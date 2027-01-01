#!/usr/bin/env python3
"""Run 3 real agent tasks inside Kata Containers, collect artifacts, and report token usage.

Subcommands:
  write-env   Write .env (0600) from GitHub Secrets without printing secret values.
  scrub-stdin Redact configured secrets and credential patterns from stdin to stdout.
  run-tasks   Execute the 3 tasks via the Möbius API, validate deliverables, and write reports.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from uuid import UUID

SECRET_ENV_NAMES: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "BRAVE_API_KEY",
    "MOBIUS_ANTHROPIC_API_KEY",
    "MOBIUS_OPENAI_API_KEY",
    "MOBIUS_BRAVE_API_KEY",
    "MOBIUS_SANDBOX_TOKEN",
    "MOBIUS_SESSION_SECRET",
    "RAW_SESSION_TOKEN",
    "MOBIUS_API_DB_PASSWORD",
    "MOBIUS_WORKER_DB_PASSWORD",
    "MOBIUS_WEBHOOK_DB_PASSWORD",
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{12,}"),
    re.compile(r"rk_(?:live|test)_[A-Za-z0-9]{12,}"),
    re.compile(r"sk_(?:live|test)_[A-Za-z0-9]{12,}"),
    re.compile(r"whsec_[A-Za-z0-9]{12,}"),
    re.compile(r"BSA[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)(x-subscription-token\s*[:=]\s*[\"']?)[^\s\"',}]+"),
)

_URL_RE = re.compile(r"https?://[^\s)\]>\"',]+")
_TEXT_SUFFIXES = {".md", ".txt", ".json", ".log", ".csv", ".yml", ".yaml", ".html"}

DEFAULT_TASK_GOALS: dict[str, str] = {
    "task1_web_summary": (
        "ค้นเว็บเกี่ยวกับฟีเจอร์ใหม่เด่น ๆ ของ Python 3.13 (หากมี Brave API ให้ใช้ web_search "
        "แล้วเปิดอ่านอย่างน้อย 1 แหล่งด้วย web_fetch; หากไม่มีให้ใช้ web_fetch อ่าน "
        "https://docs.python.org/3/whatsnew/3.13.html และ https://peps.python.org/pep-0703/ "
        "โดยตรง) จากนั้นสรุปเป็นภาษาไทยที่กระชับ ชัดเจน พร้อมระบุแหล่งอ้างอิง URL จริงทุกข้อ "
        "บันทึกเป็นไฟล์ python313_summary.md ใน /workspace และส่งมอบผ่าน tool deliver "
        "แล้วเรียก finish พร้อม artifact_ids และ check ตรวจไฟล์"
    ),
    "task2_slides_5pages": (
        "สร้างสไลด์นำเสนอ PowerPoint (.pptx) จำนวน 5 หน้าพอดี (ห้ามขาดหรือเกิน 5 หน้า) "
        "หัวข้อ 'สถาปัตยกรรม AI Agent ที่ปลอดภัยด้วย Kata Containers' เป็นภาษาไทย "
        "โดยใช้ tool make_slides ชื่อไฟล์ kata_sandbox_deck.pptx "
        "แบ่งเนื้อหาเป็น: (1) หน้าปกและภาพรวม (2) ความเสี่ยงของ Container ปกติที่แชร์ kernel "
        "(3) การแยกด้วย Kata Containers + /dev/kvm (4) Firewall (nftables) และ Egress Proxy (Squid) "
        "(5) สรุปและแนวทางขึ้นระบบจริง แล้วเรียก finish พร้อม artifact_ids และ check ตรวจจำนวนสไลด์"
    ),
    "task3_pip_analysis_xlsx": (
        "ใช้ tool shell_exec รันคำสั่ง pip install --user tabulate เพื่อติดตั้งแพ็กเกจจาก PyPI "
        "จริงภายใน Kata sandbox จากนั้นเขียนสคริปต์ Python ที่ import tabulate "
        "สร้างข้อมูลยอดขายตัวอย่าง 12 เดือนแยกตาม 3 หมวดสินค้า คำนวณยอดรวม ค่าเฉลี่ย "
        "และการเติบโต (MoM) แล้วส่งมอบไฟล์ Excel ชื่อ sales_analysis.xlsx ด้วย make_sheet "
        "หรือ deliver ที่มีอย่างน้อย 2 ชีต (RawData และ Summary) พร้อมตัวเลขและสูตรสรุปจริง "
        "จากนั้นเรียก finish พร้อม artifact_ids และ check พิสูจน์ไฟล์"
    ),
}

DEFAULT_MODELS: dict[str, str] = {
    "anthropic": "claude-sonnet-4-20250514",
    "openai": "gpt-4o",
}

DEFAULT_PRICES: dict[str, dict[str, int]] = {
    "claude-sonnet-4-20250514": {"input_per_1k": 3, "output_per_1k": 15},
    "gpt-4o": {"input_per_1k": 3, "output_per_1k": 10},
}


def collect_env_secrets(env: dict[str, str] | None = None) -> tuple[str, ...]:
    """Gather non-empty configured secret values from environment for redaction."""
    source = os.environ if env is None else env
    values: list[str] = []
    for name in SECRET_ENV_NAMES:
        val = source.get(name, "").strip()
        if len(val) >= 6 and val not in values:
            values.append(val)
    return tuple(values)


def scrub_secrets(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Replace exact secrets and common API key/header patterns with [REDACTED]."""
    result = text
    for secret in secrets:
        if len(secret) >= 6 and secret in result:
            result = result.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            result = pattern.sub(r"\1[REDACTED]", result)
        else:
            result = pattern.sub("[REDACTED]", result)
    return result


