"""Evaluation, the only reader of labels.

The evaluator's identity and custody, one scored run of it (evaluate, `lab eval`), the
quarantine of a fitness.json lab did not write, and the final read: the best candidate
run once on the final split.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from lab_config import (
    L,
    _lab,
    _read_json,
    cand_dir,
    load_campaign,
    load_pop,
    rel,
    save_pop,
    sha256_file,
    watch_entry,
    worker_env,
)


# ---------------------------------------------------------------------------
# evaluation — the only reader of labels
# ---------------------------------------------------------------------------

def evaluator_custody(cfg: dict) -> str | None:
    """With an eval user, what keeps the evaluator out of the worker's hands: None when it
    and every dir above it are root-owned and writable by root only (docs/labeval.md),
    otherwise the first path that is not. The sha256 check catches a change after the
    start; this says whether a worker running as you could have made one at all."""
    if not cfg["eval"]["user"]:
        return None
    p = cfg["data"]["evaluator"].resolve()
    for q in (p, *p.parents):
        st = q.stat()
        if st.st_uid != 0 or st.st_mode & 0o022:
            return f"{q} is not root-owned and root-writable only"
    return None


def evaluator_sha256(evaluator: Path) -> str:
    """The evaluator's identity: every file in its directory (score.py and what it imports),
    by relative name and bytes, Python caches excluded, so a change to a module the
    evaluator imports changes the hash too. An evaluator that sits in the project root has
    no directory of its own (the root holds the candidates and the records, which change
    every tick): there the entry file alone is its identity, and what it imports belongs in
    a directory with it."""
    evaluator = Path(evaluator).resolve()
    root = evaluator.parent
    if root == L.ROOT.resolve():
        return sha256_file(evaluator)
    h = hashlib.sha256()
    for f in sorted(q for q in root.rglob("*") if q.is_file()
                    and "__pycache__" not in q.relative_to(root).parts and q.suffix != ".pyc"):
        h.update(str(f.relative_to(root)).encode() + b"\0" + sha256_file(f).encode() + b"\n")
    return h.hexdigest()


def evaluator_matches(evaluator: Path, frozen: str) -> str | None:
    """The hash to record if the evaluator is the frozen one, else None. A campaign started
    before the directory hash froze its entry file's sha256: that campaign keeps the check
    it started with, so refreshed tools can resume it."""
    sha = evaluator_sha256(evaluator)
    if sha == frozen or sha256_file(evaluator) == frozen:
        return frozen
    return None


def evaluate(cfg: dict, cdir: Path, split: str) -> dict:
    fpath = cdir / "fitness.json"
    fitness = json.loads(fpath.read_text()) if fpath.exists() else {}
    if split in fitness:
        return fitness[split]                      # idempotent: a measurement is final
    rec = run_evaluator(cfg, cdir / "out" / f"predictions-{split}.json", split)
    fitness[split] = rec
    L.write_json_atomic(fpath, fitness)
    return rec


def share_with_eval_user(cdir: Path) -> None:
    """Make a candidate dir readable by the eval user before it is evaluated: o+r on files, o+rx
    on dirs, symlinks untouched. The eval user is another account, so a file a worker's code
    wrote 0600 (some libraries save models that way) would be unreadable to it. Labels never
    sit in a candidate dir, and workers run as the owner and could read it anyway."""
    for root, dirs, files in os.walk(cdir):
        for name, bits in [(d, 0o005) for d in dirs] + [(f, 0o004) for f in files] + [("", 0o005)]:
            p = os.path.join(root, name) if name else root
            try:
                st = os.lstat(p)
                if not os.path.islink(p) and st.st_mode & bits != bits:
                    os.chmod(p, (st.st_mode & 0o7777) | bits)
            except OSError:
                pass                                 # not ours, or gone: the evaluator reports it


def run_evaluator(cfg: dict, preds: Path, split: str) -> dict:
    """One evaluator call, as `lab eval` makes it (as the eval user when there is one); the
    record is returned, never written: evaluate() stores it."""
    labels = cfg["data"][split]["labels"]
    evaluator = cfg["data"]["evaluator"]
    cmd = ([sys.executable, str(evaluator)] if evaluator.suffix == ".py" else [str(evaluator)]) + \
          [str(preds), str(labels)]
    user = cfg["eval"]["user"]
    if user:
        cmd = ["sudo", "-n", "-u", user] + cmd
        share_with_eval_user(preds.parent.parent)
    frozen = cfg["eval"].get("evaluator_sha256")
    sha = evaluator_sha256(evaluator)
    if frozen and evaluator_matches(evaluator, frozen) is None:
        # not the candidate's fault and not a score: a tooling error that stops the loop,
        # leaving the candidate unsettled until the frozen evaluator is back
        L.die(f"evaluator {rel(evaluator)} changed since the campaign started (sha256 "
              f"{sha[:12]}, frozen {frozen[:12]}): no evaluation with another evaluator. Restore it, "
              "or start a new campaign; docs/labeval.md keeps it in a root-owned dir.")
    sha = frozen or sha
    rec: dict[str, Any] = {"split": split, "ts": L.now_iso(), "evaluator": rel(evaluator),
                           "evaluator_sha256": sha,
                           "privilege_separation": bool(user), "score": None, "n": None}
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=cfg["eval"]["timeout_sec"],
                            cwd=str(L.ROOT), stdin=subprocess.DEVNULL)
        if cp.returncode != 0:
            rec["error"] = (cp.stderr.strip() or f"exit {cp.returncode}")[-500:]
        else:
            out = cp.stdout.strip().splitlines()[-1] if cp.stdout.strip() else ""
            try:
                val = json.loads(out)
            except json.JSONDecodeError:
                val = None
            if isinstance(val, dict) and isinstance(val.get("score"), (int, float)):
                rec["score"], rec["n"] = float(val["score"]), val.get("n")
            elif isinstance(val, (int, float)):
                rec["score"] = float(val)
            else:
                rec["error"] = f"evaluator printed no score: {out[:200]!r}"
    except subprocess.TimeoutExpired:
        rec["error"] = f"evaluator timed out after {cfg['eval']['timeout_sec']}s"
    if rec["score"] is not None and not math.isfinite(rec["score"]):
        rec["score"], rec["error"] = None, "evaluator returned a non-finite score"
    return rec


def cmd_eval(args) -> None:
    cfg = load_campaign(Path(args.campaign))
    cdir = Path(args.dir)
    if not cdir.is_absolute():
        cdir = L.ROOT / cdir
    if not (cdir / "config.json").exists():
        L.die(f"{args.dir} is not a candidate dir")
    if args.split == "final":
        L.die("the final split is read once, by `lab run`, after the search stops — "
              "never on request")
    pop = load_pop()
    if pop and pop.get("campaign") == cfg["campaign"]["id"]:
        cfg["eval"]["evaluator_sha256"] = pop.get("evaluator_sha256")
    rec = evaluate(cfg, cdir, args.split)
    print(json.dumps(rec))
    if rec.get("score") is None:
        sys.exit(1)


def quarantine_worker_fitness(cdir: Path) -> str | None:
    """A fitness.json that lab did not write: renamed (bytes kept as evidence) so that
    evaluate() can never return it as a measurement. Returns the new name, or None."""
    p = cdir / "fitness.json"
    if not p.exists() and not p.is_symlink():
        # a crash between the rename and the saved verdict leaves the quarantined
        # file as the durable verdict
        prior = sorted(cdir.glob("fitness.worker*.json"))
        return prior[-1].name if prior else None
    for n in range(1, 100):
        q = p.with_name(f"fitness.worker{'' if n == 1 else n}.json")
        if not q.exists() and not q.is_symlink():
            os.rename(p, q)
            return q.name
    L.die(f"{rel(p)}: too many quarantined fitness files")


# ---------------------------------------------------------------------------
# the final read — once per campaign, after the search stops
# ---------------------------------------------------------------------------


def _final_read(cfg: dict, pop: dict, cid: str, fin: dict, store, poll_sec: float, op: str) -> dict:
    """Run one settled candidate's code once on the final inputs under a watcher and evaluate
    once. `fin` is its record; `store(fin)` puts it in population.json and saves, so every
    step is on disk and a restart resumes the read instead of repeating it."""
    cdir = cand_dir(cid)
    c = pop["candidates"][cid]
    if fin.get("ended"):
        return fin
    if not fin.get("watch"):
        env = worker_env(cfg, cid, "final", c["gpu"], split="final")
        budget_min = max(1, math.ceil(cfg["resources"]["job_wall_clock_sec"] / 60))
        env.pop("LAB_ROLE", None)
        # what lab left in fitness.json before the candidate's code runs again: the final
        # run may not change it (a forged "final" record would be returned as the read)
        before = _read_json(cdir / "fitness.json")
        cp = _lab("watch", "start", "--op", f"{op}-{cid}", "--budget-min", str(budget_min),
                  "--candidate-dir", str(cdir),
                  "--", "bash", "-c", f"cd {cdir} && bash code/run.sh", env=env, check=False)
        if cp.returncode != 0:
            L.die(f"`lab watch start` for the final read of {cid} failed: "
                  f"{cp.stderr.strip() or cp.stdout.strip()}")
        fin = {"candidate": cid, "watch": cp.stdout.strip().splitlines()[-1],
               "started": L.now_iso(), "score": None, "n": None, "fitness_before": before}
        store(fin)
    while True:
        entry = watch_entry(fin["watch"])
        if entry is None:
            fin["error"] = "final watch entry lost"
            break
        entry = L._watch_repair(entry)
        if entry.get("status") != "running":
            break
        time.sleep(poll_sec)
    if not fin.get("error"):
        if entry.get("status") != "done":
            fin["error"] = f"final run {entry.get('status')}: {entry.get('kill_reason') or entry.get('exit_code')}"
        elif not fin.get("eval_started") and "fitness_before" in fin \
                and (_read_json(cdir / "fitness.json") != fin["fitness_before"]
                     or (cdir / "fitness.json").is_symlink()):
            # the candidate's code rewrote lab's record during the final run: its file is
            # kept as evidence, lab's search record restored, and no read is made
            q = quarantine_worker_fitness(cdir)
            if fin["fitness_before"] is not None:
                L.write_json_atomic(cdir / "fitness.json", fin["fitness_before"])
            fin["error"] = (f"the final run changed fitness.json; {f'quarantined as {q}' if q else 'it removed it'}, "
                            "lab's search record restored, final split not read")
        else:
            fin["eval_started"] = L.now_iso()
            store(fin)      # a restart after evaluate() wrote the record adopts it as lab's own
            rec = evaluate(cfg, cdir, "final")
            fin["score"], fin["n"] = rec.get("score"), rec.get("n")
            if rec.get("score") is None:
                fin["error"] = rec.get("error")
        if (L.WATCH_DIR / f"{fin['watch']}.json").exists():
            _lab("watch", "close", fin["watch"], check=False)
    fin["ended"] = L.now_iso()
    store(fin)
    return fin


def run_final(cfg: dict, pop: dict, poll_sec: float) -> None:
    """Freeze the best candidate, run its code once on the final inputs under a watcher,
    evaluate once, and read the claim against success_threshold. One read, never used for
    selection. Restart-safe: population.json records every step."""
    best = pop.get("best")
    fin = pop.get("final") or {}
    hib = cfg["report"]["higher_is_better"]
    thr = cfg["report"]["success_threshold"]
    if not best:
        pop["final"] = {"candidate": None, "score": None, "n": None,
                        "note": "no evaluated candidate to freeze"}
        pop["claim"] = "inconclusive"
        save_pop(pop)
        return
    c = pop["candidates"][best]
    if c["status"] != "frozen":
        c["status"] = "frozen"
        save_pop(pop)
    if fin.get("score") is not None or fin.get("error"):
        return                          # settled before a restart: the claim is on disk

    def store_best(f: dict) -> None:
        nonlocal fin
        fin = f
        pop["final"] = f
        save_pop(pop)

    if not fin.get("ended") and fin.get("score") is None and not fin.get("error"):
        fin = _final_read(cfg, pop, best, fin, store_best, poll_sec, "final")

    if fin.get("score") is None:
        pop["claim"] = "inconclusive"
    else:
        ok = fin["score"] >= thr if hib else fin["score"] <= thr
        pop["claim"] = "supported" if ok else "not_supported"
    pop["final"] = fin
    save_pop(pop)
