# Reference

This document describes the configuration keys, model ids, commands, environment variables, files, and runtime rules of Labloop (`tools/lab`). For a walkthrough of setting up a first campaign, see [quickstart.md](quickstart.md). For OS-level label separation, see [labeval.md](labeval.md). For an annotated configuration showing every accepted key, see [templates/campaign.full.toml](../templates/campaign.full.toml).

`tools/lab` finds the project root in this order: `LAB_ROOT`, `CLAUDE_PROJECT_DIR`, the nearest ancestor containing `campaign.toml`, `population.json`, or `.git`, and finally the current working directory. Command errors print `lab: error: <message>` to stderr and exit `1` (except `lab validate`, which prints `FAIL:` lines, and `lab eval`, which exits `1` after printing the record when `score` is null). Argument parsing errors exit `2`. Warnings print `lab: warning: <message>` to stderr.

## campaign.toml

### Loading and validation

`campaign.toml` is parsed with Python's standard-library `tomllib` (Python 3.11 or newer; `tools/lab` requires Python 3.12 or newer). A syntax error exits `1` with `lab: error: <basename>: <tomllib message>`.

`lab run`, `lab campaign check`, and `lab eval` load `campaign.toml` by default. A relative campaign path is resolved against the project root if that file exists there; otherwise it is read as given. A missing file fails with `lab: error: <path> not found`.

Path keys (`task`, `train`, `evaluator`, `inputs`, `labels`) pass through `os.path.expandvars` and `expanduser`. A relative result resolves against the project root. If `$LAB_PRIVATE` is unset when a `labels` path uses it, `expandvars` leaves `$LAB_PRIVATE` literal and the resolved path under the project root does not exist.

Duration strings are a number with an optional unit `s`, `m`, `h`, or `d` (default seconds), e.g. `"45s"`, `"10m"`, `"1.5h"`, `"2d"`; a TOML number is also accepted as seconds. Numeric keys coerced with `int()` or `float()` are not wrapped in an error handler: a non-numeric value raises a Python traceback rather than a `lab: error:` line.

When a campaign starts, `lab run` stores the file's SHA-256 hash in `population.json` (`campaign_sha256`). Resuming `lab run` after editing the file is refused (`<name> changed since this campaign started`). Move `population.json`, `candidates/`, and `REPORT.md` aside to start a new campaign. If `population.json` records a different campaign id, `lab run` refuses with `population.json belongs to campaign <X>, not <Y>`.

### Unknown keys

Before validating values, `lab` checks every table and key against its accepted-keys table. Any unknown entry is refused by name, reporting the first unknown item (top-level entries in file order, then tables in the order `campaign`, `data`, `data.search`, `data.final`, `resources`, `usage`, `worker`, `selection`, `stop`, `report`, `eval`, with keys within each table in file order):

- Unknown top-level scalar, or top-level key containing `.`: `lab: error: campaign.toml: unknown key <name>`
- Unknown top-level table: `lab: error: campaign.toml: unknown table [<name>]`
- Unknown key in a known table: `lab: error: campaign.toml: unknown key [<table>] <name>`
- Unknown sub-table: `lab: error: campaign.toml: unknown table [<table>.<name>]`

Keys inside `[resources.worker_model_by_operator]` are validated separately against the worker operator list (`draft`, `improve`, `crossover`, `debug`).

### `[campaign]`

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `id` | string | Yes | — | Must match `[a-z0-9][a-z0-9-]{1,63}` (2–64 characters, lowercase letters, digits, hyphens, not starting with a hyphen). Names the campaign in `population.json`, `events.jsonl`, `LEDGER.md`, and `REPORT.md`. |
| `task` | string (path) | Yes | — | Task statement file shown verbatim to workers in the job card. Must exist. |
| `kind` | string | No | `"research"` | Stored in the parsed configuration. Nothing else in `tools/` reads this field. |

### `[data]`

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `train` | string (path) | Yes | — | Training data path exported to workers as `LAB_TRAIN`. Must exist unless it equals `data.search.inputs`. |
| `evaluator` | string (path) | Yes | — | Evaluator script or executable invoked as `<evaluator> <predictions> <labels_dir>`. Must exist. Files ending in `.py` run under `lab`'s own Python (`sys.executable`); other files execute directly. |
| `baseline` | string (command) | Yes | — | Shell command run through `bash -c` under a watcher as candidate `c0000`. Existence of the target file is not checked at load time. |
| `[data.search]` `inputs` | string (path) | Yes | — | Search-split inputs path. Must exist. Both `inputs` and `labels` are required. |
| `[data.search]` `labels` | string (path) | Yes | — | Search-split labels path. Must exist unless `[eval] user` is set. |
| `[data.final]` `inputs` | string (path) | Yes | — | Final-split inputs path, read once after search stops. Must exist. Both `inputs` and `labels` are required. |
| `[data.final]` `labels` | string (path) | Yes | — | Final-split labels path. Must exist unless `[eval] user` is set. |

### `[eval]`

This table is optional.

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `user` | string | No | Unset | Unix user the evaluator runs as via `sudo -n -u <user>`. An empty string counts as unset. When set, label paths need not exist or be readable to the launching account at load time. |
| `timeout` | duration | No | `"10m"` | Per-evaluation timeout. On expiry, `fitness.json` records `error: evaluator timed out after <N>s`. |

### `[resources]`

This table is optional. Note that [templates/campaign.toml](../templates/campaign.toml) and [templates/campaign.full.toml](../templates/campaign.full.toml) set `gpus = [0]` and `gpu_hours_total = 20` as template starting values; those are not parser defaults.

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `gpus` | list of ints | No | `[]` | GPU indices. Each index is one job slot leased via `CUDA_VISIBLE_DEVICES`. An empty list selects CPU-only execution (`CUDA_VISIBLE_DEVICES=""`). Invalid if not a list of integers. |
| `max_parallel_jobs` | int | No | `len(gpus)` or `1` when `gpus = []` | Maximum concurrent jobs. Must be `>= 1`. With GPUs, effective parallelism is `min(max_parallel_jobs, idle_gpu_slots)`. With `gpus = []`, this sets the number of CPU job slots. |
| `min_free_vram_mb` | int | No | `0` (off) | When `> 0`, a GPU with less free memory (MiB) reported by `nvidia-smi` is held back for that tick. Emits a `note` event when a GPU is first held back and when it becomes free again. Skipped silently if `nvidia-smi` is missing or fails. |
| `gpu_hours_total` | float | No | `0` (unlimited) | Stop condition when `> 0`, measured in GPU-slot lease hours (launch to end, whole worker session included). Counts toward the requirement of having at least one stop condition. Only accrues for candidates leased a GPU (`gpu` is not null): with `gpus = []`, `gpu_hours_total` passes validation but never accrues and never stops the campaign. |
| `job_wall_clock` | duration | No | `"3h"` | Per-job wall-clock budget enforced by `lab watch` (rounded up to whole minutes, minimum 1). Exported as `LAB_JOB_WALL_CLOCK_SEC` and shown in the job card. Also used as the wall-clock budget for the final read. |
| `stall_min` | int (minutes) | No | `0` (off) | Watcher kills a job after this many minutes with no new log output and no CPU growth in its process tree. Passed as `--stall-min` only when non-zero. Not applied to the final read. |
| `worker_model` | string | No | `"claude-sonnet-5"` | Model id for worker jobs not overridden by `worker_model_by_operator`. The id determines the harness. Invalid ids fail validation. |
| `worker_max_turns` | int | No | `40` | Turn limit per worker session. Passed as `--max-turns` to Claude Code and as the turn budget to the Pi extension. |
| `usage_soft` | float | No | Unset | Fallback default for `[usage] soft` when `[usage] soft` is not set. |
| `usage_hard` | float | No | Unset | Fallback default for `[usage] hard` when `[usage] hard` is not set. |
| `worker_model_by_operator` | table | No | `{}` | Per-operator model overrides as `operator = "model-id"`. Allowed keys: `draft`, `improve`, `crossover`, `debug`. `baseline` is refused because the baseline runs `[data] baseline`, not a session. Every value must be a valid model id. |

For each non-baseline candidate, `config.json` records `agent.requested` and `agent.requested_source`: `"campaign.toml"` when `worker_model_by_operator` is empty, `"campaign.toml worker_model"` when the table exists without the operator, or `"campaign.toml worker_model_by_operator.<op>"`. The baseline records `agent.requested: null`.

