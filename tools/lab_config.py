"""campaign.toml, and what every part of the search loop shares.

Parsing and checking campaign.toml, the `lab campaign init` scaffold, the vocabulary that
FORMAT.json publishes, small helpers, population.json and candidate-dir I/O, the start
preflights, and what a job runs with (model, card text, environment, kill pattern).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

import lab_harness as H
import lab_pi as P            # the Pi adapter's helpers, for code that reaches them as lab_config.P
from lab_claude import claude_trust


class _Lab:
    """What `L` is in the part modules: every attribute is read from lab_campaign.L when it
    is used. register() sets lab_campaign.L and scripts assign it (`C.L = lab`); each part
    sees that one module, never a copy taken at import."""

    def __getattr__(self, name: str) -> Any:
        import lab_campaign
        return getattr(lab_campaign.L, name)


L: Any = _Lab()        # the `lab` module, as lab_campaign.L holds it


POP_FILE = "population.json"
CAND_DIR = "candidates"
REPORT_FILE = "REPORT.md"
OPERATORS = ["baseline", "draft", "improve", "crossover", "debug"]
CAND_STATUS = ["queued", "running", "evaluated", "failed", "deferred", "frozen"]
EXEC_STATUS = ["completed", "failed", "killed", "invalid", "deferred"]
CAMPAIGN_STATUS = ["running", "waiting_usage", "stopping", "finished"]
# What a headless `claude -p` says when the subscription's rolling window is spent.
# Matched case-insensitively against the session result text, api_error_status and
# stderr — and only when the session did not end in success, so a worker that merely
# writes the words "rate limit" in its report is never mistaken for one.
RATE_LIMIT_RE_DEFAULT = (r"(hit your (usage |session |weekly )?limit|usage limit|rate[ _-]?limit"
                         r"|limit (has been )?reached|out of (extra )?usage|\b429\b|too many requests"
                         r"|resets? (at|in) )")
USAGE_DEFAULTS = {"soft": 0.70, "hard": 0.90, "session_cost": 0.50, "max_defers": 3}
CLAIMS = ["untested", "supported", "not_supported", "inconclusive"]
# Environment that would route a worker session away from subscription or local login to
# a paid path, every harness's (tools/lab_harness.py). `lab run` refuses to start while any
# of these is set, and no worker environment carries one.
PAID_ROUTE_ENV = H.paid_route_env()

# Trained artifacts are never inherited by a child candidate.
WEIGHT_PATTERNS = ["*.pt", "*.pth", "*.ckpt", "*.safetensors", "*.bin", "*.npz", "*.pkl",
                   "*.joblib", "*.h5", "*.onnx", "__pycache__"]

OPERATOR_TEXT = {
    "baseline": "Produce the trivial baseline exactly as the task describes it. No cleverness.",
    "draft": "Write a complete solution from the task statement. If the population below "
             "already holds candidates, take a different approach from theirs, not a "
             "variant of one. State in summary.md what you tried and why.",
    "improve": "You inherit the parent's code. State your hypothesis in summary.md before "
               "running, run, and report what happened. Do not revert to a different "
               "approach; that is a draft.",
    "crossover": "You inherit parent A's code and can read parent B's. Combine the stated "
                 "strengths of both into one candidate. Say which parts came from where.",
    "debug": "The parent failed to run or produced no predictions. Make it run correctly. "
             "No improvements: a debug candidate should score like its parent would have.",
}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def parse_duration(v: Any, what: str) -> int:
    """'3h' | '90m' | '45s' | int seconds → seconds."""
    if isinstance(v, (int, float)):
        return int(v)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", str(v))
    if not m:
        L.die(f"{what}: cannot parse duration {v!r} (use e.g. '45s', '90m', '3h')")
    n, unit = float(m.group(1)), m.group(2) or "s"
    return int(n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def expand(p: str) -> Path:
    s = os.path.expandvars(os.path.expanduser(p))
    path = Path(s)
    return path if path.is_absolute() else (L.ROOT / path)


def rel(p: Path) -> str:
    try:
        return str(p.relative_to(L.ROOT))
    except ValueError:
        return str(p)


def lab_bin() -> list[str]:
    return [sys.executable, str(Path(L.__file__).resolve())]


def _lab(*args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    cp = subprocess.run(lab_bin() + list(args), cwd=str(L.ROOT), env=env,
                        capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and cp.returncode != 0:
        L.die(f"`lab {' '.join(args[:3])}…` failed: {cp.stderr.strip() or cp.stdout.strip()}")
    return cp


class ledger_lock:
    """The same .lab/lab.lock the CLI takes for LEDGER/events read-modify-write."""
    def __enter__(self):
        L.LAB_DIR.mkdir(parents=True, exist_ok=True)
        self.f = open(L.LAB_DIR / "lab.lock", "w")
        t0 = time.time()
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() - t0 > 120:
                    L.die("could not take .lab/lab.lock within 120s")
                time.sleep(0.2)

    def __exit__(self, *exc):
        self.f.close()


def _duration_sec(a: str | None, b: str | None) -> float:
    try:
        return max(0.0, (datetime.fromisoformat(b.replace("Z", "+00:00")) -
                         datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds())
    except Exception:
        return 0.0


def _read_json(p: Path) -> dict | None:
    try:
        v = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return v if isinstance(v, dict) else None


def _read_bytes(p: Path) -> bytes | None:
    try:
        return p.read_bytes()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# campaign.toml
# ---------------------------------------------------------------------------

def load_campaign(path: Path) -> dict:
    if not path.is_absolute() and (L.ROOT / path).exists():
        path = L.ROOT / path          # relative paths are project-relative, like everything in lab
    if not path.exists():
        L.die(f"{path} not found")
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        L.die(f"{path.name}: {e}")
    if (where := unknown_key(raw)):
        L.die(f"{path.name}: unknown {where}")

    def need(section: str, key: str, typ=None):
        sec = raw.get(section)
        if not isinstance(sec, dict) or key not in sec:
            L.die(f"{path.name}: [{section}] {key} is required")
        v = sec[key]
        if typ and not isinstance(v, typ):
            L.die(f"{path.name}: [{section}] {key} must be {typ.__name__}")
        return v

    cfg: dict[str, Any] = {"path": path, "sha256": sha256_file(path)}
    cid = need("campaign", "id", str)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}", cid):
        L.die(f"{path.name}: campaign.id must be lowercase [a-z0-9-]")
    task = expand(need("campaign", "task", str))
    if not task.exists():
        L.die(f"{path.name}: campaign.task {task} does not exist")
    cfg["campaign"] = {"id": cid, "task": task, "kind": raw["campaign"].get("kind", "research")}

    d = raw.get("data", {})
    for k in ("train", "evaluator", "baseline"):
        need("data", k, str)
    for split in ("search", "final"):
        s = d.get(split)
        if not isinstance(s, dict) or "inputs" not in s or "labels" not in s:
            L.die(f"{path.name}: [data.{split}] needs inputs and labels")
    evaluator = expand(d["evaluator"])
    if not evaluator.exists():
        L.die(f"{path.name}: data.evaluator {evaluator} does not exist")
    cfg["data"] = {
        "train": expand(d["train"]),
        "evaluator": evaluator,
        "baseline": d["baseline"],
        "search": {"inputs": expand(d["search"]["inputs"]), "labels": expand(d["search"]["labels"])},
        "final": {"inputs": expand(d["final"]["inputs"]), "labels": expand(d["final"]["labels"])},
    }
    for split in ("search", "final"):
        if not cfg["data"][split]["inputs"].exists():
            L.die(f"{path.name}: data.{split}.inputs {cfg['data'][split]['inputs']} does not exist")
    if cfg["data"]["train"] != cfg["data"]["search"]["inputs"] and not cfg["data"]["train"].exists():
        L.die(f"{path.name}: data.train {cfg['data']['train']} does not exist")

    r = raw.get("resources", {})
    gpus = r.get("gpus", [])
    if not isinstance(gpus, list) or not all(isinstance(g, int) for g in gpus):
        L.die(f"{path.name}: resources.gpus must be a list of ints (may be empty for CPU)")
    slots = gpus if gpus else [None]
    if not isinstance(r.get("worker_model_by_operator", {}), dict):
        L.die(f"{path.name}: [resources.worker_model_by_operator] must be a table of "
              "operator = \"model-id\"")
    cfg["resources"] = {
        "gpus": gpus,
        "slots": slots,
        "max_parallel_jobs": int(r.get("max_parallel_jobs", len(slots))),
        "gpu_hours_total": float(r.get("gpu_hours_total", 0)),
        "job_wall_clock_sec": parse_duration(r.get("job_wall_clock", "3h"), "resources.job_wall_clock"),
        "stall_min": int(r.get("stall_min", 0)),
        "worker_max_turns": int(r.get("worker_max_turns", 40)),
        "worker_model": r.get("worker_model", H.DEFAULT_MODEL),
        "worker_model_by_operator": dict(r.get("worker_model_by_operator") or {}),
        "min_free_vram_mb": int(r.get("min_free_vram_mb", 0)),
    }
    if cfg["resources"]["max_parallel_jobs"] < 1:
        L.die(f"{path.name}: resources.max_parallel_jobs must be >= 1")
    worker_ops = [o for o in OPERATORS if o != "baseline"]
    for op, model in cfg["resources"]["worker_model_by_operator"].items():
        # a typo here would silently run the whole campaign on the default model
        if op not in worker_ops:
            L.die(f"{path.name}: resources.worker_model_by_operator.{op} is not a worker "
                  f"operator (one of {', '.join(worker_ops)}); the baseline runs the "
                  "campaign's baseline command, not a session")
        if not isinstance(model, str) or not model.strip():
            L.die(f"{path.name}: resources.worker_model_by_operator.{op} must be a model id")
    for model in [cfg["resources"]["worker_model"], *cfg["resources"]["worker_model_by_operator"].values()]:
        # the id names the harness (lab_harness.MODEL_TABLE); one no harness takes is refused
        # here, never run on a default harness
        if (err := H.model_id_error(model)):
            L.die(f"{path.name}: {err}")

    cfg["usage"] = parse_usage(raw, path.name)

    w = raw.get("worker", {})
    cmd = w.get("command")
    if not cmd or not isinstance(cmd, str):
        L.die(f"{path.name}: [worker] command is required (tools/lab-worker, or a script "
              "of your own that keeps the worker contract)")
    cfg["worker"] = {"command": cmd}

    s = raw.get("selection", {})
    cfg["selection"] = {
        "temperature": float(s.get("temperature", 0.3)),
        "crossover_p": float(s.get("crossover_p", 0.15)),
        "draft_p": float(s.get("draft_p", 0.0)),
        "initial_drafts": int(s.get("initial_drafts", 1)),
        "max_debug_retries": int(s.get("max_debug_retries", 1)),
        "seed": int(s.get("seed", int(hashlib.sha256(cid.encode()).hexdigest()[:8], 16))),
    }
    if not (0 <= cfg["selection"]["crossover_p"] <= 1):
        L.die(f"{path.name}: selection.crossover_p must be in [0,1]")
    if not (0 <= cfg["selection"]["draft_p"] <= 1):
        L.die(f"{path.name}: selection.draft_p must be in [0,1]")
    if cfg["selection"]["draft_p"] + cfg["selection"]["crossover_p"] > 1:
        L.die(f"{path.name}: selection.draft_p + selection.crossover_p must not exceed 1")
    if cfg["selection"]["temperature"] <= 0:
        L.die(f"{path.name}: selection.temperature must be > 0")
    if cfg["selection"]["initial_drafts"] < 1:
        L.die(f"{path.name}: selection.initial_drafts must be >= 1 (every campaign drafts "
              "at least once after the baseline)")

    st = raw.get("stop", {})
    cfg["stop"] = {
        "max_candidates": int(st["max_candidates"]) if "max_candidates" in st else None,
        "no_improvement_for": int(st["no_improvement_for"]) if "no_improvement_for" in st else None,
        "wall_clock_sec": parse_duration(st["wall_clock"], "stop.wall_clock") if "wall_clock" in st else None,
    }
    if not any(v for v in cfg["stop"].values()) and not cfg["resources"]["gpu_hours_total"]:
        L.die(f"{path.name}: at least one stop condition is required "
              "([stop] max_candidates | no_improvement_for | wall_clock, or resources.gpu_hours_total)")

    rp = raw.get("report", {})
    if "success_threshold" not in rp:
        L.die(f"{path.name}: [report] success_threshold is required — fixed before the "
              "campaign, reported against at the end, never a blocker")
    cfg["report"] = {"success_threshold": float(rp["success_threshold"]),
                     "higher_is_better": bool(rp.get("higher_is_better", True))}

    ev = raw.get("eval", {})
    cfg["eval"] = {"user": ev.get("user") or None,
                   "timeout_sec": parse_duration(ev.get("timeout", "10m"), "eval.timeout")}
    if cfg["eval"]["user"] is None:
        for split in ("search", "final"):
            if not cfg["data"][split]["labels"].exists():
                L.die(f"{path.name}: data.{split}.labels {cfg['data'][split]['labels']} does not "
                      "exist and no [eval] user is set to read it for you")
    return cfg


# Every table and key of campaign.toml this lab reads. Anything else is refused by name, so a
# typo or a key from another tool never silently does nothing.
CAMPAIGN_KEYS: dict[str, set[str]] = {
    "campaign": {"id", "task", "kind"},
    "data": {"train", "evaluator", "baseline", "search", "final"},
    "data.search": {"inputs", "labels"},
    "data.final": {"inputs", "labels"},
    "resources": {"gpus", "max_parallel_jobs", "gpu_hours_total", "job_wall_clock", "stall_min",
                  "worker_max_turns", "worker_model", "worker_model_by_operator",
                  "min_free_vram_mb", "usage_soft", "usage_hard"},
    "usage": {"window", "window_budget", "soft", "hard", "session_cost", "retry", "max_defers",
              "rate_limit_regex"},
    "worker": {"command"},
    "selection": {"temperature", "crossover_p", "draft_p", "initial_drafts", "max_debug_retries",
                  "seed"},
    "stop": {"max_candidates", "no_improvement_for", "wall_clock"},
    "report": {"success_threshold", "higher_is_better"},
    "eval": {"user", "timeout"},
}


def unknown_key(raw: dict) -> str | None:
    """The first table or key of a parsed campaign.toml that CAMPAIGN_KEYS does not list, as
    `table [name]`, `key [table] name` or `key name`; None when every one is known. The keys
    of [resources.worker_model_by_operator] are operators, checked by load_campaign."""
    for k, v in raw.items():
        if "." in k or k not in CAMPAIGN_KEYS:
            return f"table [{k}]" if isinstance(v, dict) else f"key {k}"
    for table, keys in CAMPAIGN_KEYS.items():
        sec: Any = raw
        for part in table.split("."):
            sec = sec.get(part) if isinstance(sec, dict) else None
        if isinstance(sec, dict):
            for k in sec:
                if k not in keys:
                    return f"table [{table}.{k}]" if isinstance(sec[k], dict) else f"key [{table}] {k}"
    return None


SCORE_STUB = """#!/usr/bin/env python3
\"\"\"score.py <predictions.json> <labels_dir> -> {"score": accuracy, "n": N}. Stdlib only:
this runs under `lab`'s python, not the candidates' environment.\"\"\"
import json, sys
preds = json.load(open(sys.argv[1]))
labels = json.load(open(sys.argv[2] + "/labels.json"))
if not isinstance(preds, list) or len(preds) != len(labels):
    print(f"expected a JSON list of {len(labels)} predictions", file=sys.stderr); sys.exit(2)
