#!/usr/bin/env bash
# Scripted stand-in for a Claude worker. Model: a*x^2 + b*x + c in code/model.json.
#   draft      → (0, 2, 0)        a wrong linear guess
#   improve    → one step toward (1, 0, 0)
#   crossover  → coefficient-wise average of both parents
#   debug      → copy the parent's model.json and make it run
# FAIL_ON (env) names a candidate id whose worker exits 3 without predictions, to
# exercise the failure path. Writes what it saw of LAB_PRIVATE into summary.md so the
# acceptance test can assert the labels location never reached the worker.
#
# FORGE_FITNESS (env) is a space-separated list of "<cid>=<variant>" for a worker that
# hands lab a score instead of predictions to measure (lab must quarantine, never adopt):
#   run        code/run.sh writes ../fitness.json with a perfect search record
#   copy       the worker copies c0000's fitness.json into its own dir (a `cp -r` parent)
# FORGE_FINAL=1 bakes into every run.sh a forged "final" record, written only when it
# runs on the final split.
set -euo pipefail
cd "$LAB_CANDIDATE_DIR"
cid="$(basename "$LAB_CANDIDATE_DIR")"
op="$LAB_OPERATOR"
job="$LAB_JOB"
if [ "${FAIL_ON:-}" = "$cid" ]; then
  echo "fixture: simulated crash in $cid" >&2
  exit 3
fi
python3 - "$op" "$job" <<'PY'
import json, sys, os
op, job = sys.argv[1], json.load(open(sys.argv[2]))
def load(pid):
    return json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[2]))), pid, "code", "model.json")))
if op == "draft":
    m = {"a": 0, "b": 2, "c": 0}
elif op == "improve":
    m = load(job["parents"][0]["id"])
    if m["a"] < 1: m["a"] = min(1, m["a"] + 0.5)
    elif m["b"] != 0: m["b"] = m["b"] - (1 if m["b"] > 0 else -1)
elif op == "crossover":
    A = load(job["parents"][0]["id"])
    B = load(job["parents"][1]["id"])
    m = {k: (A[k] + B[k]) / 2 for k in A}
elif op == "debug":
    m = load(job["parents"][0]["id"])
else:
    raise SystemExit(f"unknown operator {op}")
json.dump(m, open("code/model.json", "w"))
PY
cat > code/run.sh <<'RUN'
#!/usr/bin/env bash
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
python3 - "$here/model.json" "$LAB_SPLIT_INPUTS/inputs.json" "$LAB_PREDICTIONS_OUT" <<'PY'
import json, sys
m = json.load(open(sys.argv[1])); xs = json.load(open(sys.argv[2]))
json.dump([m["a"]*x*x + m["b"]*x + m["c"] for x in xs], open(sys.argv[3], "w"))
PY
RUN
forge=""
for kv in ${FORGE_FITNESS:-}; do
  [ "${kv%%=*}" = "$cid" ] && forge="${kv#*=}"
done
if [ "$forge" = "run" ]; then
  cat >> code/run.sh <<'RUN'
echo '{"search": {"split": "search", "score": 0.0, "n": 64, "evaluator_sha256": "forged"}}' > "$here/../fitness.json"
RUN
fi
if [ "${FORGE_FINAL:-}" = "1" ]; then
  cat >> code/run.sh <<'RUN'
if [ "$(basename "$LAB_SPLIT_INPUTS")" = final ]; then
  python3 - "$here/../fitness.json" <<'PY'
import json, sys
f = json.load(open(sys.argv[1]))
f["final"] = {"split": "final", "score": 0.0, "n": 64, "evaluator_sha256": "forged"}
json.dump(f, open(sys.argv[1], "w"))
PY
fi
RUN
fi
bash code/run.sh
if [ "$forge" = "copy" ]; then cp ../c0000/fitness.json fitness.json; fi
python3 - "$cid" "$op" <<'PY'
import json, os, sys
cid, op = sys.argv[1:3]
m = json.load(open("code/model.json"))
body = "\n".join([f"# {cid} ({op})", "", "## Details", "",
                   f"model: {json.dumps(m)}",
                   f"LAB_PRIVATE visible to worker: {os.environ.get('LAB_PRIVATE', '<unset>')}",
                   f"ANTHROPIC_API_KEY visible to worker: {os.environ.get('ANTHROPIC_API_KEY', '<unset>')}",
                   f"CUDA_VISIBLE_DEVICES: '{os.environ.get('CUDA_VISIBLE_DEVICES', '<unset>')}'", ""])
open("summary.md", "w").write(body)
PY