### `[worker]`

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `command` | string (command) | Yes | — | Non-empty shell command run per non-baseline job as `bash -c <command>` under `lab watch`, with cwd set to the project root. The templates set `tools/lab-worker`. |

### `[selection]`

This table is optional.

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `temperature` | float | No | `0.3` | Rank-selection temperature. Must be `> 0`. Lower values favour top-ranked candidates more strongly. |
| `crossover_p` | float | No | `0.15` | Probability of selecting `crossover` when at least two evaluated candidates exist. Must be in `[0, 1]`. |
| `draft_p` | float | No | `0.0` | Probability of selecting a fresh `draft` instead of `improve` or `crossover`. Drawn before `crossover_p`. Must be in `[0, 1]`, and `draft_p + crossover_p <= 1`. |
| `initial_drafts` | int | No | `1` | Number of independent opening drafts after the baseline before any `improve` or `crossover`. Must be `>= 1`. |
| `max_debug_retries` | int | No | `1` | Maximum `debug` ancestor depth for a failed non-baseline candidate. `0` disables `debug`. |
| `seed` | int | No | First 8 hex digits of `sha256(campaign.id)` as int | Seeds the per-tick scheduler RNG (`random.Random(f"{campaign}:{seed}:{tick}")`) and each candidate's own seed (`rng.randrange(2**31)`). |

### `[usage]`

This table is optional.

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `window` | duration | No | `"5h"` | Length of the rolling subscription usage window. |
| `window_budget` | float (USD) | No | Unset (off) | List-price USD budget per rolling window. Must be `> 0` if set. Without it, the spend governor is off and only rate-limit detection runs. |
| `soft` | float | No | `0.70` (or `resources.usage_soft`) | Budget fraction at which new dispatch pauses. Must satisfy `0 < soft <= hard <= 1.0`. |
| `hard` | float | No | `0.90` (or `resources.usage_hard`) | Budget fraction at which running window-drawing worker sessions are killed and deferred. Must satisfy `0 < soft <= hard <= 1.0`. |
| `session_cost` | float (USD) | No | `0.50` | Reservation per running session until at least 3 window-drawing sessions have a recorded cost; after that, the median of recorded costs is used. Must be `>= 0`. |
| `retry` | duration | No | `"30m"` | Backoff duration after a rate-limit error that states no reset time. |
| `max_defers` | int | No | `3` | Maximum deferrals for one job lineage before the job is dropped. Must be `>= 0`; `0` means a deferred job is never re-dispatched. |
| `rate_limit_regex` | string (regex) | No | See below | Case-insensitive regex matched against failed session output and stderr, and embedded in the job watcher's kill pattern after a line prefix. Must compile standalone and embedded; use scoped flags such as `(?i:...)` rather than `^` or `$`. A leading `(?i)` is rewritten to `(?i:...)`. |

Default `rate_limit_regex`:

```text
(hit your (usage |session |weekly )?limit|usage limit|rate[ _-]?limit|limit (has been )?reached|out of (extra )?usage|\b429\b|too many requests|resets? (at|in) )
```

### `[stop]`

This table is optional, but at least one `[stop]` key must be truthy or `resources.gpu_hours_total > 0`. A key set to `0` is falsy and does not satisfy the requirement.

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `max_candidates` | int | No | Unset | Stops the campaign when `settled >= max_candidates`. Dispatch also stops once `settled + queued/running` reaches this count. |
| `no_improvement_for` | int | No | Unset | Stops when `settled - settled_at_best >= N`, once a best candidate exists. |
| `wall_clock` | duration | No | Unset | Stops when elapsed time since `population.json` `started` reaches this duration. |

### `[report]`

| Key | Type | Required | Default | Rules and effect |
| --- | --- | --- | --- | --- |
| `success_threshold` | float | Yes | — | Fixed before the run and compared once against the final-split score. Never blocks or stops the search. |
| `higher_is_better` | bool | No | `true` | Score direction for ranking, tracking the best candidate, and evaluating the final claim. Coerced with Python `bool(...)`, so a non-empty TOML string such as `"false"` evaluates to `true`. |

## Model ids and harnesses

Labloop supports two worker harnesses: Claude Code (`claude`) and Pi (`pi`). `tools/lab-worker` inspects the model id and dispatches to the matching harness. `tools/lab-worker-pi` sets `LAB_WORKER_BACKEND=pi` and execs `tools/lab-worker`.

The harness is picked from the start of the model id using first-match order:

| Pattern | Harness | Form | Examples |
| --- | --- | --- | --- |
| `[^/]+/` | Pi (`pi`) | `provider/model[:level]` | `local/gpt-oss-20b`, `x/y:high` |
| `claude-` | Claude Code (`claude`) | `claude-<model>` | `claude-sonnet-5` |

Because the Pi pattern is checked first, any model id containing a slash routes to Pi, including forms such as `claude-x/y` or `a/b/c`.

Rejected forms include:

- Empty or non-string values
- `claude-` (names no model after the prefix)
- `claude`, `my-model`, `/x` (no harness matches)
- `local/` (empty model name after the slash)

### Claude Code harness

Claude Code workers run on subscription login only (`claude` on `PATH`). Six environment variables represent paid or non-subscription routes: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, and `ANTHROPIC_CUSTOM_HEADERS`.

- Starting a new campaign (`lab run` with no `population.json`) fails if any of the six variables is set.
- All six are stripped from worker environments constructed by `lab run`.
- Per-job dispatch in `lab-worker` checks the first five (all except `ANTHROPIC_CUSTOM_HEADERS`) and exits `3` if any is set or if `claude` is missing from `PATH`.
- Resuming an existing `population.json` skips the campaign-start preflight, though per-job checks in `lab-worker` still run. `lab campaign check` does not check or report paid-route environment variables.

When starting a new campaign (and during `lab campaign check`), if the first word of `[worker] command` has basename `lab-worker`, `lab` checks that the project directory has `hasTrustDialogAccepted: true` in `$CLAUDE_CONFIG_DIR/.claude.json` or `~/.claude.json` under `projects[<path>]`. If not, `lab run` refuses to start until a human opens `claude` in that directory and accepts the trust dialog.

Claude Code sessions draw on the subscription usage window (`usage_window = true`).

## Pi workers

A Pi model id has the form `provider/model[:level]`. The provider is the text before the first `/`. The model name is the remainder with any trailing `:level` stripped (`rsplit(":", 1)`). When launching a session, `tools/lab-session-pi` passes the full id (including `:level`) unchanged to `pi --model`.

Pi reads provider definitions from `$PI_CODING_AGENT_DIR/models.json` (default `~/.pi/agent/models.json`).

### Preflight

Pi preflight runs on a new `lab run` and in `lab campaign check` for every Pi model id in `campaign.toml`, regardless of `[worker] command`:

1. `pi` must be on `PATH`.
2. If `providers.<provider>` defines a `baseUrl` in `models.json`:
   - The model name (without `:level`) must appear under `providers.<provider>.models`.
   - `GET <baseUrl>/models` (5-second timeout; sends `Authorization: Bearer <apiKey>` only when `apiKey` does not start with `$` or `!`) must list the model id.
   - When both numbers are known and the model is served, the model's declared `contextWindow` in `models.json` (or provider-level `contextWindow`) must not exceed `default_generation_settings.n_ctx` returned by `/props` at the server root (a trailing `/v1` of `baseUrl` is dropped).
3. If `providers.<provider>` has no `baseUrl`: `lab` runs `pi auth check --provider <provider> --json` (with `PI_OFFLINE=1` and `PI_SKIP_VERSION_CHECK=1`) and requires exit `0`.

Any failure prevents a new campaign from starting (`refusing to start: Pi model <id>: <detail>`). Per-job execution checks that `pi` is on `PATH`. Pi has no paid-route environment variables and requires no directory trust dialog.

### Session execution and extension

`tools/lab-session-pi` runs:

```sh
python3 tools/lab_process.py pi -p --mode json \
  --no-extensions --no-skills --no-prompt-templates --no-themes --no-approve \
  -e tools/pi/lab-worker.js \
  --session-dir <candidate_dir>/session-pi \
  --model <id> -- <job_card>
```