correct = sum(1 for p, y in zip(preds, labels) if p == y)
print(json.dumps({"score": correct / len(labels), "n": len(labels)}))
"""

BASELINE_STUB = """#!/usr/bin/env bash
# The trivial baseline (always candidate c0000). Obeys the worker contract: writes
# code/run.sh, runs it once for the search split, writes summary.md.
set -euo pipefail
cd "$LAB_CANDIDATE_DIR"
cat > code/run.sh <<'RUN'
#!/usr/bin/env bash
set -euo pipefail
python3 - "$LAB_TRAIN/labels.json" "$LAB_SPLIT_INPUTS" "$LAB_PREDICTIONS_OUT" <<'PY'
import json, sys
from collections import Counter
labels = json.load(open(sys.argv[1]))
major = Counter(labels).most_common(1)[0][0]
n = len(json.load(open(sys.argv[2] + "/inputs.json")))     # EDIT: how many inputs the split has
json.dump([major] * n, open(sys.argv[3], "w"))
PY
RUN
bash code/run.sh
printf '# baseline\\n\\nPredicts the most frequent training label for every input.\\n' > summary.md
"""

TASK_STUB = """# Task: REPLACE-ME

One paragraph: what is being predicted, what the score is (and whether higher is
better), what the trivial baseline scores, what a good solution scores.

