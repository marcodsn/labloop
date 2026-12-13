"""FORMAT.json, the contract published for machines, and `lab format`.

`format_manifest` derives the whole contract from lab_core and from the campaign's
vocabulary (lab_config, through lab_campaign).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from lab_core import (
    FORMAT_VERSION, EVENT_FEED, MSG_MAX, EVENT_MAX_BYTES, METRIC_MIN_INTERVAL_SEC, ROOT,
    write_json_atomic,
)


# ---------------------------------------------------------------------------
# FORMAT.json — the contract, published for machines
# ---------------------------------------------------------------------------

FORMAT_PATH = ROOT / "FORMAT.json"


def _campaign_module():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import lab_campaign
    return lab_campaign


def format_manifest() -> dict:
    """The whole machine-readable contract, derived from the constants in tools/lab_core.py
    and in tools/lab_config.py.

    Published so a consumer can build its filters from the repo instead of
    hardcoding this table and drifting from it — the feed classes especially,
    since they decide where a reader of the feed sees an event.
    """
    C = _campaign_module()
    return {
        "format": FORMAT_VERSION,
        "generator": "labloop",
        "generated_by": "tools/lab format sync",
        "note": ("Generated file — do not edit. Regenerate with `tools/lab format "
                 "sync`; `tools/lab validate` fails if it has drifted from the code."),
        "files": {
            "campaign": "campaign.toml",
            "population": "population.json",
            "events": "events.jsonl",
            "ledger": "LEDGER.md",
            "report": "REPORT.md",
            "candidate_dir": "candidates/c<NNNN>/",
            "candidate_config": "candidates/c<NNNN>/config.json",
            "candidate_job": "candidates/c<NNNN>/job.json",
            "candidate_summary": "candidates/c<NNNN>/summary.md",
            "candidate_fitness": "candidates/c<NNNN>/fitness.json",
            "candidate_session": "candidates/c<NNNN>/session.json",
            "candidate_predictions": "candidates/c<NNNN>/out/predictions-<split>.json",
        },
        "campaign": {
            "note": ("population.json is the live state of a campaign, written only by "
                     "`lab run`: one entry per candidate plus the campaign's status, best "
                     "candidate, budgets spent, usage-governor state, final score and claim."),
            "keys": ["format", "campaign", "campaign_file", "campaign_sha256", "evaluator_sha256", "status",
                     "started", "finished", "tick", "seed", "auth_preflight", "candidates",
                     "best", "settled", "settled_at_best", "gpu_seconds", "stop_reason",
                     "final", "claim", "usage",
                     "updated_at",
                     "tooling",
                     ],
            "statuses": C.CAMPAIGN_STATUS,
            "status_badges": {"running": "Searching",
                              "waiting_usage": "Waiting for the usage window",
                              "stopping": "Finishing",
                              "finished": "Finished"},
            "claims": C.CLAIMS,
            "claim_note": ("Written once by `lab run` from the final split against the "
                           "success_threshold fixed in campaign.toml before the run. "
                           "`untested` while the search runs."),
        },
        "candidates": {
            "operators": C.OPERATORS,
            "statuses": C.CAND_STATUS,
            "exec_statuses": C.EXEC_STATUS,
            "keys": ["id", "operator", "parents", "status", "exec", "gpu", "watch",
                     "launched", "ended", "exit_code", "fitness", "n", "fail_reason",
                     "debugged", "path", "session", "redispatch_of", "defers",
                     "eval_started",
                     ],
            "fitness_note": ("`fitness` is the search-split score, read by `lab eval` "
                             "only; higher or lower is better per campaign.toml "
                             "[report].higher_is_better. It is optimistic by construction; "
                             "the final score in population.json `final` is one read of "
                             "the untouched final split."),
        },
        "events": {
            "keys": ["format", "ts", "type", "campaign", "candidate", "msg", "data"],
            "types": EVENT_FEED,
            "feed_classes": {
                "news": "what a reader following the campaign wants to hear",
                "activity": "the running record of the work",
                "none": "chart data; never a feed item",
            },
            "ts_format": "%Y-%m-%dT%H:%M:%SZ (UTC)",
        },
        "provenance": {
            "note": ("Which model produced a candidate — two facts, kept apart: "
                     "`requested` is the worker model named in campaign.toml, `served` is "
                     "what actually answered, read from the session result the worker "
                     "stores (session.json, modelUsage). `backend` is the harness the id "
                     "selects: `claude` (Claude Code, tools/lab-worker) or `pi` (pi.dev, "
                     "tools/lab-worker-pi, for `provider/model` ids)."),
            "candidate": ("candidates/c<NNNN>/config.json -> agent {requested, "
                          "requested_source, backend, served, served_source}"),
            "sources": {
                "campaign.toml": "requested: [resources] worker_model",
                "campaign.toml worker_model": ("requested: [resources] worker_model, for an "
                                              "operator the per-operator table does not name"),
                "campaign.toml worker_model_by_operator.<operator>": (
                    "requested: [resources.worker_model_by_operator] names a model for this "
                    "operator (e.g. a stronger model for `draft`)"),
                "session.json modelUsage": "served: the models that answered the session",
                "none": "no session ran (the baseline) or no result was stored",
            },
            "cost_note": ("session.json total_cost_usd is the list-price equivalent "
                          "`claude -p` reports; on a subscription it is a measure of usage, "
                          "not a bill."),
        },
        "ledger": {
            "columns": ["campaign", "operator", "candidate", "status", "claim", "path", "note"],
            "statuses": ["running", "done", "failed", "killed", "invalid", "deferred"],
            "note": "One row per candidate, written only by `lab run`; never deleted.",
        },
        "limits": {
            "msg_max_chars": MSG_MAX,
            "event_max_bytes": EVENT_MAX_BYTES,
            "metric_min_interval_sec": METRIC_MIN_INTERVAL_SEC,
        },
    }


def cmd_format(args) -> None:
    if args.action == "show":
        print(json.dumps(format_manifest(), indent=2))
        return
    if args.action == "version":
        print(FORMAT_VERSION)
        return
    write_json_atomic(FORMAT_PATH, format_manifest())
    print(f"FORMAT.json synced to format {FORMAT_VERSION}")
