# acceptance_core.sh — sourced by acceptance_campaign.sh. No LLM involved.
#
# lab refuses what it does not know rather than ignoring it: a campaign.toml key or
# table it does not know is refused by `lab campaign check` with a line naming it, and an
# unknown subcommand is an error, never a silent no-op. Then the finished toy
# campaign's records are read back: every job card inlines its parents' summaries, an
# older format 2.0 job.json still renders, and `lab validate` and `lab format sync` agree.
#
# Expects the helpers (ok/bad/assert_*), $LAB2 and the finished toy campaign from
# acceptance_campaign.sh, in its campaign directory.

# refused_by_name <file> <text>: campaign check fails on <file> with a line containing <text>
refused_by_name() {
  ! "$LAB2" campaign check "$1" >"$1.out" 2>&1 && grep -qF -- "$2" "$1.out"
}
python3 - <<'EOF'
s = open("campaign.toml").read()
open("unknown-key.toml", "w").write(s.replace("seed = 7\n", "seed = 7\nnonesuch = true\n", 1))
open("unknown-table.toml", "w").write(s + '\n[nonesuch.x]\noperators = ["draft"]\n')
EOF
assert_ok   "campaign check refuses a [selection] key it does not know, naming it" \
            refused_by_name unknown-key.toml "unknown key [selection] nonesuch"
assert_ok   "campaign check refuses a table it does not know, naming it" \
            refused_by_name unknown-table.toml "unknown table [nonesuch]"
rm -f unknown-key.toml unknown-table.toml unknown-key.toml.out unknown-table.toml.out
assert_fail "lab refuses a subcommand it does not know" timeout 10 "$LAB2" nonesuch

# --- the finished campaign's records ------------------------------------------
assert_ok   "every job inlines its parents' summaries" python3 -c "
import glob,json
for f in sorted(glob.glob('candidates/*/job.json')):
    j=json.load(open(f))
    for p in j['parents']:
        assert isinstance(p['summary'], str) and p['summary'], (f, p['id'])"
assert_ok   "every job card renders" bash -c 'for d in candidates/c*; do "$0" job card "$d" >/dev/null || exit 1; done' "$LAB2"
_old_card="$(mktemp -d "${TMPDIR:-/tmp}/labloop-old-card.XXXXXX")"
python3 -c "
import json,os
os.makedirs('candidates/old-format-fixture', exist_ok=True)
job={'candidate':'c0001','operator':'improve',
     'instructions':'Improve on the parent.','task_file':'tests/fixtures/campaign/task.md',
     'candidate_dir':'candidates/old-format-fixture','seed':4242,
     'parents':[{'id':'c0000','path':'candidates/c0000','fitness':-8533.0,'exec':'completed',
                 'fail_reason':None,
                 'summary':'a format 2.0 job card inlined the parent summary right here'}],
     'lineage':[{'id':'c0000','operator':'baseline','fitness':-8533.0,'summary':'the baseline'}],
     'population':[{'id':'c0000','operator':'baseline','status':'evaluated','fitness':-8533.0}],
     'best':'c0000',
     'contract':{'write':'code/run.sh and summary.md','run':'code/run.sh once',
                 'inherited':\"the parent's code/\",'final':'lab re-runs code/run.sh later',
                 'predictions':'out/predictions-search.json',
                 'may_write':'candidates/old-format-fixture','may_read':['data/train','data/search'],
                 'max_turns':40}}
json.dump(job, open('candidates/old-format-fixture/job.json','w'), indent=2)"
assert_ok   "a format 2.0 job.json still renders"             "$LAB2" job card candidates/old-format-fixture
"$LAB2" job card candidates/old-format-fixture > "$_old_card/jobcard.txt" 2>/dev/null
assert_grep "the old job card lists its parents"              "## Parents" "$_old_card/jobcard.txt"
assert_grep "the old job card inlines the parent summary" \
            "a format 2.0 job card inlined the parent summary right here" "$_old_card/jobcard.txt"
rm -rf candidates/old-format-fixture "$_old_card"
_sums="$(sha256sum population.json candidates/*/job.json)"
assert_ok   "format sync publishes FORMAT.json for the finished campaign" "$LAB2" format sync
assert_eq   "format sync leaves the population and the job cards untouched" \
            "$(sha256sum population.json candidates/*/job.json)" "$_sums"
assert_ok   "lab validate passes on the finished campaign"    "$LAB2" validate
rm -f FORMAT.json