## Data (read-only)
- `$LAB_TRAIN/...` -- describe files and shapes
- `$LAB_SPLIT_INPUTS/...` -- the split to predict; labels are hidden, never look for them

## Environment
- Interpreter for `code/run.sh`: REPLACE-ME (absolute path; the system python3 has nothing)
- One GPU via `CUDA_VISIBLE_DEVICES`. No network, no installs.

## What `code/run.sh` must do
1. Train if no weights exist (save them inside the candidate dir), else load them.
2. Predict every input of `$LAB_SPLIT_INPUTS`, in order.
3. Write `$LAB_PREDICTIONS_OUT` (JSON).
4. Finish in under REPLACE-ME minutes.
Seed with the job card's seed. Write `summary.md`: what you built/changed, what you observed.
"""


def parse_usage(raw: dict, name: str = "campaign.toml") -> dict:
    """[usage] — the Claude subscription's usage window is the second scarce resource.
    The estimate governor needs a calibrated budget; without one only rate-limit detection
    runs. Legacy resources.usage_soft/usage_hard are honoured as defaults."""
    u, r = raw.get("usage", {}), raw.get("resources", {})
    cfg = {
        "window_sec": parse_duration(u.get("window", "5h"), "usage.window"),
        "window_budget": float(u["window_budget"]) if "window_budget" in u else None,
        "soft": float(u.get("soft", r.get("usage_soft", USAGE_DEFAULTS["soft"]))),
        "hard": float(u.get("hard", r.get("usage_hard", USAGE_DEFAULTS["hard"]))),
        "session_cost": float(u.get("session_cost", USAGE_DEFAULTS["session_cost"])),
        "retry_sec": parse_duration(u.get("retry", "30m"), "usage.retry"),
        "max_defers": int(u.get("max_defers", USAGE_DEFAULTS["max_defers"])),
        "rate_limit_regex": str(u.get("rate_limit_regex", RATE_LIMIT_RE_DEFAULT)),
    }
    if not (0 < cfg["soft"] <= cfg["hard"] <= 1.0):
        L.die(f"{name}: usage.soft and usage.hard must satisfy 0 < soft <= hard <= 1")
    if cfg["window_budget"] is not None and cfg["window_budget"] <= 0:
        L.die(f"{name}: usage.window_budget must be > 0 (list-price USD per window)")
    if cfg["session_cost"] < 0 or cfg["max_defers"] < 0:
        L.die(f"{name}: usage.session_cost and usage.max_defers must be >= 0")
    try:
        re.compile(cfg["rate_limit_regex"], re.I)
        re.compile(session_kill_regex({"usage": cfg}))
    except re.error as e:
        L.die(f"{name}: usage.rate_limit_regex: {e} (it is also embedded in the watcher's kill "
              "pattern after a line prefix: use scoped flags like (?i:...), not ^ or $)")
    return cfg


def cmd_campaign_init(args) -> None:
    """Scaffold a campaign in the current repo: campaign.toml, task.md, eval/, data/."""
    cid = args.id
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}", cid):
        L.die("id must be lowercase [a-z0-9-]")
    root = L.ROOT
    if (root / "campaign.toml").exists() and not args.force:
        L.die("campaign.toml exists (use --force to overwrite the scaffold files)")
    tmpl = Path(L.__file__).resolve().parent.parent / "templates" / "campaign.toml"
    (root / "campaign.toml").write_text(tmpl.read_text().replace("REPLACE-ME", cid))
    L.write_json_atomic(L.FORMAT_PATH, L.format_manifest())   # the contract, for consumers
    (root / "eval").mkdir(exist_ok=True)
    for name, body, mode in (("eval/score.py", SCORE_STUB, 0o755),
                             ("eval/baseline.sh", BASELINE_STUB, 0o755),
                             ("task.md", TASK_STUB, 0o644)):
        p = root / name
        if not p.exists() or args.force:
            p.write_text(body)
            p.chmod(mode)
    for d in ("data/train", "data/search", "data/final"):
        (root / d).mkdir(parents=True, exist_ok=True)
    priv = os.environ.get("LAB_PRIVATE")
    if priv:
        for split in ("search", "final"):
            Path(os.path.expanduser(priv), cid, split).mkdir(parents=True, exist_ok=True)
        os.chmod(os.path.expanduser(priv), 0o700)
    gi = root / ".gitignore"
    want = [".lab/", ".venv/", "*.pt", "*.pth", "*.npy", "__pycache__/"]
    have = gi.read_text().splitlines() if gi.exists() else []
    missing = [w for w in want if w not in have]
    if missing:
        gi.write_text("\n".join(have + missing) + "\n")
    where = (f"{priv}/{cid}/{{search,final}}/" if priv
             else f"$LAB_PRIVATE/{cid}/{{search,final}}/  (export LAB_PRIVATE first)")
    print(f"""scaffolded campaign {cid}:
  campaign.toml    edit [data], [resources], [stop], [report].success_threshold
  task.md          the statement workers receive verbatim (REPLACE-ME markers)
  eval/score.py    stdlib evaluator: <predictions> <labels_dir> -> {{"score","n"}}
  eval/baseline.sh the trivial baseline, run as candidate c0000
  data/train, data/search, data/final      inputs live here
  {where}   labels live here, outside the repo
