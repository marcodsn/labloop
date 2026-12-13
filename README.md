<p align="center">
  <img src="docs/assets/labloop-figure.webp" alt="Labloop's figure: the candidates of a campaign on a ring, and one leaving through the gate">
</p>

<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/labloop-plate-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/labloop-plate-light.svg">
    <img src="docs/assets/labloop-plate-light.svg" alt="" height="28">
  </picture>
  Labloop
</h1>

A research harness for coding agents.

| | |
| --- | --- |
| Status | Released 07 Aug 2026, still experimental |
| Sessions | Claude Code, or Pi (local or hosted providers) |
| Records | [`FORMAT.json`](FORMAT.json), version 2.4 |
| License | Apache-2.0 |

## What Labloop is

A coding agent can write an experiment and run it, but a research campaign needs more than that. Something has to choose what to try next, keep each run inside its budget, and score every candidate the same way. Labloop does those parts through one Python CLI (`tools/lab`) and leaves the experiment code to the agent.

A campaign lives in one directory and starts from a `campaign.toml` file together with a task statement, a training split, a search split, a final split, an evaluator, and a trivial baseline command. `lab run` runs the loop in the foreground, gives each non-baseline candidate one short headless agent session, and writes `REPORT.md` when the campaign ends. Two harnesses are supported: Claude Code (`claude-<model>`) and Pi (`provider/model[:level]`). The model id in `campaign.toml` picks the harness.

## How the loop works

A campaign always begins by running the baseline command as candidate `c0000`. After the baseline, the scheduler dispatches jobs across four operators: `draft`, `improve`, `crossover`, and `debug`. Parents are drawn by temperature-scaled rank selection on search fitness. A child inherits its parent's `code/` directory, never trained weights (`*.pt`, `*.pth`, `*.ckpt`, `*.safetensors`, `*.bin`, `*.npz`, `*.pkl`, `*.joblib`, `*.h5`, `*.onnx`, or `__pycache__`).

Fitness comes only from the evaluator, run by `lab` on the hidden search split. Workers must not read search or final labels or write `fitness.json`. If a worker writes `fitness.json`, `lab` renames it to `fitness.worker*.json` and marks the candidate `invalid`.

The loop stops on `max_candidates`, `no_improvement_for`, `wall_clock`, `gpu_hours_total`, or `lab campaign stop`. Because search scores decide which candidates get pursued, the best search score is optimistic by construction. When the search ends, Labloop runs the best candidate by search fitness once on the final split and compares that one score against `success_threshold`, which was fixed in `campaign.toml` before the run. The resulting claim is `supported`, `not_supported`, or `inconclusive`. A restarted `lab run` resumes from `population.json`. A changed `campaign.toml` is refused when resuming; a changed evaluator stops the loop at the next evaluation.

## What it enforces

- **Watcher budgets.** Every candidate runs under `lab watch`, a detached supervisor that kills a job on wall-clock budget, stall (no output and no CPU), a kill pattern, or a manual kill request.
- **Guard hooks.** `.claude/hooks/guard.sh` blocks shell and editor writes to `population.json`, `LEDGER.md`, `events.jsonl`, `FORMAT.json`, and `fitness.json` outside `tools/lab`, blocks deleting or moving candidate directories and the record files, and refuses worker shell commands that mention `LAB_PRIVATE`, `labels.json`, or `/labels`. That rule does not cover the file-reading tools under Claude Code, so only the `[eval] user` setup keeps a worker from reading a label file.
- **Usage governor.** For Claude Code sessions, when `[usage] window_budget` is set, `[usage]` paces dispatch against that list-price budget per rolling window and defers jobs hit by a rate limit rather than failing them; otherwise only rate-limit detection runs. Pi sessions do not draw on this budget.
- **Records that are never deleted.** Candidate records in `population.json`, `LEDGER.md`, `events.jsonl`, `candidates/c<NNNN>/`, and `REPORT.md` are never deleted; failed, killed, invalid, and interrupted candidates stay in the record with their configuration and stop reason. Event lines are redacted for secret-shaped strings and environment variables named in `.lab-redact`, and capped at 140-character messages and 4096-byte lines.

## Where to start