It sets `PI_OFFLINE=1` and `PI_SKIP_VERSION_CHECK=1`, writes the raw event stream to `session.stream.jsonl`, writes CLI stderr to `session.stderr` (echoed with prefix `[pi stderr] `), records `.lab/sessions/<session_id>.json` (with `backend`), and converts the stream into `session.json`. If no model turn completed, the script exits `3`.

Normalised `session.json` `subtype` values for Pi are `success`, `error_max_turns` (when `lab: turn budget` appears in a tool result), and `error_during_execution` (when the last stop reason is `error` or `aborted`, or an error message is present).

The extension `tools/pi/lab-worker.js` enforces:

- **Turn budget**: counts `turn_start` events against `LAB_WORKER_MAX_TURNS`, emits a countdown starting 5 turns before the cap, and blocks tool calls once the cap is exceeded.
- **Length nudges**: sends continuation follow-ups after an output-length cut, up to `LAB_LENGTH_NUDGES` (default `2`).
- **Result clipping**: truncates tool results to `LAB_TOOL_RESULT_MAX_CHARS` (default `16000`, floor `2000`).
- **Bash timeout**: sets or lowers a bash timeout to the remaining `LAB_JOB_WALL_CLOCK_SEC`.
- **Guard hook**: runs `LAB_GUARD` (default `<cwd>/.claude/hooks/guard.sh`) on `bash`, `write`, `edit`, `read`, `grep`, `find`, and `ls` tool calls, plus an additional check rejecting label paths (`LAB_PRIVATE|labels.json|/labels(/|$)`) on file tools.

### Usage accounting and local server helper

Pi sessions do not draw on the subscription usage window (`usage_window = false`). If every model in a campaign is a Pi model, the window-budget estimator is disabled. Session cost is whatever Pi computes from `models.json` prices (`0` on a local server).

The repository includes [scripts/llm-server.sh](../scripts/llm-server.sh) for starting a local `llama.cpp` CUDA container on localhost (default port `8083`, never managed by `lab run`):

```sh
scripts/llm-server.sh start <alias> [gpu] [ctx]
scripts/llm-server.sh stop
scripts/llm-server.sh status
scripts/llm-server.sh logs [n]
```

The script's alias table (`MODELS`) holds one example, `gpt-oss-20b`; add a `MODELS` line (alias to file name) in the script per GGUF kept in the `LLM_SERVER_MODELS` directory (default `~/models/gguf`). Defaults are `gpu` = `0`, `ctx` = `32768`, and `n` = `50` for `logs`. `start` exits `2` on a missing alias or file and `1` if a container is already running; the script requires `curl`.

## Commands

`lab` requires a subcommand. `lab log` and `lab eval` acquire a blocking exclusive lock on `.lab/lab.lock` (timeout 120 seconds).

### Campaign and search loop

| Command | Flags / arguments | Behaviour |
| --- | --- | --- |
| `lab run [campaign]` | `campaign` (default `campaign.toml`), `--once`, `--max-ticks N` (default `0`, unlimited), `--poll-sec S` (default `15.0`) | Runs the campaign loop. Takes a non-blocking lock on `.lab/campaign.lock`. On a new campaign: removes any stale `.lab/campaign.stop` with a warning, runs start preflights, freezes `evaluator_sha256`, creates `population.json`, emits `campaign.start`. On resume: checks `campaign_sha256` and campaign id; if already `finished`, prints a notice and exits. Records tooling identity (`clean`, `modified`, `unstamped`) and warns if `tools/` changed since last run without refusing. Each tick reaps finished watches, settles candidates, checks stop conditions, runs the usage governor, and dispatches up to available slots. Does not detach; run under `lab watch start --op campaign`. `--once` and `--max-ticks` print a JSON status summary before exiting. |
| `lab campaign init <id>` | `id` (required), `--force` | Scaffolds `campaign.toml` (from [templates/campaign.toml](../templates/campaign.toml) with `REPLACE-ME` substituted), `FORMAT.json`, `eval/score.py` (`0755`), `eval/baseline.sh` (`0755`), `task.md`, `data/{train,search,final}`, and updates `.gitignore`. If `LAB_PRIVATE` is set, creates `$LAB_PRIVATE/<id>/{search,final}` and sets `chmod 700` on `$LAB_PRIVATE`. Refuses to overwrite an existing `campaign.toml` without `--force`. |
| `lab campaign check [file]` | `file` (default `campaign.toml`) | Validates `campaign.toml` and prints resolved settings as JSON (excluding `rate_limit_regex`). Warns if `usage.window_budget` is unset while any model draws on the usage window, prints harness preflight lines (trust and Pi checks), and warns if `[eval] user` is set without root-owned evaluator custody. Does not report paid-route environment variables. |
| `lab campaign status` | `--once`, `--plain`, `--interval S` (default `2.0`), `--no-color` | Read-only status monitor. Queries `nvidia-smi` once per frame if available. On a TTY, opens a full-screen view (`q` quit, `j`/`k` or arrows scroll, `r` refresh, `+`/`=`/`-` double or halve interval between `0.5` and `60` s). `--once` prints one frame; `--plain`, or no flag on a non-TTY, prints the campaign line, the governor line (when the campaign file loads), and one line per candidate. Requires `population.json`. |
| `lab campaign usage` | `--json` | Prints the usage governor's current state and a per-candidate session table (candidate, end time, turns, cost). Falls back to reading only `[usage]` if the full campaign file cannot load (for example when `LAB_PRIVATE` is unset). Distinct from `lab usage`. |
| `lab campaign stop` | `--now` | Writes `.lab/campaign.stop`. The next tick transitions to `stopping`, lets running jobs finish, runs the final read, and writes `REPORT.md`. With `--now`, also requests kills on all running candidate watches (`campaign stopped --now`). |
| `lab candidate list` | — | Prints one JSON object per candidate (`id`, `operator`, `parents`, `status`, `exec`, `fitness`). Requires `population.json`. |
| `lab eval <dir>` | `dir` (candidate dir), `--split search\|final` (default `search`), `--campaign FILE` (default `campaign.toml`) | Evaluates a candidate on the search split and prints the `fitness.json` record as JSON. Refuses `--split final`. Uses the frozen `evaluator_sha256` from `population.json` if campaign ids match. Idempotent: prints an existing split record unchanged. Exits `1` if `score` is null. |
| `lab job card <dir>` | `dir` (candidate dir) | Renders `<dir>/job.json` and the task file to stdout as markdown. |

### Watchers

| Command | Flags / arguments | Behaviour |
| --- | --- | --- |
| `lab watch start` | `--op NAME` (required), `--budget-min N` (required), `--stall-min N` (default `0`), `--kill-regex RE`, `-- <command...>` | Starts a detached watcher (`lab watch _run <id>`, internal subcommand), prints the watch id (`<UTC %Y%m%dT%H%M>-<slug>`), and returns. Fails if the same id already exists within the minute or if `LAB_ROLE=worker`. `lab run` also passes internal `--candidate-dir` to enable contained mode. |
| `lab watch list` | `--json` | Lists active (unclosed) watches in `.lab/watch/`, or prints entries as JSON. |
| `lab watch check` | `--counts`, `--fingerprint`, `--next-deadline` | Repairs dead watchers first. Default prints `<id> <status> heartbeat=<ts>`. `--counts` prints `live=N pending=M` (`pending` = finished, not yet closed). `--fingerprint` prints a 12-hex hash of `id:status` pairs. `--next-deadline` prints seconds until the nearest live budget deadline (empty if none). |
| `lab watch kill <id>` | `id`, `--reason TEXT` (required) | Writes `.lab/watch/<id>.kill` so the running watcher kills the job on its next poll. Fails if the watch does not exist or is not `running`. |
| `lab watch close <id>` | `id` | Moves a non-running watch entry (and its `.kill` file) to `.lab/watch/done/`. Fails if still `running`. `lab run` closes its own job watches automatically. |

### Feed, usage, validation and format