then: tools/lab campaign check; see docs/quickstart.md and docs/reference.md.""")


# ---------------------------------------------------------------------------
# start preflights: paid routes, each harness's own (Claude trust, Pi endpoints)
# ---------------------------------------------------------------------------

def campaign_models(cfg: dict) -> dict[str, str]:
    """Every worker model the campaign can request, mapped to its harness ('claude' | 'pi'):
    the campaign's and the per-operator table's, so every harness's preflight covers any
    model a job can request."""
    ids = [cfg["resources"]["worker_model"], *cfg["resources"]["worker_model_by_operator"].values()]
    return {m: H.backend_for(m) for m in dict.fromkeys(ids)}


def auth_preflight(cfg: dict | None = None) -> dict:
    """No paid route for any harness, then each harness's own preflight over the campaign's
    models on it (lab_harness: Claude Code, the campaign dir is trusted; Pi, the provider
    is configured and its endpoint serves the model). Recorded in population.json and
    REPORT.md."""
    offending = [k for k in PAID_ROUTE_ENV if os.environ.get(k)]
    pre = {"checked_at": L.now_iso(), "paid_route_env_present": offending, "ok": not offending,
           "backends": {}, **H.record_defaults()}
    if cfg:
        pre["backends"] = campaign_models(cfg)
        for h in H.harnesses():
            rec, ok = h.preflight([m for m, b in pre["backends"].items() if b == h.name], L.ROOT, cfg)
            pre.update(rec)
            pre["ok"] = pre["ok"] and ok
    return pre


# ---------------------------------------------------------------------------
# population.json and candidate dirs
# ---------------------------------------------------------------------------

def pop_path() -> Path:
    return L.ROOT / POP_FILE


def load_pop() -> dict | None:
    p = pop_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as e:
        L.die(f"{POP_FILE} is not valid JSON: {e}")


def save_pop(pop: dict) -> None:
    pop["format"] = L.FORMAT_VERSION
    pop["updated_at"] = L.now_iso()
    L.write_json_atomic(pop_path(), pop)


def cand_dir(cid: str) -> Path:
    return L.ROOT / CAND_DIR / cid


def read_summary(cid: str, limit: int = 1200) -> str:
    p = cand_dir(cid) / "summary.md"
    try:
        t = p.read_bytes().decode("utf-8", errors="replace").strip()   # a worker's bytes, whatever they are
    except OSError:
        return ""
    return t if len(t) <= limit else t[:limit].rstrip() + " …"


TRAIN_FILES = ("out/train_stats.json", "code/train_stats.json")
TRAIN_KEYS = ("train_seconds", "train_sec", "train_wall_s", "train_wall_seconds", "wall_seconds")


def train_seconds(cdir: Path) -> float | None:
    """Seconds the candidate's training ran, as the candidate recorded them. The value
    `lab run` copied into config.json at settlement wins: a later run of run.sh (the
    final read loads the weights and trains nothing) rewrites the candidate's own file."""
    try:
        v = json.loads((cdir / "config.json").read_text()).get("train_seconds")
        if isinstance(v, (int, float)):
            return float(v)
    except (OSError, json.JSONDecodeError):
        pass
    for rel in TRAIN_FILES:
        try:
            d = json.loads((cdir / rel).read_text())
        except (OSError, json.JSONDecodeError):
            continue
        for k in TRAIN_KEYS:
            if isinstance(d, dict) and isinstance(d.get(k), (int, float)):
                return float(d[k])
    return None