def verify_no_leaked_secrets(output_dir: Path, secrets: tuple[str, ...]) -> None:
    """Scrub text/JSON files under output_dir and fail if any exact secret remains."""
    for path in sorted(output_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in _TEXT_SUFFIXES:
            continue
        raw = path.read_text(encoding="utf-8", errors="replace")
        cleaned = scrub_secrets(raw, secrets)
        if cleaned != raw:
            path.write_text(cleaned, encoding="utf-8")
        for secret in secrets:
            if len(secret) >= 6 and secret in cleaned:
                raise RuntimeError(f"Secret value leaked into {path}")


def resolve_provider_config(env: dict[str, str]) -> dict[str, str]:
    """Resolve primary provider, model, API key, and base URL without exposing keys in output."""
    requested = env.get("MOBIUS_RUN_PROVIDER", "auto").strip().lower() or "auto"
    anthropic_key = env.get("ANTHROPIC_API_KEY", "").strip()
    openai_key = env.get("OPENAI_API_KEY", "").strip()
    model_override = env.get("MOBIUS_RUN_MODEL", "").strip()
    openai_base_url = env.get("MOBIUS_RUN_OPENAI_BASE_URL", "").strip() or (
        "https://api.openai.com/v1"
    )

    if requested == "auto":
        if anthropic_key:
            provider = "anthropic"
        elif openai_key:
            provider = "openai"
        else:
            raise ValueError(
                "No LLM API key found in GitHub Secrets. Configure "
                "MOBIUS_ANTHROPIC_API_KEY (or ANTHROPIC_API_KEY) or "
                "MOBIUS_OPENAI_API_KEY (or OPENAI_API_KEY)."
            )
    elif requested == "anthropic":
        if not anthropic_key:
            raise ValueError(
                "Provider 'anthropic' selected, but MOBIUS_ANTHROPIC_API_KEY / "
                "ANTHROPIC_API_KEY secret is not configured."
            )
        provider = "anthropic"
    elif requested == "openai":
        if not openai_key:
            raise ValueError(
                "Provider 'openai' selected, but MOBIUS_OPENAI_API_KEY / "
                "OPENAI_API_KEY secret is not configured."
            )
        provider = "openai"
    else:
        raise ValueError(f"Unsupported provider: {requested}")

    model = model_override or DEFAULT_MODELS[provider]
    return {
        "provider": provider,
        "model": model,
        "anthropic_key": anthropic_key,
        "openai_key": openai_key,
        "openai_base_url": openai_base_url,
        "brave_key": env.get("BRAVE_API_KEY", "").strip(),
        "sandbox_token": env.get("MOBIUS_SANDBOX_TOKEN", "").strip(),
        "session_secret": env.get("MOBIUS_SESSION_SECRET", "").strip(),
    }


def write_env_file(env_path: Path, env: dict[str, str]) -> dict[str, Any]:
    """Write docker compose .env with 0600 permissions; return non-secret metadata only."""
    cfg = resolve_provider_config(env)
    if not cfg["sandbox_token"]:
        raise ValueError("MOBIUS_SANDBOX_TOKEN must be set")
    if not cfg["session_secret"]:
        raise ValueError("MOBIUS_SESSION_SECRET must be set")

    provider = cfg["provider"]
    model = cfg["model"]
    price = DEFAULT_PRICES.get(model, {"input_per_1k": 3, "output_per_1k": 15})
    api_db_pw = env.get("MOBIUS_API_DB_PASSWORD", "").strip() or secrets.token_hex(24)
    worker_db_pw = env.get("MOBIUS_WORKER_DB_PASSWORD", "").strip() or secrets.token_hex(24)
    webhook_db_pw = env.get("MOBIUS_WEBHOOK_DB_PASSWORD", "").strip() or secrets.token_hex(24)
    lines = [
        "MOBIUS_DATABASE_URL=postgresql://postgres:postgres@postgres:5432/mobius",
        f"MOBIUS_API_DATABASE_URL=postgresql://mobius_api:{api_db_pw}@postgres:5432/mobius",
        f"MOBIUS_WORKER_DATABASE_URL=postgresql://mobius_worker:{worker_db_pw}@postgres:5432/mobius",
        (
            "MOBIUS_WEBHOOK_DATABASE_URL="
            f"postgresql://mobius_webhook:{webhook_db_pw}@postgres:5432/mobius"
        ),
        "MOBIUS_ENVIRONMENT=production",
        f"MOBIUS_PRIMARY_PROVIDER={provider}",
        "MOBIUS_FALLBACK_PROVIDER=",
        f"MOBIUS_ANTHROPIC_API_KEY={cfg['anthropic_key']}",
        f"MOBIUS_ANTHROPIC_MODEL={model if provider == 'anthropic' else ''}",
        f"MOBIUS_OPENAI_API_KEY={cfg['openai_key']}",
        f"MOBIUS_OPENAI_MODEL={model if provider == 'openai' else ''}",
        f"MOBIUS_OPENAI_BASE_URL={cfg['openai_base_url']}",
        f"MOBIUS_MODEL_PRICES={json.dumps({model: price})}",
        f"MOBIUS_BRAVE_API_KEY={cfg['brave_key']}",
        "MOBIUS_SANDBOX_MANAGER_URL=http://sandbox-manager:8080",
        f"MOBIUS_SANDBOX_TOKEN={cfg['sandbox_token']}",
        "MOBIUS_EGRESS_PROXY=http://proxy-internal:3128",
        "MOBIUS_PUBLIC_URL=https://mobius.example.com",
        f"MOBIUS_SESSION_SECRET={cfg['session_secret']}",
        "MOBIUS_DAILY_CREDIT_CAP=1000000",
        "MOBIUS_MAX_CONCURRENT_TASKS_PER_USER=3",
    ]
    fd = os.open(str(env_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    os.chmod(env_path, 0o600)
    return {
        "provider": provider,
        "model": model,
        "brave_configured": bool(cfg["brave_key"]),
    }


def summarize_task_tokens(
    task_json: dict[str, Any],
    events: list[dict[str, Any]],
) -> dict[str, int]:
    """Compute exact step count and input/output/verifier/total token breakdown."""
    steps = 0
    agent_in = 0
    agent_out = 0
    for ev in events:
        etype = ev.get("type")
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if etype == "model_response":
            steps += 1
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            agent_in += int(usage.get("input_tokens", 0) or 0)
            agent_out += int(usage.get("output_tokens", 0) or 0)
        elif etype == "context_compacted":
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            agent_in += int(usage.get("input_tokens", 0) or 0)
            agent_out += int(usage.get("output_tokens", 0) or 0)
    total_tokens = int(task_json.get("tokens_used", 0) or 0)
    verifier_other = max(0, total_tokens - (agent_in + agent_out))
    return {
        "steps": steps,
        "agent_input_tokens": agent_in,
        "agent_output_tokens": agent_out,
        "verifier_and_other_tokens": verifier_other,
        "total_tokens": total_tokens,
    }


def extract_finish_summary(events: list[dict[str, Any]]) -> str:
    """Extract the most recent finish() summary text from task events."""
    summary = ""
    for ev in events:
        if ev.get("type") != "model_response":
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        for block in payload.get("blocks") or []:
            if isinstance(block, dict) and block.get("name") == "finish":
                raw_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                text = str(raw_input.get("summary", "")).strip()
                if text:
                    summary = text
    return summary


def _tool_calls_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("type") != "model_response":
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        for block in payload.get("blocks") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                calls.append(block)
    return calls


def _tool_results_by_id(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("type") != "tool_result":
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        tid = str(payload.get("tool_use_id", ""))
        if tid:
            results[tid] = payload
    return results


def validate_deliverables(
    slug: str,
    task_status: str,
    events: list[dict[str, Any]],
    artifact_paths: list[Path],
    summary_text: str,
) -> dict[str, Any]:
    """Validate task status and deliverable requirements for each of the 3 Kata tasks."""
    checks: list[dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    status_ok = task_status.upper() == "DONE"
    _add("task_done", status_ok, f"status={task_status}")

    calls = _tool_calls_from_events(events)
    results = _tool_results_by_id(events)

    if slug == "task1_web_summary":
        web_calls = [c for c in calls if c.get("name") in {"web_search", "web_fetch"}]
        _add("used_web_tool", bool(web_calls), f"web_calls={len(web_calls)}")
        combined_text = summary_text
        for path in artifact_paths:
            if path.is_file() and path.suffix.lower() in {".md", ".txt", ".html", ".json"}:
                combined_text += "\n" + path.read_text(encoding="utf-8", errors="replace")
        urls = sorted(set(_URL_RE.findall(combined_text)))
        _add("has_source_url", bool(urls), f"urls_found={len(urls)}")
    elif slug == "task2_slides_5pages":
        pptx_files = [p for p in artifact_paths if p.is_file() and p.suffix.lower() == ".pptx"]
        _add("has_pptx", bool(pptx_files), f"pptx_count={len(pptx_files)}")
        if pptx_files:
            from pptx import Presentation

            slide_count = len(Presentation(str(pptx_files[0])).slides)
            _add("slides_exact_5", slide_count == 5, f"slides={slide_count}")
        else:
            _add("slides_exact_5", False, "no .pptx artifact")
    elif slug == "task3_pip_analysis_xlsx":
        pip_ok = False
        pip_detail = "no successful pip install shell_exec"
        for call in calls:
            if call.get("name") != "shell_exec":
                continue
            inp = call.get("input") if isinstance(call.get("input"), dict) else {}
            cmd = str(inp.get("command", ""))
            if "pip install" not in cmd and "pip3 install" not in cmd:
                continue
            res = results.get(str(call.get("id", "")), {})
            content = str(res.get("content", ""))
            if not res.get("is_error") and "exit_code=0" in content:
                pip_ok = True
                pip_detail = cmd[:120]
                break
        _add("pip_install_succeeded", pip_ok, pip_detail)

        xlsx_files = [p for p in artifact_paths if p.is_file() and p.suffix.lower() == ".xlsx"]
        _add("has_xlsx", bool(xlsx_files), f"xlsx_count={len(xlsx_files)}")
        if xlsx_files:
            import openpyxl

            wb = openpyxl.load_workbook(str(xlsx_files[0]), data_only=False)
            try:
                non_empty_sheets = 0
                total_cells = 0
                for name in wb.sheetnames:
                    ws = wb[name]
                    sheet_cells = sum(
                        1
                        for row in ws.iter_rows(values_only=True)
                        for val in row
                        if val is not None
                    )
                    if sheet_cells > 0:
                        non_empty_sheets += 1
                    total_cells += sheet_cells
                _add(
                    "xlsx_non_empty",
                    non_empty_sheets >= 1 and total_cells > 0,
                    f"sheets={wb.sheetnames} non_empty={non_empty_sheets} cells={total_cells}",
                )
            finally:
                wb.close()
        else:
            _add("xlsx_non_empty", False, "no .xlsx artifact")

    return {"passed": all(c["ok"] for c in checks), "checks": checks}


def render_report_markdown(
    results: list[dict[str, Any]],
    *,
    provider: str,
    model: str,
    host_kernel: str,
) -> str:
    """Render a Markdown summary table with per-task and grand-total token usage."""
    header = (
        "| Task | Status | Checks | Steps | Input tok | Output tok "
        "| Verifier/Other tok | Total tok | Duration (s) | Artifacts |"
    )
    lines = [
        "# Möbius.ide — Kata Real Agent Tasks Report",
        "",
        f"- **Provider**: `{provider}`",
        f"- **Model**: `{model}`",
        f"- **Host kernel**: `{host_kernel}`",
        "",
        header,
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    grand = {
        "steps": 0,
        "agent_input_tokens": 0,
        "agent_output_tokens": 0,
        "verifier_and_other_tokens": 0,
        "total_tokens": 0,
        "duration_s": 0.0,
    }
    for item in results:
        tok = item["tokens"]
        grand["steps"] += int(tok["steps"])
        grand["agent_input_tokens"] += int(tok["agent_input_tokens"])
        grand["agent_output_tokens"] += int(tok["agent_output_tokens"])
        grand["verifier_and_other_tokens"] += int(tok["verifier_and_other_tokens"])
        grand["total_tokens"] += int(tok["total_tokens"])
        grand["duration_s"] += float(item["duration_s"])
        check_badge = "PASS" if item["validation"]["passed"] else "FAIL"
        arts = ", ".join(item["artifacts"]) if item["artifacts"] else "(none)"
        lines.append(
            f"| `{item['slug']}` | `{item['status']}` | **{check_badge}** | "
            f"{tok['steps']} | {tok['agent_input_tokens']:,} | "
            f"{tok['agent_output_tokens']:,} | {tok['verifier_and_other_tokens']:,} | "
            f"**{tok['total_tokens']:,}** | {item['duration_s']:.1f} | {arts} |"
        )
    lines.append(
        f"| **GRAND TOTAL** | - | - | {grand['steps']} | "
        f"{grand['agent_input_tokens']:,} | {grand['agent_output_tokens']:,} | "
        f"{grand['verifier_and_other_tokens']:,} | **{grand['total_tokens']:,}** | "
        f"{grand['duration_s']:.1f} | - |"
    )
    lines.extend(["", "## Validation Details", ""])
    for item in results:
        lines.append(f"### `{item['slug']}` (task `{item['task_id']}`)")
        for check in item["validation"]["checks"]:
            mark = "PASS" if check["ok"] else "FAIL"
            lines.append(f"- [{mark}] `{check['name']}` — {check['detail']}")
        lines.append("")
    return "\n".join(lines)


def _api_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout_s: int = 60,
) -> tuple[int, bytes]:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Unsupported URL scheme: {url}")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


def _fetch_events_from_postgres(task_id: str) -> list[dict[str, Any]]:
    safe_uuid = str(UUID(task_id))
    sql = (
        "SELECT coalesce(json_agg(e ORDER BY ts, seq), '[]'::json) "
        "FROM (SELECT task_id, seq, type, payload, ts FROM events "
        "WHERE task_id IN (SELECT id FROM tasks WHERE id = :'tid' "
        "OR root_id = :'tid')) e;\n"
    )
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "postgres",
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            f"tid={safe_uuid}",
            "-t",
            "-A",
            "-U",
            "postgres",
            "-d",
            "mobius",
        ],
        input=sql,
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    raw = proc.stdout.strip() or "[]"
    loaded = json.loads(raw)
    return loaded if isinstance(loaded, list) else []


def _safe_filename(raw_name: str) -> str:
    base = Path(raw_name).name.replace("\r", "").replace("\n", "")
    return base or "artifact.bin"


def run_tasks_cli(args: argparse.Namespace) -> int:
    secrets = collect_env_secrets()
    raw_token = os.environ.get("RAW_SESSION_TOKEN", "").strip()
    if not raw_token:
        raise SystemExit("RAW_SESSION_TOKEN is required")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    api_url = args.api_url.rstrip("/")
    headers = {
        "Cookie": f"mobius_session={raw_token}",
        "Origin": args.public_url,
    }
    goals = [
        ("task1_web_summary", args.task1_goal or DEFAULT_TASK_GOALS["task1_web_summary"]),
        ("task2_slides_5pages", args.task2_goal or DEFAULT_TASK_GOALS["task2_slides_5pages"]),
        (
            "task3_pip_analysis_xlsx",
            args.task3_goal or DEFAULT_TASK_GOALS["task3_pip_analysis_xlsx"],
        ),
    ]

    results: list[dict[str, Any]] = []
    for slug, goal in goals:
        print(f"=== Starting {slug} ===", flush=True)
        task_dir = output_dir / slug
        art_dir = task_dir / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)

        t0 = time.monotonic()
        status_code, raw_create = _api_request(
            f"{api_url}/v1/tasks",
            method="POST",
            headers=headers,
            payload={"goal": goal},
        )
        if status_code >= 300:
            raise RuntimeError(
                f"Failed creating {slug} (HTTP {status_code}): "
                f"{scrub_secrets(raw_create.decode('utf-8', errors='replace'), secrets)[:400]}"
            )
        task_json = json.loads(raw_create.decode("utf-8"))
        task_id = str(task_json["id"])
        print(f"{slug}: created task_id={task_id}", flush=True)

        auto_replies = 0
        deadline = t0 + args.timeout_s
        while time.monotonic() < deadline:
            sc, raw_get = _api_request(f"{api_url}/v1/tasks/{task_id}", headers=headers)
            if sc < 300:
                task_json = json.loads(raw_get.decode("utf-8"))
                st = str(task_json.get("status", "")).upper()
                print(
                    f"{slug}: status={st} tokens_used={task_json.get('tokens_used', 0)}",
                    flush=True,
                )
                if st in {"DONE", "FAILED", "CANCELLED"}:
                    break
                if st == "WAITING_USER" and auto_replies < 2:
                    auto_replies += 1
                    _api_request(
                        f"{api_url}/v1/tasks/{task_id}/messages",
                        method="POST",
                        headers=headers,
                        payload={
                            "text": "ดำเนินการต่อให้เสร็จสมบูรณ์และส่งมอบไฟล์ตามโจทย์ได้เลย ไม่ต้องถามเพิ่ม"
                        },
                    )
            time.sleep(3)

        duration_s = time.monotonic() - t0
        events = _fetch_events_from_postgres(task_id)
        tokens = summarize_task_tokens(task_json, events)
        summary_text = scrub_secrets(extract_finish_summary(events), secrets)

        # Download artifacts.
        sc_list, raw_list = _api_request(f"{api_url}/v1/tasks/{task_id}/artifacts", headers=headers)
        artifact_paths: list[Path] = []
        if sc_list < 300:
            for art in json.loads(raw_list.decode("utf-8")):
                aid = str(art["id"])
                fname = _safe_filename(str(art.get("name", aid)))
                sc_dl, raw_dl = _api_request(
                    f"{api_url}/v1/artifacts/{aid}/download",
                    headers=headers,
                    timeout_s=120,
                )
                if sc_dl < 300:
                    dest = art_dir / fname
                    dest.write_bytes(raw_dl)
                    artifact_paths.append(dest)

        # Persist scrubbed summary & events.
        (task_dir / "summary.md").write_text(
            summary_text or f"(no finish summary; final status={task_json.get('status')})\n",
            encoding="utf-8",
        )
        events_text = scrub_secrets(json.dumps(events, ensure_ascii=False, indent=2), secrets)
        (task_dir / "events.json").write_text(events_text + "\n", encoding="utf-8")

        validation = validate_deliverables(
            slug,
            str(task_json.get("status", "UNKNOWN")),
            events,
            artifact_paths,
            summary_text,
        )
        results.append(
            {
                "slug": slug,
                "task_id": task_id,
                "status": str(task_json.get("status", "UNKNOWN")),
                "duration_s": round(duration_s, 2),
                "tokens": tokens,
                "artifacts": [p.name for p in artifact_paths],
                "validation": validation,
            }
        )

    provider = os.environ.get("MOBIUS_RESOLVED_PROVIDER", "unknown")
    model = os.environ.get("MOBIUS_RESOLVED_MODEL", "unknown")
    report_md = scrub_secrets(
        render_report_markdown(
            results,
            provider=provider,
            model=model,
            host_kernel=args.host_kernel,
        ),
        secrets,
    )
    (output_dir / "report.md").write_text(report_md + "\n", encoding="utf-8")
    report_payload = {
        "provider": provider,
        "model": model,
        "host_kernel": args.host_kernel,
        "tasks": results,
    }
    report_json = scrub_secrets(json.dumps(report_payload, ensure_ascii=False, indent=2), secrets)
    (output_dir / "token-report.json").write_text(report_json + "\n", encoding="utf-8")

    verify_no_leaked_secrets(output_dir, secrets)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write(report_md + "\n")
    print("\n" + report_md, flush=True)

    return 0 if all(item["validation"]["passed"] for item in results) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 3 real agent tasks in Kata Containers")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_env = sub.add_parser("write-env", help="Write 0600 .env from GitHub Secrets")
    p_env.add_argument("--output", default=".env")
    p_env.add_argument("--github-env", default="")

    sub.add_parser("scrub-stdin", help="Scrub secrets from stdin to stdout")

    p_run = sub.add_parser("run-tasks", help="Execute the 3 real Kata tasks and write reports")
    p_run.add_argument("--api-url", default="http://127.0.0.1:8000")
    p_run.add_argument("--public-url", default="https://mobius.example.com")
    p_run.add_argument("--output-dir", default="outputs")
    p_run.add_argument("--task1-goal", default="")
    p_run.add_argument("--task2-goal", default="")
    p_run.add_argument("--task3-goal", default="")
    p_run.add_argument("--host-kernel", default="")
    p_run.add_argument("--timeout-s", type=int, default=600)

    args = parser.parse_args()
    if args.cmd == "write-env":
        meta = write_env_file(Path(args.output), dict(os.environ))
        brave_flag = "yes" if meta["brave_configured"] else "no"
        print(
            f"Configured provider={meta['provider']} model={meta['model']} "
            f"brave_configured={brave_flag}"
        )
        if args.github_env:
            with open(args.github_env, "a", encoding="utf-8") as handle:
                handle.write(f"MOBIUS_RESOLVED_PROVIDER={meta['provider']}\n")
                handle.write(f"MOBIUS_RESOLVED_MODEL={meta['model']}\n")
                handle.write(f"MOBIUS_BRAVE_CONFIGURED={brave_flag}\n")
        return 0
    if args.cmd == "scrub-stdin":
        secrets = collect_env_secrets()
        for line in sys.stdin:
            sys.stdout.write(scrub_secrets(line, secrets))
        return 0
    return run_tasks_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
