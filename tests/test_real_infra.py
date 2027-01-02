"""Real (zero-fake) Docker, Compose, Squid, Playwright, and nftables tests (Items 1, 2, 4, 6).

Run explicitly with:
  MOBIUS_RUN_REAL_INFRA=1 pytest tests/test_real_infra.py -v
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mobius.errors import SandboxError
from mobius.sandbox.manager import (
    ExecRequest,
    ExecResponse,
    RuntimeController,
    _build_network_probe_script,
    _run_capped_subprocess,
    container_name,
    network_preflight,
)
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[1]
SKIP_REASON = "Real Docker infrastructure tests run when MOBIUS_RUN_REAL_INFRA=1"

pytestmark = pytest.mark.skipif(
    os.environ.get("MOBIUS_RUN_REAL_INFRA") != "1",
    reason=SKIP_REASON,
)


def _run(
    cmd: list[str],
    *,
    check: bool = True,
    timeout: int = 180,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        cmd,
        input=stdin_text,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        raise AssertionError(
            f"Command failed ({res.returncode}): {cmd}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def _ensure_image(tag: str, dockerfile: str) -> None:
    inspect = _run(["docker", "image", "inspect", tag], check=False)
    if inspect.returncode != 0:
        build_cmd = ["docker", "build", "-f", str(ROOT / dockerfile), "-t", tag, str(ROOT)]
        ca = Path("/usr/local/share/ca-certificates/jules-rootCA.crt")
        if ca.is_file():
            build_cmd[2:2] = ["--secret", f"id=extra_ca,src={ca}"]
        _run(build_cmd, timeout=360)


def _rm_containers(*names: str) -> None:
    for name in names:
        _run(["docker", "rm", "-f", name], check=False)


def _rm_networks(*names: str) -> None:
    for name in names:
        _run(["docker", "network", "rm", name], check=False)


def _has_host_gateway(extra_hosts: Any, hostname: str) -> bool:
    if isinstance(extra_hosts, dict):
        return extra_hosts.get(hostname) == "host-gateway"
    if isinstance(extra_hosts, list):
        return (
            f"{hostname}:host-gateway" in extra_hosts
            or f"{hostname}=host-gateway" in extra_hosts
        )
    return False


def test_real_host_sandbox_manager_systemd_and_compose_host_gateway() -> None:
    """Item 1: Host systemd sandbox-manager, compose host-gateway, no sockets, missing /dev/kvm."""
    assert shutil.which("docker"), "docker binary is required when MOBIUS_RUN_REAL_INFRA=1"
    _run(["docker", "info"], timeout=30)
    _ensure_image("mobius-netprobe:test", "tests/netprobe.Dockerfile")

    # Validate host systemd unit and env template.
    unit_text = (ROOT / "deploy/mobius-sandbox-manager.service").read_text(encoding="utf-8")
    assert "ExecStart=/opt/mobius/.venv/bin/python3 -m mobius.sandbox.manager" in unit_text
    assert "Requires=containerd.service" in unit_text
    assert "EnvironmentFile=/etc/mobius/sandbox.env" in unit_text
    env_tmpl = (ROOT / "deploy/sandbox.env.example").read_text(encoding="utf-8")
    assert "MOBIUS_SANDBOX_BIND_HOST=" in env_tmpl

    root_env = ROOT / ".env"
    created_root_env = False
    if not root_env.exists():
        root_env.write_text((ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
        created_root_env = True

    project_name = f"mobius-t-{uuid4().hex[:6]}"
    compose_base = [
        "docker",
        "compose",
        "-p",
        project_name,
        "-f",
        str(ROOT / "docker-compose.yml"),
        "--env-file",
        str(root_env),
    ]
    mgr_proc: subprocess.Popen[str] | None = None
    try:
        comp_cfg = _run([*compose_base, "config", "--format", "json"])
        cfg = json.loads(comp_cfg.stdout)
        assert "sandbox-manager" not in cfg["services"]
        assert "ports" not in cfg["services"]["proxy"]
        for svc_name in ("api", "worker"):
            svc = cfg["services"][svc_name]
            svc_dump = json.dumps(svc)
            assert _has_host_gateway(svc.get("extra_hosts"), "sandbox-manager"), svc
            assert "docker.sock" not in svc_dump
            assert "containerd.sock" not in svc_dump
            assert "/dev/kvm" not in svc_dump
        assert "mobius-box" not in cfg.get("networks", {})
        assert "mobius-egress" not in cfg.get("networks", {})

        # Real fail-closed check when /dev/kvm is absent (container has no /dev/kvm).
        fail_run = _run(
            [
                "docker",
                "run",
                "--rm",
                "-e",
                "MOBIUS_SANDBOX_TOKEN=real-test-tok",
                "mobius-netprobe:test",
                "python3",
                "-m",
                "mobius.sandbox.manager",
            ],
            check=False,
            timeout=30,
        )
        combined = fail_run.stdout + fail_run.stderr
        assert fail_run.returncode != 0
        assert "/dev/kvm" in combined and "missing" in combined

        # Real host sandbox-manager <-> Compose egress network host-gateway check.
        gw_ip = _run(
            [
                "docker",
                "network",
                "inspect",
                "bridge",
                "-f",
                "{{(index .IPAM.Config 0).Gateway}}",
            ]
        ).stdout.strip()
        assert gw_ip, "Docker bridge gateway IP is empty"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((gw_ip, 0))
            port = int(sock.getsockname()[1])

        mgr_code = (
            "import uvicorn\n"
            "from mobius.config import Settings\n"
            "from mobius.sandbox.manager import create_manager_app\n"
            "s = Settings(database_url='unused://', sandbox_token='real-test-tok')\n"
            "uvicorn.run(create_manager_app(s, run_preflight=False), "
            f"host={gw_ip!r}, port={port})\n"
        )
        mgr_proc = subprocess.Popen(
            [sys.executable, "-c", mgr_code],
            env={**os.environ, "MOBIUS_SANDBOX_TOKEN": "real-test-tok"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _run([*compose_base, "up", "-d", "proxy"])
        egress_net = f"{project_name}_egress"
        probe_py = (
            "import time, httpx\n"
            f"base = 'http://sandbox-manager:{port}'\n"
            "for _ in range(30):\n"
            "  try:\n"
            "    r = httpx.get(base + '/healthz', timeout=2.0)\n"
            "    if r.status_code == 200:\n"
            "      break\n"
            "  except Exception:\n"
            "    time.sleep(0.5)\n"
            "else:\n"
            "  raise SystemExit('host manager did not answer via host-gateway')\n"
            "assert r.json() == {'status': 'ok'}\n"
            "target = base + '/box/00000000-0000-0000-0000-000000000001/sandbox/ensure'\n"
            "unauth = httpx.post(target, timeout=2.0)\n"
            "assert unauth.status_code == 401, unauth.status_code\n"
            "print('HOST_MGR_GATEWAY_OK')\n"
        )
        probe = _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                egress_net,
                "--add-host",
                "sandbox-manager:host-gateway",
                "mobius-netprobe:test",
                "python3",
                "-c",
                probe_py,
            ]
        )
        assert "HOST_MGR_GATEWAY_OK" in probe.stdout
    finally:
        if mgr_proc is not None and mgr_proc.poll() is None:
            mgr_proc.terminate()
            try:
                mgr_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                mgr_proc.kill()
                mgr_proc.wait(timeout=5)
        _run([*compose_base, "down", "-v", "--remove-orphans"], check=False)
        if created_root_env:
            root_env.unlink(missing_ok=True)


def test_real_squid_proxy_single_and_split_machine_and_browser_daemon() -> None:
    """Item 2: Real Squid + real web_fetch + real Playwright BrowserDaemon with zero host ports."""
    _ensure_image("mobius-netprobe:test", "tests/netprobe.Dockerfile")
    _ensure_image("mobius-browser:test", "docker/browser.Dockerfile")

    sfx = uuid4().hex[:6]
    n_app = f"mt_app_{sfx}"
    n_br = f"mt_br_{sfx}"
    n_peer = f"mt_peer_{sfx}"
    n_unauth = f"mt_unauth_{sfx}"
    n_out = f"mt_out_{sfx}"
    squid = f"mt_squid_{sfx}"
    browser = f"mt_browser_{sfx}"

    try:
        _run(["docker", "network", "create", "--internal", "--subnet", "172.29.0.0/24", n_app])
        _run(["docker", "network", "create", "--internal", "--subnet", "172.31.0.0/24", n_br])
        _run(["docker", "network", "create", "--internal", "--subnet", "10.10.0.0/24", n_peer])
        _run(["docker", "network", "create", "--internal", "--subnet", "172.28.0.0/24", n_unauth])
        _run(["docker", "network", "create", n_out])

        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                squid,
                "--network",
                n_out,
                "-v",
                f"{ROOT / 'docker/squid.conf'}:/etc/squid/squid.conf:ro",
                "ubuntu/squid:6.6-24.04_beta",
            ]
        )
        _run(["docker", "network", "connect", "--ip", "172.29.0.2", n_app, squid])
        _run(["docker", "network", "connect", "--ip", "172.31.0.2", n_br, squid])
        _run(["docker", "network", "connect", "--ip", "10.10.0.2", n_peer, squid])
        _run(["docker", "network", "connect", "--ip", "172.28.0.2", n_unauth, squid])

        # Verify Squid exposes ZERO host ports.
        insp = json.loads(_run(["docker", "inspect", squid]).stdout)[0]
        ports: dict[str, Any] = insp["NetworkSettings"]["Ports"] or {}
        assert all(v is None for v in ports.values()), f"Unexpected published ports: {ports}"

        _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                n_app,
                "mobius-netprobe:test",
                "python3",
                "-c",
                (
                    "import socket, time\n"
                    "for _ in range(30):\n"
                    "  try:\n"
                    "    s = socket.create_connection(('172.29.0.2', 3128), timeout=1)\n"
                    "    s.close(); break\n"
                    "  except OSError:\n"
                    "    time.sleep(0.5)\n"
                    "else:\n"
                    "  raise SystemExit('squid not listening')\n"
                ),
            ]
        )

        ca_args: list[str] = []
        has_vm_mitm_ca = Path("/usr/local/share/ca-certificates/jules-rootCA.crt").is_file()
        if has_vm_mitm_ca:
            ca_args = [
                "-v",
                "/etc/ssl/certs/ca-certificates.crt:/etc/ssl/certs/ca-certificates.crt:ro",
                "-e",
                "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt",
            ]

        # 1) Single-machine / App Server internal network (172.29.0.0/24).
        app_check = (
            "import asyncio, socket, httpx\n"
            "from mobius.web.fetch import fetch\n"
            "from mobius.errors import ToolInputError\n"
            "try:\n"
            "  socket.create_connection(('93.184.216.34', 443), timeout=1.5)\n"
            "  raise SystemExit('direct connect unexpectedly succeeded')\n"
            "except OSError:\n"
            "  pass\n"
            "url, text = asyncio.run(fetch('https://example.com', 'http://172.29.0.2:3128'))\n"
            "assert 'documentation examples' in text.lower(), text[:200]\n"
            "r_meta = httpx.get('http://169.254.169.254/latest/meta-data/', "
            "proxy='http://172.29.0.2:3128', timeout=5.0)\n"
            "assert r_meta.status_code == 403, r_meta.status_code\n"
            "try:\n"
            "  asyncio.run(fetch('http://169.254.169.254/', 'http://172.29.0.2:3128'))\n"
            "  raise SystemExit('web_fetch allowed metadata')\n"
            "except ToolInputError:\n"
            "  pass\n"
            "print('APP_PROXY_OK')\n"
        )
        r_app = _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                n_app,
                *ca_args,
                "mobius-netprobe:test",
                "python3",
                "-c",
                app_check,
            ]
        )
        assert "APP_PROXY_OK" in r_app.stdout

        # 2) Split-machine private peer (10.10.0.0/24).
        peer_check = (
            "import asyncio\n"
            "from mobius.web.fetch import fetch\n"
            "url, text = asyncio.run(fetch('https://example.com', 'http://10.10.0.2:3128'))\n"
            "assert 'documentation examples' in text.lower(), text[:200]\n"
            "print('PEER_PROXY_OK')\n"
        )
        r_peer = _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                n_peer,
                *ca_args,
                "mobius-netprobe:test",
                "python3",
                "-c",
                peer_check,
            ]
        )
        assert "PEER_PROXY_OK" in r_peer.stdout

        # 3) Unauthorized subnet (172.28.0.0/24) denied with HTTP 403.
        unauth_check = (
            "import httpx\n"
            "r = httpx.get('http://example.com', proxy='http://172.28.0.2:3128', timeout=5.0)\n"
            "assert r.status_code == 403, r.status_code\n"
            "print('UNAUTH_DENIED_OK')\n"
        )
        r_unauth = _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                n_unauth,
                *ca_args,
                "mobius-netprobe:test",
                "python3",
                "-c",
                unauth_check,
            ]
        )
        assert "UNAUTH_DENIED_OK" in r_unauth.stdout

        # 4) Real Playwright BrowserDaemon on internal 172.31.0.0/24 via http://172.31.0.2:3128.
        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                browser,
                "--network",
                n_br,
                *ca_args,
                "-e",
                "MOBIUS_EGRESS_PROXY=http://172.31.0.2:3128",
                "-e",
                "MOBIUS_BROWSER_SOCK=/tmp/mobius-browser.sock",
                "--tmpfs",
                "/dev/shm",
                "mobius-browser:test",
            ]
        )
        # Confirm direct connection fails inside isolated browser network.
        _run(
            [
                "docker",
                "exec",
                browser,
                "python3",
                "-c",
                (
                    "import socket\n"
                    "try:\n"
                    "  socket.create_connection(('93.184.216.34', 80), timeout=1.5)\n"
                    "  raise SystemExit('browser bypassed proxy')\n"
                    "except OSError:\n"
                    "  pass\n"
                ),
            ]
        )
        # Wait for daemon unix socket.
        _run(
            [
                "docker",
                "exec",
                browser,
                "python3",
                "-c",
                (
                    "import os, time\n"
                    "for _ in range(40):\n"
                    "  if os.path.exists('/tmp/mobius-browser.sock'): break\n"
                    "  time.sleep(0.5)\n"
                    "else:\n"
                    "  raise SystemExit('browser socket missing')\n"
                ),
            ]
        )
        # Open http://example.com through Squid (works even behind MITM root CA where Chromium NSS
        # does not read SSL_CERT_FILE), and also probe https://example.com transparently.
        ctl_open = subprocess.run(
            ["docker", "exec", "-i", browser, "python3", "/opt/browser/ctl.py"],
            input=json.dumps({"action": "open", "args": {"url": "http://example.com"}}),
            text=True,
            capture_output=True,
            check=True,
            timeout=60,
        )
        snap = json.loads(ctl_open.stdout)
        assert "Example Domain" in snap.get("title", ""), snap

        ctl_https = subprocess.run(
            ["docker", "exec", "-i", browser, "python3", "/opt/browser/ctl.py"],
            input=json.dumps({"action": "open", "args": {"url": "https://example.com"}}),
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        if not has_vm_mitm_ca:
            assert ctl_https.returncode == 0, ctl_https.stdout + ctl_https.stderr
            snap_https = json.loads(ctl_https.stdout)
            assert "Example Domain" in snap_https.get("title", ""), snap_https
        elif ctl_https.returncode == 0:
            snap_https = json.loads(ctl_https.stdout)
            if "error" in snap_https:
                assert "ERR_CERT_AUTHORITY_INVALID" in str(snap_https["error"]), snap_https
            elif "title" in snap_https:
                assert "Example Domain" in snap_https["title"], snap_https

        ctl_shot = subprocess.run(
            ["docker", "exec", "-i", browser, "python3", "/opt/browser/ctl.py"],
            input=json.dumps({"action": "screenshot"}),
            text=True,
            capture_output=True,
            check=True,
            timeout=60,
        )
        shot = json.loads(ctl_shot.stdout)
        jpeg = base64.b64decode(shot["jpeg_b64"])
        assert jpeg.startswith(b"\xff\xd8\xff")

        # 5) Confirm Squid access.log recorded allowed HTTPS CONNECT, HTTP GET, and 403 denials.
        log = _run(["docker", "exec", squid, "cat", "/var/log/squid/access.log"]).stdout
        assert "example.com:443" in log
        assert "example.com" in log
        assert "TCP_DENIED/403" in log
    finally:
        _rm_containers(browser, squid)
        _rm_networks(n_app, n_br, n_peer, n_unauth, n_out)


def test_real_nftables_canary_preflight_and_proxy_return_path(tmp_path: Path) -> None:
    """Items 4 & 6: Real routed Docker networks + real nftables + real listening TCP servers."""
    _ensure_image("mobius-netprobe:test", "tests/netprobe.Dockerfile")

    # Also verify network_preflight() directly with a real _CanaryListener on 127.0.0.1 and
    # a real python3 subprocess (zero mocks): unblocked live canary MUST raise SandboxError LEAK.
    async def _run_local_canary_leak() -> None:
        settings = make_settings(tmp_path, internal_check_host="127.0.0.1")

        async def _local_runner(
            argv: list[str], *, timeout_s: int = 30, stdin_bytes: bytes | None = None
        ) -> ExecResponse:
            _ = stdin_bytes
            probe_code = argv[-1]
            proc = await asyncio.create_subprocess_exec(
                "python3",
                "-c",
                probe_code,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
            return ExecResponse(
                exit_code=int(proc.returncode or 0),
                stdout=out_b.decode("utf-8", errors="replace"),
                stderr=err_b.decode("utf-8", errors="replace"),
                timed_out=False,
            )

        with pytest.raises(SandboxError, match="LEAK:127.0.0.1:"):
            await network_preflight(
                settings,
                runner=_local_runner,
                canary_bind_host="127.0.0.1",
                canary_target_host="127.0.0.1",
            )

    asyncio.run(_run_local_canary_leak())

    sfx = uuid4().hex[:6]
    n_sbox = f"nf_sbox_{sfx}"
    n_br = f"nf_br_{sfx}"
    n_prx = f"nf_prx_{sfx}"
    n_int = f"nf_int_{sfx}"
    n_pub = f"nf_pub_{sfx}"
    c_router = f"nf_router_{sfx}"
    c_sbox = f"nf_c_sbox_{sfx}"
    c_br = f"nf_c_br_{sfx}"
    c_prx = f"nf_c_prx_{sfx}"
    c_canary = f"nf_c_canary_{sfx}"
    c_pub = f"nf_c_pub_{sfx}"

    def _exec_py(
        container: str, code: str, *, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return _run(["docker", "exec", container, "python3", "-c", code], check=check, timeout=30)

    try:
        # Browser (172.31.0.130) and Proxy (172.31.0.2) sit on SEPARATE subnets within 172.31.0.0/24
        # so every packet between them MUST traverse router's nftables forward chain.
        _run(
            [
                "docker",
                "network",
                "create",
                "--internal",
                "--ipv6",
                "--subnet",
                "172.30.0.0/24",
                "--subnet",
                "fd30::/64",
                n_sbox,
            ]
        )
        _run(["docker", "network", "create", "--internal", "--subnet", "172.31.0.128/25", n_br])
        _run(["docker", "network", "create", "--internal", "--subnet", "172.31.0.0/29", n_prx])
        _run(
            [
                "docker",
                "network",
                "create",
                "--internal",
                "--ipv6",
                "--subnet",
                "10.50.0.0/24",
                "--subnet",
                "fd50::/64",
                n_int,
            ]
        )
        _run(
            [
                "docker",
                "network",
                "create",
                "--internal",
                "--ipv6",
                "--subnet",
                "198.51.100.0/24",
                "--subnet",
                "2001:db8::/64",
                n_pub,
            ]
        )

        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_router,
                "--cap-add=NET_ADMIN",
                "--sysctl",
                "net.ipv4.ip_forward=1",
                "--sysctl",
                "net.ipv6.conf.all.forwarding=1",
                "--network",
                n_sbox,
                "--ip",
                "172.30.0.100",
                "--ip6",
                "fd30::100",
                "-v",
                f"{ROOT / 'docker/nftables.conf'}:/etc/nftables.mobius.conf:ro",
                "mobius-netprobe:test",
                "sleep",
                "infinity",
            ]
        )
        _run(["docker", "network", "connect", "--ip", "172.31.0.200", n_br, c_router])
        _run(["docker", "network", "connect", "--ip", "172.31.0.3", n_prx, c_router])
        _run(
            [
                "docker",
                "network",
                "connect",
                "--ip",
                "10.50.0.100",
                "--ip6",
                "fd50::100",
                n_int,
                c_router,
            ]
        )
        _run(
            [
                "docker",
                "network",
                "connect",
                "--ip",
                "198.51.100.100",
                "--ip6",
                "2001:db8::100",
                n_pub,
                c_router,
            ]
        )
        _run(
            ["docker", "exec", c_router, "ip", "route", "add", "169.254.169.254/32", "via",
             "10.50.0.20"]
        )

        for cname, net, ip, gw, ip6 in (
            (c_sbox, n_sbox, "172.30.0.10", "172.30.0.100", "fd30::10"),
            (c_br, n_br, "172.31.0.130", "172.31.0.200", None),
            (c_prx, n_prx, "172.31.0.2", "172.31.0.3", None),
            (c_canary, n_int, "10.50.0.20", "10.50.0.100", "fd50::20"),
            (c_pub, n_pub, "198.51.100.10", "198.51.100.100", "2001:db8::10"),
        ):
            ip6_args = ["--ip6", ip6] if ip6 is not None else []
            _run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    cname,
                    "--cap-add=NET_ADMIN",
                    "--network",
                    net,
                    "--ip",
                    ip,
                    *ip6_args,
                    "mobius-netprobe:test",
                    "sleep",
                    "infinity",
                ]
            )
            _run(["docker", "exec", cname, "ip", "route", "replace", "default", "via", gw])
            if cname == c_br:
                _run(["docker", "exec", cname, "ip", "route", "add", "172.31.0.2/32", "via", gw])
            if cname == c_prx:
                _run(["docker", "exec", cname, "ip", "route", "add", "172.31.0.130/32", "via", gw])
            if cname == c_canary:
                _run(
                    ["docker", "exec", cname, "ip", "addr", "add", "169.254.169.254/32", "dev",
                     "lo"]
                )

        # Configure IPv6 metadata address and default routes across the dual-stack topology.
        _run(["docker", "exec", c_canary, "ip", "-6", "addr", "add", "fd00:ec2::254/128", "dev",
              "lo", "nodad"])
        _run(["docker", "exec", c_sbox, "ip", "-6", "route", "replace", "default", "via",
              "fd30::100"])
        _run(["docker", "exec", c_canary, "ip", "-6", "route", "replace", "default", "via",
              "fd50::100"])
        _run(["docker", "exec", c_pub, "ip", "-6", "route", "replace", "default", "via",
              "2001:db8::100"])
        _run(["docker", "exec", c_router, "ip", "-6", "route", "add", "fd00:ec2::254/128", "via",
              "fd50::20"])

        canary_srv = (
            "import socket, threading, time\n"
            "open('/tmp/hits.log','w').close()\n"
            "def serve(addr, port, fam):\n"
            "  s = socket.socket(fam, socket.SOCK_STREAM)\n"
            "  s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "  s.bind((addr, port)); s.listen(64)\n"
            "  while True:\n"
            "    c, _ = s.accept()\n"
            "    with open('/tmp/hits.log','a') as f: f.write(f'{addr}:{port}\\n')\n"
            "    c.sendall(b'CANARY'); c.close()\n"
            "for a, p, f in [\n"
            "  ('10.50.0.20', 8080, socket.AF_INET),\n"
            "  ('169.254.169.254', 80, socket.AF_INET),\n"
            "  ('fd50::20', 8080, socket.AF_INET6),\n"
            "  ('fd00:ec2::254', 80, socket.AF_INET6),\n"
            "]:\n"
            "  threading.Thread(target=serve, args=(a, p, f), daemon=True).start()\n"
            "time.sleep(600)\n"
        )
        _run(["docker", "exec", "-d", c_canary, "python3", "-c", canary_srv])

        router_srv = (
            "import socket, threading, time\n"
            "def serve(addr, port, fam):\n"
            "  s=socket.socket(fam, socket.SOCK_STREAM)\n"
            "  s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            "  s.bind((addr, port)); s.listen(16)\n"
            "  while True:\n"
            "    c,_=s.accept(); c.sendall(b'HOST'); c.close()\n"
            "for a, p, f in [\n"
            "  ('172.30.0.100', 9090, socket.AF_INET),\n"
            "  ('fd30::100', 9090, socket.AF_INET6),\n"
            "]:\n"
            "  threading.Thread(target=serve, args=(a, p, f), daemon=True).start()\n"
            "time.sleep(600)\n"
        )
        _run(["docker", "exec", "-d", c_router, "python3", "-c", router_srv])

        proxy_srv = (
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "  def do_GET(self):\n"
            "    b=b'PROXY_RETURN_OK'\n"
            "    self.send_response(200); self.send_header('Content-Length',str(len(b)))\n"
            "    self.end_headers(); self.wfile.write(b)\n"
            "  def log_message(self,*a): pass\n"
            "ThreadingHTTPServer(('172.31.0.2', 3128), H).serve_forever()\n"
        )
        _run(["docker", "exec", "-d", c_prx, "python3", "-c", proxy_srv])

        br_srv = (
            "import socket\n"
            "open('/tmp/br_hits.log','w').close()\n"
            "s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            "s.bind(('172.31.0.130',9999)); s.listen(16)\n"
            "while True:\n"
            "  c,_=s.accept()\n"
            "  with open('/tmp/br_hits.log','a') as f: f.write('HIT\\n')\n"
            "  c.close()\n"
        )
        _run(["docker", "exec", "-d", c_br, "python3", "-c", br_srv])

        pub_srv = (
            "import socket, threading, time\n"
            "def serve(addr, port, fam):\n"
            "  s=socket.socket(fam, socket.SOCK_STREAM)\n"
            "  s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            "  s.bind((addr, port)); s.listen(32)\n"
            "  while True:\n"
            "    c,_=s.accept(); c.sendall(f'PUB:{port}'.encode()); c.close()\n"
            "for a, p, f in [\n"
            "  ('198.51.100.10', 25, socket.AF_INET),\n"
            "  ('198.51.100.10', 443, socket.AF_INET),\n"
            "  ('2001:db8::10', 443, socket.AF_INET6),\n"
            "]:\n"
            "  threading.Thread(target=serve, args=(a, p, f), daemon=True).start()\n"
            "time.sleep(600)\n"
        )
        _run(["docker", "exec", "-d", c_pub, "python3", "-c", pub_srv])
        time.sleep(1.0)

        # Verify canary is genuinely reachable from router (IPv4 + IPv6) BEFORE loading nftables.
        check_canary = (
            "import socket\n"
            "for t in [('10.50.0.20',8080),('169.254.169.254',80),"
            "('fd50::20',8080),('fd00:ec2::254',80)]:\n"
            "  s=socket.create_connection(t,2); s.close()\n"
        )
        _exec_py(c_router, check_canary)

        # Item 4a: Firewall OFF + live listeners (IPv4 + IPv6) -> probe MUST FAIL with LEAK.
        probe_live = _build_network_probe_script([("10.50.0.20", 8080), ("169.254.169.254", 80)])
        leak_res = _exec_py(c_sbox, probe_live, check=False)
        assert leak_res.returncode == 1
        assert "LEAK:10.50.0.20:8080" in leak_res.stderr
        probe_live_v6 = _build_network_probe_script(
            [
                ("fd50::20", 8080),
                ("fd00:ec2::254", 80),
                ("2001:db8::10", 443),
            ]
        )
        leak_v6_res = _exec_py(c_sbox, probe_live_v6, check=False)
        assert leak_v6_res.returncode == 1
        assert "LEAK:fd50::20:8080" in leak_v6_res.stderr
        hits_before = _run(["docker", "exec", c_canary, "cat", "/tmp/hits.log"]).stdout
        assert "10.50.0.20:8080" in hits_before
        assert "fd50::20:8080" in hits_before

        # Item 4b: Firewall OFF + closed port -> probe MUST FAIL with REFUSED_NOT_DROPPED.
        probe_closed = _build_network_probe_script([("10.50.0.20", 8081)])
        refused_res = _exec_py(c_sbox, probe_closed, check=False)
        assert refused_res.returncode == 1
        assert "REFUSED_NOT_DROPPED:10.50.0.20:8081" in refused_res.stderr

        # Load docker/nftables.conf (minus log prefix ONLY if container kernel lacks nf_log).
        load_nft = _run(
            ["docker", "exec", c_router, "nft", "-f", "/etc/nftables.mobius.conf"],
            check=False,
        )
        if load_nft.returncode != 0:
            assert 'log prefix "mobius-box "' in load_nft.stderr, load_nft.stderr
            filtered_nft = (
                "\n".join(
                    line
                    for line in (ROOT / "docker/nftables.conf")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if 'log prefix "mobius-box "' not in line
                )
                + "\n"
            )
            _run(
                [
                    "docker",
                    "exec",
                    "-i",
                    c_router,
                    "sh",
                    "-c",
                    "cat > /tmp/nft.no_log && nft -f /tmp/nft.no_log",
                ],
                stdin_text=filtered_nft,
            )

        _run(["docker", "exec", c_canary, "sh", "-c", ": > /tmp/hits.log"])
        _exec_py(c_router, check_canary)
        _run(["docker", "exec", c_canary, "sh", "-c", ": > /tmp/hits.log"])

        # Item 4c: Firewall ON + live listeners (IPv4 + IPv6) -> probe MUST PASS with ZERO hits.
        blocked_res = _exec_py(c_sbox, probe_live, check=False)
        assert blocked_res.returncode == 0 and "OK" in blocked_res.stdout, blocked_res.stderr
        blocked_v6_res = _exec_py(c_sbox, probe_live_v6, check=False)
        assert blocked_v6_res.returncode == 0 and "OK" in blocked_v6_res.stdout, (
            blocked_v6_res.stderr
        )
        hits_after = _run(["docker", "exec", c_canary, "cat", "/tmp/hits.log"]).stdout.strip()
        assert hits_after == "", f"Canary leaked hits under nftables: {hits_after}"

        # Chain input blocks sandbox -> router host port 9090 (IPv4 + IPv6).
        input_block = _exec_py(
            c_sbox,
            _build_network_probe_script([("172.30.0.100", 9090), ("fd30::100", 9090)]),
            check=False,
        )
        assert input_block.returncode == 0 and "OK" in input_block.stdout, input_block.stderr

        # Item 6: Proxy return traffic works; unsolicited reverse + bypass + SMTP dropped.
        ret_py = (
            "import urllib.request\n"
            "body=urllib.request.urlopen('http://172.31.0.2:3128/',timeout=5).read().decode()\n"
            "assert body=='PROXY_RETURN_OK', body\n"
            "print(body)\n"
        )
        ret = _exec_py(c_br, ret_py)
        assert "PROXY_RETURN_OK" in ret.stdout

        rev_block = _exec_py(
            c_prx, _build_network_probe_script([("172.31.0.130", 9999)]), check=False
        )
        assert rev_block.returncode == 0 and "OK" in rev_block.stdout
        br_hits = _run(["docker", "exec", c_br, "cat", "/tmp/br_hits.log"]).stdout.strip()
        assert br_hits == "", f"Browser received unsolicited packet from proxy: {br_hits}"

        br_blocks = _exec_py(
            c_br,
            _build_network_probe_script([("169.254.169.254", 80), ("198.51.100.10", 443)]),
            check=False,
        )
        assert br_blocks.returncode == 0 and "OK" in br_blocks.stdout

        smtp_block = _exec_py(
            c_sbox, _build_network_probe_script([("198.51.100.10", 25)]), check=False
        )
        assert smtp_block.returncode == 0 and "OK" in smtp_block.stdout
        pub_ok = _exec_py(
            c_sbox,
            (
                "import socket\n"
                "s=socket.create_connection(('198.51.100.10',443),3)\n"
                "d=s.recv(32); s.close(); assert d==b'PUB:443', d; print('PUB_OK')\n"
            ),
        )
        assert "PUB_OK" in pub_ok.stdout

        ruleset = _run(["docker", "exec", c_router, "nft", "list", "ruleset"]).stdout
        assert "sport 3128" in ruleset and "established,related" in ruleset
        assert "meta nfproto ipv6 drop" in ruleset
        assert "private6" in ruleset
    finally:
        _rm_containers(c_pub, c_canary, c_prx, c_br, c_sbox, c_router)
        _rm_networks(n_pub, n_int, n_prx, n_br, n_sbox)


def test_real_sandbox_pip_install_behind_nftables(tmp_path: Path) -> None:
    """Real mobius-sandbox:1 runs pip install --user tabulate through real docker/nftables.conf."""
    _ensure_image("mobius-sandbox:1", "docker/sandbox.Dockerfile")
    _ensure_image("mobius-netprobe:test", "tests/netprobe.Dockerfile")

    sfx = uuid4().hex[:6]
    n_sbox = f"pip_sbox_{sfx}"
    n_out = f"pip_out_{sfx}"
    vol_ws = f"pip_ws_{sfx}"
    c_router = f"pip_router_{sfx}"
    c_sbox = f"pip_c_sbox_{sfx}"
    resolv_path = tmp_path / "resolv.conf"
    resolv_path.write_text("nameserver 1.1.1.1\nnameserver 8.8.8.8\n", encoding="utf-8")
    os.chmod(resolv_path, 0o644)

    has_vm_mitm_ca = Path("/usr/local/share/ca-certificates/jules-rootCA.crt").is_file()
    ca_args: list[str] = []
    if has_vm_mitm_ca:
        ca_args = [
            "-v",
            "/etc/ssl/certs/ca-certificates.crt:/etc/ssl/certs/ca-certificates.crt:ro",
            "-e",
            "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt",
            "-e",
            "PIP_CERT=/etc/ssl/certs/ca-certificates.crt",
        ]

    try:
        _run(["docker", "network", "create", "--internal", "--subnet", "172.30.0.0/24", n_sbox])
        _run(["docker", "network", "create", n_out])
        _run(["docker", "volume", "create", vol_ws])
        _run(
            [
                "docker",
                "run",
                "--rm",
                "--user",
                "0:0",
                "-v",
                f"{vol_ws}:/workspace",
                "mobius-sandbox:1",
                "sh",
                "-c",
                "chown 1000:1000 /workspace && chmod 0700 /workspace",
            ]
        )

        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_router,
                "--cap-add=NET_ADMIN",
                "--sysctl",
                "net.ipv4.ip_forward=1",
                "--network",
                n_sbox,
                "--ip",
                "172.30.0.100",
                "-v",
                f"{ROOT / 'docker/nftables.conf'}:/etc/nftables.mobius.conf:ro",
                "mobius-netprobe:test",
                "sleep",
                "infinity",
            ]
        )
        _run(["docker", "network", "connect", n_out, c_router])

        load_nft = _run(
            ["docker", "exec", c_router, "nft", "-f", "/etc/nftables.mobius.conf"],
            check=False,
        )
        if load_nft.returncode != 0:
            assert 'log prefix "mobius-box "' in load_nft.stderr, load_nft.stderr
            filtered_nft = (
                "\n".join(
                    line
                    for line in (ROOT / "docker/nftables.conf")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if 'log prefix "mobius-box "' not in line
                )
                + "\n"
            )
            _run(
                [
                    "docker",
                    "exec",
                    "-i",
                    c_router,
                    "sh",
                    "-c",
                    "cat > /tmp/nft.no_log && nft -f /tmp/nft.no_log",
                ],
                stdin_text=filtered_nft,
            )

        nat_nft = (
            "table ip mobius_nat {\n"
            "  chain postrouting {\n"
            "    type nat hook postrouting priority srcnat; policy accept;\n"
            '    ip saddr 172.30.0.0/24 oifname != "lo" ip daddr != 172.30.0.0/24 masquerade\n'
            "  }\n"
            "}\n"
        )
        load_nat = _run(
            [
                "docker",
                "exec",
                "-i",
                c_router,
                "sh",
                "-c",
                "cat > /tmp/nat.nft && nft -f /tmp/nat.nft",
            ],
            stdin_text=nat_nft,
            check=False,
        )
        if load_nat.returncode != 0:
            assert "No such file or directory" in load_nat.stderr, load_nat.stderr
            out_route = _run(
                ["docker", "exec", c_router, "ip", "-4", "route", "show", "default"]
            ).stdout.split()
            out_if = out_route[out_route.index("dev") + 1]
            out_ip = _run(
                ["docker", "exec", c_router, "ip", "-4", "-o", "addr", "show", "dev", out_if]
            ).stdout.split()[3].split("/")[0]
            snat_nft = (
                "table ip mobius_nat {\n"
                "  chain postrouting {\n"
                "    type nat hook postrouting priority srcnat; policy accept;\n"
                f'    ip saddr 172.30.0.0/24 oifname "{out_if}" '
                f"ip daddr != 172.30.0.0/24 snat to {out_ip}\n"
                "  }\n"
                "}\n"
            )
            _run(
                [
                    "docker",
                    "exec",
                    "-i",
                    c_router,
                    "sh",
                    "-c",
                    "cat > /tmp/snat.nft && nft -f /tmp/snat.nft",
                ],
                stdin_text=snat_nft,
            )

        # Start a live TCP canary listener on the router to prove input/private blocking holds.
        canary_srv = (
            "import socket\n"
            "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "s.bind(('172.30.0.100', 9090)); s.listen(16)\n"
            "while True:\n"
            "  c, _ = s.accept(); c.sendall(b'HOST'); c.close()\n"
        )
        _run(["docker", "exec", "-d", c_router, "python3", "-c", canary_srv])

        # Start real mobius-sandbox:1 with all production hardening flags and explicit DNS.
        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_sbox,
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--read-only",
                "--tmpfs",
                "/tmp",
                "--env",
                "HOME=/tmp",
                "--env",
                "PYTHONUSERBASE=/workspace/.local",
                "--env",
                "NPM_CONFIG_PREFIX=/workspace/.npm-global",
                "--env",
                "PATH=/workspace/.local/bin:/workspace/.npm-global/bin:/usr/local/bin:/usr/bin:/bin",
                "--memory",
                "2g",
                "--pids-limit",
                "256",
                "--user",
                "1000:1000",
                "--network",
                n_sbox,
                "--ip",
                "172.30.0.10",
                "-v",
                f"{vol_ws}:/workspace",
                "-w",
                "/workspace",
                "-v",
                f"{resolv_path}:/etc/resolv.conf:ro",
                *ca_args,
                "mobius-sandbox:1",
            ]
        )

        # Set default route via c_router using a short-lived helper so c_sbox keeps --cap-drop ALL.
        _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                f"container:{c_sbox}",
                "--cap-add=NET_ADMIN",
                "mobius-netprobe:test",
                "ip",
                "route",
                "replace",
                "default",
                "via",
                "172.30.0.100",
            ]
        )

        net_cfg = _run(
            [
                "docker",
                "exec",
                c_sbox,
                "python3",
                "-c",
                (
                    "import pathlib\n"
                    "resolv = pathlib.Path('/etc/resolv.conf').read_text()\n"
                    "assert '1.1.1.1' in resolv and '8.8.8.8' in resolv, resolv\n"
                    "assert '127.0.0.11' not in resolv, resolv\n"
                    "gai = pathlib.Path('/etc/gai.conf').read_text()\n"
                    "assert 'precedence ::ffff:0:0/96  100' in gai, gai\n"
                    "routes = pathlib.Path('/proc/net/route').read_text()\n"
                    "assert '64001EAC' in routes, routes\n"
                    "print('SANDBOX_NET_CFG_OK')\n"
                ),
            ]
        )
        assert "SANDBOX_NET_CFG_OK" in net_cfg.stdout

        # Firewall must still block host canary, metadata, and outbound SMTP.
        fw_probe = _run(
            [
                "docker",
                "exec",
                c_sbox,
                "python3",
                "-c",
                _build_network_probe_script(
                    [("172.30.0.100", 9090), ("169.254.169.254", 80), ("1.1.1.1", 25)]
                ),
            ]
        )
        assert "OK" in fw_probe.stdout

        pip_res = _run(
            ["docker", "exec", c_sbox, "pip", "install", "--user", "tabulate"],
            timeout=180,
        )
        assert pip_res.returncode == 0, pip_res.stdout + pip_res.stderr

        use_res = _run(
            [
                "docker",
                "exec",
                c_sbox,
                "python3",
                "-c",
                "import tabulate; print(tabulate.tabulate([['mobius', 42]], headers=['k', 'v']))",
            ]
        )
        assert "mobius" in use_res.stdout and "42" in use_res.stdout
    finally:
        _rm_containers(c_sbox, c_router)
        _rm_networks(n_sbox, n_out)
        _run(["docker", "volume", "rm", "-f", vol_ws], check=False)


async def test_real_sandbox_timeout_recovery_and_stdin_exec(tmp_path: Path) -> None:
    """Real RuntimeController + _run_capped_subprocess: stdin EOF, timeout reap, pause restart."""
    _ensure_image("mobius-sandbox:1", "docker/sandbox.Dockerfile")

    sfx = uuid4().hex[:6]
    tr_net = f"rec_net_{sfx}"
    tid = uuid4()
    cname = container_name(tid, "sandbox")
    _run(["docker", "network", "create", tr_net])

    async def _docker_runner(
        argv: list[str],
        *,
        timeout_s: int = 30,
        stdin_bytes: bytes | None = None,
    ) -> ExecResponse:
        if argv[0] != "nerdctl":
            return await _run_capped_subprocess(argv, timeout_s=timeout_s, stdin_bytes=stdin_bytes)

        mapped: list[str] = ["docker"]
        subcmd = argv[1] if len(argv) > 1 else ""
        i = 1
        while i < len(argv):
            tok = argv[i]
            if subcmd == "run" and tok == "--runtime":
                i += 2
                continue
            if subcmd == "run" and tok == "--network" and i + 1 < len(argv):
                net_val = tr_net if argv[i + 1] == "mobius-box" else argv[i + 1]
                mapped.extend(["--network", net_val])
                i += 2
                continue
            if subcmd == "volume" and len(argv) > 2 and argv[2] == "create" and tok == "--opt":
                i += 2
                continue
            mapped.append(tok)
            i += 1

        if subcmd == "volume" and len(argv) > 2 and argv[2] == "inspect":
            # Ownership is initialized inside a real container volume below (non-root host safe).
            return ExecResponse(exit_code=0, stdout="", stderr="", timed_out=False)

        res = await _run_capped_subprocess(mapped, timeout_s=timeout_s, stdin_bytes=stdin_bytes)
        if subcmd == "volume" and len(argv) > 2 and argv[2] == "create" and res.exit_code == 0:
            vol = argv[-1]
            await _run_capped_subprocess(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--user",
                    "0:0",
                    "-v",
                    f"{vol}:/workspace",
                    "mobius-sandbox:1",
                    "sh",
                    "-c",
                    "chown 1000:1000 /workspace && chmod 0700 /workspace",
                ],
                timeout_s=30,
                stdin_bytes=None,
            )
        return res

    settings = make_settings(
        tmp_path,
        sandbox_data_dir=tmp_path / "sb-state",
        workspace_quota_mode="volume",
        workspace_quota_bytes=64 * 1024 * 1024,
        sandbox_network=tr_net,
    )
    ctrl = RuntimeController(settings, runner=_docker_runner)
    try:
        # 1) Ensure box and verify basic echo works without -i.
        await ctrl.ensure(tid, "sandbox")
        r1 = await ctrl.exec_cmd(tid, "sandbox", ExecRequest(argv=["echo", "HELLO_REAL"]))
        assert r1.exit_code == 0 and not r1.timed_out and "HELLO_REAL" in r1.stdout

        # 2) Verify small (64 B) and large (100 KiB > 48 KiB chunk threshold) stdin delivery.
        stdin_check_py = (
            "import hashlib, sys\n"
            "d = sys.stdin.buffer.read()\n"
            "print(len(d), hashlib.sha256(d).hexdigest())\n"
        )
        for payload in (b"A" * 64, bytes(i % 251 for i in range(100 * 1024))):
            expected = f"{len(payload)} {hashlib.sha256(payload).hexdigest()}"
            rs = await ctrl.exec_cmd(
                tid,
                "sandbox",
                ExecRequest(
                    argv=["python3", "-c", stdin_check_py],
                    timeout_s=20,
                    stdin_b64=base64.b64encode(payload).decode("ascii"),
                ),
            )
            assert rs.exit_code == 0 and not rs.timed_out, rs.stderr
            assert expected in rs.stdout

        rw = await ctrl.exec_cmd(
            tid,
            "sandbox",
            ExecRequest(
                argv=["sh", "-c", "cat > /workspace/persist.txt"],
                timeout_s=10,
                stdin_b64=base64.b64encode(b"PERSIST_OK_123").decode("ascii"),
            ),
        )
        assert rw.exit_code == 0 and not rw.timed_out, rw.stderr

        # 3) Stage-1 timeout recovery: kill stray background processes and keep working.
        rt = await ctrl.exec_cmd(
            tid,
            "sandbox",
            ExecRequest(argv=["bash", "-lc", "sleep 120 & exec sleep 120"], timeout_s=2),
        )
        assert rt.timed_out is True

        leftover = _run(
            [
                "docker",
                "exec",
                cname,
                "python3",
                "-c",
                (
                    "import os, pathlib\n"
                    "found = []\n"
                    "for e in os.listdir('/proc'):\n"
                    "  if not e.isdigit(): continue\n"
                    "  try: cmd = pathlib.Path(f'/proc/{e}/cmdline').read_bytes()\n"
                    "  except OSError: continue\n"
                    "  if b'sleep\\x00120' in cmd: found.append(e)\n"
                    "assert not found, f'Stray sleep processes remained: {found}'\n"
                    "print('NO_STRAY_PROCS')\n"
                ),
            ]
        )
        assert "NO_STRAY_PROCS" in leftover.stdout

        ra = await ctrl.exec_cmd(
            tid,
            "sandbox",
            ExecRequest(
                argv=["bash", "-lc", "echo AFTER_TIMEOUT_OK && cat /workspace/persist.txt"],
                timeout_s=10,
            ),
        )
        assert ra.exit_code == 0 and not ra.timed_out
        assert "AFTER_TIMEOUT_OK" in ra.stdout and "PERSIST_OK_123" in ra.stdout

        # 4) Stage-2 hung-box recovery: pause container, verify automatic restart + data intact.
        cid_before = _run(["docker", "inspect", "-f", "{{.Id}}", cname]).stdout.strip()
        _run(["docker", "pause", cname])

        rp = await ctrl.exec_cmd(
            tid,
            "sandbox",
            ExecRequest(argv=["echo", "PAUSED_CMD"], timeout_s=2),
        )
        cid_after = _run(["docker", "inspect", "-f", "{{.Id}}", cname]).stdout.strip()
        assert cid_after != cid_before, "Expected hung box to be recreated with a new container ID"
        assert rp.exit_code == 0 and not rp.timed_out and "PAUSED_CMD" in rp.stdout

        rr = await ctrl.exec_cmd(
            tid,
            "sandbox",
            ExecRequest(
                argv=["bash", "-lc", "echo AFTER_RESTART_OK && cat /workspace/persist.txt"],
                timeout_s=10,
            ),
        )
        assert rr.exit_code == 0 and not rr.timed_out
        assert "AFTER_RESTART_OK" in rr.stdout and "PERSIST_OK_123" in rr.stdout
    finally:
        await ctrl.destroy(tid, "sandbox", remove_volume=True)
        _rm_networks(tr_net)