| Command | Flags / arguments | Behaviour |
| --- | --- | --- |
| `lab log <type>` | `type`, `--msg TEXT` (required), `--data JSON`, `--candidate ID` | Appends a redacted event to `events.jsonl` and prints it as JSON. Allowed types: `campaign.paused`, `campaign.start`, `campaign.stop`, `candidate.done`, `candidate.failed`, `candidate.launch`, `error`, `metric`, `note`. Collapses `--msg` to one line and truncates past 140 characters to `139` + `…` with a warning. Refuses lines over 4096 bytes. Throttles `metric` events to one per 60 seconds per candidate (or `global`), printing a warning on stderr and nothing on stdout and exiting `0` when throttled. |
| `lab events tail` | `-n N` (default `20`), `--class news\|activity\|none` | Prints the last `N` raw lines of `events.jsonl`, optionally filtered by feed class. Prints nothing if the file is missing. |
| `lab usage` | `--since YYYY-MM-DD`, `--json` | Reads `.lab/sessions/*.json` and their transcripts. Prints per-session date, role, candidate, turns, subagent turns, output tokens, cache-read tokens, and input-equivalent tokens (`input * 1.0 + output * 5.0 + cache_write * 1.25 + cache_read * 0.1`), plus totals by model and role. Distinct from `lab campaign usage`. |
| `lab validate` | — | Checks `FORMAT.json` (presence, valid JSON, matches `format_manifest()`), `events.jsonl` (line length `<= 4096`, valid JSON, required fields, `msg <= 140` single line, known types for current major version, feed class defined), and `population.json` (required keys, valid status/claim/operators, `config.json` present for every candidate, `summary.md` present once `evaluated`/`failed`/`deferred`/`frozen`, `fitness.json` present once `evaluated`/`frozen`). Exits `1` on failures. |
| `lab format <action>` | `show \| sync \| version` | `show` prints the manifest JSON; `sync` writes `FORMAT.json`; `version` prints `2.4`. |

### Helper scripts and module CLIs

