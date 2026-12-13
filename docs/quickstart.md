# Quickstart

From a fresh clone of Labloop to a finished small campaign.

## Prerequisites

- **Linux** with `/proc`, `prctl`, and `pidfd` support (required for worker process containment).
- **Python 3.12 or newer** for `tools/lab` and the evaluator (standard library only).
- **Git** (recommended): candidate records capture the current commit and record `no-git` without it.
- **A coding-agent harness**:
  - **Claude Code** (`claude` on `PATH`): the CLI must be signed in on a subscription with `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_CUSTOM_HEADERS`, `CLAUDE_CODE_USE_BEDROCK`, and `CLAUDE_CODE_USE_VERTEX` unset (a new campaign refuses to start while any is set, whatever the harness; see [reference.md](reference.md#claude-code-harness)), or
  - **Pi** (`pi` on `PATH`), with a provider Pi can use (a `baseUrl` provider in `models.json` under `~/.pi/agent` or `$PI_CODING_AGENT_DIR`, or a built-in provider that `pi auth check` accepts; see [reference.md](reference.md#pi-workers)).
- **A Python environment for candidate code** (for example a virtualenv) that has the libraries your task needs. System `python3` runs only `lab` and the evaluator.

## 1. Create a campaign directory

Create a git repository for the campaign, copy the Labloop tooling into it, set `LAB_PRIVATE` to a directory outside the repository for hidden labels, and scaffold the campaign files:

```sh
mkdir my-campaign && cd my-campaign
git init
bash /path/to/labloop/scripts/sync-project.sh .
export LAB_PRIVATE=~/.local/share/labloop-private
tools/lab campaign init my-campaign
```

`lab campaign init` creates `campaign.toml`, `task.md`, `eval/score.py`, `eval/baseline.sh`, `FORMAT.json`, `data/{train,search,final}`, and (when `LAB_PRIVATE` is set) `$LAB_PRIVATE/my-campaign/{search,final}`, and updates `.gitignore` (when `LAB_PRIVATE` is set, it gets mode 700; `task.md` carries `REPLACE-ME` markers to fill in).

## 2. Write the five required pieces

1. **Task statement (`task.md`)** — what workers receive verbatim. State what is predicted, the metric and whether higher is better, the data files under `$LAB_TRAIN` and `$LAB_SPLIT_INPUTS`, the absolute path to the candidate Python interpreter, and the runtime target for `code/run.sh`.
2. **Data splits** — put training data in `data/train`, search and final inputs in `data/search` and `data/final`, and search and final labels in `$LAB_PRIVATE/my-campaign/search` and `$LAB_PRIVATE/my-campaign/final`. Never put search or final labels inside the repository. For OS-level label hiding, see [labeval.md](labeval.md).
3. **Evaluator (`eval/score.py`)** — standard-library Python invoked as `score.py <predictions> <labels_dir>`, printing a JSON object `{"score": x, "n": k}` on the last line of stdout. Keep any helper modules it imports inside `eval/`; the directory is hashed at campaign start and re-checked before every evaluation.
4. **Baseline (`eval/baseline.sh`)** — the trivial solution, always run as `c0000`. It must write `code/run.sh` inside `$LAB_CANDIDATE_DIR`, run `code/run.sh` once to write `$LAB_PREDICTIONS_OUT`, and write `summary.md`.
5. **Configuration (`campaign.toml`)** — set `[resources]` (`gpus = []` for CPU-only, `worker_model`, budgets), `[stop]` limits (for a small first run, set `max_candidates = 6`), and fix `[report] success_threshold` and `higher_is_better` before starting. A changed `campaign.toml` cannot resume a started campaign.

Commit these files with git.

## 3. Trust the directory (Claude Code only)

If your campaign uses a `claude-…` model, open `claude` once inside the campaign directory and accept the trust dialog. Trust on a parent directory does not carry over; `lab run` refuses to start in an untrusted directory because Claude Code ignores project permissions there. Pi workers need no trust step.

## 4. Check the configuration

```sh
export LAB_PRIVATE=~/.local/share/labloop-private
tools/lab campaign check
```

`lab campaign check` validates `campaign.toml`, verifies the data paths, checks Claude trust or Pi model endpoints, and prints the resolved configuration. Fix any errors before starting.

## 5. Start the campaign under a watcher

Export `LAB_PRIVATE` only in the shell that starts the campaign (`lab run` strips it from every worker). Launch `lab run` under `lab watch` with a wall-clock budget that leaves time for the final read:

```sh
tools/lab watch start --op campaign --budget-min 120 -- tools/lab run campaign.toml --poll-sec 10
```

Do not pass `--stall-min` to the outer campaign watcher. The controller can appear idle while candidate jobs run in separate sessions; candidate jobs carry their own wall-clock and stall checks from `campaign.toml`.

## 6. Watch and control the run

- **Terminal view:** `tools/lab campaign status` shows a live view of GPUs, the usage window, every candidate, and recent events (`--once` prints one frame; `--plain` prints plain text).
- **Stopping early:** `tools/lab campaign stop` stops dispatching new jobs, waits for running jobs to finish, then runs the final read and writes `REPORT.md`. Add `--now` to kill running jobs immediately before the final read.

## 7. Read the report

When the campaign finishes, open `REPORT.md`. It records the baseline score, the best candidate on the search split, the single evaluation of that frozen candidate on the final split against your pre-fixed `success_threshold`, the resulting claim (`supported`, `not_supported`, or `inconclusive`), the full population table, and resource usage.

For every `campaign.toml` key and CLI command, usage pacing and Pi models, see [reference.md](reference.md) and [templates/campaign.full.toml](../templates/campaign.full.toml).
