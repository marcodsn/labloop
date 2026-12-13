"""REPORT.md, written once by `lab run` when the campaign finishes.

write_report and its rows; the usage section is lab_usage's.
"""
from __future__ import annotations

from lab_config import (L, REPORT_FILE, _duration_sec, cand_dir, read_summary,
                        train_seconds)
from lab_eval import evaluator_custody
from lab_usage import usage_report_lines


def write_report(cfg: dict, pop: dict) -> None:
    cands = pop["candidates"]
    base = next((c for c in cands.values() if c["operator"] == "baseline"), None)
    best = cands.get(pop["best"]) if pop.get("best") else None
    fin = pop.get("final") or {}
    counts: dict[str, int] = {}
    for c in cands.values():
        counts[c["exec"] or c["status"]] = counts.get(c["exec"] or c["status"], 0) + 1
    hours = pop["gpu_seconds"] / 3600
    wall = _duration_sec(pop["started"], pop.get("finished") or L.now_iso()) / 3600
    thr = cfg["report"]["success_threshold"]
    fmt = lambda v: "—" if v is None else f"{v:.6g}"
    hib_word = "higher" if cfg["report"]["higher_is_better"] else "lower"
    threshold_rows = [
        f"| success threshold (fixed before the campaign) | {fmt(thr)} ({hib_word} is better) |",
        f"| final score (best candidate, final split, read once) | {fmt(fin.get('score'))}"
        + (f" — {fin['error']}" if fin.get("error") else "") + " |",
    ]
    lines = [
        f"# REPORT — campaign {pop['campaign']}",
        "",
        f"Written once by `lab run` on {L.now_iso()}. Search fitness is measured on the hidden "
        "search split and is optimistic by construction; the final score is one read of the "
        "final split, never used during search.",
        "",
        "| | |",
        "|---|---|",
        f"| claim | **{pop['claim']}** |",
        *threshold_rows,
        f"| best candidate by search fitness | {f"{best['id']} ({best['operator']}) {fmt(best['fitness'])}" if best else '—'} |",
        f"| baseline search fitness | {fmt(base['fitness']) if base else '—'} |",
        f"| candidates settled | {pop['settled']} ({', '.join(f'{k} {v}' for k, v in sorted(counts.items()))}) |",
        f"| GPU-hours (slot lease: job launch to end, the worker session included) | {hours:.2f} of {cfg['resources']['gpu_hours_total'] or '∞'} |",
        f"| settled candidates per GPU-hour | {(pop['settled'] / hours):.2f} |" if hours > 0
        else "| settled candidates per GPU-hour | — (no GPU time recorded) |",
        _training_row(pop, cands),
        f"| GPUs | {', '.join(str(g) for g in cfg['resources']['gpus']) or 'none (CPU)'}; "
        f"max parallel {cfg['resources']['max_parallel_jobs']}"
        + (f"; min free VRAM {cfg['resources']['min_free_vram_mb']} MiB" if cfg['resources']['min_free_vram_mb'] else "") + " |",
        f"| wall clock | {wall:.2f} h |",
        f"| stop reason | {pop.get('stop_reason') or '—'} |",
        f"| privilege separation for labels | {'on (' + cfg['eval']['user'] + ')' if cfg['eval']['user'] else 'OFF — labels were readable to the evaluator user only by convention'}"
        + (f"; but {evaluator_custody(cfg)}, so it held against a careless worker, not a determined one "
           "(docs/labeval.md)" if evaluator_custody(cfg) else "") + " |",
        f"| evaluator sha256 | `{(pop.get('evaluator_sha256') or '—')[:16]}`, frozen at the start and checked before every evaluation |",
        *([f"| tooling | labloop `{tl.get('labloop_commit') or '—'}`, tools sha256 `{tl['tools_sha256'][:16]}`, {tl['state']}"
           + (f"; changed {len(tl['changes'])} time(s) during the campaign" if tl.get("changes") else "") + " |"]
          if (tl := pop.get("tooling")) else []),
        f"| auth preflight | {'ok' if pop['auth_preflight']['ok'] else 'FAILED'} at {pop['auth_preflight']['checked_at']} |",
        f"| campaign.toml sha256 | `{pop['campaign_sha256'][:16]}` |",
        "",
        "## Population",
        "",
        "| id | operator | parents | exec | search fitness | note |",
        "|---|---|---|---|---|---|",
    ]
    for cid, c in cands.items():
        lines.append(f"| {cid} | {c['operator']} | {','.join(c['parents']) or '—'} | "
                     f"{c['exec'] or c['status']} | {fmt(c['fitness'])} | "
                     f"{(c.get('fail_reason') or ('frozen' if c['status'] == 'frozen' else '')).replace('|', '/')} |")
    lines += ["", "## Usage (the usage window)", ""] + usage_report_lines(cfg, pop, wall)
    lines += ["", "## Best candidate summary", "", read_summary(best["id"], 4000) if best else "_none_", ""]
    (L.ROOT / REPORT_FILE).write_text("\n".join(lines))


def _training_row(pop: dict, cands: dict) -> str:
    """Lease time charges the agent's session as GPU time; this row separates the two."""
    rows = [(c, train_seconds(cand_dir(c["id"]))) for c in cands.values()
            if c["operator"] != "baseline" and c.get("gpu") is not None]
    have = [(c, t) for c, t in rows if t is not None]
    if not have:
        return "| fit time recorded by candidates | — (none wrote out/train_stats.json) |"
    outside = sorted(_duration_sec(c.get("launched"), c.get("ended")) - t for c, t in have
                     if c.get("launched") and c.get("ended"))
    med = f"; median lease outside fitting {outside[len(outside) // 2] / 60:.1f} min" if outside else ""
    return (f"| fit time recorded by candidates | {sum(t for _, t in have) / 3600:.2f} h in "
            f"{len(have)} of {len(rows)} leased candidates{med} |")