- `tools/lab-worker`, `tools/lab-worker-pi`, `tools/lab-session-claude`, `tools/lab-session-pi`, `tools/lab-stderr-prefix`: worker wrappers described under [Worker contract and guard hooks](#worker-contract-and-guard-hooks).
- `python3 tools/lab_harness.py {worker | resolve MODEL | prefix NAME | forms}`: harness inspection and dispatch helper.
- `python3 tools/lab_pi.py {convert <stream.jsonl> <model> <duration_ms> | check <provider/model>}`: Pi stream conversion and preflight check.
- `python3 tools/lab_process.py <command...>`: runs a command under Linux child-subreaper cleanup; exits `125` if live descendants had to be terminated.
- [scripts/sync-project.sh](../scripts/sync-project.sh) `<project-dir>`: copies `tools/`, `.claude/`, `templates/` (replacing them) and `CLAUDE.md`, `.lab-redact`, `FORMAT.json` into a campaign directory, and writes `tools/TOOLING.json`. Refuses if `<project-dir>/.lab/campaign.lock` is held. Never modifies `candidates/`, `population.json`, `LEDGER.md`, `events.jsonl`, `REPORT.md`, `data/`, or `campaign.toml`.
- [scripts/labeval-install.sh](../scripts/labeval-install.sh): installs a root-owned evaluator and `labeval` sudoers rule; see [Evaluator and label hiding](#evaluator-and-label-hiding).
- [scripts/llm-server.sh](../scripts/llm-server.sh): local Docker `llama.cpp` server helper; see [Pi workers](#pi-workers).
- [tests/acceptance.sh](../tests/acceptance.sh): self-test suite using throwaway directories and no live LLM calls.

## Environment variables

When `lab run` launches a job, the worker receives a copy of `lab`'s environment with `LAB_PRIVATE`, `LAB_ROLE`, and the six Claude paid-route variables removed, plus the job variables below. Contained watchers and `lab-worker` then set `LAB_ROLE=worker`.

### Paths and runtime control

| Variable | Set by | Effect |
| --- | --- | --- |
| `LAB_ROOT` | User | Overrides project root discovery for `tools/lab` and `tools/lab-worker`. |
| `CLAUDE_PROJECT_DIR` | Claude Code | Second fallback for project root discovery; used by `.claude/hooks/`. |
| `LAB_PRIVATE` | User | Base directory for hidden labels. Expands `$LAB_PRIVATE` in `campaign.toml`, used by `lab campaign init` (creates `<dir>/<id>/{search,final}` and `chmod 700` on `LAB_PRIVATE`), and scrubbed from text shown to workers. Stripped from worker environments. |
| `LAB_ROLE` | Watcher / `lab-worker` | Set to `worker` in campaign job sessions; absent in operator sessions. Causes `lab watch start/_run` to refuse, activates worker rules in `guard.sh`, and sets the role in `session_start.sh`. |
| `LAB_WATCH_POLL_SEC` | User | Watcher poll interval in seconds (default `15`). |
| `LAB_HOOK_INPUT` | `guard.sh` (internal) | Passes hook JSON payload to `guard.sh`'s embedded Python script. |
| `HOME` | System | Default location for `~/.claude.json` and `~/.pi/agent`. |

### Worker job environment

Set by `lab run` (and `lab-worker`) for each candidate job or final read.

| Variable | Set by | Effect |
| --- | --- | --- |
| `LAB_CANDIDATE_DIR` | `lab run` / watcher | Absolute path to `candidates/c<NNNN>`. |
| `LAB_JOB` | `lab run` | Path to `<candidate_dir>/job.json`. |
| `LAB_OPERATOR` | `lab run` | `baseline`, `draft`, `improve`, `crossover`, `debug`, or `final` (during the final read). |
| `LAB_TASK` | `lab run` | Resolved `[campaign] task` path. |
| `LAB_TRAIN` | `lab run` | Resolved `[data] train` path. |
| `LAB_SPLIT` | `lab run` | `search` during candidate jobs, `final` during the final read. |
| `LAB_SPLIT_INPUTS` | `lab run` | Resolved inputs path for the active split. |
| `LAB_PREDICTIONS_OUT` | `lab run` | Target predictions path `<candidate_dir>/out/predictions-<split>.json`. |
| `LAB_WORKER_MODEL` | `lab run` / `lab-worker` | Model id for the job (the campaign's `worker_model` for the baseline and the final read, which run no session). |
| `LAB_WORKER_BACKEND` | `lab run` / `lab-worker` | `claude` or `pi`; `tools/lab-worker-pi` forces `pi`. |
| `LAB_WORKER_MAX_TURNS` | `lab run` | `[resources] worker_max_turns`. |
| `LAB_JOB_WALL_CLOCK_SEC` | `lab run` | `[resources] job_wall_clock` in seconds. |
| `CUDA_VISIBLE_DEVICES` | `lab run` | Leased GPU index, or `""` for CPU-only slots. |
| `LAB_WORKER_TAG` | `lab-worker` | Prefix tag (`lab-worker` or `lab-worker-pi`) required by session scripts. |
| `LAB_MODEL` | `lab-worker` | Exported copy of the requested worker model id. |

### Claude Code variables

| Variable | Set by | Effect |
| --- | --- | --- |
| `CLAUDE_CONFIG_DIR` | User | Directory containing `.claude.json` checked for project trust (default `~`). |
| `LAB_PERMISSION_MODE` | User | Value passed to `claude --permission-mode` (default `auto`). |
| `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS` | `lab-session-claude` | Set to `1` to disable Claude Code background tasks in worker sessions. |
| `BASH_DEFAULT_TIMEOUT_MS` | `lab-session-claude` | Set to `LAB_JOB_WALL_CLOCK_SEC * 1000` (at least `1`; default 600 s if unset). |
| `BASH_MAX_TIMEOUT_MS` | `lab-session-claude` | Same value as `BASH_DEFAULT_TIMEOUT_MS`. |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `ANTHROPIC_CUSTOM_HEADERS` | Must be unset | Any set value refuses a new `lab run` and is stripped from worker environments; the first five also cause `lab-worker` jobs to exit `3`. |

### Pi variables

| Variable | Set by | Effect |
| --- | --- | --- |
| `PI_CODING_AGENT_DIR` | User | Directory containing Pi's `models.json` (default `~/.pi/agent`). |
| `PI_OFFLINE` | `lab-session-pi` / `lab_pi.py` | Set to `1` for Pi worker sessions and `pi auth check`. |
| `PI_SKIP_VERSION_CHECK` | `lab-session-pi` / `lab_pi.py` | Set to `1` for Pi worker sessions and `pi auth check`. |
| `LAB_GUARD` | User | Path to the guard script called by `tools/pi/lab-worker.js` (default `<cwd>/.claude/hooks/guard.sh`). |
| `LAB_TOOL_RESULT_MAX_CHARS` | User | Maximum tool-result characters retained by the Pi extension (default `16000`, floor `2000`). |
| `LAB_LENGTH_NUDGES` | User | Number of continuation nudges after an output-length cut in the Pi extension (default `2`). |

### Display, redaction, and helper scripts

| Variable | Set by | Effect |
| --- | --- | --- |
| `NO_COLOR` | User | Disables ANSI colour in `lab campaign status`. |
| `COLORTERM` | Terminal | `truecolor` or `24bit` selects 24-bit colour in `lab campaign status`; otherwise 256-colour is used. |
| `COLUMNS` | Terminal | Terminal width used by `lab campaign status --once`. |
| Names listed in `.lab-redact` | User | Each non-comment line names an environment variable whose value (if `>= 6` characters) is replaced with `[REDACTED]` in `events.jsonl`. |
| `SUDO_USER` | `sudo` | Non-root account granted the sudoers rule by `scripts/labeval-install.sh`. |
| `LLM_SERVER_NAME`, `LLM_SERVER_IMAGE`, `LLM_SERVER_PORT`, `LLM_SERVER_MODELS`, `LLM_SERVER_SPEC`, `LLM_SERVER_EFFORT` | User | Configuration for `scripts/llm-server.sh` (defaults: `labloop-llm`, `ghcr.io/ggml-org/llama.cpp:server-cuda`, `8083`, `~/models/gguf`, unset, unset). |

The acceptance test suite (`tests/acceptance.sh`) and its fixtures additionally read test-only variables: `KEEP`, `TMPDIR`, `FAIL_ON`, `FORGE_FITNESS`, `FORGE_FINAL`, `FAKE_CLAUDE_*`, `FAKE_PI_*`, and `FAKE_SMI`.

## Files written by a campaign

### Project root

| Path | Writer | Contents |
| --- | --- | --- |
| `campaign.toml` | Human / `lab campaign init` | Campaign configuration. |
| `task.md` | Human / `lab campaign init` | Task statement (`[campaign] task`). |
| `eval/score.py`, `eval/baseline.sh` | Human / `lab campaign init` | Evaluator and baseline command. |
| `data/train`, `data/search`, `data/final` | Human | Training data and split inputs (empty dirs created by `init`). |
| `population.json` | `lab run` (atomic replace) | Live campaign state, updated every tick and settlement. |
| `LEDGER.md` | `lab run` | Append/update table of candidates; rows are never deleted. |
| `events.jsonl` | `lab` / `lab log` (append-only, atomic write) | Structured event stream. |
| `REPORT.md` | `lab run` (once at finish) | Final campaign report. |
| `FORMAT.json` | `lab format sync` / `lab campaign init` | Machine format contract (version `2.4`); never edit by hand. |
| `.lab-redact` | Human / repo | Environment variable names to redact from `events.jsonl`. |
| `.gitignore` | Human / `lab campaign init` | `init` ensures `.lab/`, `.venv/`, `*.pt`, `*.pth`, `*.npy`, `__pycache__/` are ignored. |
| `candidates/c<NNNN>/` | `lab run` and worker | One directory per candidate (`c0000`, `c0001`, ...). |
| `tools/TOOLING.json` | `scripts/sync-project.sh` | Tooling provenance stamp (`labloop_commit`, `labloop_dirty`, `tools_sha256`, `synced`). |
| `.claude/settings.json`, `.claude/hooks/*`, `CLAUDE.md` | Repo / `sync-project.sh` | Claude Code permissions, hooks, and session guidance. |
| `.lab/` | `lab` (gitignored) | Runtime state: `lab.lock`, `campaign.lock`, `campaign.stop`, `metric_throttle.json`, `watch/<id>.{json,log,kill}`, `watch/done/`, `sessions/<session_id>.json`. |

### `population.json`

Top-level keys: `format`, `campaign`, `campaign_file`, `campaign_sha256`, `evaluator_sha256`, `status`, `started`, `finished`, `tick`, `seed`, `auth_preflight`, `candidates`, `best`, `settled`, `settled_at_best`, `gpu_seconds`, `stop_reason`, `final`, `claim`, `usage`, `updated_at`, `tooling`, plus `vram_held` (created on demand when GPUs are held back by `min_free_vram_mb`).

- `status`: `running`, `waiting_usage`, `stopping`, or `finished`.
- `claim`: `untested`, `supported`, `not_supported`, or `inconclusive`.
- `auth_preflight`: `checked_at`, `paid_route_env_present`, `ok`, `backends`, `pi` (`{}` when no Pi model is configured), and optional `claude_trust`.
- `usage`: `waiting_seconds`, `waiting_since`, `waiting_reason`, `next_eligible`, `pauses`, `rate_limits`, `deferred`, `hard_kills`, `peak_fraction`, `blocked_until`, `blocked_reason`, `deferred_jobs`.
- `tooling`: `tools_sha256`, `labloop_commit`, `state` (`clean`, `modified`, or `unstamped`), plus optional `labloop_dirty`, `synced`, `changes`.
- `final`: set during the final read to `{candidate, watch, started, score, n, fitness_before, eval_started, ended, error}` or `{candidate: null, score: null, n: null, note: "no evaluated candidate to freeze"}`.

Each candidate entry in `candidates` records: `id`, `operator`, `parents`, `status`, `exec`, `gpu`, `watch`, `launched`, `ended`, `exit_code`, `fitness`, `n`, `fail_reason`, `debugged`, `path`, `session`, `redispatch_of`, `defers`, `eval_started`, plus `usage_kill` when killed by the usage governor.

- Candidate `status`: `queued`, `running`, `evaluated`, `failed`, `deferred`, or `frozen`.
- Candidate `exec`: `completed` (maps to status `evaluated`), `deferred` (maps to `deferred`), or `failed`, `killed`, `invalid` (map to `failed`). `frozen` is set on the best candidate before the final read.
- `session` (parsed from `session.json`): `id`, `turns`, `duration_ms`, `cost_usd`, `subtype`, `is_error`, `api_error_status`, `models`, `output_tokens`, `cache_read_input_tokens`, `rate_limited`, `message`, `reset_at`.

`vram_held` (top-level) and `usage_kill` (per-candidate) are written by `lab run` and omitted from `FORMAT.json`.

### `LEDGER.md`

Columns: `campaign | operator | candidate | status | claim | path | note`. Row `status` is `running`, `done` (evaluated), or the `exec` value (`failed`, `killed`, `invalid`, `deferred`). `note` holds `fitness <x>` or the failure reason (with `|` replaced by `/`).

The `claim` column is left empty on every update.

### `events.jsonl`

Each line is a JSON object `{"format", "ts", "type", "campaign", "candidate", "msg", "data"}` with UTC timestamp `%Y-%m-%dT%H:%M:%SZ`, single-line `msg <= 140` characters, and total line size `<= 4096` bytes.

Event types and feed classes:

| Type | Feed class |
| --- | --- |
| `campaign.start`, `campaign.stop` | `news` |
| `campaign.paused`, `candidate.launch`, `candidate.done`, `candidate.failed`, `note`, `error` | `activity` |
| `metric` | `none` |

Before writing, `lab` recursively redacts token patterns (`sk-...` with at least 8 characters not preceded by an alphanumeric, `AKIA...`, `hf_...`, `gh[pousr]_...`, `github_pat_...`, `bearer <token>`, `xox[abprs]-...`) and literal values of environment variables named in `.lab-redact` (`>= 6` characters).

### `REPORT.md`

Written once when `lab run` finishes. Includes: claim, success threshold and direction, final score (and any error), best candidate on search, baseline search score, settled candidate count with `exec` breakdown, GPU-hours, settled candidates per GPU-hour, fit time recorded by candidates (`train_seconds`, see below; leased non-baseline candidates only) and median lease time outside fitting, GPUs and parallelism and `min_free_vram_mb`, wall clock, stop reason, privilege-separation status and custody caveat, evaluator SHA-256 (16 hex chars), tooling state, auth preflight, `campaign.toml` SHA-256, the full population table, the usage summary table, and the best candidate's `summary.md` (truncated to 4000 characters).

### Candidate directory (`candidates/c<NNNN>/`)

| Path | Writer | Contents |
| --- | --- | --- |
| `config.json` | `lab run` (updated at settlement) | `format`, `candidate`, `campaign`, `campaign_sha256`, `operator`, `parents`, `seed`, `start_time`, `gpu`, `job_wall_clock_sec`, `command`, `argv`, `cwd`, `git_commit` (`git rev-parse --short HEAD` or `"no-git"`), `git_dirty`, `hardware`, `packages`, `agent` (`requested`, `requested_source`, `backend`, `served`, `served_source`), `redispatch_of`, `defers`, and optional `train_seconds`. |
| `job.json` | `lab run` | Structured job card data. |
| `code/` | `lab run` (copied from `parents[0]/code`), then worker | Candidate source code; must contain `run.sh`. Files matching `*.pt`, `*.pth`, `*.ckpt`, `*.safetensors`, `*.bin`, `*.npz`, `*.pkl`, `*.joblib`, `*.h5`, `*.onnx`, and `__pycache__` are excluded when copying from a parent; weights saved under other extensions (such as `.npy` or `.json`) are copied. |
| `out/` | Worker / `code/run.sh` | `predictions-search.json` (required), `predictions-final.json` (written during final read), optional `train_stats.json`. |
| `summary.md` | Worker (fallback stub by `lab-worker` or `lab run`) | What changed, the hypothesis, and what happened. |
| `fitness.json` | `lab eval` / `lab run` only | `{"search": <record>, "final": <record>}`. |
| `fitness.worker*.json` | `lab` | Worker-written `fitness.json` files quarantined before evaluation (numbered up to 99). |
| `session.json` | Session script | Normalised session result object. |
| `session.stderr` | Session script | Captured CLI stderr. |
| `session.stream.jsonl`, `session-pi/` | `lab-session-pi` | Raw Pi JSONL event stream and Pi session directory (Pi only). |

`config.json` provenance captures `hardware` (`platform`, `machine`, `processor`, `hostname`, `cpu_count`, `ram_gb`, and `gpus` from `nvidia-smi`) and `packages` (Python version, executable, and installed versions of `torch`, `transformers`, `numpy`, `scipy`, `pandas`, `datasets`, `jax`, `sklearn`, `scikit-learn`, `accelerate`, `vllm`). Although the RAM lookup has a macOS fallback branch, worker containment requires Linux, so campaign jobs cannot run on macOS.

Training duration (`train_seconds`) is read from `config.json` if set, otherwise from `out/train_stats.json` or `code/train_stats.json` under any of the keys `train_seconds`, `train_sec`, `train_wall_s`, `train_wall_seconds`, or `wall_seconds`.

## Worker contract and guard hooks

### What a worker receives

Each non-baseline job runs `bash -c <[worker] command>` under a contained watcher with `cwd` set to the project root, `LAB_ROLE=worker`, the worker environment variables, `--budget-min ceil(job_wall_clock / 60)`, optional `--stall-min`, and the job kill pattern:

```text
(?im)^(?:\[claude stderr\] |\[pi stderr\] ).*(?:<rate_limit_regex>)
```

With the default session scripts, candidate program output is not prefixed and cannot trigger it.

`job.json` (rendered to markdown by `lab job card`) gives the worker:

- Candidate id, operator, operator instructions, task statement, candidate directory, and candidate seed.
- Contract rules: write only inside the candidate directory; read training data, search inputs, task file, and listed parent directories; write `code/run.sh` and `summary.md`; run `code/run.sh` synchronously in the foreground once to produce `out/predictions-search.json`; persist trained weights inside the candidate directory so the final read can re-run `code/run.sh`; never detach processes or start nested watchers; respect the turn budget.
- Parents (`id`, `path`, `fitness`, `exec`, sanitized `fail_reason` stripped of private paths and secrets and capped at one line / 240 bytes, `summary` up to 1200 chars, `summary_file`).
- Lineage beyond the first parent (up to 4 ancestors, summaries capped at 400 chars).
- Population summary table and best score so far.

Re-dispatch occurs only for usage-window deferrals (not on turn-budget exit); failed candidates may instead receive a `debug` child up to `max_debug_retries`.

### `tools/lab-worker` and session runners

`tools/lab-worker` requires `LAB_CANDIDATE_DIR`, `LAB_JOB`, and `LAB_PREDICTIONS_OUT`. It resolves the harness via `tools/lab_harness.py worker`, renders the job card, runs the harness session script once, and checks the file contract mechanically:

- Exit `0`: `code/run.sh` and `$LAB_PREDICTIONS_OUT` exist and the session exited `0`.
- Exit `2`: contract unmet (missing `code/run.sh`, missing predictions file, or session exited `125` because live detached descendants had to be cleaned up).
- Exit `3`: session failed to start or harness precheck failed.

If `summary.md` is missing or empty after the session, `lab-worker` writes a stub containing up to 3000 characters of the session's final text (and `lab run` writes a facts-only stub if `summary.md` is still missing at settlement).

`tools/lab-session-claude` runs `python3 tools/lab_process.py claude -p <card> --model <id> --max-turns <N> --permission-mode <LAB_PERMISSION_MODE|auto> --output-format json`, writing stdout to `session.json` and teeing stderr to `session.stderr` with the `[claude stderr] ` prefix.

### What a worker must produce

- `code/run.sh`: reads `$LAB_SPLIT_INPUTS` and writes `$LAB_PREDICTIONS_OUT`. Must be re-runnable on the final split using weights saved in the candidate directory.
- `out/predictions-search.json`: generated by running `code/run.sh` once on the search split. `lab` imposes no internal schema on the predictions file; the campaign's evaluator defines the format.
- `summary.md`: plain summary of the hypothesis, change, and outcome.
- Never write `fitness.json`.

The baseline (`[data] baseline`) runs directly as a job without an agent session or kill pattern and must satisfy the same file contract.

### Settlement precedence

When a candidate watch finishes, `lab run` reads `session.json`, checks for forged `fitness.json`, and determines the outcome by first match:

1. Watch entry missing -> `exec = "failed"` (recorded reason `worker exited None`).
2. `fitness.json` already exists before `lab` ran the evaluator -> quarantined as `fitness.worker*.json`, `exec = "invalid"`.
3. Watch status `done` and `out/predictions-search.json` exists -> stamps `eval_started`, saves `population.json`, runs evaluator on `search`:
   - `score` is null -> `exec = "invalid"` (`evaluator: <error>`).
   - `score` is finite -> `exec = "completed"`, `fitness` recorded.
4. Watch killed with reason starting `kill pattern matched:` -> `exec = "deferred"`.
5. Session record has `rate_limited: true` -> `exec = "deferred"`.
6. Watch killed with reason starting `usage_hard` -> `exec = "deferred"`.
7. Watch status `done` without `out/predictions-search.json` -> `exec = "invalid"`.
8. Watch killed for another reason (wall-clock, stall, `campaign stop --now`, manual kill) -> `exec = "killed"`.
9. Watcher recorded `start_error` -> `exec = "failed"`.
10. Exit code `2` -> `exec = "invalid"` (`worker reported the contract unmet (exit 2)`).
11. Otherwise -> `exec = "failed"` (`worker exited <code>`).

### Guard hooks and permissions

`.claude/settings.json` configures:

- **Permissions**: denies `Bash(rm -rf:*)`, `Bash(sudo:*)`, `Bash(chmod 777:*)`, `Read(./.env)`, `Read(./.lab-redact)`. Allows `Bash(tools/lab:*)`, `Bash(./tools/lab:*)`, and `Bash(git status|diff|log|add|commit:*)`.
- **SessionStart**: runs `.claude/hooks/session_start.sh`, which writes `.lab/sessions/<session_id>.json` and prints a worker or operator brief without emitting events.
- **PreToolUse**: runs `.claude/hooks/guard.sh` on `Bash` and on `Write|Edit|MultiEdit|NotebookEdit|Read|Grep|Glob`. (`guard.sh` also handles `LS`, which the Pi extension sends, though `LS` is not listed in Claude Code's matcher.)

`guard.sh` exits `2` and prints `Blocked: ...` when a rule triggers:

- **All sessions (operator and worker)**:
  - Bash: deleting or moving evidence (`candidates/`, `events.jsonl`, `LEDGER.md`, `population.json`, `REPORT.md`) via `rm`, `rmdir`, `shred`, `unlink`, `trash`, `mv`, or `git rm|clean|checkout --|restore`; overwriting or editing machine files (`events.jsonl`, `population.json`, `FORMAT.json`, `fitness.json`, `LEDGER.md`) via redirection, `tee`, `truncate`, `dd`, `cp`, `install`, `mv`, `ln`, `rsync`, `touch`, or `sed -i`/`perl -i`; piping `curl` to `sh`.
  - Write/Edit/MultiEdit/NotebookEdit: any edit to `events.jsonl`, `population.json`, `FORMAT.json`, `fitness.json`, or `LEDGER.md`.
- **Worker sessions only (`LAB_ROLE=worker`)**:
  - Bash: backgrounding or detaching (`run_in_background`, standalone `&`, `nohup`, `setsid`, `disown`, `lab watch start`, `lab watch _run`); privilege escalation (`sudo`, `doas`, `pkexec`, `run0`); commands mentioning `LAB_PRIVATE`, `labels.json`, or `/labels`; writing into any candidate directory other than `LAB_CANDIDATE_DIR`; reading `candidates/<id>` other than `LAB_CANDIDATE_DIR` and parents listed in `job.json` `may_read` (resolved across `cd`, shell variables, globs, brace expansion, and recursive walkers such as `find`, `grep -r`, `ls -R`, `cp -r`, `tar c`, `rg` from a parent directory).
  - Write/Edit: content containing privilege-escalation commands; target paths inside another candidate's directory.
  - Read/Grep/Glob/LS: paths, globs, or recursive searches reaching candidates other than the worker's own and its `may_read` parents.

`guard.sh` is a hook guard, not an OS sandbox. It has no label-path rule for file tools (`Read`, `Grep`, `Glob`, `Write`, `Edit`); the Pi extension adds a label-path check on file tools, whereas for Claude Code OS-level label hiding depends on `[eval] user`.

## Watcher kill conditions

Watch entries live in `.lab/watch/<id>.json` (archived to `.lab/watch/done/` on close) with log file `.lab/watch/<id>.log`. Entry fields: `format`, `id`, `kind` (`"op"`), `candidate_dir`, `name`, `cmd`, `log`, `budget_min`, `stall_min`, `kill_regex`, `started`, `heartbeat`, `pid`, `child_pid`, `status` (`running`, `done`, `failed`, `killed`), `exit_code`, `kill_reason`, `ended`, plus optional `start_error`, `cpu_seconds`, and `cleanup_error`.

Every `LAB_WATCH_POLL_SEC` (default `15` s), the watcher checks four kill conditions in order; the first match kills the job:

1. **Kill file**: `.lab/watch/<id>.kill` exists (created by `lab watch kill`, `lab campaign stop --now`, or the usage governor at `hard`). Default reason: `killed by session request`.
2. **Wall-clock budget**: `now > started + budget_min * 60` (`wall-clock budget N min exceeded`).
3. **Stall**: `stall_min > 0`, the log file mtime is older than `stall_min`, and total CPU time across the child's process tree (`ps -o pid= -g <pid>` and `/proc/<pid>/stat`) has not grown for `stall_min` (`stalled: no new output and no CPU activity in N min`).
4. **Kill regex**: `kill_regex` compiled with `re.compile` (no extra flags added by `lab watch`) matches newly appended log text (partial trailing lines are carried across polls up to 64 KiB) (`kill pattern matched: '<first 80 chars>'`).

Termination behaviour:

- **Normal watchers**: send `SIGTERM` to the child's process group, wait up to 30 seconds, then send `SIGKILL`.
- **Contained watchers (candidate jobs)**: require Linux with `pidfd` and `prctl(PR_SET_CHILD_SUBREAPER)`. On kill or exit, direct children receive `SIGTERM` for 1 second then `SIGKILL`, up to 6 seconds total. If cleanup fails, the entry stays `running` with `cleanup_error`. If a job exits on its own (not killed) with live detached descendants still running, they are cleaned up, the exit code is forced to `2`, and the log records `lab watch: lifecycle violation: live candidate descendants cleaned up`.

If a watcher process dies without finalizing and its heartbeat is older than 120 seconds, `lab watch check` marks the entry `failed` (`watcher process died without finalizing`) and warns if an orphan child process is still alive.

## Usage governor

The governor tracks list-price USD (`total_cost_usd` from `session.json`) across harnesses that draw on a rolling subscription window (`Claude Code`: yes; `Pi`: no; `baseline`: no session). If all models in the campaign use Pi, the budget estimator is off.

### Window state and levels

- `spend`: sum of `cost_usd` for non-baseline, window-drawing, non-running candidates whose end time (or launch time) falls within the last `[usage] window`.
- `running`: count of queued or running non-baseline, window-drawing candidates.
- `reserve_each`: median of all recorded session costs across window-drawing candidates in the campaign (not only those inside the current window) once at least 3 have a recorded cost; otherwise `[usage] session_cost`.
- `reserved`: `reserve_each * running`.
- `fraction`: `(spend + reserved) / window_budget` when `window_budget` is set.

Levels evaluated in order:

1. `hard`: `window_budget` is set and `fraction >= hard`.
2. `soft`: `window_budget` is set and either `fraction >= soft` or admitting one more session would reach `hard` (`(spend + reserved + reserve_each) / window_budget >= hard`).
3. `blocked`: neither `hard` nor `soft` applies (or `window_budget` is unset) and `blocked_until` (from rate-limit detection) is in the future.
4. `ok`: otherwise.

Without `window_budget`, only `blocked` and `ok` occur. `next_eligible` is the earliest time enough spend ages out of the rolling window to drop below `min(soft * window_budget, hard * window_budget - reserve_each)`, or `now + window` otherwise.

### Actions and deferrals

- Whenever the level is not `ok`, `lab run` dispatches no new jobs. If the campaign was `running`, status changes to `waiting_usage`, `pauses` increments, a `campaign.paused` event is emitted, and `waiting_seconds` accumulates until the level returns to `ok` (which restores `running` and emits a `note` event).
- At level `hard`, every running window-drawing non-baseline job with a watch receives `lab watch kill --reason "usage_hard: ..."` once (`usage_kill` set, `hard_kills` incremented). `peak_fraction` records the highest fraction reached.
- A session counts as `rate_limited` when it did not succeed (`subtype == "success"`, not `is_error`, no `api_error_status`) and its session text (`result`, `subtype`, `api_error_status`, `terminal_reason`, `error`) plus the last 4000 characters of `session.stderr` match `rate_limit_regex` (case-insensitively). Reset time is parsed from an ISO timestamp after `resets`, a relative duration (`resets in 2h 15m`), or a local clock time (`resets 3pm` / `resets at 14:30`, advancing to tomorrow if already past); if none is parsed, `blocked_until` uses `now + retry`. `blocked_until` never moves backward.
- A candidate killed by `usage_hard`, killed by the rate-limit kill pattern, or marked `rate_limited` settles with `exec = "deferred"` and `status = "deferred"`. It does not count toward `settled` and is never debugged. If `defers < max_defers`, `{operator, parents, from, defers: defers + 1, reason}` is appended to `usage.deferred_jobs` and re-dispatched as a new candidate with `redispatch_of`. Once `defers` reaches `max_defers`, the job is dropped.

Calibrate `window_budget` from the list-price USD reported by `lab campaign usage` on a prior run; the unit is list-price USD, not tokens or plan percentage.

## Evaluator and label hiding

### Invocation and output contract

`lab` runs the evaluator with `cwd` set to the project root, stdin closed, and timeout `[eval] timeout`:

- Without `[eval] user`: `[sys.executable] <evaluator> <predictions> <labels_dir>` (`sys.executable` is prepended when `<evaluator>` ends in `.py`).
- With `[eval] user`: makes the candidate directory world-readable (`o+r` on files, `o+rx` on directories, leaving symlinks untouched), then runs `sudo -n -u <user> ...`.

The evaluator must exit `0` and print either a JSON object `{"score": <number>, "n": <int>}` (`n` optional) or a bare number on the last line of stdout. The score must be finite. Non-zero exit records the last 500 characters of stderr (or `exit N`); missing or non-finite scores record an error in `fitness.json`.

Each split record in `fitness.json` stores `split`, `ts`, `evaluator` (relative path), `evaluator_sha256`, `privilege_separation` (bool), `score`, `n`, and optional `error`. Evaluation is idempotent per split.

### Frozen evaluator hash

At campaign start, `lab run` hashes every file in the evaluator's directory (relative paths and file bytes, excluding `__pycache__` and `.pyc`), or the entry file alone if the evaluator sits directly in the project root. Before every evaluation, `lab` recomputes the hash and compares it with `evaluator_sha256`. A mismatch aborts `lab run` as a tooling error and leaves the candidate unsettled.

### Label hiding and `scripts/labeval-install.sh`

Without `[eval] user`, labels are separated only by convention (`LAB_PRIVATE` is stripped from worker environments, label paths are scrubbed from `fail_reason`, and `guard.sh` blocks label mentions in Bash). `REPORT.md` states `OFF — labels were readable to the evaluator user only by convention`.

With `[eval] user` set, `lab` checks evaluator custody: the evaluator and every parent directory must be owned by root (`uid == 0`) and not group- or world-writable (`mode & 0o022 == 0`). If custody fails, `lab campaign check` warns and `REPORT.md` records that separation held only against a careless worker, not a determined one.

A human administrator can install a root-owned evaluator with [scripts/labeval-install.sh](../scripts/labeval-install.sh) (never run by `lab`; see [labeval.md](labeval.md)):

```sh
sudo bash scripts/labeval-install.sh <campaign-id> <evaluator> [helper ...] \
  [--labels DIR] [--docker IMAGE@sha256:...] [--drop-general-line]
```

The script requires root and a non-root `SUDO_USER`, creates the system user `labeval` if absent (and removes it from the `docker` group), installs root-owned copies under `/opt/labloop-eval/<id>/` with wrapper `/opt/labloop-eval/<id>/evaluate` (`python3 -E -s` for `.py` evaluators), writes and validates `/etc/sudoers.d/labloop-eval-<id>`, optionally copies `DIR/search` and `DIR/final` to `/srv/labloop-private/<id>/` (`labeval:labeval`, mode `700`), and optionally moves a general `NOPASSWD: /usr/bin/python3` rule at `/etc/sudoers.d/labloop-eval` to `/root/labloop-eval-backup/` (`--drop-general-line`). With `--docker` (digest-pinned `name@sha256:...`), it also installs `/opt/labloop-eval/<id>/sandbox` and a sudoers line allowing `labeval` to invoke it; nothing in `tools/` calls `sandbox`, which is provided for evaluators that need to execute candidate code inside a container.

### Forged-fitness quarantine

- **At settlement**: if `fitness.json` exists before `lab` stamped `eval_started`, `lab` renames it to `fitness.worker.json` (or `fitness.worker2.json` ... up to `99`) and marks the candidate `invalid`.
- **At the final read**: `lab` snapshots `fitness.json` before running `code/run.sh` and compares afterwards (including symlink checks). If changed, `lab` quarantines the file, restores its prior search record, skips evaluating the final split, and sets the claim to `inconclusive`.

## Scheduler

### Decision order

On each dispatch slot, `choose_job(cfg, pop, rng)` selects the next job in this exact order:

1. **Baseline**: if no candidate with operator `baseline` exists yet, return `("baseline", [], None)`. A queued or running baseline counts as existing, so with `max_parallel_jobs >= 2` an opening draft can launch in the same tick before the baseline settles.
2. **Deferred jobs**: while `pop.usage.deferred_jobs` is non-empty, pop the first entry. If all of its parents still exist in `pop.candidates`, return `(operator, parents, origin)`; otherwise discard it and continue.
3. **Debug**: scan candidates in id order where `status == "failed"`, `debugged` is false, and `operator != "baseline"`. Count `debug` ancestors along `parents[0]`. If `depth < max_debug_retries`, set `debugged = true` and return `("debug", [id], None)`; otherwise set `debugged = true` and continue. Deferred candidates have `status == "deferred"` and are never debugged.
4. **Opening drafts**: count candidates with `operator == "draft"` and no `redispatch_of` (all statuses). If fewer than `initial_drafts`, return `("draft", [], None)` when queued/running drafts `< max_parallel_jobs`, else return `None`.
5. **Rescue draft**: if no evaluated non-baseline candidate exists, return `None` if any candidate is queued or running, else return `("draft", [], None)`.
6. **Random draft**: if `draft_p > 0` and `rng.random() < draft_p`, return `("draft", [], None)`. When `draft_p == 0`, no random number is consumed.
7. **Crossover**: if at least two candidates are in the evaluated pool (`status == "evaluated"` with non-null fitness; the baseline counts) and `rng.random() < crossover_p`, pick two distinct parents via `rank_select` and return `("crossover", [a, b], None)`.
8. **Improve**: pick one parent from the evaluated pool via `rank_select` and return `("improve", [p], None)`.

`pick_job` wraps `choose_job`: for `improve` and `crossover` (not `baseline`, `draft`, `debug`, or deferred re-dispatches), if `(operator, parents)` duplicates a currently queued or running job, it re-samples up to 8 additional times before accepting the duplicate.

Each tick creates `rng = random.Random(f"{campaign}:{seed}:{tick}")` shared across dispatches in that tick. Child code is copied from `parents[0]/code` only (excluding weights); for `crossover`, `parents[1]` is added to `may_read`.

### Rank selection and best candidate

`rank_select` sorts the evaluated pool by fitness (descending when `higher_is_better` is true, ascending otherwise; ties preserve population order). For a pool of size `n`, rank `i` (`0` = best) receives weight:

```text
w(i) = exp(-(i / max(1, n - 1)) / temperature)
```

Rank `0` has weight `1` and rank `n - 1` has weight `exp(-1 / temperature)`. Parents are drawn without replacement using `rng.choices`.

The campaign's `best` candidate updates only on strict improvement (`>` when `higher_is_better`, `<` otherwise), so ties keep the earlier candidate. The baseline `c0000` is eligible to be `best`.

## Stop conditions, final read and claim

### Stop conditions

Every tick while status is `running` or `waiting_usage`, `lab run` checks stop conditions in this order:

1. `.lab/campaign.stop` exists -> `stopped by \`lab campaign stop\``
2. `max_candidates` set and `settled >= max_candidates` -> `max_candidates N reached`
3. `no_improvement_for` set, a best candidate exists, and `settled - settled_at_best >= no_improvement_for` -> `no improvement in N settled candidates`
4. `wall_clock` set and elapsed seconds since `started >= wall_clock` -> `wall clock Ns reached`
5. `gpu_hours_total > 0` and `gpu_seconds / 3600 >= gpu_hours_total` -> `gpu_hours_total X reached`

`settled` counts candidates that finished as `evaluated`, `failed`, `killed`, or `invalid` (including `baseline`), and excludes `deferred`. The first matching condition sets `status = "stopping"` and `stop_reason`. Running jobs are allowed to finish unless `lab campaign stop --now` was requested.

### Final read

Once `status == "stopping"` and no candidate is queued or running, `lab run` executes the final read once:

1. Selects `pop.best` (baseline eligible). If no evaluated candidate exists, sets `final = {candidate: null, score: null, n: null, note: "no evaluated candidate to freeze"}` and `claim = "inconclusive"`.
2. Marks the chosen candidate `status = "frozen"`.
3. Runs `cd <candidate_dir> && bash code/run.sh` once under a watcher (`--op final-<cid>`, `--budget-min ceil(job_wall_clock / 60)`, no `--stall-min`, no `--kill-regex`) with `LAB_OPERATOR=final`, `LAB_SPLIT=final`, `LAB_SPLIT_INPUTS=<final inputs>`, and `LAB_PREDICTIONS_OUT=<candidate_dir>/out/predictions-final.json`. Because `code/run.sh` runs again on the final split, the candidate must reuse its persisted weights.
4. Verifies `fitness.json` was not modified during the final run.
5. Runs the evaluator once on `<candidate_dir>/out/predictions-final.json` against `[data.final] labels`.

Each step is saved to `population.json` (`final`) so an interrupted final read can resume without re-reading an already settled final score or error. `lab eval --split final` is always refused.

### Claim

| Condition | `claim` |
| --- | --- |
| Campaign not yet finished | `untested` |
| No evaluated candidate, final run failed, evaluator error, or forged `fitness.json` | `inconclusive` |
| `higher_is_better = true` and `final_score >= success_threshold` | `supported` |
| `higher_is_better = false` and `final_score <= success_threshold` | `supported` |
| Final score recorded but fails the threshold comparison | `not_supported` |

Equality with `success_threshold` counts as `supported`. After computing the claim, `lab run` sets `status = "finished"`, records `finished`, writes `REPORT.md`, and emits `campaign.stop`.
