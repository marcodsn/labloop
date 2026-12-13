"""The usage governor: the Claude subscription's usage window as a resource.

What each worker session cost and whether a rate limit stopped it, the pacing and deferral
of jobs against usage.window_budget, and the window in REPORT.md and `lab campaign usage`.
(`lab usage`, token use per session, is tools/lab's, written in lab_sessions.py.)
"""
from __future__ import annotations

import json
import os
import re
import time
import tomllib
from contextlib import redirect_stderr as _redirect_stderr
from datetime import datetime, timezone
from pathlib import Path

import lab_harness as H
from lab_config import (
    L,
    POP_FILE,
    _lab,
    campaign_models,
    load_campaign,
    load_pop,
    parse_usage,
    worker_model_for,
)


# ---------------------------------------------------------------------------
# worker sessions: what each cost, and whether the window stopped it
# ---------------------------------------------------------------------------

def _iso_epoch(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _epoch_iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_reset_time(text: str, now: float) -> float | None:
    """'resets 3pm', 'resets at 14:30', 'resets in 2h 15m', an ISO timestamp → epoch.
    Clock times are read in the local timezone, as Claude Code prints them; a time
    already past today means tomorrow. None when nothing parses."""
    m = re.search(r"resets?\s+(?:at\s+)?(\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)", text, re.I)
    if m:
        t = _iso_epoch(m.group(1))
        if t:
            return t
    m = re.search(r"resets?\s+in\s+((?:\d+\s*(?:h|hr|hours?|m|min|minutes?|s|sec)\s*)+)", text, re.I)
    if m:
        secs = 0
        for n, unit in re.findall(r"(\d+)\s*(h|hr|hours?|m|min|minutes?|s|sec)", m.group(1), re.I):
            secs += int(n) * (3600 if unit.lower().startswith("h") else 60 if unit.lower().startswith("m") else 1)
        return now + secs if secs else None
    # a clock time: "resets 3pm", "resets at 14:30"
    m = re.search(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text, re.I)
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        if not (0 <= hour < 24 and 0 <= minute < 60):
            return None
        local = datetime.fromtimestamp(now).astimezone()
        cand = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cand.timestamp() <= now:
            cand = datetime.fromtimestamp(cand.timestamp() + 86400).astimezone()
        return cand.timestamp()
    return None


def _empty_session() -> dict:
    """The session record's full shape with nothing known (no session.json, no stderr)."""
    return {"id": None, "turns": None, "duration_ms": None, "cost_usd": None, "subtype": None,
            "is_error": None, "api_error_status": None, "models": [], "output_tokens": None,
            "cache_read_input_tokens": None, "rate_limited": False, "message": None, "reset_at": None}


def read_session(cfg: dict, cdir: Path) -> dict | None:
    """What the worker's one session cost and how it ended, from the session.json its
    session script leaves in the common shape, whatever the harness (lab_harness), and
    session.stderr when the CLI died before writing one. None for candidates that ran no
    session (the baseline)."""
    sj, se = cdir / "session.json", cdir / "session.stderr"
    if not sj.exists() and not se.exists():
        return None
    r: dict = {}
    if sj.exists():
        try:
            r = json.loads(sj.read_text()) or {}
        except (json.JSONDecodeError, OSError):
            r = {}
    stderr = ""
    if se.exists():
        try:
            stderr = se.read_text(errors="replace")[-4000:]
        except OSError:
            stderr = ""
    usage = r.get("usage") or {}
    rec = {
        "id": r.get("session_id"),
        "turns": r.get("num_turns"),
        "duration_ms": r.get("duration_ms"),
        "cost_usd": r.get("total_cost_usd"),
        "subtype": r.get("subtype"),
        "is_error": bool(r.get("is_error")) if r else None,
        "api_error_status": r.get("api_error_status"),
        "models": sorted((r.get("modelUsage") or {}).keys()),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        "rate_limited": False, "message": None, "reset_at": None,
    }
    succeeded = bool(r) and r.get("subtype") == "success" and not r.get("is_error") \
        and not r.get("api_error_status")
    haystack = " ".join(str(r.get(k) or "") for k in ("result", "subtype", "api_error_status",
                                                      "terminal_reason", "error")) + "\n" + stderr
    m = re.search(cfg["usage"]["rate_limit_regex"], haystack, re.I)
    if m and not succeeded:
        rec["rate_limited"] = True
        line = next((ln for ln in haystack.splitlines() if re.search(cfg["usage"]["rate_limit_regex"], ln, re.I)), "")
        rec["message"] = re.sub(r"\s+", " ", line).strip()[:100] or m.group(0)
        t = parse_reset_time(haystack, time.time())
        rec["reset_at"] = _epoch_iso(t) if t else None
    return rec


# ---------------------------------------------------------------------------
# the usage governor — the Claude subscription's usage window as a resource
# ---------------------------------------------------------------------------
#
# Two signals, one policy. The *estimate*: list-price cost of every worker session
# that ended inside the rolling window (from session.json, as `claude -p` reports it),
# plus a reservation per running session, against `usage.window_budget`, counting only
# sessions on a harness that draws on the window (draws_window: Claude Code; a Pi
# session is neither counted, reserved nor killed at hard); at `soft`
# nothing new is dispatched, at `hard` running sessions are killed (a session cannot
# be paused) and their jobs deferred. The *fact*: a rate-limit message in a session's
# result defers that job and blocks dispatch until the stated reset time, or
# `usage.retry` later. Waiting is a campaign status, `waiting_usage`, with a reason
# and a next-eligible time; nobody polls the API for it.

def usage_defaults() -> dict:
    return {"waiting_seconds": 0.0, "waiting_since": None, "waiting_reason": None,
            "next_eligible": None, "pauses": 0, "rate_limits": 0, "deferred": 0,
            "hard_kills": 0, "peak_fraction": 0.0, "blocked_until": None,
            "blocked_reason": None, "deferred_jobs": []}


def defer_job(cfg: dict, pop: dict, c: dict, reason: str) -> None:
    u = pop["usage"]
    u["deferred"] += 1
    sess = c.get("session") or {}
    now = time.time()
    if sess.get("rate_limited"):
        u["rate_limits"] += 1
        until = _iso_epoch(sess.get("reset_at")) or (now + cfg["usage"]["retry_sec"])
        until = max(until, _iso_epoch(u.get("blocked_until")) or 0)
        u["blocked_until"] = _epoch_iso(until)
        u["blocked_reason"] = (f"usage limit message in {c['id']}'s session"
                               + (f" (resets {sess['reset_at']})" if sess.get("reset_at")
                                  else f" (no reset time stated; retry in {cfg['usage']['retry_sec'] // 60} min)"))
    if c.get("defers", 0) < cfg["usage"]["max_defers"]:
        u["deferred_jobs"].append({"operator": c["operator"], "parents": list(c["parents"]),
                                   "from": c["id"], "defers": c.get("defers", 0) + 1,
                                   "reason": reason})


def draws_window(cfg: dict, c: dict) -> bool:
    """Whether a candidate's session draws on the window [usage] budgets: the usage_window of
    the harness its job runs on (lab_harness; Claude Code yes, Pi no), for the model its
    operator runs on. True when the config cannot say (the read-only views' [usage]-only
    config)."""
    if "resources" not in cfg:
        return True
    try:
        h = H.resolve(worker_model_for(cfg, c["operator"])[0])
    except (KeyError, TypeError, ValueError):
        return True
    return True if h is None else h.usage_window


def campaign_draws_window(cfg: dict) -> bool:
    """Whether any model the campaign can request runs on a harness that draws on the window.
    A campaign that cannot (Pi only) is not paced by the estimate at all: with no session to
    count, its admission rule would still reserve one Claude session for every dispatch.
    True when the config cannot say."""
    if "resources" not in cfg:
        return True
    try:
        return any(H.get(b).usage_window for b in campaign_models(cfg).values())
    except (KeyError, TypeError, ValueError):
        return True


def usage_state(cfg: dict, pop: dict, now: float | None = None) -> dict:
    """The governor's view of the window: what was spent, what is reserved, how full
    the window is, and when dispatch becomes eligible again. Pure; no side effects."""
    now = now or time.time()
    u, ucfg = pop["usage"], cfg["usage"]
    win = ucfg["window_sec"]
    budget = ucfg["window_budget"] if campaign_draws_window(cfg) else None
    in_window: list[tuple[float, float]] = []
    all_costs: list[float] = []
    running = 0
    for c in pop["candidates"].values():
        # the baseline runs no session; a Pi session does not draw on the window
        if c["operator"] == "baseline" or not draws_window(cfg, c):
            continue
        if c["status"] in ("queued", "running"):
            running += 1
            continue
        s = c.get("session") or {}
        cost = s.get("cost_usd")
        if cost is None:
            continue
        all_costs.append(float(cost))
        end = _iso_epoch(c.get("ended")) or _iso_epoch(c.get("launched"))
        if end is not None and now - end < win:
            in_window.append((end, float(cost)))
    if len(all_costs) >= 3:
        srt = sorted(all_costs)
        reserve_each = srt[len(srt) // 2] if len(srt) % 2 else (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]) / 2
    else:
        reserve_each = ucfg["session_cost"]
    spend = sum(cost for _, cost in in_window)
    reserved = reserve_each * running
    st = {"window_sec": win, "budget": budget, "spend": round(spend, 4), "reserved": round(reserved, 4),
          "reserve_each": round(reserve_each, 4), "sessions_in_window": len(in_window),
          "running": running, "fraction": None, "level": "ok", "reason": None,
          "next_eligible": None, "now": _epoch_iso(now)}
    blocked_until = _iso_epoch(u.get("blocked_until"))
    if blocked_until and blocked_until > now:
        st["level"], st["reason"], st["next_eligible"] = "blocked", u.get("blocked_reason"), u["blocked_until"]
    if budget:
        frac = (spend + reserved) / budget
        st["fraction"] = round(frac, 4)
        # Admission: a new session is dispatched only if its own reservation keeps the
        # estimate under hard. Without this, dispatching into the last of the window
        # crosses hard, the kill frees the reservation, the estimate drops, the jobs are
        # re-dispatched, and the loop repeats every tick.
        next_hard = (spend + reserved + reserve_each) / budget >= ucfg["hard"]
        level = "hard" if frac >= ucfg["hard"] else "soft" if frac >= ucfg["soft"] or next_hard else "ok"
        if level != "ok":
            remaining = spend + reserved
            room = min(ucfg["soft"] * budget, ucfg["hard"] * budget - reserve_each)
            t = None
            for end, cost in sorted(in_window):
                remaining -= cost
                if remaining < room:
                    t = end + win
                    break
            t = t or (now + win)
            reason = (f"window estimate {frac:.0%} of budget ${budget:g} "
                      f"(${spend:.2f} spent in the last {win // 3600}h{(win % 3600) // 60:02d}m"
                      + (f" + ${reserved:.2f} reserved for {running} running" if running else "")
                      + (f") ≥ {level} {ucfg[level]:.0%}" if frac >= ucfg["soft"] else
                         f"); one more session (${reserve_each:.2f}) would reach hard {ucfg['hard']:.0%}"))
            if st["level"] != "blocked" or (st["next_eligible"] and _iso_epoch(st["next_eligible"]) < t):
                st["level"], st["reason"], st["next_eligible"] = level, reason, _epoch_iso(t)
            elif st["level"] == "blocked":
                st["level"] = level   # a hard level still kills; keep the later next_eligible
                st["reason"] = f"{u.get('blocked_reason')}; also {reason}"
    return st


def _close_wait(pop: dict, now: float) -> None:
    u = pop["usage"]
    since = _iso_epoch(u.get("waiting_since"))
    if since is not None:
        u["waiting_seconds"] += max(0.0, now - since)
    u["waiting_since"] = None


def govern(cfg: dict, pop: dict) -> dict:
    """Move the campaign between running and waiting_usage; kill at hard. Returns the state."""
    now = time.time()
    st = usage_state(cfg, pop, now)
    u = pop["usage"]
    if st["fraction"] is not None:
        u["peak_fraction"] = max(u.get("peak_fraction", 0.0), st["fraction"])
    if st["level"] == "hard":
        for c in pop["candidates"].values():
            if c["status"] == "running" and c["operator"] != "baseline" and c.get("watch") \
                    and not c.get("usage_kill") and draws_window(cfg, c):
                c["usage_kill"] = True
                u["hard_kills"] += 1
                _lab("watch", "kill", c["watch"], "--reason",
                     f"usage_hard: {st['reason']}", check=False)
    blocked = st["level"] != "ok"
    if blocked and pop["status"] == "running":
        pop["status"] = "waiting_usage"
        u["waiting_since"] = _epoch_iso(now)
        u["pauses"] += 1
        u["waiting_reason"], u["next_eligible"] = st["reason"], st["next_eligible"]
        L.emit("campaign.paused",
               f"campaign {pop['campaign']} waiting on usage ({st['level']}): next eligible "
               f"{st['next_eligible']}",
               {"campaign": pop["campaign"], "level": st["level"], "reason": st["reason"],
                "next_eligible": st["next_eligible"], "spend": st["spend"], "reserved": st["reserved"],
                "budget": st["budget"], "fraction": st["fraction"],
                "kills": u["hard_kills"] if st["level"] == "hard" else 0})
    elif blocked and pop["status"] == "waiting_usage":
        u["waiting_reason"], u["next_eligible"] = st["reason"], st["next_eligible"]
    elif not blocked and pop["status"] == "waiting_usage":
        since = _iso_epoch(u.get("waiting_since")) or now
        _close_wait(pop, now)
        pop["status"] = "running"
        u["waiting_reason"], u["next_eligible"] = None, None
        L.emit("note", f"campaign {pop['campaign']} resumed after {(now - since) / 60:.1f} min "
                       f"waiting on usage; {len(u['deferred_jobs'])} deferred job(s) queued",
               {"campaign": pop["campaign"], "waited_sec": round(now - since),
                "waiting_total_sec": round(u["waiting_seconds"]),
                "deferred_jobs": len(u["deferred_jobs"])})
    return st


# ---------------------------------------------------------------------------
# the window in REPORT.md and in `lab campaign usage`
# ---------------------------------------------------------------------------

def usage_report_lines(cfg: dict, pop: dict, wall_hours: float) -> list[str]:
    u = pop.get("usage") or usage_defaults()
    ucfg = cfg["usage"]
    sessions = [c["session"] for c in pop["candidates"].values() if c.get("session")]
    costs = sorted(float(s["cost_usd"]) for s in sessions if s.get("cost_usd") is not None)
    turns = [s["turns"] for s in sessions if s.get("turns") is not None]
    total = sum(costs)
    median = (costs[len(costs) // 2] if len(costs) % 2 else
              (costs[len(costs) // 2 - 1] + costs[len(costs) // 2]) / 2) if costs else None
    waited_h = u["waiting_seconds"] / 3600
    idle_pct = (waited_h / wall_hours * 100) if wall_hours > 0 else 0.0
    win = ucfg["window_sec"]
    gov = (f"estimate against ${ucfg['window_budget']:g} per {win / 3600:g} h window, "
           f"soft {ucfg['soft']:.0%} / hard {ucfg['hard']:.0%}, plus rate-limit detection"
           if ucfg["window_budget"] else
           "OFF — no usage.window_budget; rate-limit detection only")
    # what campaign.toml asked for, per operator when it names one; what actually answered
    # is per candidate in config.json agent.served.
    by_op = cfg["resources"].get("worker_model_by_operator") or {}
    models = cfg["resources"]["worker_model"] + "".join(f"; {op} {m}" for op, m in sorted(by_op.items()))
    return [
        "| | |", "|---|---|",
        f"| governor | {gov} |",
        f"| worker model requested | {models} |",
        f"| worker sessions | {len(sessions)} (turns: median {sorted(turns)[len(turns) // 2] if turns else '—'}, "
        f"max {max(turns) if turns else '—'}) |",
        f"| list-price equivalent, all sessions | ${total:.2f} (median ${median:.2f} per session) |" if costs
        else "| list-price equivalent, all sessions | — (no session.json costs) |",
        f"| peak window estimate | {u['peak_fraction']:.0%} of budget |" if ucfg["window_budget"]
        else "| peak window estimate | — |",
        f"| pauses on usage | {u['pauses']} ({u['rate_limits']} after a rate-limit message, "
        f"{u['hard_kills']} session(s) killed at hard) |",
        f"| time waiting on usage | {waited_h:.2f} h = {idle_pct:.1f}% of wall clock |",
        f"| jobs deferred | {u['deferred']} (re-dispatched: "
        f"{sum(1 for c in pop['candidates'].values() if c.get('redispatch_of'))}) |",
        "",
        _cost_note(cfg, pop),
    ]


def _cost_note(cfg: dict, pop: dict) -> str:
    """Each harness the campaign ran on says what its session costs mean (lab_harness)."""
    backends = set(campaign_models(cfg).values())
    pre = pop.get("auth_preflight") or {}
    return " ".join(h.cost_note(pre) for h in H.harnesses() if h.name in backends)


def _campaign_cfg(pop: dict) -> dict | None:
    """The campaign config for read-only views. A full load needs LAB_PRIVATE and the
    data dirs; when that fails (another shell, a finished campaign moved elsewhere) fall
    back to the [usage] table alone, which is all the governor's view needs."""
    p = L.ROOT / pop.get("campaign_file", "campaign.toml")
    if not p.exists():
        return None
    try:
        with open(os.devnull, "w") as sink, _redirect_stderr(sink):
            return load_campaign(p)
    except SystemExit:
        try:
            raw = tomllib.loads(p.read_text())
            return {"usage": parse_usage(raw, p.name), "partial": True}
        except (SystemExit, tomllib.TOMLDecodeError, OSError):
            return None


def _usage_line(cfg: dict, pop: dict, st: dict) -> str:
    u = pop["usage"]
    if st["budget"]:
        head = (f"${st['spend']:.2f} spent + ${st['reserved']:.2f} reserved of ${st['budget']:g} "
                f"({st['fraction']:.0%}) in the last {st['window_sec'] / 3600:g} h, "
                f"{st['sessions_in_window']} session(s)")
    else:
        head = (f"${st['spend']:.2f} spent in the last {st['window_sec'] / 3600:g} h, "
                f"{st['sessions_in_window']} session(s); no window_budget (rate-limit detection only)")
    tail = f"; level {st['level']}"
    if st["level"] != "ok":
        tail += f", next eligible {st['next_eligible']}"
    tail += (f"; waited {u['waiting_seconds'] / 60:.0f} min over {u['pauses']} pause(s)"
             f", {u['deferred']} deferred, {u['rate_limits']} rate-limit message(s)")
    return head + tail


def cmd_campaign_usage(args) -> None:
    """The governor's view: what the window holds and when dispatch is eligible.
    The number to calibrate `usage.window_budget` from: run a short campaign, read the
    spend per session here, and set the budget to what the plan tolerated."""
    pop = load_pop()
    if pop is None:
        L.die(f"no {POP_FILE}: no campaign has started here")
    pop.setdefault("usage", usage_defaults())
    cfg = _campaign_cfg(pop)
    if cfg is None:
        L.die(f"{pop.get('campaign_file')} not found; the governor needs the campaign file")
    st = usage_state(cfg, pop)
    sessions = [{"candidate": k, "ended": v.get("ended"), **{kk: v["session"].get(kk) for kk in
                 ("id", "turns", "cost_usd", "rate_limited", "reset_at")}}
                for k, v in pop["candidates"].items() if v.get("session")]
    if args.json:
        print(json.dumps({"state": st, "governor": pop["usage"], "sessions": sessions,
                          "config": {k: v for k, v in cfg["usage"].items() if k != "rate_limit_regex"}},
                         indent=2))
        return
    print(f"campaign {pop['campaign']}  status {pop['status']}")
    print("usage: " + _usage_line(cfg, pop, st))
    if pop["usage"]["deferred_jobs"]:
        print("deferred jobs queued: " + ", ".join(
            f"{j['operator']}({','.join(j['parents']) or '-'}) from {j['from']}" for j in pop["usage"]["deferred_jobs"]))
    print(f"{'candidate':10} {'ended (UTC)':20} {'turns':>5} {'cost $':>8}  note")
    for s in sessions:
        note = "RATE LIMITED" + (f", resets {s['reset_at']}" if s.get("reset_at") else "") if s.get("rate_limited") else ""
        cost = "—" if s.get("cost_usd") is None else f"{float(s['cost_usd']):.2f}"
        print(f"{s['candidate']:10} {(s.get('ended') or '?'):20} {str(s.get('turns') or '—'):>5} {cost:>8}  {note}")
