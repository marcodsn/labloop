"""Pi (pi.dev) as a worker backend — the session converter and the endpoint preflight.

Pi has no `--output-format json` result object; `pi -p --mode json` streams one JSON
event per line. `convert()` folds that stream into the same `session.json` shape
`claude -p` produces, so `lab run`'s accounting (turns, cost, served models, error
text for the rate-limit regex) is backend-agnostic. `check_model()` is what `lab run`
and `lab campaign check` ask before a Pi-backed campaign starts: is the provider
configured, and does its endpoint serve the requested model.

This module is also the Pi adapter (`HARNESS`, tools/lab_harness.py); its session script
is tools/lab-session-pi. A worker model id names the harness (lab_harness.MODEL_TABLE):
Pi's own `provider/model[:level]` syntax runs through Pi. The provider comes from Pi's
own configuration (`~/.pi/agent/models.json`, or PI_CODING_AGENT_DIR), never from
labloop: a fork points Pi at any OpenAI-compatible server or a hosted API the same
way it would for interactive use.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from lab_harness import Harness

TURN_CAP_MARKER = "lab: turn budget"        # the extension's block reason starts with this


def backend_for(model: str) -> str:
    """The harness a model id names ('claude' | 'pi'). Moved to lab_harness.backend_for,
    which reads the model id table and raises ValueError for an id no harness takes."""
    import lab_harness
    return lab_harness.backend_for(model)


def split_model(model: str) -> tuple[str, str]:
    """('provider', 'model') from 'provider/model[:thinking]'."""
    provider, _, rest = model.partition("/")
    return provider, rest.rsplit(":", 1)[0] if ":" in rest else rest


def pi_config_dir() -> Path:
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")


def provider_config(provider: str) -> dict | None:
    """The provider's entry in Pi's models.json, or None (a built-in provider)."""
    p = pi_config_dir() / "models.json"
    try:
        data = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    entry = (data.get("providers") or {}).get(provider)
    return entry if isinstance(entry, dict) else None


def check_model(model: str, timeout: float = 5.0) -> dict:
    """Is `provider/model` reachable? For a provider defined in models.json with a
    baseUrl, GET <baseUrl>/models and require the id among the served ones (a llama.cpp
    server answers with its --alias, a hosted API with its catalogue). For a built-in
    provider, `pi auth check`. Never raises; the dict says what was checked."""
    provider, mid = split_model(model)
    out = {"model": model, "provider": provider, "id": mid, "ok": False, "base_url": None,
           "served": [], "context_declared": None, "context_served": None,
           "server_build": None, "detail": ""}
    if not provider or not mid:
        out["detail"] = "a Pi model id is provider/model"
        return out
    cfg = provider_config(provider)
    if cfg and cfg.get("baseUrl"):
        base = str(cfg["baseUrl"]).rstrip("/")
        out["base_url"] = base
        models = [m for m in (cfg.get("models") or []) if isinstance(m, dict)]
        ids = [m.get("id") for m in models]
        mine = next((m for m in models if m.get("id") == mid), {})
        # what Pi believes the window is: it compacts against this number, so it must
        # not exceed what the server actually serves
        declared = mine.get("contextWindow") or cfg.get("contextWindow")
        out["context_declared"] = int(declared) if isinstance(declared, (int, float)) else None
        if mid not in ids:
            out["detail"] = (f"{mid} is not listed under providers.{provider}.models in "
                             f"{pi_config_dir() / 'models.json'}")
            return out
        req = urllib.request.Request(base + "/models", headers={"Accept": "application/json"})
        key = str(cfg.get("apiKey") or "")
        if key and not key.startswith(("$", "!")):
            req.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, OSError, ValueError) as e:
            out["detail"] = f"{base}/models: {getattr(e, 'reason', e)}"
            return out
        served = [str(m.get("id")) for m in (data.get("data") or []) if isinstance(m, dict)]
        out["served"] = served
        out["context_served"], out["server_build"] = _served_props(base, key, timeout)
        ctx = (f"; context declared {out['context_declared'] or '?'}, "
               f"served {out['context_served'] or 'unknown (no /props)'}"
               + (f", server build {out['server_build']}" if out["server_build"] else ""))
        if mid in served and out["context_declared"] and out["context_served"] \
                and out["context_declared"] > out["context_served"]:
            out["detail"] = (f"{mid} declares a {out['context_declared']}-token context in Pi's "
                             f"models.json but {base} serves {out['context_served']}: Pi would never "
                             "compact before the server refuses a request. Lower contextWindow or "
                             "start the server with a larger -c")
        elif mid in served:
            out["ok"] = True
            out["detail"] = f"{base} serves {mid}{ctx}"
        else:
            out["detail"] = (f"{base} serves {', '.join(served) or 'nothing'}, not {mid}; "
                             "start the server with that model (scripts/llm-server.sh)")
        return out
    cp = subprocess.run(["pi", "auth", "check", "--provider", provider, "--json"],
                        capture_output=True, text=True,
                        env={**os.environ, "PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"})
    out["ok"] = cp.returncode == 0
    out["detail"] = (cp.stdout or cp.stderr).strip()[:300] or f"pi auth check exit {cp.returncode}"
    return out


def _served_props(base: str, key: str, timeout: float) -> tuple[int | None, str | None]:
    """(loaded window, server build) from llama.cpp's /props (at the server root, not
    under /v1); a hosted API has no such route and the declared window is all there is.
    The build matters since server-side features such as speculative decoding and the
    reasoning-effort flag depend on it, and are otherwise invisible."""
    root = base[:-3] if base.endswith("/v1") else base
    req = urllib.request.Request(root + "/props", headers={"Accept": "application/json"})
    if key and not key.startswith(("$", "!")):
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        n = (data.get("default_generation_settings") or {}).get("n_ctx")
        build = data.get("build_info")
        return (int(n) if isinstance(n, (int, float)) and n > 0 else None,
                str(build)[:40] if isinstance(build, str) and build else None)
    except (urllib.error.URLError, OSError, ValueError, AttributeError):
        return None, None


# ---------------------------------------------------------------------------
# the stream → session.json
# ---------------------------------------------------------------------------

def _text_of(message: dict) -> str:
    return "\n".join(b.get("text", "") for b in (message.get("content") or [])
                     if isinstance(b, dict) and b.get("type") == "text").strip()


def convert(lines, model_requested: str, duration_ms: int | None = None) -> dict:
    """One result object from Pi's JSON event lines, in `claude -p` vocabulary:
    session_id, num_turns, duration_ms, is_error, subtype, result (the last assistant
    text), total_cost_usd, usage, modelUsage — plus what Pi adds: provider, model, api,
    stop_reason, error, turns_capped, backend."""
    sid = None
    turns = 0
    last_text = ""
    last_stop = None
    last_error = None
    assistant_msgs = 0
    completed = 0
    capped = False
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    cost = 0.0
    by_model: dict[str, dict] = {}
    provider = api = model = None
    for line in lines:
        try:
            e = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        t = e.get("type")
        if t == "session":
            sid = e.get("id")
        elif t == "turn_end":
            turns += 1
        elif t == "message_end":
            m = e.get("message") or {}
            role = m.get("role")
            if role == "assistant":
                assistant_msgs += 1
                provider, model, api = m.get("provider"), m.get("model"), m.get("api")
                last_stop = m.get("stopReason")
                last_error = m.get("errorMessage") or None
                if last_stop not in (None, "error"):
                    completed += 1
                text = _text_of(m)
                if text:
                    last_text = text
                u = m.get("usage") or {}
                add = {"input_tokens": int(u.get("input") or 0), "output_tokens": int(u.get("output") or 0),
                       "cache_read_input_tokens": int(u.get("cacheRead") or 0),
                       "cache_creation_input_tokens": int(u.get("cacheWrite") or 0)}
                for k, v in add.items():
                    usage[k] += v
                c = float(((u.get("cost") or {}).get("total")) or 0.0)
                cost += c
                key = f"{provider}/{model}" if provider and model else model_requested
                mu = by_model.setdefault(key, {"inputTokens": 0, "outputTokens": 0,
                                               "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0,
                                               "costUSD": 0.0})
                mu["inputTokens"] += add["input_tokens"]; mu["outputTokens"] += add["output_tokens"]
                mu["cacheReadInputTokens"] += add["cache_read_input_tokens"]
                mu["cacheCreationInputTokens"] += add["cache_creation_input_tokens"]
                mu["costUSD"] += c
            elif role == "toolResult":
                if TURN_CAP_MARKER in _text_of(m):
                    capped = True
    # "started" means at least one model completion succeeded. Pi retries a failed
    # request a few times before giving up, each as its own assistant message with
    # stopReason "error", so a server that is down looks like several turns of nothing.
    ran = completed > 0
    if capped:
        subtype = "error_max_turns"
    elif last_stop == "error" or last_error:
        subtype = "error_during_execution"
    elif last_stop == "aborted":
        subtype = "error_during_execution"
    else:
        subtype = "success"
    return {
        "type": "result", "backend": "pi", "subtype": subtype,
        "is_error": subtype != "success",
        "session_id": sid, "num_turns": turns, "duration_ms": duration_ms,
        "result": last_text, "error": last_error, "stop_reason": last_stop,
        "session_started": ran, "turns_capped": capped,
        "provider": provider, "model": model, "api": api,
        "total_cost_usd": round(cost, 6), "usage": usage, "modelUsage": by_model,
    }


# ---------------------------------------------------------------------------
# the adapter (tools/lab_harness.py)
# ---------------------------------------------------------------------------

PREFLIGHT_KEYS = ("ok", "base_url", "served", "context_declared", "server_build", "context_served", "detail")


class PiHarness(Harness):
    name = "pi"
    label = "Pi"
    id_forms = ("provider/model[:level], e.g. local/gpt-oss-20b (a provider in Pi's models.json)",)
    session_script = "lab-session-pi"
    worker_tag = "lab-worker-pi"
    stderr_prefix = "[pi stderr] "
    default_model = None
    record_defaults = {"pi": {}}       # population.json has always carried the Pi table

    def id_problem(self, model: str) -> str | None:
        return None if all(split_model(model)) else "a Pi model id is provider/model, both parts non-empty"

    def job_refusal(self, model: str, env: dict) -> str | None:
        return None if shutil.which("pi", path=env.get("PATH")) else "no `pi` on PATH"

    def preflight(self, models: list[str], root: Path, cfg: dict) -> tuple[dict, bool]:
        """The provider must be configured and its endpoint must serve the requested model:
        a local server that is down, or serving another GGUF, is caught here and not forty
        candidates later."""
        out: dict[str, dict] = {}
        for model in models:
            if shutil.which("pi") is None:
                out[model] = {"ok": False, "base_url": None, "served": [], "detail": "no `pi` on PATH"}
            else:
                r = check_model(model)
                out[model] = {k: r[k] for k in PREFLIGHT_KEYS}
        return {"pi": out}, all(r["ok"] for r in out.values())

    def refusals(self, pre: dict) -> list[str]:
        return [f"Pi model {m}: {r['detail']}" for m, r in (pre.get("pi") or {}).items() if not r["ok"]]

    def check_lines(self, pre: dict) -> list[tuple[bool, str]]:
        return [(r["ok"], f"pi {m}: {r['detail']}") for m, r in (pre.get("pi") or {}).items()]

    def cost_note(self, pre: dict) -> str:
        served = "; ".join(f"{m}: {r.get('detail', '')}" for m, r in (pre.get("pi") or {}).items())
        return ("Pi sessions (tools/lab-worker-pi) cost what Pi computes from its models.json "
                "prices: zero on a local server, the provider's list price on a hosted API. "
                f"Endpoint preflight at start: {served or 'none recorded'}.")

    def transcript_message(self, event: dict) -> dict | None:
        """A Pi session file (session-pi/): the same four counters, Pi's names."""
        msg = event.get("message") or {}
        if not (event.get("type") == "message" and msg.get("role") == "assistant"
                and "input" in (msg.get("usage") or {})):
            return None
        u = msg["usage"]
        usage = {"input_tokens": u.get("input"), "output_tokens": u.get("output"),
                 "cache_read_input_tokens": u.get("cacheRead"),
                 "cache_creation_input_tokens": u.get("cacheWrite")}
        return {**msg, "usage": usage, "model": f"{msg.get('provider', '?')}/{msg.get('model', '?')}"}


HARNESS = PiHarness()


def main(argv: list[str]) -> int:
    """lab_pi.py convert <stream.jsonl> <model> <duration_ms> > session.json
       lab_pi.py check <provider/model>"""
    if len(argv) >= 2 and argv[0] == "convert":
        stream = Path(argv[1])
        model = argv[2] if len(argv) > 2 else ""
        dur = int(argv[3]) if len(argv) > 3 else None
        lines = stream.read_text(encoding="utf-8", errors="replace").splitlines() if stream.exists() else []
        print(json.dumps(convert(lines, model, dur), indent=1))
        return 0
    if len(argv) == 2 and argv[0] == "check":
        r = check_model(argv[1])
        print(json.dumps(r, indent=1))
        return 0 if r["ok"] else 1
    print(main.__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
