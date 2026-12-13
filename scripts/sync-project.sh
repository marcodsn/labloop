#!/usr/bin/env bash
# sync-project.sh <project-dir> — refresh a campaign project's copy of the labloop
# tooling (tools/, .claude/, templates/, CLAUDE.md, .lab-redact, FORMAT.json) from this repo.
# Evidence (candidates/, population.json, LEDGER.md, events.jsonl, REPORT.md), data and
# campaign.toml are never touched. Run it before a campaign, never during one: a
# running `lab run` must keep the tools it started with.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DST="${1:?usage: sync-project.sh <project-dir>}"
[ -d "$DST" ] || { echo "no such dir: $DST" >&2; exit 1; }
if [ -e "$DST/.lab/campaign.lock" ] && command -v flock >/dev/null 2>&1 \
   && ! flock -n "$DST/.lab/campaign.lock" true 2>/dev/null; then
  echo "refusing: a lab run holds $DST/.lab/campaign.lock" >&2; exit 1
fi
for d in tools .claude templates; do
  rm -rf "$DST/$d.sync-new"
  cp -R "$SRC/$d" "$DST/$d.sync-new"
  # agent worktrees under .claude/ are this repo's scratch, not tooling: they would carry
  # embedded git repos into every project
  rm -rf "$DST/$d.sync-new/worktrees"
  rm -rf "$DST/$d.sync-old"
  [ -e "$DST/$d" ] && mv "$DST/$d" "$DST/$d.sync-old"
  mv "$DST/$d.sync-new" "$DST/$d"
  rm -rf "$DST/$d.sync-old"
done
# FORMAT.json is generated from the tools (`lab format sync`); a project must carry the
# contract of the tools it runs, so it is copied with them
cp "$SRC/CLAUDE.md" "$SRC/.lab-redact" "$SRC/FORMAT.json" "$DST/"
rev="$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo unknown)"
# the stamp: which labloop these tools are, and their hash as copied. `lab run` records it in
# population.json and marks a copy that was patched afterwards as modified.
dirty=false; [ -n "$(git -C "$SRC" status --porcelain -- tools 2>/dev/null)" ] && dirty=true
python3 - "$DST/tools" "$rev" "$dirty" <<'PY'
import datetime, json, sys
sys.path.insert(0, sys.argv[1])
import lab_campaign as C
json.dump({"labloop_commit": sys.argv[2], "labloop_dirty": sys.argv[3] == "true",
           "tools_sha256": C.tools_sha256(), "synced": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
          open(f"{sys.argv[1]}/TOOLING.json", "w"), indent=1)
PY
echo "synced tools/ .claude/ templates/ CLAUDE.md .lab-redact FORMAT.json into $DST from labloop $rev"