- [Quickstart](docs/quickstart.md) — set up a campaign directory, write the five required pieces, and run a small campaign.
- [Reference](docs/reference.md) — every `campaign.toml` key, CLI command, environment variable, record file, and worker rule, alongside [`templates/campaign.full.toml`](templates/campaign.full.toml).
- [Label isolation with `labeval`](docs/labeval.md) — isolate search and final labels under a separate Unix user.

## Requirements

- **Linux** with `/proc`, `prctl`, and `pidfd` support (`prctl` and `pidfd` for worker containment; `/proc` and `ps` for stall detection).
- **Python 3.12 or newer**, standard library only; no third-party Python packages.
- **A coding-agent harness**: `claude` (Claude Code CLI signed in on a subscription plan, with the campaign directory trusted in `~/.claude.json` when `[worker] command` starts with `lab-worker`), or `pi` (Pi CLI; a provider with a `baseUrl` in `~/.pi/agent/models.json`, or `$PI_CODING_AGENT_DIR/models.json` when set, or a built-in provider that `pi auth check` accepts). A new campaign refuses to start while any of the six paid-route variables is set.
- **Standard shell utilities**: `bash`, `tee`, `ps`, and `date`.
- **Recommended**: `git` (candidate records capture the commit and dirty state; without it they record `no-git`).
- **Optional**: `nvidia-smi` (for `min_free_vram_mb`, the status view, and hardware records; CPU-only campaigns use `gpus = []`), `sudo` and a separate Unix user for `[eval] user`, `docker` only for `scripts/labeval-install.sh --docker` or `scripts/llm-server.sh` (`scripts/llm-server.sh` also needs `curl` and the NVIDIA runtime), and `node` for the acceptance suite only.

## Trying the toy task

[`tests/fixtures/campaign/`](tests/fixtures/campaign/) holds a small quadratic-fitting task (`y = x*x` on an integer grid, train `-5..5`, search `6..12`, final `-12..-6`, scored by negative MSE, baseline predicting 0) and a scripted worker (`worker.sh`) that stands in for an agent so you can exercise the loop without an LLM or a GPU. The fixtures do not include a `campaign.toml`.

1. From the repository root (or a throwaway copy of it), generate the splits and point `LAB_PRIVATE` at a directory outside the project:
   ```sh
   python3 tests/fixtures/campaign/make_data.py . /path/to/private
   export LAB_PRIVATE=/path/to/private
   export LAB_ROOT=$PWD
   ```
2. Write `campaign.toml`:
   ```toml
   [campaign]
   id   = "acc-quadratic"
   task = "tests/fixtures/campaign/task.md"

   [data]
   train     = "data/train"
   evaluator = "tests/fixtures/campaign/eval_mse.py"
   baseline  = "bash tests/fixtures/campaign/baseline.sh"

   [data.search]
   inputs = "data/search"
   labels = "$LAB_PRIVATE/search"

   [data.final]
   inputs = "data/final"
   labels = "$LAB_PRIVATE/final"

   [resources]
   gpus = []
   max_parallel_jobs = 2
   job_wall_clock = "2m"

   [worker]
   command = "bash tests/fixtures/campaign/worker.sh"

   [selection]
   temperature = 0.01
   crossover_p = 0.0
   max_debug_retries = 1
   seed = 7

   [stop]
   max_candidates = 9

   [report]
   success_threshold = -1.0
   higher_is_better = true
   ```
3. Validate, run, and verify the records:
   ```sh
   tools/lab campaign check campaign.toml
   tools/lab run --poll-sec 1
   tools/lab validate
   ```

The run takes about a minute and a half, and `lab` refuses to start while a paid-route variable such as `ANTHROPIC_API_KEY` is set. While it runs, inspect progress with `tools/lab campaign status` (or `--plain`), `tools/lab candidate list`, and `tools/lab events tail`. When it ends, `REPORT.md`, `LEDGER.md`, and `population.json` hold the result. Because `worker.sh` is a scripted stand-in, a toy run tests only the harness.

## Commands

