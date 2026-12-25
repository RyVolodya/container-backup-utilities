#!/usr/bin/env bash
# Isolated CI Docker host only, with CBU started and logged in.
set -euo pipefail
base=http://127.0.0.1:8090/api
cookie=/tmp/cbu.cookies
name=cbu-ci-schedule
sid=''
cleanup() {
  if [[ -n "$sid" ]]; then
    curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -H 'Content-Type: application/json' -d '{}' "$base/schedules/$sid/delete" >/dev/null 2>&1 || true
  fi
  docker rm -f "$name" cbu-ci-live-a cbu-ci-live-b >/dev/null 2>&1 || true
}
trap cleanup EXIT
get() { curl -fsS -b "$cookie" "$base/$1"; }
post() { curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -H 'Content-Type: application/json' -d "$2" "$base/$1"; }

# PID 1 must explicitly handle SIGTERM. A bare sleep as PID 1 can ignore
# Docker's stop signal and be killed with exit code 137, correctly causing
# a consistent backup to fail. Use the same graceful fixture as other smoke tests.
docker run -d --name "$name" alpine:3.20 sh -c 'trap "exit 0" TERM; echo scheduled-data >/data.txt; while :; do sleep 1 & wait $!; done'
# Wait until the fixture has written its data (the TERM handler is installed first).
for attempt in $(seq 1 30); do
  if docker exec "$name" grep -qx scheduled-data /data.txt 2>/dev/null; then break; fi
  sleep 1
done
docker exec "$name" grep -qx scheduled-data /data.txt
cid=$(docker inspect --format '{{.Id}}' "$name")
get schedules/targets | jq -e --arg n "$name" '.containers[] | select(.name==$n)'
manual=$(post "backups" "$(jq -nc --arg id "$cid" '{container_id:$id,mode:"consistent",confirmed:true}')" | jq -er '.id')
for i in $(seq 1 120); do
  job=$(get backups | jq -c --arg id "$manual" '.items[] | select(.id==$id)')
  [[ $(jq -r '.status' <<< "$job") != failed ]] || { echo "$job"; exit 1; }
  if [[ $(jq -r '.status' <<< "$job") == completed ]]; then break; fi
  sleep 3
done
jq -e '.status=="completed"' <<< "$job"
sid=$(post schedules "$(jq -nc --arg n "$name" '{kind:"container",target:$n,frequency:"daily",time:"03:00",timezone:"UTC",keep:1,enabled:false,confirmed:true}')" | jq -er '.id')

run_now() {
  local rid r status
  rid=$(post "schedules/$sid/run" '{"confirmed":true}' | jq -er '.id')
  for i in $(seq 1 120); do
    r=$(get schedules | jq -c --arg id "$rid" '.runs[] | select(.id==$id)')
    status=$(jq -r '.status' <<< "$r")
    if [[ "$status" == completed ]]; then jq -er '.backup_id' <<< "$r"; return; fi
    if [[ "$status" == failed || "$status" == skipped ]]; then echo "$r" >&2; return 1; fi
    sleep 3
  done
  echo 'Scheduled backup timed out' >&2; return 1
}
first=$(run_now)
second=$(run_now)
test "$first" != "$second"
# Cleanup may be deferred briefly; wait until retention has removed only the older scheduled archive.
for i in $(seq 1 20); do
  jobs=$(get backups)
  if jq -e --arg first "$first" --arg second "$second" --arg manual "$manual" --arg sid "$sid" '
    any(.items[]; .id==$manual and .status=="completed") and
    any(.items[]; .id==$second and .schedule_id==$sid and .status=="completed") and
    (any(.items[]; .id==$first)|not)' <<< "$jobs"; then break; fi
  sleep 3
done
jq -e --arg first "$first" --arg second "$second" --arg manual "$manual" '
  any(.items[]; .id==$manual) and any(.items[]; .id==$second) and (any(.items[]; .id==$first)|not)' <<< "$jobs"
get schedules | jq -e --arg first "$first" 'any(.runs[]; .backup_id==$first and .archive_deleted==true)'
[[ $(docker inspect --format '{{.State.Running}}' "$name") == true ]]
[[ $(docker exec "$name" cat /data.txt) == scheduled-data ]]
started_before=$(docker inspect --format '{{.State.StartedAt}}' "$name")
post "schedules/$sid/update" "$(jq -nc --arg n "$name" '{kind:"container",target:$n,mode:"live",frequency:"daily",time:"03:00",timezone:"UTC",keep:0,enabled:false,confirmed:true}')" | jq -e '.mode=="live"'
live=$(run_now)
[[ $(docker inspect --format '{{.State.StartedAt}}' "$name") == "$started_before" ]]
[[ $(docker inspect --format '{{.State.Running}}' "$name") == true ]]
get backups | jq -e --arg id "$live" 'any(.items[]; .id==$id and .mode=="live" and .encrypted==true and .status=="completed")'
get schedules | jq -e --arg id "$live" 'any(.runs[]; .backup_id==$id and .mode=="live")'
post "schedules/$sid/delete" '{}' >/dev/null
sid=''
post "backups/$manual/delete" '{}' >/dev/null
post "backups/$second/delete" '{}' >/dev/null
post "backups/$live/delete" '{}' >/dev/null


# Live project runs must also avoid source stops/restarts and preserve the mode.
project=cbu-ci-live-project
for service in a b; do
  docker run -d --name "cbu-ci-live-$service" --label "com.docker.compose.project=$project" \
    --label "com.docker.compose.service=$service" alpine:3.20 sh -c 'while :; do sleep 1; done'
done
started_a=$(docker inspect --format '{{.State.StartedAt}}' cbu-ci-live-a)
started_b=$(docker inspect --format '{{.State.StartedAt}}' cbu-ci-live-b)
sid=$(post schedules "$(jq -nc --arg n "$project" '{kind:"project",target:$n,mode:"live",frequency:"daily",time:"03:00",timezone:"UTC",keep:0,enabled:false,confirmed:true}')" | jq -er '.id')
live_project=$(run_now)
[[ $(docker inspect --format '{{.State.StartedAt}} {{.State.Running}}' cbu-ci-live-a) == "$started_a true" ]]
[[ $(docker inspect --format '{{.State.StartedAt}} {{.State.Running}}' cbu-ci-live-b) == "$started_b true" ]]
get backups | jq -e --arg id "$live_project" 'any(.items[]; .id==$id and .kind=="project" and .mode=="live" and .encrypted==true and .member_count==2 and .status=="completed")'
get schedules | jq -e --arg id "$live_project" 'any(.runs[]; .backup_id==$id and .mode=="live")'
post "schedules/$sid/delete" '{}' >/dev/null
sid=''
post "backups/$live_project/delete" '{}' >/dev/null
