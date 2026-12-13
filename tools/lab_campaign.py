"""lab campaign | candidate | eval | job | run — the AIRA₂-style search loop.

The loop is split over these modules in tools/. This one keeps the loop itself and
imports every name of the others, so `import lab_campaign as C` reaches all of them:

  lab_campaign  the loop: starting the population, new candidates, launch, settle, reap,
                tick, finish, `lab run`, the job card, CLI registration
  lab_config    campaign.toml, the shared vocabulary and helpers, population.json and
                candidate-dir I/O, the start preflights, what a job runs with
  lab_usage     the usage governor, and what each worker session cost
  lab_select    rank selection and the choice of the next job
  lab_eval      the evaluator, `lab eval`, the final read
  lab_report    REPORT.md

The worker harnesses (one adapter each, and the model id table) are lab_harness, with
lab_claude and lab_pi; lab_config and the loop reach them through `H`.

See docs/reference.md. This module is registered into `tools/lab` and shares its helpers
(events, redaction, provenance, LEDGER, watchers), so `lab` stays the single writer
of population.json, LEDGER.md and events.jsonl. Those helpers live in lab_core and the
parts of tools/lab (lab_events, lab_format, lab_ledger, lab_provenance, lab_watch,
lab_sessions, lab_validate; the map is in tools/lab), which imports every one of their
names, so they are all reached here as `L`, the `lab` module.

The loop (`lab run`): reap finished jobs → enforce budgets (GPU-hours, and the usage
window through the usage governor) → dispatch while a GPU slot is free
(rank-selected parent + operator; a job the window pushed out first) → stop on a stop
condition → freeze the best candidate by search fitness → evaluate it once on the
final split → REPORT.md. Campaign status: running | waiting_usage | stopping | finished.

Every job is a worker process under `lab watch`. The worker's contract:

  env  LAB_CANDIDATE_DIR   the candidate dir it may write to (and nothing else)
       LAB_JOB             job.json: operator, parents, lineage summaries, population
       LAB_OPERATOR        baseline | draft | improve | crossover | debug
       LAB_TASK            the task statement file
       LAB_TRAIN           training data (readable)
       LAB_SPLIT_INPUTS    inputs of the split to predict (search during the loop)
       LAB_PREDICTIONS_OUT where to write predictions for that split
       CUDA_VISIBLE_DEVICES the leased GPU, or "" for CPU

  must write   code/run.sh   — reads $LAB_SPLIT_INPUTS, writes $LAB_PREDICTIONS_OUT
               summary.md    — one page: what changed, what happened
  must run     code/run.sh once, so predictions for the search split exist on exit
  exit codes   0 contract met · 2 contract unmet (→ exec "invalid") · other → "failed"

`lab eval` is the only reader of labels. Fitness is written by `lab`, never by a
worker. The final split is read exactly once per campaign.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import random
import re
import shutil
import subprocess
import sys
import time
import tomllib
from contextlib import redirect_stderr as _redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import lab_harness as H
import lab_pi as P

# The parts (the map above). Every one of their names is imported here: lab_campaign is
# the module scripts and the other tools reach into. A name patched on lab_campaign
# (C.save_pop = ...) reaches the functions defined below, not the parts' own calls.
from lab_config import (
    POP_FILE, CAND_DIR, REPORT_FILE, OPERATORS, CAND_STATUS,
    EXEC_STATUS, CAMPAIGN_STATUS, RATE_LIMIT_RE_DEFAULT, USAGE_DEFAULTS, CLAIMS, PAID_ROUTE_ENV,
    WEIGHT_PATTERNS, OPERATOR_TEXT, parse_duration, sha256_file, expand, rel, lab_bin, _lab,
    ledger_lock, _duration_sec, _read_json, _read_bytes, load_campaign,
    SCORE_STUB, BASELINE_STUB, TASK_STUB, parse_usage,
    cmd_campaign_init, campaign_models, claude_trust, auth_preflight,
    pop_path, load_pop, save_pop, cand_dir, read_summary,
    TRAIN_FILES, TRAIN_KEYS, train_seconds, watch_entry, worker_model_for,
    requested_model, worker_env,
    STDERR_PREFIX, STDERR_PREFIX_PI, KILL_PATTERN_PREFIX, _GLOBAL_FLAGS, session_kill_regex,
)
from lab_core import _private_paths, sanitize_text
from lab_usage import (
    _iso_epoch, _epoch_iso, parse_reset_time, _empty_session, read_session, usage_defaults,
    defer_job, usage_state, _close_wait, govern, usage_report_lines, _cost_note, _campaign_cfg,
    _usage_line, cmd_campaign_usage,
)
from lab_select import (
    better, rank_select,
    choose_job, pick_job,
)
from lab_eval import (
    evaluator_custody, evaluator_sha256, evaluator_matches, evaluate, share_with_eval_user,
    run_evaluator, cmd_eval, quarantine_worker_fitness,
    _final_read, run_final,
)
from lab_report import (
    write_report, _training_row,
)


L: Any = None          # the `lab` module, injected by register()


# ---------------------------------------------------------------------------
# population.json — the campaign's start, and the tools it runs
# ---------------------------------------------------------------------------

def init_pop(cfg: dict) -> dict:
    pre = auth_preflight(cfg)
    if pre["paid_route_env_present"]:
        L.die("refusing to start: " + ", ".join(pre["paid_route_env_present"]) +
              " is set. The loop runs on subscription login only (docs/reference.md); unset it.")
    for h in H.harnesses():      # each harness's own: Claude Code's trust, Pi's endpoints
        for why in h.refusals(pre):
            L.die(f"refusing to start: {why}")
    # the evaluator is frozen with the campaign: run_evaluator checks it before every call
    cfg["eval"]["evaluator_sha256"] = evaluator_sha256(cfg["data"]["evaluator"])
    pop = {
        "format": L.FORMAT_VERSION,
        "campaign": cfg["campaign"]["id"],
        "campaign_file": rel(cfg["path"]),
        "campaign_sha256": cfg["sha256"],
        "evaluator_sha256": cfg["eval"]["evaluator_sha256"],
        "status": "running",          # running | stopping | finished
        "started": L.now_iso(),
        "finished": None,
        "tick": 0,
        "seed": cfg["selection"]["seed"],
        "auth_preflight": pre,
        "candidates": {},
        "best": None,
        "settled": 0,
        "settled_at_best": 0,
        "gpu_seconds": 0.0,
        "stop_reason": None,
        "final": None,
        "claim": "untested",
        "usage": usage_defaults(),
        "tooling": tooling_identity(),
    }
    if pop["tooling"]["state"] == "modified":
        L.warn(f"tools/ no longer matches its stamp (labloop {pop['tooling']['labloop_commit']}): this "
               "campaign runs patched tooling, and its records say so. Port the patch to labloop.")
    save_pop(pop)
    L.emit("campaign.start", f"campaign {cfg['campaign']['id']} started: "
           f"{len(cfg['resources']['slots'])} slot(s), stop {json.dumps(cfg['stop'])}",
           {"campaign": cfg["campaign"]["id"], "campaign_sha256": cfg["sha256"],
            "slots": cfg["resources"]["slots"], "stop": cfg["stop"],
            "success_threshold": cfg["report"]["success_threshold"]})
    return pop


TOOLING_STAMP = "TOOLING.json"


def tools_sha256(tools: Path | None = None) -> str:
    """The identity of the tooling a campaign runs: every file under tools/, by relative name
    and bytes, without bytecode caches and without the stamp itself."""
    root = (tools or Path(__file__).resolve().parent).resolve()
    h = hashlib.sha256()
    for f in sorted(q for q in root.rglob("*") if q.is_file() and q.name != TOOLING_STAMP
                    and "__pycache__" not in q.relative_to(root).parts and q.suffix != ".pyc"):
        h.update(str(f.relative_to(root)).encode() + b"\0" + sha256_file(f).encode() + b"\n")
    return h.hexdigest()


def tooling_identity() -> dict:
    """What population.json records about the tools: their hash now, and the stamp
    scripts/sync-project.sh left (the labloop commit they were copied from, and their hash
    then). `modified` is true when the copy no longer matches its stamp: a campaign that
    patched its own tools says so in its records. A copy with no stamp (the labloop repo
    itself, or a copy made by hand) is `unstamped`, neither clean nor modified."""
    tools = Path(__file__).resolve().parent
    now = tools_sha256(tools)
    stamp = _read_json(tools / TOOLING_STAMP)
    if not isinstance(stamp, dict) or not stamp.get("tools_sha256"):
        return {"tools_sha256": now, "labloop_commit": None, "state": "unstamped"}
    return {"tools_sha256": now, "labloop_commit": stamp.get("labloop_commit"),
            "labloop_dirty": bool(stamp.get("labloop_dirty")), "synced": stamp.get("synced"),
            "state": "clean" if stamp["tools_sha256"] == now else "modified"}


# ---------------------------------------------------------------------------
# candidates
# ---------------------------------------------------------------------------

def lineage(pop: dict, cid: str, depth: int = 5) -> list[str]:
    out, cur = [], cid
    while cur and len(out) < depth:
        c = pop["candidates"].get(cur)
        if not c:
            break
        out.append(cur)
        cur = (c.get("parents") or [None])[0]
    return out


def new_candidate(cfg: dict, pop: dict, operator: str, parents: list[str],
                  gpu: int | None, rng: random.Random, origin: dict | None = None) -> str:
    """origin: the deferred job this candidate re-dispatches ({from, defers}), if any."""
    cid = f"c{len(pop['candidates']):04d}"
    cdir = cand_dir(cid)
    cdir.mkdir(parents=True, exist_ok=False)
    (cdir / "code").mkdir()
    (cdir / "out").mkdir()
    if parents:
        # Inherit the parent's code, never its trained artifacts: a child that finds
        # weights would load them and skip training, and "improve" would silently be
        # the parent scored twice.
        src = cand_dir(parents[0]) / "code"
        if src.exists():
            shutil.copytree(src, cdir / "code", dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(*WEIGHT_PATTERNS))
    seed = rng.randrange(2**31)
    # the baseline runs a command, not a session: no model is requested for it
    req_model, req_source = (worker_model_for(cfg, operator) if operator != "baseline"
                             else (None, "campaign.toml"))
    snapshot = {
        "format": L.FORMAT_VERSION,
        "candidate": cid,
        "campaign": cfg["campaign"]["id"],
        "campaign_sha256": cfg["sha256"],
        "operator": operator,
        "parents": parents,
        "seed": seed,
        "start_time": L.now_iso(),
        "gpu": gpu,
        "job_wall_clock_sec": cfg["resources"]["job_wall_clock_sec"],
        "command": cfg["worker"]["command"] if operator != "baseline" else cfg["data"]["baseline"],
        "argv": sys.argv,
        "cwd": str(Path.cwd()),
        "git_commit": L.git("rev-parse", "--short", "HEAD") or "no-git",
        "git_dirty": bool(L.git("status", "--porcelain")),
        "hardware": L.hardware_fingerprint(),
        "packages": L.package_versions([]),
        "agent": {"requested": req_model, "requested_source": req_source,
                  "backend": H.backend_for(req_model) if req_model else None,
                  "served": [], "served_source": "none"},
        "redispatch_of": origin["from"] if origin else None,
        "defers": origin["defers"] if origin else 0,
    }
    L.write_json_atomic(cdir / "config.json", snapshot)

    rows = [{"id": k, "operator": v["operator"], "parents": list(v.get("parents") or []),
             "status": v["status"], "fitness": v.get("fitness")}
            for k, v in pop["candidates"].items()]
    card = {
        "candidate": cid,
        "operator": operator,
        "instructions": OPERATOR_TEXT[operator],
        "task_file": rel(cfg["campaign"]["task"]),
        "candidate_dir": rel(cdir),
        "seed": seed,
        "parents": [{
            "id": p, "path": rel(cand_dir(p)),
            "fitness": pop["candidates"][p].get("fitness"),
            "exec": pop["candidates"][p].get("exec"),
            # evaluator stderr can name the labels dir: a worker sees a sanitized line
            "fail_reason": sanitize_text(pop["candidates"][p].get("fail_reason"),
                                         lambda s: L.redact(s), _private_paths(cfg)),
            "summary": read_summary(p),
            "summary_file": rel(cand_dir(p) / "summary.md"),
        } for p in parents],
        "lineage": [{"id": a, "operator": pop["candidates"][a]["operator"],
                     "fitness": pop["candidates"][a].get("fitness"),
                     "summary": read_summary(a, 400)}
                    for a in (lineage(pop, parents[0])[1:] if parents else [])],
        "population": rows,
        "best": pop.get("best"),
        "contract": {
            "write": "code/run.sh (reads $LAB_SPLIT_INPUTS, writes $LAB_PREDICTIONS_OUT) and summary.md",
            "run": "code/run.sh once for the search split before exiting, synchronously in the foreground "
                   f"(job wall-clock cap {cfg['resources']['job_wall_clock_sec']} seconds). "
                   "Use a bounded Bash timeout within the remaining job budget; never run_in_background, "
                   "shell &, nohup, setsid or nested lab watch. Wait for exit, check its exit code and "
                   "predictions, then write summary.md before ending the session. An end_turn is not "
                   "a handoff: pending work is killed and the candidate is invalid",
            "inherited": "the parent's code/ without its trained weights (*.pt etc.); you train afresh",
            "final": "lab re-runs code/run.sh later with LAB_SPLIT_INPUTS pointing at the final split; "
                     "it must reuse what you trained (persist weights inside the candidate dir and "
                     "load them when present), so the final score is of the same model",
            "predictions": "out/predictions-search.json",
            "train_stats": "Record `out/train_stats.json` with `{\"train_seconds\": <seconds your training "
                           "loop ran>}` when run.sh trains; leave it alone when it only loads weights",
            "may_write": rel(cdir), "may_read": [rel(cfg["data"]["train"]),
                                                  rel(cfg["data"]["search"]["inputs"]),
                                                  rel(cfg["campaign"]["task"])] +
                                                 [rel(cand_dir(p)) for p in parents],
            "max_turns": cfg["resources"]["worker_max_turns"],
        },
    }
    L.write_json_atomic(cdir / "job.json", card)

    pop["candidates"][cid] = {
        "id": cid, "operator": operator, "parents": parents, "status": "queued",
        "exec": None, "gpu": gpu, "watch": None, "launched": None, "ended": None,
        "fitness": None, "n": None, "fail_reason": None, "debugged": False,
        "path": rel(cdir), "session": None,
        "redispatch_of": origin["from"] if origin else None,
        "defers": origin["defers"] if origin else 0,
    }
    return cid


def launch(cfg: dict, pop: dict, cid: str) -> None:
    c = pop["candidates"][cid]
    env = worker_env(cfg, cid, c["operator"], c["gpu"])
    command = cfg["data"]["baseline"] if c["operator"] == "baseline" else cfg["worker"]["command"]
    budget_min = max(1, math.ceil(cfg["resources"]["job_wall_clock_sec"] / 60))
    args = ["watch", "start", "--op", f"job-{cid}", "--budget-min", str(budget_min),
            "--candidate-dir", str(cand_dir(cid))]
    if cfg["resources"]["stall_min"]:
        args += ["--stall-min", str(cfg["resources"]["stall_min"])]
    if c["operator"] != "baseline":
        args += ["--kill-regex", session_kill_regex(cfg)]
    args += ["--", "bash", "-c", command]
    env.pop("LAB_ROLE", None)  # the watcher is the operator; only its child is a worker
    cp = _lab(*args, env=env, check=False)
    if cp.returncode != 0:
        L.die(f"`lab watch start` for {cid} failed: {cp.stderr.strip() or cp.stdout.strip()}")
    wid = cp.stdout.strip().splitlines()[-1]
    c.update({"status": "running", "watch": wid, "launched": L.now_iso()})
    with ledger_lock():
        L.ledger_upsert(cid, {"run": pop["campaign"], "exp": c["operator"], "status": "running",
                              "verdict": "", "path": c["path"], "note": ""})
    L.emit("candidate.launch",
           f"{cid} {c['operator']}" + (f" from {','.join(c['parents'])}" if c["parents"] else "") +
           (f" on gpu {c['gpu']}" if c["gpu"] is not None else " on cpu") +
           (f" (re-dispatch of {c['redispatch_of']})" if c.get("redispatch_of") else ""),
           {"candidate": cid, "operator": c["operator"], "parents": c["parents"],
            "gpu": c["gpu"], "watch": wid, "campaign": pop["campaign"],
            "redispatch_of": c.get("redispatch_of")})


def stub_summary(cdir: Path, title: str, facts: list[str]) -> None:
    p = cdir / "summary.md"
    try:
        if p.exists() and p.read_bytes().strip():   # never decoded: invalid UTF-8 is still a summary
            return
    except OSError:
        return
    p.write_text(f"# summary — {title}\n\n" + "".join(f"- {f}\n" for f in facts) +
                 "\nFacts-only stub written mechanically by `lab run`; the worker left no summary.\n")


def _record_served(cdir: Path, sess: dict | None) -> None:
    """Fill config.json's agent.served from the session's modelUsage (provenance)."""
    if not sess or not sess.get("models"):
        return
    try:
        cfgp = cdir / "config.json"
        snap = json.loads(cfgp.read_text())
        snap.setdefault("agent", {})["served"] = sess["models"]
        snap["agent"]["served_source"] = "session.json modelUsage"
        L.write_json_atomic(cfgp, snap)
    except (OSError, json.JSONDecodeError):
        pass


def _record_train(cdir: Path) -> None:
    v = train_seconds(cdir)
    if v is None:
        return
    try:
        cfgp = cdir / "config.json"
        snap = json.loads(cfgp.read_text())
        if "train_seconds" not in snap:
            snap["train_seconds"] = v
            L.write_json_atomic(cfgp, snap)
    except (OSError, json.JSONDecodeError):
        pass


def settle(cfg: dict, pop: dict, cid: str, entry: dict) -> None:
    c = pop["candidates"][cid]
    cdir = cand_dir(cid)
    status = entry.get("status")
    exec_status = {"done": "completed", "failed": "failed", "killed": "killed"}.get(status, "failed")
    c["ended"] = entry.get("ended") or L.now_iso()
    c["exit_code"] = entry.get("exit_code")
    sess = read_session(cfg, cdir) if c["operator"] != "baseline" else None
    c["session"] = sess
    _record_served(cdir, sess)
    _record_train(cdir)

    preds = cdir / "out" / "predictions-search.json"
    reason = None
    kill_reason = entry.get("kill_reason") or ""
    # lab writes fitness.json only from evaluate(), which settle has not called yet unless
    # eval_started says so (a restart after the write): one that exists now is the worker's,
    # from code/run.sh writing ../fitness.json or a copied parent dir. Never adopted, since
    # evaluate() returns an existing record as final.
    forged_fit = None if c.get("eval_started") else quarantine_worker_fitness(cdir)
    if forged_fit:
        exec_status = "invalid"
        reason = f"a fitness.json lab did not write; quarantined as {forged_fit}"
    elif exec_status == "completed" and preds.exists():
        c["eval_started"] = L.now_iso()
        save_pop(pop)   # durable before the record exists: a restart adopts it as lab's own
        fit = evaluate(cfg, cdir, "search")
        if fit.get("score") is None:
            exec_status, reason = "invalid", f"evaluator: {fit.get('error', 'no score')}"
        else:
            c["fitness"], c["n"] = fit["score"], fit.get("n")
    elif exec_status == "killed" and kill_reason.startswith(KILL_PATTERN_PREFIX):
        # the CLI printed a usage-limit message and kept running; the watcher's kill
        # pattern (session_kill_regex) ended it. Deferred like any rate limit; the
        # reset time comes from the same stderr line via read_session.
        if not sess:
            sess = c["session"] = _empty_session()
        if not sess.get("rate_limited"):
            sess["rate_limited"], sess["message"], sess["reset_at"] = True, kill_reason[:100], None
        exec_status = "deferred"
        reason = (f"usage limit: {sess['message']}; the session kept running past it and was "
                  "killed by the watcher")
    elif sess and sess["rate_limited"]:
        # the window is spent: not the candidate's fault, never `failed`
        exec_status, reason = "deferred", f"usage limit: {sess['message']}"
    elif exec_status == "killed" and kill_reason.startswith("usage_hard"):
        exec_status, reason = "deferred", kill_reason
    elif exec_status == "completed":
        exec_status, reason = "invalid", "worker exited 0 but wrote no out/predictions-search.json"
    elif exec_status == "killed":
        reason = kill_reason or "killed by watcher"
    elif entry.get("start_error"):
        reason = entry["start_error"]         # the watcher could not start the job at all
    elif entry.get("exit_code") == 2:
        # the worker's own verdict: the session ran but left no runnable candidate
        exec_status, reason = "invalid", "worker reported the contract unmet (exit 2)"
    else:
        reason = f"worker exited {entry.get('exit_code')}"
    if c.get("gpu") is not None:   # after the eval_started save, so a restart adds it once
        pop["gpu_seconds"] += _duration_sec(entry.get("started"), entry.get("ended"))
    c["exec"] = exec_status
    c["fail_reason"] = reason
    c["status"] = {"completed": "evaluated", "deferred": "deferred"}.get(exec_status, "failed")

    stub_summary(cdir, f"{cid} ({c['operator']}, {exec_status})",
                 [f"operator: {c['operator']}, parents: {', '.join(c['parents']) or 'none'}",
                  f"exec: {exec_status}" + (f" — {reason}" if reason else ""),
                  f"started {entry.get('started')}, ended {c['ended']}, exit code {c['exit_code']}",
                  f"search fitness: {c['fitness']}"]
                 + ([f"session: {sess['id']}, {sess['turns']} turns, list-price ${sess['cost_usd']}"]
                    if sess and sess.get("id") else []))

    if c["status"] == "deferred":
        defer_job(cfg, pop, c, reason or "deferred")
    else:
        pop["settled"] += 1
        if c["status"] == "evaluated" and better(cfg, c["fitness"], pop["candidates"].get(pop["best"], {}).get("fitness") if pop["best"] else None):
            pop["best"] = cid
            pop["settled_at_best"] = pop["settled"]

    save_pop(pop)   # measurement is durable before the ledger/feed/archive side effects
    with ledger_lock():
        L.ledger_upsert(cid, {"run": pop["campaign"], "exp": c["operator"],
                              "status": "done" if c["status"] == "evaluated" else exec_status,
                              "verdict": "", "path": c["path"],
                              "note": (f"fitness {c['fitness']:.6g}" if c["fitness"] is not None else (reason or ""))})
    if c["status"] == "evaluated":
        L.emit("candidate.done", f"{cid} {c['operator']} search fitness {c['fitness']:.6g}"
               + (" (new best)" if pop["best"] == cid else ""),
               {"candidate": cid, "operator": c["operator"], "parents": c["parents"],
                "fitness": c["fitness"], "n": c["n"], "best": pop["best"] == cid,
                "campaign": pop["campaign"]})
    elif c["status"] == "deferred":
        job = pop["usage"]["deferred_jobs"][-1] if pop["usage"]["deferred_jobs"] else None
        again = job is not None and job.get("from") == cid
        short = (f"usage limit message, resets {sess['reset_at'] or 'unstated'}" if sess and sess["rate_limited"]
                 else "killed at usage_hard")
        L.emit("note", f"{cid} {c['operator']} deferred, not failed: {short}"
               + ("; re-dispatched when the window has room" if again
                  else f"; dropped after {c['defers'] + 1} deferrals"),
               {"candidate": cid, "operator": c["operator"], "parents": c["parents"],
                "exec": exec_status, "reason": reason, "redispatch": again,
                "next_eligible": pop["usage"].get("blocked_until"), "campaign": pop["campaign"]})
    else:
        L.emit("candidate.failed", f"{cid} {c['operator']} {exec_status}: {reason}",
               {"candidate": cid, "operator": c["operator"], "parents": c["parents"],
                "exec": exec_status, "reason": reason, "campaign": pop["campaign"]})
    if entry.get("status") != "running" and (L.WATCH_DIR / f"{entry['id']}.json").exists():
        _lab("watch", "close", entry["id"], check=False)


def reap(cfg: dict, pop: dict) -> None:
    for cid, c in list(pop["candidates"].items()):
        if c["status"] != "running":
            continue
        entry = watch_entry(c["watch"]) if c.get("watch") else None
        if entry is None:
            settle(cfg, pop, cid, {"id": c.get("watch") or "?", "status": "failed",
                                   "kill_reason": "watch entry lost", "exit_code": None,
                                   "started": c.get("launched"), "ended": L.now_iso()})
            continue
        entry = L._watch_repair(entry)
        if entry.get("status") == "running":
            continue
        settle(cfg, pop, cid, entry)


# ---------------------------------------------------------------------------
# stop, finish (the report itself is lab_report's)
# ---------------------------------------------------------------------------

def stop_reason(cfg: dict, pop: dict) -> str | None:
    st = cfg["stop"]
    if (L.LAB_DIR / "campaign.stop").exists():
        return "stopped by `lab campaign stop`"
    if st["max_candidates"] and pop["settled"] >= st["max_candidates"]:
        return f"max_candidates {st['max_candidates']} reached"
    if st["no_improvement_for"] and pop["best"] and \
            pop["settled"] - pop["settled_at_best"] >= st["no_improvement_for"]:
        return f"no improvement in {st['no_improvement_for']} settled candidates"
    if st["wall_clock_sec"] and _duration_sec(pop["started"], L.now_iso()) >= st["wall_clock_sec"]:
        return f"wall clock {st['wall_clock_sec']}s reached"
    if cfg["resources"]["gpu_hours_total"] and \
            pop["gpu_seconds"] / 3600 >= cfg["resources"]["gpu_hours_total"]:
        return f"gpu_hours_total {cfg['resources']['gpu_hours_total']} reached"
    return None


def finish(cfg: dict, pop: dict, poll_sec: float) -> None:
    pop.setdefault("usage", usage_defaults())
    _close_wait(pop, time.time())
    run_final(cfg, pop, poll_sec)
    pop["status"] = "finished"
    pop["finished"] = pop.get("finished") or L.now_iso()
    save_pop(pop)
    write_report(cfg, pop)
    fin = pop.get("final") or {}
    msg = (f"campaign {pop['campaign']} finished: claim {pop['claim']}, best {pop.get('best')} "
           f"final {fin.get('score') if fin.get('score') is not None else 'n/a'} vs threshold "
           f"{cfg['report']['success_threshold']:.6g}; {pop['settled']} candidates")
    L.emit("campaign.stop", msg,
           {"campaign": pop["campaign"], "claim": pop["claim"], "best": pop.get("best"),
            "final_score": fin.get("score"), "success_threshold": cfg["report"]["success_threshold"],
            "settled": pop["settled"], "gpu_hours": round(pop["gpu_seconds"] / 3600, 3),
            "stop_reason": pop.get("stop_reason"), "report": REPORT_FILE})


# ---------------------------------------------------------------------------
# the loop
# ---------------------------------------------------------------------------

def gpu_free_vram_mb() -> dict[int, int] | None:
    """{gpu index: free MiB} from nvidia-smi, or None when it is unavailable."""
    try:
        cp = subprocess.run(["nvidia-smi", "--query-gpu=index,memory.used,memory.total",
                             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    out: dict[int, int] = {}
    for line in cp.stdout.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) == 3 and all(x.lstrip("-").isdigit() for x in parts):
            out[int(parts[0])] = int(parts[2]) - int(parts[1])
    return out


def free_slots(cfg: dict, pop: dict) -> list[int | None]:
    """GPU slots (or CPU slots) that may take a job this tick. A GPU whose free VRAM is
    under resources.min_free_vram_mb — something else is using it — is skipped, once
    per tick, with a note the first time; it is leased again when the memory is back."""
    busy = [c["gpu"] for c in pop["candidates"].values() if c["status"] in ("queued", "running")]
    n_running = len(busy)
    if n_running >= cfg["resources"]["max_parallel_jobs"]:
        return []
    room = cfg["resources"]["max_parallel_jobs"] - n_running
    if not cfg["resources"]["gpus"]:
        return [None] * room
    idle = [g for g in cfg["resources"]["gpus"] if g not in busy]
    need = cfg["resources"]["min_free_vram_mb"]
    if idle and need > 0:
        free = gpu_free_vram_mb()
        if free is not None:
            held = pop.setdefault("vram_held", {})
            ok = []
            for g in idle:
                have = free.get(g)
                if have is not None and have < need:
                    if not held.get(str(g)):
                        held[str(g)] = L.now_iso()
                        L.emit("note", f"gpu {g} has {have} MiB free, below {need}; not leasing it "
                                       "until the memory is back", {"gpu": g, "free_mb": have,
                                                                    "min_free_vram_mb": need})
                    continue
                if held.get(str(g)):
                    held.pop(str(g), None)
                    L.emit("note", f"gpu {g} has {have} MiB free again; leasing it",
                           {"gpu": g, "free_mb": have})
                ok.append(g)
            idle = ok
    return idle[:room]


def tick(cfg: dict, pop: dict) -> None:
    pop["tick"] += 1
    rng = random.Random(f"{pop['campaign']}:{pop['seed']}:{pop['tick']}")
    pop.setdefault("usage", usage_defaults())
    reap(cfg, pop)
    save_pop(pop)          # settlement is durable before anything is dispatched
    if pop["status"] in ("running", "waiting_usage"):
        reason = stop_reason(cfg, pop)
        if reason:
            _close_wait(pop, time.time())
            pop["status"], pop["stop_reason"] = "stopping", reason
            L.emit("note", f"campaign {pop['campaign']} stopping: {reason}",
                   {"campaign": pop["campaign"], "reason": reason})
    if pop["status"] in ("running", "waiting_usage"):
        govern(cfg, pop)
    if pop["status"] == "running":
        in_flight = {(c["operator"], tuple(c["parents"])) for c in pop["candidates"].values()
                     if c["status"] in ("queued", "running")}
        cap = cfg["stop"]["max_candidates"]
        for gpu in free_slots(cfg, pop):
            # stop_reason is read once a tick: without this a second free slot dispatches
            # past max_candidates and the campaign settles more than it was asked for.
            if cap and pop["settled"] + sum(1 for c in pop["candidates"].values()
                                            if c["status"] in ("queued", "running")) >= cap:
                break
            # govern() read the window before this tick's launches; each launch adds a
            # reservation, so a second free slot asks again (the next tick pauses)
            if usage_state(cfg, pop)["level"] != "ok":
                break
            job = pick_job(cfg, pop, rng, in_flight)
            if job is None:
                break
            op, parents, origin = job
            in_flight.add((op, tuple(parents)))
            cid = new_candidate(cfg, pop, op, parents, gpu, rng, origin)
            save_pop(pop)
            launch(cfg, pop, cid)
            save_pop(pop)
    save_pop(pop)


def cmd_run(args) -> None:
    cfg = load_campaign(Path(args.campaign))
    L.LAB_DIR.mkdir(parents=True, exist_ok=True)
    lockf = open(L.LAB_DIR / "campaign.lock", "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        L.die("another `lab run` holds .lab/campaign.lock")
    pop = load_pop()
    if pop is None:
        # a stop file belongs to the campaign that was running here; a new campaign
        # starts clean, otherwise `lab campaign stop` from the last run ends this one
        # on its first tick
        stale = L.LAB_DIR / "campaign.stop"
        if stale.exists():
            L.warn(f"removing stale {stale.relative_to(L.LAB_DIR.parent)} "
                   f"(written {stale.read_text().strip() or '?'}) before this campaign starts")
            stale.unlink()
        pop = init_pop(cfg)
    elif pop["campaign_sha256"] != cfg["sha256"]:
        L.die(f"{cfg['path'].name} changed since this campaign started (population.json records "
              f"{pop['campaign_sha256'][:12]}, file is {cfg['sha256'][:12]}). A changed campaign "
              "is a new campaign: move population.json, candidates/ and REPORT.md aside first.")
    elif pop["campaign"] != cfg["campaign"]["id"]:
        L.die(f"population.json belongs to campaign {pop['campaign']}, not {cfg['campaign']['id']}")
    if pop["status"] == "finished":
        print(f"campaign {pop['campaign']} is finished; see {REPORT_FILE}")
        return
    pop.setdefault("usage", usage_defaults())
    if not pop.get("evaluator_sha256"):
        # a population from before the evaluator was frozen: frozen from here on
        pop["evaluator_sha256"] = evaluator_sha256(cfg["data"]["evaluator"])
        L.warn(f"{POP_FILE} records no evaluator sha256 (an older campaign): freezing "
               f"{rel(cfg['data']['evaluator'])} at {pop['evaluator_sha256'][:12]} now, not at its start")
        save_pop(pop)
    cfg["eval"]["evaluator_sha256"] = pop["evaluator_sha256"]
    # the tools a resumed campaign runs: a change since the start is recorded, never refused
    # (sync-project.sh between runs is the supported way to refresh them)
    tl, now_t = pop.get("tooling"), tooling_identity()
    if tl and now_t["tools_sha256"] != (tl.get("changes") or [tl])[-1]["tools_sha256"]:
        tl.setdefault("changes", []).append({"at": L.now_iso(), **now_t})
        L.warn(f"tools/ changed since this campaign last ran ({now_t['state']}, labloop "
               f"{now_t['labloop_commit']}); recorded in {POP_FILE} tooling.changes")
        save_pop(pop)

    ticks = 0
    while True:
        tick(cfg, pop)
        ticks += 1
        running = [c for c in pop["candidates"].values() if c["status"] in ("queued", "running")]
        if pop["status"] == "stopping" and not running:
            finish(cfg, pop, args.poll_sec)
            print(f"finished: claim {pop['claim']}; see {REPORT_FILE}")
            return
        if args.once or (args.max_ticks and ticks >= args.max_ticks):
            break
        time.sleep(args.poll_sec)
    print(json.dumps({"status": pop["status"], "tick": pop["tick"], "settled": pop["settled"],
                      "running": len([c for c in pop["candidates"].values() if c["status"] == "running"]),
                      "best": pop["best"], "next_eligible": pop["usage"].get("next_eligible")}))


# ---------------------------------------------------------------------------
# commands: campaign check | stop, candidate list, job card
# ---------------------------------------------------------------------------

def cmd_campaign_check(args) -> None:
    cfg = load_campaign(Path(args.file))
    print(json.dumps({
        "id": cfg["campaign"]["id"], "sha256": cfg["sha256"][:12],
        "slots": cfg["resources"]["slots"], "max_parallel_jobs": cfg["resources"]["max_parallel_jobs"],
        "stop": cfg["stop"], "gpu_hours_total": cfg["resources"]["gpu_hours_total"],
        "privilege_separation": bool(cfg["eval"]["user"]),
        "success_threshold": cfg["report"]["success_threshold"],
        "worker_model": cfg["resources"]["worker_model"],
        "worker_model_by_operator": cfg["resources"]["worker_model_by_operator"],
        "worker_backends": campaign_models(cfg),
        "initial_drafts": cfg["selection"]["initial_drafts"],
        "usage_governor": ("estimate + rate-limit detection" if cfg["usage"]["window_budget"]
                           else "rate-limit detection only (no usage.window_budget)"),
        "usage": {k: v for k, v in cfg["usage"].items() if k != "rate_limit_regex"},
    }, indent=2))
    backends = campaign_models(cfg)
    if not cfg["usage"]["window_budget"] and any(H.get(b).usage_window for b in set(backends.values())):
        L.warn("no usage.window_budget: the loop cannot pace itself inside the usage window; "
               "it will only defer jobs after a rate-limit message. Calibrate one from "
               "`lab campaign usage` of a previous run before an unattended campaign.")
    pre = auth_preflight(cfg)
    for h in H.harnesses():
        for ok, line in h.check_lines(pre):
            (print if ok else L.warn)(line)
    if (custody := evaluator_custody(cfg)):
        L.warn(f"[eval] user is set but {custody}: a worker running as you can change what "
               "reads the labels. Install a root-owned copy (docs/labeval.md).")


def cmd_campaign_stop(args) -> None:
    L.LAB_DIR.mkdir(parents=True, exist_ok=True)
    (L.LAB_DIR / "campaign.stop").write_text(L.now_iso() + "\n")
    if args.now:
        pop = load_pop() or {"candidates": {}}
        for c in pop["candidates"].values():
            if c["status"] == "running" and c.get("watch"):
                _lab("watch", "kill", c["watch"], "--reason", "campaign stopped --now", check=False)
    print("stop requested; `lab run` finishes when running jobs end"
          + (" (kills requested)" if args.now else ""))


def cmd_candidate_list(args) -> None:
    pop = load_pop()
    if pop is None:
        L.die(f"no {POP_FILE}")
    for k, v in pop["candidates"].items():
        print(json.dumps({"id": k, "operator": v["operator"], "parents": v["parents"],
                          "status": v["status"], "exec": v["exec"], "fitness": v["fitness"]}))


def cmd_job_card(args) -> None:
    cdir = Path(args.dir)
    if not cdir.is_absolute():
        cdir = L.ROOT / cdir
    card = json.loads((cdir / "job.json").read_text())
    task = (L.ROOT / card["task_file"]).read_text()
    print(render_job_card(card, task))


def population_table(rows: list[dict]) -> list[str]:
    """The job card's population table, parents included, so a worker can see every
    candidate's lineage and score together; a job.json without parents renders a dash."""
    out = ["| id | operator | parents | status | fitness |", "|---|---|---|---|---|"]
    for p in rows:
        parents = ",".join(p["parents"]) if p.get("parents") else "—"
        out.append(f"| {p['id']} | {p['operator']} | {parents} | {p['status']} | {p['fitness']} |")
    return out


