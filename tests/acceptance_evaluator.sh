# acceptance_evaluator.sh — sourced by acceptance.sh. No LLM involved.
#
# The evaluator's identity and the tooling's: an evaluator in a directory of its own is
# frozen with every file there, so a changed module it imports is refused; a campaign
# frozen on the entry file alone (before the directory hash) keeps that check; and the
# copy of tools/ a campaign ran is part of its records, stamped by sync-project.sh or not.
#
# Expects the helpers (ok/bad/assert_*) and $SRC from acceptance.sh.

section "J. The evaluator's directory and the tooling a campaign ran — scripted worker, no LLM"

WORKJ="$(mktemp -d "${TMPDIR:-/tmp}/labloop-evaluator.XXXXXX")"
PRIVJ="$(mktemp -d "${TMPDIR:-/tmp}/labloop-evaluator-private.XXXXXX")"
_saved_root_j="$LAB_ROOT"
export LAB_PRIVATE="$PRIVJ" LAB_WATCH_POLL_SEC=1
unset FAIL_ON
pj() { python3 -c "import json,sys;p=json.load(open('population.json'));print(eval(sys.argv[1]))" "$1"; }

cp -R "$SRC/tools" "$SRC/templates" "$SRC/.claude" "$WORKJ/"
mkdir -p "$WORKJ/tests" && cp -R "$SRC/tests/fixtures" "$WORKJ/tests/"
cp "$SRC/.lab-redact" "$SRC/.gitignore" "$WORKJ/"
(cd "$WORKJ" && git init -q . && git add -A && git -c user.email=a@b -c user.name=t commit -qm init)
python3 "$WORKJ/tests/fixtures/campaign/make_data.py" "$WORKJ" "$PRIVJ" >/dev/null
cd "$WORKJ" || return 1
export LAB_ROOT="$WORKJ"
LABJ="$WORKJ/tools/lab"
# an evaluator in a directory of its own, with a module beside it
cat > campaign.toml <<'EOF'
[campaign]
id   = "acc-evaluator"
task = "tests/fixtures/campaign/task.md"

[data]
train     = "data/train"
evaluator = "eval/eval_mse.py"
baseline  = "bash tests/fixtures/campaign/baseline.sh"
[data.search]
inputs = "data/search"
labels = "$LAB_PRIVATE/search"
[data.final]
inputs = "data/final"
labels = "$LAB_PRIVATE/final"

[resources]
gpus = []
max_parallel_jobs = 1
job_wall_clock = "2m"

[worker]
command = "bash tests/fixtures/campaign/worker.sh"

[selection]
temperature = 0.01
crossover_p = 0.0
max_debug_retries = 1
seed = 7
initial_drafts = 3

[stop]
max_candidates = 5

[report]
success_threshold = 0.0
higher_is_better = true
EOF
mkdir -p eval && cp tests/fixtures/campaign/eval_mse.py eval/ && echo "# imported by the evaluator" > eval/helper.py
assert_ok   "the campaign runs to completion" timeout 300 "$LABJ" run --poll-sec 1

# --- the evaluator's directory is its identity -------------------------------------------
_dirsha=$(pj "p['evaluator_sha256']")
[ "$_dirsha" != "$(sha256sum eval/eval_mse.py | cut -d' ' -f1)" ] \
  && ok "the frozen hash is not the entry file's alone" || bad "the frozen hash is the entry file's alone"
# an evaluation is final once recorded, so the checks below evaluate a candidate without a record
_unscored() { rm -f candidates/c0004/fitness.json; }
_unscored
echo "# changed after the start" >> eval/helper.py
assert_fail "a changed module beside the evaluator is refused" "$LABJ" eval candidates/c0004
assert_ok   "and the refusal says so" bash -c '"$0" eval candidates/c0004 2>&1 | grep -q "changed since the campaign started"' "$LABJ"
echo "# imported by the evaluator" > eval/helper.py
mkdir -p eval/__pycache__ && echo junk > eval/__pycache__/helper.cpython-312.pyc
assert_ok   "restored, with a bytecode cache beside it, it evaluates again" "$LABJ" eval candidates/c0004

# --- a campaign frozen before the directory hash keeps its entry-file check ----------------
python3 - <<'EOF'
import hashlib, json, pathlib, subprocess
# rewrite the frozen hash to the entry file's sha256, as an older campaign recorded it;
# population.json has one writer, so this goes through a copy of the project's records
p = pathlib.Path("population.json"); pop = json.loads(p.read_text())
pop["evaluator_sha256"] = hashlib.sha256(pathlib.Path("eval/eval_mse.py").read_bytes()).hexdigest()
p.write_text(json.dumps(pop, indent=1))
EOF
_unscored
assert_ok   "a population frozen on the entry file still evaluates" "$LABJ" eval candidates/c0004
echo "# changed" >> eval/eval_mse.py
_unscored
assert_fail "and still refuses a changed entry file" "$LABJ" eval candidates/c0004

# --- the tools a campaign ran are part of its records -------------------------------------
assert_eq   "a hand-made copy of the tools is recorded as unstamped" "$(pj "p['tooling']['state']")" unstamped
assert_grep "REPORT names the tooling" "| tooling | labloop" REPORT.md
_tid() { (cd "$1/tools" && python3 -c "import lab_campaign as C; t=C.tooling_identity(); print(t['state'], bool(t['labloop_commit']))"); }
WORKJ2="$(mktemp -d "${TMPDIR:-/tmp}/labloop-stamp.XXXXXX")"
assert_ok   "sync-project.sh stamps the copy it makes" bash "$SRC/scripts/sync-project.sh" "$WORKJ2"
assert_file "the stamp is beside the tools" "$WORKJ2/tools/TOOLING.json"
assert_eq   "a synced copy is clean and names its labloop commit" "$(_tid "$WORKJ2")" "clean True"
mkdir -p "$WORKJ2/tools/__pycache__" && echo junk > "$WORKJ2/tools/__pycache__/x.pyc"
assert_eq   "a bytecode cache does not make it modified" "$(_tid "$WORKJ2")" "clean True"
echo "# a local patch" >> "$WORKJ2/tools/lab_status.py"
assert_eq   "a patched copy is modified" "$(_tid "$WORKJ2")" "modified True"
rm -rf "$WORKJ2"

cd "$WORK" || return 1
export LAB_ROOT="$_saved_root_j"
unset LAB_PRIVATE LAB_WATCH_POLL_SEC
if [ "${KEEP:-0}" = "1" ]; then echo "kept: $WORKJ $PRIVJ"; else rm -rf "$WORKJ" "$PRIVJ"; fi
