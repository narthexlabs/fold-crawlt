#!/usr/bin/env bash
# Refresh one state group's parish sites: calendars, Mass-times pages and home page of sites already read ok, longest ago first
# (ingest/us/sites/run_state.py refresh). Runs in the sites matrix job (job=refresh): same runner cache, same concurrency group
# as the crawl, so no host is read by two jobs.
#   STATES='NY' bash scripts/us/refresh_chunk.sh [minutes]
# Works in slices of 25 minutes; each slice is committed (one commit per diocese) and pushed, so a cut job keeps what it did.
set -u
cd "$(git rev-parse --show-toplevel)"
RMIN="${1:-60}"
: "${STATES:?set STATES to the matrix group, e.g. STATES=NY}"
RAWD=data/raw/us/sites
TRAILER=$'\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\nClaude-Session: https://claude.ai/code/session_01F7aytnYU6g442TAMRT7M4m'
REPORT="data/real/us/refresh/sites-${STATES//,/-}.json"
END=$(( $(date +%s) + RMIN * 60 ))
rc=0
git pull --rebase --autostash -q origin main || true
while :; do
  LEFT=$(( (END - $(date +%s)) / 60 ))
  [ "$LEFT" -ge 4 ] || break
  CH=$(( LEFT < 25 ? LEFT : 25 ))
  rm -f "$RAWD/_last_touched.json"
  timeout $(( CH * 60 + 900 )) python3 -I -u ingest/us/sites/run_state.py refresh --state "$STATES" --minutes "$CH" --workers "${WORKERS:-128}"
  rc=$?
  [ "$rc" = 3 ] && break
  for d in $( [ -f "$RAWD/_last_touched.json" ] && python3 -c "import json;print(' '.join(json.load(open('$RAWD/_last_touched.json'))))" ); do
    git add "data/real/us/sites/$d/" && git commit -q -m "US parish sites: refresh, $d$TRAILER" 2>/dev/null
  done
  if [ "$rc" != 0 ]; then       # crashed or cut: keep the records already written, then stop
    git add data/real/us/sites && git commit -q -m "US parish sites: refresh, partial slice ($STATES)$TRAILER" 2>/dev/null
  fi
  git add data/real/us/refresh 2>/dev/null && git commit -q -m "US parish sites: refresh report $STATES$TRAILER" 2>/dev/null
  bash scripts/push_main.sh || exit 1
  [ "$rc" = 0 ] || break
  [ "$(python3 -c "import json;print(json.load(open('$REPORT'))['runs'][-1]['sites_left'])")" = 0 ] && break
done
[ -f "$REPORT" ] && [ -n "${GITHUB_STEP_SUMMARY:-}" ] && python3 -c "import json;print('REFRESH $STATES', json.dumps(json.load(open('$REPORT'))['runs'][-1]))" >> "$GITHUB_STEP_SUMMARY"
exit $rc
