"""Selection: which job runs next, and from which parents.

AIRA₂ temperature-scaled rank selection and the scheduler (choose_job, pick_job) built on
it: a crossover pairs two candidates drawn by rank.
"""
from __future__ import annotations

import math
import random


# ---------------------------------------------------------------------------
# selection — AIRA₂ temperature-scaled rank selection
# ---------------------------------------------------------------------------

def better(cfg: dict, a: float | None, b: float | None) -> bool:
    """Is a strictly better than b?"""
    if a is None:
        return False
    if b is None:
        return True
    return a > b if cfg["report"]["higher_is_better"] else a < b


def rank_select(cfg: dict, pool: list[dict], rng: random.Random, k: int = 1) -> list[dict]:
    hib = cfg["report"]["higher_is_better"]
    ranked = sorted(pool, key=lambda c: c["fitness"], reverse=hib)
    n = len(ranked)
    tau = cfg["selection"]["temperature"]
    weights = [math.exp(-(i / max(1, n - 1)) / tau) for i in range(n)]
    chosen: list[dict] = []
    idx = list(range(n))
    for _ in range(min(k, n)):
        pick = rng.choices(idx, weights=[weights[i] for i in idx])[0]
        chosen.append(ranked[pick])
        idx.remove(pick)
    return chosen


def choose_job(cfg: dict, pop: dict, rng: random.Random) -> tuple | None:
    """(operator, parents, origin) — origin names the deferred job being re-dispatched."""
    cands = pop["candidates"]
    running = [c for c in cands.values() if c["status"] in ("queued", "running")]
    if not any(c["operator"] == "baseline" for c in cands.values()):
        return ("baseline", [], None)
    # a job the window pushed out comes back before anything new is chosen
    while pop["usage"]["deferred_jobs"]:
        job = pop["usage"]["deferred_jobs"].pop(0)
        if all(p in cands for p in job["parents"]):
            return (job["operator"], list(job["parents"]), {"from": job["from"], "defers": job["defers"]})
    evaluated = [c for c in cands.values() if c["status"] == "evaluated" and c["fitness"] is not None]
    # a failed candidate under its retry cap gets one debug child before anything else
    for c in sorted(cands.values(), key=lambda c: c["id"]):
        if c["status"] == "failed" and not c["debugged"] and c["operator"] != "baseline":
            depth = 0
            cur = c
            while cur and cur["operator"] == "debug" and cur["parents"]:
                depth += 1
                cur = cands.get(cur["parents"][0])
            if depth < cfg["selection"]["max_debug_retries"]:
                c["debugged"] = True
                return ("debug", [c["id"]], None)
            c["debugged"] = True
    non_baseline = [c for c in evaluated if c["operator"] != "baseline"]
    # The opening drafts: `selection.initial_drafts` (default 1) independent first
    # approaches before any improve or crossover is drawn, so the whole search does not
    # hang off one draft's luck — each extra draft costs one improve slot. Dispatched
    # drafts are counted whatever became of them (running, failed, deferred), and a
    # re-dispatch counts with its original, not again.
    drafted = sum(1 for c in cands.values()
                  if c["operator"] == "draft" and not c.get("redispatch_of"))
    if drafted < cfg["selection"].get("initial_drafts", 1):
        # don't stack more drafts than slots; the rest are dispatched on later ticks
        if len([c for c in running if c["operator"] == "draft"]) < cfg["resources"]["max_parallel_jobs"]:
            return ("draft", [], None)
        return None
    if not non_baseline:
        # The quota is spent and nothing non-baseline has been evaluated yet, so there is
        # nothing to improve on. A free slot waits for what is in flight: drafting again
        # here would quietly turn a one-draft campaign into a two-draft one on any machine
        # with a second slot. Only when nothing is left running — every draft failed and
        # its debug retries are spent — does a fresh draft rescue a dead campaign.
        return None if running else ("draft", [], None)
    # a fresh approach, not a tweak: drawn before crossover, and only when draft_p > 0 so
    # a campaign without the key consumes exactly the random stream it always did
    if cfg["selection"].get("draft_p", 0.0) > 0 and rng.random() < cfg["selection"]["draft_p"]:
        return ("draft", [], None)
    if len(evaluated) >= 2 and rng.random() < cfg["selection"]["crossover_p"]:
        a, b = rank_select(cfg, evaluated, rng, k=2)
        return ("crossover", [a["id"], b["id"]], None)
    (a,) = rank_select(cfg, evaluated, rng, k=1)
    return ("improve", [a["id"]], None)


def pick_job(cfg: dict, pop: dict, rng: random.Random, in_flight: set) -> tuple | None:
    """choose_job, but two free slots in one tick must not both improve (or cross) the
    same parents: with a seeded worker that is the same job twice. Re-sample a few
    times; a persistent duplicate (tiny population) is accepted rather than idling."""
    job = choose_job(cfg, pop, rng)
    for _ in range(8):
        if job is None or job[2] is not None or job[0] in ("baseline", "draft", "debug") \
                or (job[0], tuple(job[1])) not in in_flight:
            break
        job = choose_job(cfg, pop, rng)
    return job
