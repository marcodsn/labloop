"""`lab usage`: token use per session, model and role, from the session records.

(The campaign's usage governor, `lab campaign usage`, is lab_usage, a part of lab_campaign.)
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from lab_core import die, LAB_DIR


# ---------------------------------------------------------------------------
# usage — where the tokens went.
#
# Reads the session records in .lab/sessions/*.json (written by the SessionStart
# hook for every session: worker and operator alike) and pulls per-turn usage from
# each session's transcript: Claude Code's or the Pi session file lab-session-pi keeps
# (each harness's reader is its adapter's, tools/lab_harness.py). Subagent (sidechain) turns are counted and
# attributed separately, so delegation shows up as delegation instead of vanishing
# into the parent's numbers. The per-candidate list-price view is `lab campaign
# usage`, read from each worker's session.json.
#
# `in_equiv` is input-equivalent tokens per model, using the price ratios shared
# by all current Claude models (in 1.0, cache write 1.25, cache read 0.1, out 5.0).
# It compares sessions on the same model; across models, weight by the per-MTok
# price of each before comparing.
# ---------------------------------------------------------------------------

USAGE_KEYS = ("input_tokens", "output_tokens",
              "cache_creation_input_tokens", "cache_read_input_tokens")
IN_EQUIV_WEIGHTS = {"input_tokens": 1.0, "output_tokens": 5.0,
                    "cache_creation_input_tokens": 1.25,
                    "cache_read_input_tokens": 0.1}


def _in_equiv(agg: dict) -> int:
    return int(sum(agg.get(k, 0) * w for k, w in IN_EQUIV_WEIGHTS.items()))


def _usage_add(dst: dict, usage: dict) -> None:
    for k in USAGE_KEYS:
        dst[k] = dst.get(k, 0) + (usage.get(k) or 0)


def _usage_from_lines(lines, sidechain_of) -> dict:
    """Aggregate assistant-message usage from an iterable of JSONL lines.
    sidechain_of(event) says whether the event belongs to a subagent."""
    import lab_harness
    out = {"turns": 0, "models": {}, "total": {}, "sub": {}, "sub_turns": 0}
    for line in lines:
        try:
            e = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        # an assistant message, in Claude Code's vocabulary, from any harness's transcript
        # (lab_harness: Claude Code's own, or the Pi session file lab-session-pi keeps)
        msg = lab_harness.transcript_message(e) if isinstance(e, dict) else None
        if msg is None:
            continue
        usage = msg.get("usage") or {}
        if not usage:
            continue
        out["turns"] += 1
        model = msg.get("model") or "?"
        _usage_add(out["models"].setdefault(model, {}), usage)
        _usage_add(out["total"], usage)
        if sidechain_of(e):
            out["sub_turns"] += 1
            _usage_add(out["sub"], usage)
    return out


def cmd_usage(args) -> None:
    since = None
    if args.since:
        try:
            since = datetime.strptime(args.since, "%Y-%m-%d").timestamp()
        except ValueError:
            die("--since wants YYYY-MM-DD")

    sessions = []
    for rec_path in sorted((LAB_DIR / "sessions").glob("*.json")):
        try:
            rec = json.loads(rec_path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        start = rec.get("start_epoch") or 0
        if since and start < since:
            continue
        sid = rec.get("session_id", rec_path.stem)
        transcript = rec.get("transcript_path") or ""
        source = transcript if transcript and os.path.exists(transcript) else None
        cand = os.path.basename(rec.get("candidate_dir") or "") or "-"
        row = {"session": sid, "start": start,
               "date": datetime.fromtimestamp(start, tz=timezone.utc)
                       .strftime("%m-%d %H:%M") if start else "?",
               "role": rec.get("role", "operator"), "candidate": cand,
               "source": str(source) if source else None}
        if source:
            u = _usage_from_lines(open(source, encoding="utf-8", errors="replace"),
                                  lambda e: bool(e.get("isSidechain")))
            row.update(u)
            row["in_equiv"] = _in_equiv(u["total"])
        sessions.append(row)
    sessions.sort(key=lambda r: r["start"])

    if args.json:
        print(json.dumps(sessions, indent=2))
        return

    by_model: dict[str, dict] = {}
    by_role: dict[str, dict] = {}
    missing = 0
    for r in sessions:
        if not r.get("source"):
            missing += 1
            continue
        for model, agg in r["models"].items():
            m = by_model.setdefault(model, {"sessions": 0, "turns": 0})
            m["sessions"] += 1
            _usage_add(m, agg)
        m = by_role.setdefault(r["role"], {"sessions": 0, "turns": 0,
                                           "sub_turns": 0, "sub": {}})
        m["sessions"] += 1
        m["turns"] += r["turns"]
        m["sub_turns"] += r["sub_turns"]
        _usage_add(m, r["total"])
        _usage_add(m["sub"], r["sub"])

    print(f"{'date (UTC)':11} {'role':8} {'candidate':9} {'turns':>5} {'sub':>4} "
          f"{'out':>8} {'cache_r':>12} {'in_equiv':>10}")
    for r in sessions:
        if not r.get("source"):
            print(f"{r['date']:11} {r['role'][:8]:8} {r['candidate'][:9]:9} "
                  f"{'—':>5} {'—':>4} {'—':>8} {'—':>12} {'—':>10}  (no transcript)")
            continue
        t = r["total"]
        print(f"{r['date']:11} {r['role'][:8]:8} {r['candidate'][:9]:9} {r['turns']:>5} "
              f"{r['sub_turns']:>4} {t.get('output_tokens',0):>8,} "
              f"{t.get('cache_read_input_tokens',0):>12,} {r['in_equiv']:>10,}")

    print("\nby model (in_equiv compares sessions on the SAME model; across models,"
          " weight by each model's per-MTok price):")
    for model, m in sorted(by_model.items(),
                           key=lambda kv: -_in_equiv(kv[1])):
        print(f"  {model:22} sessions={m['sessions']:<3} in={m.get('input_tokens',0):<10,} "
              f"out={m.get('output_tokens',0):<9,} cache_w={m.get('cache_creation_input_tokens',0):<11,} "
              f"cache_r={m.get('cache_read_input_tokens',0):<13,} in_equiv={_in_equiv(m):,}")
    print("by role:")
    for role, m in sorted(by_role.items(), key=lambda kv: -_in_equiv(kv[1])):
        sub = (f"  (subagents: {m['sub_turns']} turns, in_equiv={_in_equiv(m['sub']):,})"
               if m["sub_turns"] else "")
        print(f"  {role:12} sessions={m['sessions']:<3} turns={m['turns']:<5} "
              f"cache_r={m.get('cache_read_input_tokens',0):<13,} in_equiv={_in_equiv(m):,}{sub}")
    if missing:
        print(f"\n{missing} session(s) had no transcript — their tokens are not counted above.")