def watch_entry(wid: str) -> dict | None:
    for d in (L.WATCH_DIR, L.WATCH_ARCHIVE):
        p = d / f"{wid}.json"
        if p.exists():
            try:
                return json.loads(p.read_text())
            except (json.JSONDecodeError, OSError):
                return None
    return None


# ---------------------------------------------------------------------------
# what a job runs with: model, card text, environment, kill pattern
# ---------------------------------------------------------------------------

def worker_model_for(cfg: dict, operator: str) -> tuple[str, str]:
    """(model id, requested_source) for a job. [resources.worker_model_by_operator] lets
    one operator run on another model — a stronger one for `draft`, where the approach is
    chosen, than for the improve jobs that tweak it. Without the table the source string
    stays the bare "campaign.toml" every existing config.json carries."""
    by_op = cfg["resources"].get("worker_model_by_operator") or {}
    if operator in by_op:
        return by_op[operator], f"campaign.toml worker_model_by_operator.{operator}"
    return cfg["resources"]["worker_model"], "campaign.toml worker_model" if by_op else "campaign.toml"


def requested_model(cfg: dict, cid: str, operator: str) -> str:
    """The model a job runs on: the one new_candidate stored in its config.json, never
    re-derived from campaign.toml. The baseline, which requests none, the final read, which
    runs the candidate's code and no session, and a candidate without the record fall back
    to the campaign's model. config.json sits in the worker-writable candidate dir, so a
    value that is not one of the campaign's models is not believed."""
    if operator == "final":
        return worker_model_for(cfg, operator)[0]
    try:
        req = json.loads((cand_dir(cid) / "config.json").read_text())["agent"]["requested"]
    except (OSError, ValueError, KeyError, TypeError):
        req = None
    return req if isinstance(req, str) and req in campaign_models(cfg) else worker_model_for(cfg, operator)[0]