| Command | Purpose |
| --- | --- |
| `lab run [campaign.toml]` | Run or resume the search loop (`--once`, `--max-ticks`, `--poll-sec`). |
| `lab campaign init \| check \| status \| usage \| stop` | Scaffold, validate, watch, check usage window, or stop a campaign. |
| `lab candidate list` | List candidates in `population.json`. |
| `lab eval <candidate dir>` | Run the evaluator on a candidate. |
| `lab job card <candidate dir>` | Print a candidate's job card. |
| `lab watch start \| list \| check \| kill \| close` | Launch, inspect, kill, or close detached supervised jobs. |
| `lab log` / `lab events tail` | Append to or read `events.jsonl`. |
| `lab usage` | Report token usage per session from transcripts. |
| `lab validate` / `lab format show \| sync \| version` | Validate campaign records and manage `FORMAT.json`. |

Helper scripts in `scripts/`: `sync-project.sh` copies Labloop tooling into a campaign directory, `labeval-install.sh` installs OS-level label isolation, and `llm-server.sh` manages a local server for Pi.

## Repository layout

- `tools/` — `lab` CLI, loop, scheduler, usage governor, evaluator, report generator, watcher, harness adapters (`lab_claude.py`, `lab_pi.py`), worker wrappers, and the Pi extension (`pi/lab-worker.js`).
- `.claude/` — Claude Code settings and hooks (`guard.sh`, `session_start.sh`).
- `templates/` — [`campaign.toml`](templates/campaign.toml) (minimal) and [`campaign.full.toml`](templates/campaign.full.toml) (every key).
- `scripts/` — `sync-project.sh`, `labeval-install.sh`, and `llm-server.sh`.
- `tests/` — acceptance suite ([`acceptance.sh`](tests/acceptance.sh)), worker lifecycle and Pi extension tests, and [`fixtures/campaign/`](tests/fixtures/campaign/).
- `docs/` — [`quickstart.md`](docs/quickstart.md), [`reference.md`](docs/reference.md), and [`labeval.md`](docs/labeval.md).
- Root files — [`CLAUDE.md`](CLAUDE.md) (rules for agent sessions), [`FORMAT.json`](FORMAT.json), [`LICENSE`](LICENSE), [`NOTICE`](NOTICE), and `.lab-redact`.

## Acceptance suite

Run the acceptance suite with no live LLM or GPU; it needs `git`, `node`, and `python3` on `PATH`. It builds throwaway project directories and uses the fake `claude`, `pi`, and `nvidia-smi` executables under `tests/fixtures/campaign/fake-*/`. Unset `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, and `ANTHROPIC_CUSTOM_HEADERS`:

```sh
env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u ANTHROPIC_BASE_URL -u CLAUDE_CODE_USE_BEDROCK -u CLAUDE_CODE_USE_VERTEX -u ANTHROPIC_CUSTOM_HEADERS bash tests/acceptance.sh
```

Set `KEEP=1` to preserve the temporary directories after the run.

## Limits to know before trusting it

- **Linux only.** Worker containment requires Linux `prctl`, `pidfd`, and `/proc`.
- **Not a security sandbox.** `.claude/hooks/guard.sh` and `tools/lab_process.py` are shallow guards, not sandboxes. For Claude Code workers, the guard's label rule applies to shell commands, not to the Read, Grep, Glob, Write, and Edit tools. Without `[eval] user` and a root-owned evaluator, search and final labels are hidden only by convention; `REPORT.md` states which mode applied.
- **Two harnesses, subscription auth for Claude Code.** Only Claude Code and Pi are supported. Starting a campaign refuses `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_CUSTOM_HEADERS`, and Bedrock or Vertex settings.
- **Usage pacing covers Claude Code only.** Pi sessions do not draw on `[usage]`, so a Pi-only campaign has no usage pacing. Reported `total_cost_usd` is a list-price estimate from the CLI, not a bill.
- **One final read.** One chosen candidate is evaluated once on the final split against one pre-fixed threshold; there is no multi-seed aggregation or multiple-comparison correction.
- **Local foreground process.** There is no database, remote daemon, or multi-node scheduler; state lives in local files.
- **CPU-only stop condition.** `gpu_hours_total` never accrues when `gpus = []`, so a CPU-only campaign needs `max_candidates`, `no_improvement_for`, or `wall_clock`.

## License

Apache License, Version 2.0. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). External CLIs and tools (Claude Code, Pi, Docker) are not bundled and carry their own licenses.
