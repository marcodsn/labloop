"""The event feed: redaction, events, `lab log`, `lab events`.

`emit` is the one way an event reaches events.jsonl: validated against the contract in
lab_core, redacted and appended atomically.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any

from lab_core import (
    FORMAT_VERSION, EVENT_FEED, MSG_MAX, EVENT_MAX_BYTES, METRIC_MIN_INTERVAL_SEC, die,
    warn, now_iso, ROOT, EVENTS_PATH, LAB_DIR, write_json_atomic,
)


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

# Secret shapes that must never reach a public feed.
REDACT_PATTERNS = [
    # Not after a letter or digit: "mask-construction" and "task-specific" are words, not keys.
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{12,}"),
    re.compile(r"hf_[A-Za-z0-9]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{8,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"xox[abprs]-[A-Za-z0-9\-]{8,}"),
]
REDACTED = "[REDACTED]"


def _env_secrets() -> list[str]:
    """Literal values of env vars named in .lab-redact (one name per line)."""
    out: list[str] = []
    f = ROOT / ".lab-redact"
    if f.exists():
        for line in f.read_text().splitlines():
            name = line.split("#", 1)[0].strip()
            if not name:
                continue
            val = os.environ.get(name)
            if val and len(val) >= 6:
                out.append(val)
    return out


def redact(value: Any, secrets: list[str] | None = None) -> Any:
    """Recursively strip secret-shaped substrings from strings."""
    secrets = _env_secrets() if secrets is None else secrets
    if isinstance(value, str):
        s = value
        for lit in secrets:
            s = s.replace(lit, REDACTED)
        for pat in REDACT_PATTERNS:
            s = pat.sub(REDACTED, s)
        return s
    if isinstance(value, dict):
        return {k: redact(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    return value


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def append_event(event: dict) -> None:
    line = json.dumps(event, separators=(",", ":"), default=str)
    if len(line.encode()) > EVENT_MAX_BYTES:
        die(f"event is {len(line.encode())} bytes, limit is {EVENT_MAX_BYTES} "
            "— put the detail in a summary.md, not the public feed")
    EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(EVENTS_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, (line + "\n").encode())   # single atomic append
    finally:
        os.close(fd)


def _metric_throttled(key: str) -> bool:
    """True if a metric event for this key (a candidate) was emitted < 60s ago."""
    LAB_DIR.mkdir(parents=True, exist_ok=True)
    path = LAB_DIR / "metric_throttle.json"
    try:
        seen = json.loads(path.read_text())
    except Exception:
        seen = {}
    last = seen.get(key, 0)
    now = time.time()
    if now - last < METRIC_MIN_INTERVAL_SEC:
        return True
    seen[key] = now
    write_json_atomic(path, seen)
    return False


def emit(etype: str, msg: str, data: dict | None = None,
         candidate: str | None = None) -> dict | None:
    """Validate, redact and append one event. Returns the event, or None if dropped.

    Every event carries `campaign` and `candidate` at the top level (null when the
    payload names none), so a consumer can group the feed without reading `data`."""
    if etype not in EVENT_FEED:
        die(f"unknown event type '{etype}'. Known types: {', '.join(sorted(EVENT_FEED))}")

    data = dict(data or {})
    if candidate:
        data.setdefault("candidate", candidate)
    if etype == "metric":
        key = data.get("candidate") or "global"
        if _metric_throttled(str(key)):
            # Not an error: the feed carries metrics at a coarse rate, by design.
            warn(f"metric event throttled (<{METRIC_MIN_INTERVAL_SEC}s since last for {key})")
            return None

    msg = " ".join(str(msg).split())          # single line, collapse whitespace
    if len(msg) > MSG_MAX:
        warn(f"msg truncated to {MSG_MAX} chars (an event's msg is one short line)")
        msg = msg[: MSG_MAX - 1].rstrip() + "…"

    event = {
        "format": FORMAT_VERSION,
        "ts": now_iso(),
        "type": etype,
        "campaign": data.get("campaign"),
        "candidate": data.get("candidate"),
        "msg": msg,
        "data": data,
    }
    event = redact(event)
    append_event(event)
    return event


# ---------------------------------------------------------------------------
# Commands: the feed
# ---------------------------------------------------------------------------

def cmd_log(args) -> None:
    data = {}
    if args.data:
        try:
            data = json.loads(args.data)
        except json.JSONDecodeError as e:
            die(f"--data is not valid JSON: {e}")
        if not isinstance(data, dict):
            die("--data must be a JSON object")
    ev = emit(args.type, args.msg, data, candidate=args.candidate)
    if ev is None:
        sys.exit(0)
    print(json.dumps(ev, separators=(",", ":")))


def cmd_events(args) -> None:
    if not EVENTS_PATH.exists():
        return
    lines = [l for l in EVENTS_PATH.read_text().splitlines() if l.strip()]
    if args.feed_class:
        keep = []
        for l in lines:
            try:
                if EVENT_FEED.get(json.loads(l).get("type")) == args.feed_class:
                    keep.append(l)
            except json.JSONDecodeError:
                continue
        lines = keep
    for l in lines[-args.n:]:
        print(l)
