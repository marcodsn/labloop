"""Worker harnesses: one adapter per harness, and the table that maps a model id to one.

A worker job is ONE headless agent session, run through a harness: Claude Code
(tools/lab_claude.py) or Pi (tools/lab_pi.py). What differs between harnesses lives
behind an adapter; what does not (rendering the job card, dispatching to the harness,
the contract check, the summary stub) is tools/lab-worker, and the loop reads every
harness's result through one session.json shape (below).

The model id names the harness through MODEL_TABLE: id patterns in order, first match
wins. An id that matches no row is refused by `lab campaign check` and `lab run`, with
the known forms listed; nothing falls through to a default harness. Every harness runs
on a subscription or local login, never an API key from the environment.

Adding a harness
----------------
1. An adapter module `tools/lab_<name>.py` that defines `HARNESS`, an instance of a
   subclass of `Harness` below: its name, id forms and validation, the job-time and
   start preflights, the environment that would route it to a paid API
   (`paid_route_env`: refused at start, stripped from every worker), its stderr
   prefix, its cost note for REPORT.md and its transcript reader for `lab usage`.
2. A session script `tools/lab-session-<name>` that keeps the contract below.
3. One row in MODEL_TABLE. Of two rows that match an id, the earlier one takes it, so
   place the row where every id another harness runs keeps its harness (after Pi's
   row, so that an id with a slash stays Pi's).
Nothing else in the loop names a harness: the kill pattern, the preflight record, the
cost note and the dispatch all iterate the adapters. Add acceptance cases with a fake
CLI on PATH, as tests/acceptance_pi.sh does for Pi.

The session-script contract
---------------------------
tools/lab-worker runs `tools/<session_script> CARD` in the campaign root, after the
adapter's job_refusal passed and the card was rendered, with the worker environment
`lab run` gives a job plus LAB_WORKER_MODEL, LAB_WORKER_BACKEND, LAB_WORKER_TAG,
LAB_MODEL and LAB_ROLE=worker. The script
- runs ONE headless session under tools/lab_process.py, which cleans up whatever the
  session detached (and exits 125 when it had to);
- keeps the CLI's stderr in session.stderr and echoes it, unbuffered, under the
  adapter's stderr_prefix (`tools/lab-stderr-prefix --harness NAME`) to its stdout,
  the watcher's log, where the job's kill pattern is scoped to those prefixes;
- leaves $LAB_CANDIDATE_DIR/session.json in the common shape and prints one line
  `$LAB_WORKER_TAG: session …`;
- exits 3 when the session never started (nothing for the contract to check), 125 when
  lab_process cleaned up live descendants, and 0 otherwise, whatever the CLI returned.

session.json, the common shape, is `claude -p --output-format json`'s result object:
session_id, num_turns, duration_ms, is_error, subtype ("success" or an error_* subtype),
result (the final text), total_cost_usd (list price; 0 on a local server), usage
{input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens} and
modelUsage {served model id: counters}, whose keys are the served models. A failure
leaves its text in result, error, api_error_status or terminal_reason, where
lab_usage.read_session looks for a rate limit. A harness may add keys (Pi adds backend,
provider, model, stop_reason, error, session_started, turns_capped). A harness's own turn
cap is subtype error_max_turns with turns_capped true (Pi).

`usage_window` says whether a harness's sessions draw on the subscription's usage window
that `[usage]` budgets: the governor counts, reserves and kills at its hard line only the
sessions of a harness that does (lab_usage.draws_window).

This module imports no other part of labloop at load time: tools/lab-worker asks it for
the dispatch (`lab_harness.py worker`) once per job.
"""
from __future__ import annotations

import importlib
import os
import re
import sys
from pathlib import Path
from typing import Any

DEFAULT_MODEL = "claude-sonnet-5"   # [resources] worker_model when campaign.toml names none

# The model id → harness table. Ordered: the first row whose pattern matches the start of
# the id names its harness; the adapter then checks the id is well formed. The Pi row is
# first because an id with a slash is Pi's, whatever its provider is called.
MODEL_TABLE: tuple[tuple[str, str], ...] = (
    (r"[^/]+/", "lab_pi"),          # provider/model[:level], Pi's own syntax
    (r"claude-", "lab_claude"),     # claude-<model>, Claude Code
)


class Harness:
    """The interface. Class attributes are data; the methods have harmless defaults."""

    name: str = ""                      # agent.backend in config.json, LAB_WORKER_BACKEND
    label: str = ""                     # for messages: "Claude Code", "Pi"
    id_forms: tuple[str, ...] = ()      # how a user writes an id, for the refusal message
    session_script: str = ""            # in tools/; the session-script contract above
    worker_tag: str = ""                # what tools/lab-worker prints, and the summary stub names
    stderr_prefix: str = ""             # the session script's CLI stderr, echoed under this
    default_model: str | None = None    # when LAB_WORKER_MODEL is unset; None: required
    paid_route_env: tuple[str, ...] = ()    # refused at start, stripped from every worker
    usage_window: bool = False          # sessions draw on the subscription window [usage] budgets
    record_defaults: dict[str, Any] = {}    # keys this harness always writes into auth_preflight

    def id_problem(self, model: str) -> str | None:
        """Why `model`, which matched this harness's row, is not a well-formed id."""
        return None

    def job_refusal(self, model: str, env: dict) -> str | None:
        """What this harness must never run a job with (a paid route, no CLI), checked by
        tools/lab-worker before the card is rendered; the job exits 3."""
        return None

    def preflight(self, models: list[str], root: Path, cfg: dict) -> tuple[dict, bool]:
        """(keys for population.json's auth_preflight, ok) for the campaign's models on
        this harness, checked by `lab run` before anything is dispatched and by
        `lab campaign check`. `models` may be empty."""
        return {}, True

    def refusals(self, pre: dict) -> list[str]:
        """What `lab run` refuses to start on, from the preflight record."""
        return []

    def check_lines(self, pre: dict) -> list[tuple[bool, str]]:
        """(ok, line) for `lab campaign check`."""
        return []

    def cost_note(self, pre: dict) -> str:
        """REPORT.md's sentence on what this harness's session costs mean."""
        return ""

    def transcript_message(self, event: dict) -> dict | None:
        """An assistant message with usage in `claude -p` vocabulary ({model, usage:
        {input_tokens, …}}) from one line of this harness's session transcript, or None:
        how `lab usage` reads every harness's transcripts."""
        return None


