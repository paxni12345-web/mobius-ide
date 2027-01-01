"""Real (zero-fake) Docker, Compose, Squid, Playwright, and nftables tests (Items 1, 2, 4, 6).

Run explicitly with:
  MOBIUS_RUN_REAL_INFRA=1 pytest tests/test_real_infra.py -v
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mobius.errors import SandboxError
from mobius.sandbox.manager import (
    ExecResponse,
    _build_network_probe_script,
    network_preflight,
)
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[1]
SKIP_REASON = "Real Docker infrastructure tests run when MOBIUS_RUN_REAL_INFRA=1"


def _docker_available() -> bool:
    if os.environ.get("MOBIUS_RUN_REAL_INFRA") != "1":
        return False
    if not shutil.which("docker"):
        return False
    return (
        subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


pytestmark = pytest.mark.skipif(not _docker_available(), reason=SKIP_REASON)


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
        _run(build_cmd, timeout=300)


def _rm_containers(*names: str) -> None:
    for name in names:
        _run(["docker", "rm", "-f", name], check=False)


def _rm_networks(*names: str) -> None:
    for name in names:
        _run(["docker", "network", "rm", name], check=False)


def test_real_sandbox_manager_image_has_nerdctl_and_refuses_missing_kvm() -> None:
    """Item 1: Real sandbox-manager via docker compose has nerdctl & refuses missing /dev/kvm."""
    _ensure_image("mobius-sandbox-manager:test", "docker/sandbox-manager.Dockerfile")

    ver = _run(["docker", "run", "--rm", "mobius-sandbox-manager:test", "nerdctl", "--version"])
    assert "nerdctl version" in ver.stdout

    root_env = ROOT / ".env"
    created_root_env = False
    if not root_env.exists():
        root_env.write_text((ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
        created_root_env = True

    project_name = f"mobius-t-{uuid4().hex[:6]}"
    override_fd, override_path = tempfile.mkstemp(suffix=".yml")
    os.close(override_fd)
    # Override drops /dev/kvm (absent in this VM) and starts uvicorn with run_preflight=False
    # solely to prove real docker compose networking, nerdctl presence, healthz, and auth.
    Path(override_path).write_text(
        "\n".join(
            [
                "services:",
                "  sandbox-manager:",
                "    image: mobius-sandbox-manager:test",
                "    devices: !reset []",
                "    environment:",
                "      MOBIUS_SANDBOX_TOKEN: real-test-tok",
                '    command: ["python3", "-c", '
                '"import uvicorn; from mobius.config import Settings; '
                "from mobius.sandbox.manager import create_manager_app; "
                "s = Settings(database_url='unused://', sandbox_token='real-test-tok'); "
                "uvicorn.run(create_manager_app(s, run_preflight=False), "
                'host=\'0.0.0.0\', port=8080)"]',
                "",
            ]
        ),
        encoding="utf-8",
    )

    compose_base = [
        "docker",
        "compose",
        "-p",
        project_name,
        "-f",
        str(ROOT / "docker-compose.yml"),
        "-f",
        override_path,
        "--env-file",
        str(root_env),
    ]
    try:
        comp_cfg = _run(
            [
                "docker",
                "compose",
                "-f",
                str(ROOT / "docker-compose.yml"),
                "--env-file",
                str(root_env),
                "config",
                "--format",
                "json",
            ]
        )
        cfg = json.loads(comp_cfg.stdout)
        sm_cfg = cfg["services"]["sandbox-manager"]
        assert sm_cfg["build"]["dockerfile"] == "docker/sandbox-manager.Dockerfile"
        assert "ports" not in cfg["services"]["proxy"]
        assert "ports" not in sm_cfg
        assert "docker.sock" not in json.dumps(cfg["services"]["api"])
        assert "containerd.sock" not in json.dumps(cfg["services"]["api"])
        assert "docker.sock" not in json.dumps(cfg["services"]["worker"])
        assert "containerd.sock" not in json.dumps(cfg["services"]["worker"])

        # Real fail-closed check when /dev/kvm is absent (no fallback to runc).
        fail_run = _run(
            [
                "docker",
                "run",
                "--rm",
                "-e",
                "MOBIUS_SANDBOX_TOKEN=real-test-tok",
                "mobius-sandbox-manager:test",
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

        # Real containerd socket check via nerdctl inside the built image.
        sock_info = _run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                "/run/containerd/containerd.sock:/run/containerd/containerd.sock",
                "mobius-sandbox-manager:test",
                "nerdctl",
                "--address",
                "/run/containerd/containerd.sock",
                "version",
            ],
            check=False,
            timeout=30,
        )
        assert sock_info.returncode == 0
        assert "Server:" in sock_info.stdout or "Version:" in sock_info.stdout

        # Real docker compose up on the compose internal network.
        _run([*compose_base, "up", "-d", "--no-build", "sandbox-manager"])
        exec_ver = _run([*compose_base, "exec", "-T", "sandbox-manager", "nerdctl", "--version"])
        assert "nerdctl version" in exec_ver.stdout

        internal_net = f"{project_name}_internal"
        probe_py = (
            "import time, httpx\n"
            "base = 'http://sandbox-manager:8080'\n"
            "for _ in range(30):\n"
            "  try:\n"
            "    r = httpx.get(base + '/healthz', timeout=2.0)\n"
            "    if r.status_code == 200:\n"
            "      break\n"
            "  except Exception:\n"
            "    time.sleep(0.5)\n"
            "else:\n"
            "  raise SystemExit('manager did not become healthy')\n"
            "assert r.json() == {'status': 'ok'}\n"
            "target = base + '/box/00000000-0000-0000-0000-000000000001/sandbox/ensure'\n"
            "unauth = httpx.post(target, timeout=2.0)\n"
            "assert unauth.status_code == 401, unauth.status_code\n"
            "print('COMPOSE_MGR_OK')\n"
        )
        probe = _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                internal_net,
                "mobius-sandbox-manager:test",
                "python3",
                "-c",
                probe_py,
            ]
        )
        assert "COMPOSE_MGR_OK" in probe.stdout
    finally:
        _run([*compose_base, "down", "-v", "--remove-orphans"], check=False)
        Path(override_path).unlink(missing_ok=True)
        if created_root_env:
            root_env.unlink(missing_ok=True)


def test_real_squid_proxy_single_and_split_machine_and_browser_daemon() -> None:
    """Item 2: Real Squid + real web_fetch + real Playwright BrowserDaemon with zero host ports."""
    _ensure_image("mobius-sandbox-manager:test", "docker/sandbox-manager.Dockerfile")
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
                "mobius-sandbox-manager:test",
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
                "mobius-sandbox-manager:test",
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
                "mobius-sandbox-manager:test",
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
                "mobius-sandbox-manager:test",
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
        if ctl_https.returncode == 0:
            snap_https = json.loads(ctl_https.stdout)
            if "error" in snap_https and has_vm_mitm_ca:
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
    _ensure_image("mobius-sandbox-manager:test", "docker/sandbox-manager.Dockerfile")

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
        _run(["docker", "network", "create", "--internal", "--subnet", "172.30.0.0/24", n_sbox])
        _run(["docker", "network", "create", "--internal", "--subnet", "172.31.0.128/25", n_br])
        _run(["docker", "network", "create", "--internal", "--subnet", "172.31.0.0/29", n_prx])
        _run(["docker", "network", "create", "--internal", "--subnet", "10.50.0.0/24", n_int])
        _run(["docker", "network", "create", "--internal", "--subnet", "198.51.100.0/24", n_pub])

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
                "mobius-sandbox-manager:test",
                "sleep",
                "infinity",
            ]
        )
        _run(["docker", "network", "connect", "--ip", "172.31.0.200", n_br, c_router])
        _run(["docker", "network", "connect", "--ip", "172.31.0.3", n_prx, c_router])
        _run(["docker", "network", "connect", "--ip", "10.50.0.100", n_int, c_router])
        _run(["docker", "network", "connect", "--ip", "198.51.100.100", n_pub, c_router])
        _run(
            ["docker", "exec", c_router, "ip", "route", "add", "169.254.169.254/32", "via",
             "10.50.0.20"]
        )

        for cname, net, ip, gw in (
            (c_sbox, n_sbox, "172.30.0.10", "172.30.0.100"),
            (c_br, n_br, "172.31.0.130", "172.31.0.200"),
            (c_prx, n_prx, "172.31.0.2", "172.31.0.3"),
            (c_canary, n_int, "10.50.0.20", "10.50.0.100"),
            (c_pub, n_pub, "198.51.100.10", "198.51.100.100"),
        ):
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
                    "mobius-sandbox-manager:test",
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

        canary_srv = (
            "import socket, threading, time\n"
            "open('/tmp/hits.log','w').close()\n"
            "def serve(addr, port):\n"
            "  s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "  s.bind((addr, port)); s.listen(64)\n"
            "  while True:\n"
            "    c, _ = s.accept()\n"
            "    with open('/tmp/hits.log','a') as f: f.write(f'{addr}:{port}\\n')\n"
            "    c.sendall(b'CANARY'); c.close()\n"
            "for a, p in [('10.50.0.20', 8080), ('169.254.169.254', 80)]:\n"
            "  threading.Thread(target=serve, args=(a, p), daemon=True).start()\n"
            "time.sleep(600)\n"
        )
        _run(["docker", "exec", "-d", c_canary, "python3", "-c", canary_srv])

        router_srv = (
            "import socket\n"
            "s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            "s.bind(('172.30.0.100',9090)); s.listen(16)\n"
            "while True:\n"
            "  c,_=s.accept(); c.sendall(b'HOST'); c.close()\n"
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
            "def serve(port):\n"
            "  s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            "  s.bind(('198.51.100.10',port)); s.listen(32)\n"
            "  while True:\n"
            "    c,_=s.accept(); c.sendall(f'PUB:{port}'.encode()); c.close()\n"
            "for p in (25, 443): threading.Thread(target=serve, args=(p,), daemon=True).start()\n"
            "time.sleep(600)\n"
        )
        _run(["docker", "exec", "-d", c_pub, "python3", "-c", pub_srv])
        time.sleep(1.0)

        # Verify canary is genuinely reachable from router BEFORE loading nftables.
        check_canary = (
            "import socket\n"
            "for t in [('10.50.0.20',8080),('169.254.169.254',80)]:\n"
            "  s=socket.create_connection(t,2); s.close()\n"
        )
        _exec_py(c_router, check_canary)

        # Item 4a: Firewall OFF + live listeners -> probe MUST FAIL with LEAK.
        probe_live = _build_network_probe_script([("10.50.0.20", 8080), ("169.254.169.254", 80)])
        leak_res = _exec_py(c_sbox, probe_live, check=False)
        assert leak_res.returncode == 1
        assert "LEAK:10.50.0.20:8080" in leak_res.stderr
        hits_before = _run(["docker", "exec", c_canary, "cat", "/tmp/hits.log"]).stdout
        assert "10.50.0.20:8080" in hits_before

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

        # Item 4c: Firewall ON + live listeners -> probe MUST PASS with ZERO canary hits.
        blocked_res = _exec_py(c_sbox, probe_live, check=False)
        assert blocked_res.returncode == 0 and "OK" in blocked_res.stdout, blocked_res.stderr
        hits_after = _run(["docker", "exec", c_canary, "cat", "/tmp/hits.log"]).stdout.strip()
        assert hits_after == "", f"Canary leaked hits under nftables: {hits_after}"

        # Chain input blocks sandbox -> router host port 9090.
        input_block = _exec_py(
            c_sbox, _build_network_probe_script([("172.30.0.100", 9090)]), check=False
        )
        assert input_block.returncode == 0 and "OK" in input_block.stdout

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
    finally:
        _rm_containers(c_pub, c_canary, c_prx, c_br, c_sbox, c_router)
        _rm_networks(n_pub, n_int, n_prx, n_br, n_sbox)
