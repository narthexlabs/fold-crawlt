#!/usr/bin/env bash
# Push this clone's commits to origin/main while up to 20 other jobs push to the same branch: rebase, push, wait 5-60 s,
# up to 15 tries. (2026-12-22: the single-host jobs tried once or twice and a round failed on "cannot lock ref" / "fetch
# first", which is only another job pushing in the same second.) Each job commits its own folder, so -X theirs keeps ours.
set -u
for i in $(seq 1 15); do
  git pull --rebase -X theirs --autostash -q origin main || { git rebase --abort 2>/dev/null || true; }
  git push -q origin HEAD:main && exit 0
  echo "push $i rejected (another job pushed first); retrying"
  sleep $(( 5 + RANDOM % 56 ))
done
echo "::error::commits did not reach origin/main after 15 tries"
exit 1