_LOADED: dict[str, Harness] = {}


def _adapter(module: str) -> Harness:
    h = _LOADED.get(module)
    if h is None:
        h = _LOADED[module] = importlib.import_module(module).HARNESS
    return h


def harnesses() -> list[Harness]:
    """Every adapter once, by name: the order the preflight, the kill pattern and the cost
    note iterate in."""
    seen = {a.name: a for a in (_adapter(m) for _, m in MODEL_TABLE)}
    return [seen[n] for n in sorted(seen)]


def get(name: str) -> Harness:
    for h in harnesses():
        if h.name == name:
            return h
    raise ValueError(f"no harness named {name!r} (known: {', '.join(h.name for h in harnesses())})")


def resolve(model: str) -> Harness | None:
    """The harness whose row matches `model` first, or None. The id may still be malformed
    for it (model_id_error says)."""
    for pattern, module in MODEL_TABLE:
        if re.match(pattern, model or ""):
            return _adapter(module)
    return None


def known_forms() -> str:
    return "; ".join(f"{h.label}: {form}" for h in harnesses() for form in h.id_forms)


def model_id_error(model: Any) -> str | None:
    """None for a model id a harness runs; otherwise why not, with the known forms."""
    if not isinstance(model, str) or not model.strip():
        return f"{model!r} is not a model id. Known forms: {known_forms()}"
    h = resolve(model)
    if h is None:
        return f"{model!r} is not a model id: no harness takes it. Known forms: {known_forms()}"
    why = h.id_problem(model)
    return f"{model!r} is not a model id: {why}. Known forms: {known_forms()}" if why else None


def backend_for(model: str) -> str:
    """The harness name for a model id ('claude' | 'pi'); ValueError when no row matches."""
    h = resolve(model)
    if h is None:
        raise ValueError(model_id_error(model))
    return h.name


def paid_route_env() -> list[str]:
    """Every harness's paid-route variables: `lab run` refuses to start while one is set,
    and no worker's environment carries one, whichever harness the job runs on."""
    return list(dict.fromkeys(v for h in harnesses() for v in h.paid_route_env))


def stderr_prefixes() -> list[str]:
    return [h.stderr_prefix for h in harnesses()]


def record_defaults() -> dict:
    out: dict[str, Any] = {}
    for h in harnesses():
        out.update({k: (dict(v) if isinstance(v, dict) else v) for k, v in h.record_defaults.items()})
    return out


def transcript_message(event: dict) -> dict | None:
    for h in harnesses():
        m = h.transcript_message(event)
        if m is not None:
            return m
    return None


class Refused(Exception):
    pass


def worker_dispatch(env: dict) -> tuple[Harness, str]:
    """(harness, model) for one job, as tools/lab-worker runs it. LAB_WORKER_BACKEND, which
    `lab run` sets from the model id and tools/lab-worker-pi sets to pi, names the harness;
    without it the model id does. Refused: an unknown harness, an id that is not this
    harness's, and whatever the harness's job_refusal names."""
    name = env.get("LAB_WORKER_BACKEND") or ""
    model = env.get("LAB_WORKER_MODEL") or ""
    if name:
        try:
            h = get(name)
        except ValueError as e:
            raise Refused(f"lab-worker: LAB_WORKER_BACKEND: {e}")
        if not model:
            if not h.default_model:
                raise Refused(f"{h.worker_tag}: LAB_WORKER_MODEL ({', '.join(h.id_forms)}) is required")
            model = h.default_model
        if resolve(model) is not h or h.id_problem(model):
            raise Refused(f"{h.worker_tag}: {model} is not a {h.label} model id ({', '.join(h.id_forms)})")
    else:
        model = model or DEFAULT_MODEL
        err = model_id_error(model)
        if err:
            raise Refused(f"lab-worker: {err}")
        h = resolve(model)
        assert h is not None
    why = h.job_refusal(model, env)
    if why:
        raise Refused(f"{h.worker_tag}: {why}")
    return h, model


def main(argv: list[str]) -> int:
    """lab_harness.py worker           the job's dispatch from the environment: one line,
                                       name TAB session script TAB worker tag TAB model
       lab_harness.py resolve MODEL    the harness name, or why the id is refused
       lab_harness.py prefix NAME      the harness's stderr prefix
       lab_harness.py forms            the known model id forms"""
    if argv == ["worker"]:
        try:
            h, model = worker_dispatch(dict(os.environ))
        except Refused as e:
            print(str(e), file=sys.stderr)
            return 3
        print("\t".join((h.name, h.session_script, h.worker_tag, model)))
        return 0
    if len(argv) == 2 and argv[0] == "resolve":
        err = model_id_error(argv[1])
        if err:
            print(err, file=sys.stderr)
            return 1
        print(backend_for(argv[1]))
        return 0
    if len(argv) == 2 and argv[0] == "prefix":
        print(get(argv[1]).stderr_prefix, end="")
        return 0
    if argv == ["forms"]:
        print(known_forms())
        return 0
    print(main.__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