def render_job_card(card: dict, task: str) -> str:
    """The prompt a worker receives, from its job.json snapshot and the task text."""
    out = [f"# Job {card['candidate']} — operator `{card['operator']}`", "",
           card["instructions"], "",
           "## Task", "", task.strip(), "",
           "## Contract", "",
           f"- You may write only inside `{card['contract']['may_write']}`.",
           f"- You may read: {', '.join('`' + p + '`' for p in card['contract']['may_read'])}.",
           f"- Write `{card['contract']['write']}`.",
           f"- Run `{card['contract']['run']}`; `{card['contract']['predictions']}` must exist when you exit.",
           f"- {card['contract']['final']}.",
           f"- Inherited: {card['contract'].get('inherited', 'nothing')}.",
           *([f"- {card['contract']['train_stats']}."] if card['contract'].get('train_stats') else []),
           f"- Seed everything with {card['seed']}.",
           f"- Turn budget: {card['contract']['max_turns']}. If you cannot finish, write summary.md "
           "saying what you learned and exit; the job is re-dispatched once with your summary.",
           ""]
    if card["parents"]:
        out += ["## Parents", ""]
        for p in card["parents"]:
            out += [f"### {p['id']} — fitness {p['fitness']} — exec {p['exec']}"
                    + (f" — {p['fail_reason']}" if p.get("fail_reason") else ""),
                    f"code: `{p['path']}/code`"]
            out += ["", p["summary"] or "_no summary_", ""]
    if card["lineage"]:
        out += ["## Lineage (newest first)", ""]
        for a in card["lineage"]:
            out += [f"- **{a['id']}** ({a['operator']}, fitness {a['fitness']}): {a['summary'] or '_no summary_'}"]
        out += [""]
    out += ["## Population", ""] + population_table(card["population"])
    out += ["", f"Best so far: {card['best']}", ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

def register(sub, lab_module) -> None:
    global L
    L = lab_module
    sp = sub.add_parser("campaign", help="the search loop's campaign: check | status | stop")
    s2 = sp.add_subparsers(dest="campaign_cmd", required=True)
    q = s2.add_parser("init", help="scaffold campaign.toml, task.md, eval/, data/ here")
    q.add_argument("id")
    q.add_argument("--force", action="store_true")
    q.set_defaults(func=cmd_campaign_init)
    q = s2.add_parser("check", help="validate a campaign.toml")
    q.add_argument("file", nargs="?", default="campaign.toml")
    q.set_defaults(func=cmd_campaign_check)
    import lab_status
    lab_status.register(s2, lab_module)   # `campaign status`: live view, --once, --plain
    q = s2.add_parser("usage", help="the usage governor's view of the usage window; calibrate "
                                    "usage.window_budget from it")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_campaign_usage)
    q = s2.add_parser("stop", help="stop dispatching; finish when running jobs end")
    q.add_argument("--now", action="store_true", help="also kill running jobs")
    q.set_defaults(func=cmd_campaign_stop)

    sp = sub.add_parser("candidate", help="candidates of the running campaign")
    s2 = sp.add_subparsers(dest="candidate_cmd", required=True)
    q = s2.add_parser("list")
    q.set_defaults(func=cmd_candidate_list)

    sp = sub.add_parser("eval", help="score a candidate's predictions on the search split "
                                     "(the only reader of labels)")
    sp.add_argument("dir")
    sp.add_argument("--split", default="search", choices=["search", "final"])
    sp.add_argument("--campaign", default="campaign.toml")
    sp.set_defaults(func=cmd_eval)

    sp = sub.add_parser("job", help="job cards for workers")
    s2 = sp.add_subparsers(dest="job_cmd", required=True)
    q = s2.add_parser("card", help="print the job card for a candidate dir as markdown")
    q.add_argument("dir")
    q.set_defaults(func=cmd_job_card)

    sp = sub.add_parser("run", help="run the campaign loop (reap → enforce → dispatch → stop → report)")
    sp.add_argument("campaign", nargs="?", default="campaign.toml")
    sp.add_argument("--once", action="store_true", help="one tick, then exit")
    sp.add_argument("--max-ticks", type=int, default=0)
    sp.add_argument("--poll-sec", type=float, default=15.0)
    sp.set_defaults(func=cmd_run)
