"""Tests for manual Kata 3-task workflow, runner/reporter/scrubber script, and proxy-internal."""

from __future__ import annotations

import importlib.util
import stat
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook
from pptx import Presentation

from mobius.logging import redact_secrets

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "run_kata_real_tasks.py"
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "kata-real-tasks.yml"


def _load_runner_module() -> Any:
    spec = importlib.util.spec_from_file_location("run_kata_real_tasks", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_kata_real_tasks_workflow_security_and_structure() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    # Must be manual-only (workflow_dispatch, never push/pull_request).
    assert "workflow_dispatch:" in text
    assert "\n  push:" not in text
    assert "\n  pull_request:" not in text
    # Must read API keys from GitHub Secrets and support both naming styles.
    assert "secrets.MOBIUS_ANTHROPIC_API_KEY" in text
    assert "secrets.ANTHROPIC_API_KEY" in text
    assert "secrets.MOBIUS_OPENAI_API_KEY" in text
    assert "secrets.OPENAI_API_KEY" in text
    assert "secrets.MOBIUS_BRAVE_API_KEY" in text
    assert "secrets.BRAVE_API_KEY" in text
    # Must mask secrets and upload deliverables via upload-artifact@v4.
    assert "::add-mask::" in text
    assert "actions/upload-artifact@v4" in text
    assert "scrub-stdin" in text
    # Never print env files or shell trace in workflow.
    assert "cat .env" not in text
    assert "printenv" not in text
    assert "set -x" not in text
    assert "docker compose config" not in text


def test_compose_uses_proxy_internal_alias() -> None:
    for rel in ("docker-compose.yml", "deploy/compose.app.yml"):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert "- proxy-internal" in txt, rel
        assert "MOBIUS_EGRESS_PROXY: http://proxy-internal:3128" in txt, rel


def test_secret_redaction_in_logging_and_script(tmp_path: Path) -> None:
    mod = _load_runner_module()
    anth_key = "sk-ant-api03-TESTSECRET1234567890"
    oai_key = "sk-proj-TESTSECRET9876543210"
    brave_key = "BSA1234567890abcdefghij"
    custom = "ephemeral-custom-secret-value"

    sample = (
        f"Authorization: Bearer {oai_key}\n"
        f"x-api-key: {anth_key}\n"
        f"X-Subscription-Token: {brave_key}\n"
        f"raw={custom}\n"
    )
    for fn in (
        lambda s: redact_secrets(s, (custom,)),
        lambda s: mod.scrub_secrets(s, (anth_key, oai_key, brave_key, custom)),
    ):
        scrubbed = fn(sample)
        assert anth_key not in scrubbed
        assert oai_key not in scrubbed
        assert brave_key not in scrubbed
        assert custom not in scrubbed
        assert "[REDACTED]" in scrubbed

    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    leaked_file = out_dir / "events.json"
    leaked_file.write_text(sample, encoding="utf-8")
    mod.verify_no_leaked_secrets(out_dir, (anth_key, oai_key, brave_key, custom))
    cleaned = leaked_file.read_text(encoding="utf-8")
    assert anth_key not in cleaned
    assert oai_key not in cleaned
    assert brave_key not in cleaned
    assert custom not in cleaned


def test_write_env_file_permissions_and_provider_selection(tmp_path: Path) -> None:
    mod = _load_runner_module()
    env_path = tmp_path / ".env"

    with pytest.raises(ValueError, match="No LLM API key"):
        mod.write_env_file(
            env_path,
            {
                "MOBIUS_RUN_PROVIDER": "auto",
                "MOBIUS_SANDBOX_TOKEN": "sb-tok-123456",
                "MOBIUS_SESSION_SECRET": "ss-sec-123456",
            },
        )

    meta = mod.write_env_file(
        env_path,
        {
            "MOBIUS_RUN_PROVIDER": "auto",
            "ANTHROPIC_API_KEY": "sk-ant-secret-abcdef123456",
            "BRAVE_API_KEY": "BSAabcdef1234567890",
            "MOBIUS_SANDBOX_TOKEN": "sb-tok-123456",
            "MOBIUS_SESSION_SECRET": "ss-sec-123456",
        },
    )
    assert meta == {
        "provider": "anthropic",
        "model": "claude-sonnet-4-20250514",
        "brave_configured": True,
    }
    assert "sk-ant-" not in str(meta)
    mode = stat.S_IMODE(env_path.stat().st_mode)
    assert mode == 0o600
    env_text = env_path.read_text(encoding="utf-8")
    assert "MOBIUS_EGRESS_PROXY=http://proxy-internal:3128" in env_text
    assert "MOBIUS_PRIMARY_PROVIDER=anthropic" in env_text
    assert "MOBIUS_ENVIRONMENT=production" in env_text
    assert "MOBIUS_API_DATABASE_URL=postgresql://mobius_api:" in env_text
    assert "MOBIUS_WORKER_DATABASE_URL=postgresql://mobius_worker:" in env_text
    assert "MOBIUS_WEBHOOK_DATABASE_URL=postgresql://mobius_webhook:" in env_text

    # Explicit OpenAI selection works even when Anthropic key is also present.
    meta_oai = mod.write_env_file(
        env_path,
        {
            "MOBIUS_RUN_PROVIDER": "openai",
            "MOBIUS_RUN_MODEL": "gpt-4o-mini",
            "ANTHROPIC_API_KEY": "sk-ant-secret-abcdef123456",
            "OPENAI_API_KEY": "sk-openai-secret-9876543210",
            "MOBIUS_SANDBOX_TOKEN": "sb-tok-123456",
            "MOBIUS_SESSION_SECRET": "ss-sec-123456",
        },
    )
    assert meta_oai == {
        "provider": "openai",
        "model": "gpt-4o-mini",
        "brave_configured": False,
    }


def test_token_accounting_and_markdown_report() -> None:
    mod = _load_runner_module()
    events = [
        {
            "type": "model_response",
            "payload": {"usage": {"input_tokens": 1000, "output_tokens": 250}},
        },
        {
            "type": "context_compacted",
            "payload": {"usage": {"input_tokens": 300, "output_tokens": 50}},
        },
        {
            "type": "model_response",
            "payload": {"usage": {"input_tokens": 500, "output_tokens": 100}},
        },
    ]
    tok = mod.summarize_task_tokens({"tokens_used": 2500}, events)
    assert tok == {
        "steps": 2,
        "agent_input_tokens": 1800,
        "agent_output_tokens": 400,
        "verifier_and_other_tokens": 300,
        "total_tokens": 2500,
    }
    report = mod.render_report_markdown(
        [
            {
                "slug": "task1_web_summary",
                "task_id": "id-1",
                "status": "DONE",
                "duration_s": 12.5,
                "tokens": tok,
                "artifacts": ["python313_summary.md"],
                "validation": {
                    "passed": True,
                    "checks": [{"name": "task_done", "ok": True, "detail": "ok"}],
                },
            },
            {
                "slug": "task2_slides_5pages",
                "task_id": "id-2",
                "status": "DONE",
                "duration_s": 8.0,
                "tokens": {
                    "steps": 1,
                    "agent_input_tokens": 200,
                    "agent_output_tokens": 100,
                    "verifier_and_other_tokens": 50,
                    "total_tokens": 350,
                },
                "artifacts": ["deck.pptx"],
                "validation": {
                    "passed": True,
                    "checks": [{"name": "slides_exact_5", "ok": True, "detail": "5"}],
                },
            },
        ],
        provider="anthropic",
        model="claude-sonnet-4-20250514",
        host_kernel="7.0.0-azure",
    )
    assert "**GRAND TOTAL**" in report
    assert "**2,850**" in report
    assert "python313_summary.md" in report


def test_validate_deliverables_for_all_3_tasks(tmp_path: Path) -> None:
    mod = _load_runner_module()

    # Task 1: web tool + URL required.
    t1_md = tmp_path / "python313_summary.md"
    t1_md.write_text(
        "สรุป Python 3.13 จาก https://docs.python.org/3/whatsnew/3.13.html\n",
        encoding="utf-8",
    )
    t1_events = [
        {
            "type": "model_response",
            "payload": {
                "blocks": [{"type": "tool_use", "id": "w1", "name": "web_fetch", "input": {}}]
            },
        }
    ]
    assert mod.validate_deliverables("task1_web_summary", "DONE", t1_events, [t1_md], "")["passed"]
    assert not mod.validate_deliverables("task1_web_summary", "DONE", [], [t1_md], "")["passed"]

    # Task 2: real PPTX must have exactly 5 slides.
    pptx_5 = tmp_path / "deck5.pptx"
    prs5 = Presentation()
    for _ in range(5):
        prs5.slides.add_slide(prs5.slide_layouts[5])
    prs5.save(str(pptx_5))
    assert mod.validate_deliverables("task2_slides_5pages", "DONE", [], [pptx_5], "")["passed"]

    pptx_4 = tmp_path / "deck4.pptx"
    prs4 = Presentation()
    for _ in range(4):
        prs4.slides.add_slide(prs4.slide_layouts[5])
    prs4.save(str(pptx_4))
    assert not mod.validate_deliverables("task2_slides_5pages", "DONE", [], [pptx_4], "")["passed"]

    # Task 3: pip install exit_code=0 + non-empty XLSX.
    xlsx_path = tmp_path / "sales_analysis.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "RawData"
    ws.append(["Month", "Sales"])
    ws.append(["2026-01", 100])
    wb.save(str(xlsx_path))
    t3_events = [
        {
            "type": "model_response",
            "payload": {
                "blocks": [
                    {
                        "type": "tool_use",
                        "id": "s1",
                        "name": "shell_exec",
                        "input": {"command": "pip install --user tabulate"},
                    }
                ]
            },
        },
        {
            "type": "tool_result",
            "payload": {
                "tool_use_id": "s1",
                "is_error": False,
                "content": "exit_code=0\nstdout:\nSuccessfully installed tabulate",
            },
        },
    ]
    assert mod.validate_deliverables(
        "task3_pip_analysis_xlsx", "DONE", t3_events, [xlsx_path], ""
    )["passed"]
    assert not mod.validate_deliverables(
        "task3_pip_analysis_xlsx", "DONE", [], [xlsx_path], ""
    )["passed"]
