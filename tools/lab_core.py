"""The shared core of the `lab` CLI: the contract, the paths, the small helpers.

The output-format version and the event vocabulary and limits (published in FORMAT.json by
lab_format), the repo paths, computed once when this module is first imported, and the
helpers every part of tools/lab uses. Nothing here imports another lab module.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


# ---------------------------------------------------------------------------
# The contract: event types and their feed class, limits, the format version.
# The campaign vocabulary (operators, candidate and campaign statuses, claims)
# lives in tools/lab_config.py and is published through FORMAT.json from there.
# ---------------------------------------------------------------------------

# Output format version, for any parser of a campaign's records.
# MAJOR bumps when a consumer that ignores the change would misread the data:
# a key renamed or removed, a status renamed, an event type's feed class changed,
# a limit tightened. MINOR bumps for additive changes a consumer can safely
# ignore: a new event type, a new optional key.
#
# It is stamped into population.json, into every event as it is written, into
# each candidate's config.json and each watch entry, and published whole in
# FORMAT.json. Per-event stamping is what makes an append-only feed readable
# across upgrades: lines written by an older lab keep their old version forever,
# so a consumer never has to guess which rules applied to a given line.
FORMAT_VERSION = "2.4"

# Every event type carries a fixed feed class, so a reader of the feed can filter it:
# `news` is what someone following the campaign wants to hear, `activity` the running
# record of the work, `none` chart data.
EVENT_FEED: dict[str, str] = {
    "campaign.start": "news",
    "campaign.stop": "news",
    "campaign.paused": "activity",
    "candidate.launch": "activity",
    "candidate.done": "activity",
    "candidate.failed": "activity",
    "metric": "none",
    "note": "activity",
    "error": "activity",
}

MSG_MAX = 140
EVENT_MAX_BYTES = 4096
METRIC_MIN_INTERVAL_SEC = 60  # per candidate


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[valid-type]
    print(f"lab: error: {msg}", file=sys.stderr)
    sys.exit(code)


def warn(msg: str) -> None:
    print(f"lab: warning: {msg}", file=sys.stderr)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def repo_root() -> Path:
    """Repo root = nearest ancestor holding campaign.toml or population.json, else
    the git root, else the working directory."""
    env = os.environ.get("LAB_ROOT") or os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env).resolve()
    here = Path.cwd().resolve()
    for cand in [here, *here.parents]:
        if (cand / "campaign.toml").exists() or (cand / "population.json").exists() \
                or (cand / ".git").exists():
            return cand
    return here


ROOT = repo_root()
EVENTS_PATH = ROOT / "events.jsonl"
LEDGER_PATH = ROOT / "LEDGER.md"
LAB_DIR = ROOT / ".lab"          # runtime scratch, gitignored

LAB_EXECUTABLE = Path(__file__).resolve().parent / "lab"   # the CLI beside this file, which the watcher re-executes

def write_json_atomic(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=False) + "\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Text a worker may see: private paths and secret shapes out, one line, bounded
# ---------------------------------------------------------------------------

Redact = Callable[[str], str]
REASON_MAX_BYTES = 240
TRUNCATED = "… [truncated]"


def _identity(s: str) -> str:
    return s


def normalize_ws(s: str) -> str:
    return " ".join(s.split())


def truncate_utf8(s: str, limit: int, marker: str = TRUNCATED) -> tuple[str, bool]:
    """Bound s to `limit` UTF-8 bytes, marker included, never splitting a code point."""
    if len(s.encode("utf-8")) <= limit:
        return s, False
    room = limit - len(marker.encode("utf-8"))
    if room < 0:
        raise ValueError("limit smaller than the truncation marker")
    head = s.encode("utf-8")[:room].decode("utf-8", errors="ignore").rstrip()
    return head + marker, True


def scrub_private(s: str, private_paths: tuple[str, ...] = ()) -> str:
    """Every recorded private location (the label dirs, LAB_PRIVATE) out of a string,
    longest first so a parent dir never leaves a child's tail behind."""
    for p in sorted((p for p in private_paths if p), key=len, reverse=True):
        s = s.replace(p, "[private path]")
    return s


def cleaner(redact: Redact = _identity, private_paths: tuple[str, ...] = ()) -> Redact:
    """The one text filter every worker-written or diagnostic string passes through
    before it is shown to a worker: private paths, then secret shapes."""
    return lambda s: redact(scrub_private(s, private_paths))


def clean_line(s: str, clean: Redact) -> str:
    """Clean, collapse whitespace, clean again: collapsing whitespace must not be able
    to re-form a private path or secret that was written with a tab in it."""
    return clean(normalize_ws(clean(s)))


def sanitize_text(s: Any, redact: Redact = _identity, private_paths: tuple[str, ...] = (),
                  limit: int = REASON_MAX_BYTES) -> str | None:
    """Diagnostic text fit for a worker to read: private paths and secrets out, one
    line, bounded."""
    if s is None:
        return None
    t = clean_line(str(s), cleaner(redact, private_paths))
    t, _ = truncate_utf8(t, limit)
    return t or None


def _private_paths(cfg: dict) -> tuple[str, ...]:
    """The locations a worker must never learn: both label dirs and LAB_PRIVATE."""
    out = [str(cfg["data"][s]["labels"]) for s in ("search", "final")]
    priv = os.environ.get("LAB_PRIVATE")
    if priv:
        out.append(os.path.expanduser(priv))
    return tuple(p for p in out if p and p != "/")