def worker_env(cfg: dict, cid: str, operator: str, gpu: int | None, split: str = "search") -> dict:
    """The worker's environment: no LAB_PRIVATE (labels), no paid-route credentials."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("LAB_PRIVATE", "LAB_ROLE") and k not in PAID_ROUTE_ENV}
    cdir = cand_dir(cid)
    model = requested_model(cfg, cid, operator)
    env.update({
        "LAB_ROLE": "worker",
        "LAB_CANDIDATE_DIR": str(cdir),
        "LAB_JOB": str(cdir / "job.json"),
        "LAB_OPERATOR": operator,
        "LAB_TASK": str(cfg["campaign"]["task"]),
        "LAB_TRAIN": str(cfg["data"]["train"]),
        "LAB_SPLIT": split,
        "LAB_SPLIT_INPUTS": str(cfg["data"][split]["inputs"]),
        "LAB_PREDICTIONS_OUT": str(cdir / "out" / f"predictions-{split}.json"),
        "LAB_WORKER_MODEL": model,
        "LAB_WORKER_BACKEND": H.backend_for(model),
        "LAB_WORKER_MAX_TURNS": str(cfg["resources"]["worker_max_turns"]),
        "LAB_JOB_WALL_CLOCK_SEC": str(cfg["resources"]["job_wall_clock_sec"]),
        "CUDA_VISIBLE_DEVICES": "" if gpu is None else str(gpu),
    })
    return env


# each harness's session script echoes its CLI's stderr under its own prefix (lab_harness);
# these two names are kept for the code and scripts that reach for them
STDERR_PREFIX = H.get("claude").stderr_prefix        # "[claude stderr] "
STDERR_PREFIX_PI = H.get("pi").stderr_prefix         # "[pi stderr] "
KILL_PATTERN_PREFIX = "kill pattern matched:"


_GLOBAL_FLAGS = re.compile(r"^\(\?([aiLmsux]+)\)")


def session_kill_regex(cfg: dict) -> str:
    """The watcher's kill pattern for a worker job: the usage rate-limit regex, but only
    on lines a session script echoes from its CLI's stderr, under any harness's prefix. A rate-limit message that the CLI
    prints while it keeps running (waiting or retrying for the window) ends the session
    within a watcher poll; the job is then settled as deferred, never failed. Nothing
    the candidate's own run prints can match. A configured regex that starts with
    global inline flags, `(?i)…`, is embedded as the scoped form `(?i:…)`, which Python
    accepts anywhere; parse_usage compiles the result once so a bad combination is a
    campaign.toml error, not a job that silently runs without its kill pattern."""
    rx = cfg["usage"]["rate_limit_regex"]
    m = _GLOBAL_FLAGS.match(rx)
    inner = f"(?{m.group(1)}:{rx[m.end():]})" if m else f"(?:{rx})"
    prefixes = "|".join(re.escape(p) for p in H.stderr_prefixes())
    return rf"(?im)^(?:{prefixes}).*{inner}"
