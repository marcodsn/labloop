"""Claude Code as a worker harness: the adapter (tools/lab_harness.py).

The session script is tools/lab-session-claude: one `claude -p --output-format json`
session, whose result object already is the common session.json shape. Subscription
login only: a paid-route variable refuses the job and the campaign start, and no worker
environment carries one. Claude Code ignores a project's permissions.allow in a dir it
has not been told to trust, so the start also checks the campaign dir is trusted. The
transcript `lab usage` reads is the one the SessionStart hook records
(.claude/hooks/session_start.sh).
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from lab_harness import Harness

# Environment that would route a Claude Code session away from subscription login or to a
# paid path. `lab run` refuses to start while any of these is set.
PAID_ROUTE_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                  "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                  "ANTHROPIC_CUSTOM_HEADERS")
# The variables tools/lab-worker refuses a job on. ANTHROPIC_CUSTOM_HEADERS is refused at
# the start and stripped from every worker, as before, but never checked per job.
JOB_REFUSED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                   "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")


def claude_trust(root: Path) -> dict:
    """Claude Code ignores a project's permissions.allow until its dir is trusted, and trust on
    a parent dir does not carry over: an untrusted campaign dir runs every job without the
    allow list. The human trusts each campaign dir before launch, and the launch checks it."""
    cdir = os.environ.get("CLAUDE_CONFIG_DIR")
    f = Path(cdir) / ".claude.json" if cdir else Path.home() / ".claude.json"
    try:
        projects = json.loads(f.read_text()).get("projects") or {}
    except (OSError, ValueError) as e:
        return {"ok": False, "detail": f"cannot read {f}: {e}"}
    keys = dict.fromkeys([os.path.abspath(root), str(Path(root).resolve())])
    ok = any((projects.get(k) or {}).get("hasTrustDialogAccepted") for k in keys)
    return {"ok": ok, "detail": f"{next(iter(keys))} is {'' if ok else 'NOT '}trusted in {f}"
                                + ("" if ok else " (open `claude` there once and accept the trust "
                                                 "dialog; that is the human's step)")}


class ClaudeHarness(Harness):
    name = "claude"
    label = "Claude Code"
    id_forms = ("claude-<model>, e.g. claude-sonnet-5",)
    session_script = "lab-session-claude"
    worker_tag = "lab-worker"
    stderr_prefix = "[claude stderr] "
    default_model = "claude-sonnet-5"
    paid_route_env = PAID_ROUTE_ENV
    usage_window = True

    def id_problem(self, model: str) -> str | None:
        return None if len(model) > len("claude-") else "claude- names no model"

    def job_refusal(self, model: str, env: dict) -> str | None:
        for v in JOB_REFUSED_ENV:
            if env.get(v):
                return f"{v} is set; the loop runs on subscription login only (docs/reference.md)"
        if shutil.which("claude", path=env.get("PATH")) is None:
            return "no `claude` on PATH"
        return None

    def preflight(self, models: list[str], root: Path, cfg: dict) -> tuple[dict, bool]:
        # the trust dialog matters only where lab-worker drives claude; a scripted
        # [worker] command runs no Claude Code session
        if models and Path(cfg["worker"]["command"].split()[0]).name == "lab-worker":
            t = claude_trust(root)
            return {"claude_trust": t}, t["ok"]
        return {}, True

    def refusals(self, pre: dict) -> list[str]:
        t = pre.get("claude_trust")
        return [t["detail"]] if t and not t["ok"] else []

    def check_lines(self, pre: dict) -> list[tuple[bool, str]]:
        t = pre.get("claude_trust")
        return [(t["ok"], f"claude trust: {t['detail']}")] if t else []

    def cost_note(self, pre: dict) -> str:
        return ("Claude Code costs are the list-price equivalents `claude -p` reports for a "
                "subscription session; the subscription itself is prepaid. Sessions ran on "
                f"subscription login only (auth preflight {'ok' if pre.get('ok') else 'FAILED'}).")

    def transcript_message(self, event: dict) -> dict | None:
        return (event.get("message") or {}) if event.get("type") == "assistant" else None


HARNESS = ClaudeHarness()
