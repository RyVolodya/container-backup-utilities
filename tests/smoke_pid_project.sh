#!/usr/bin/env bash
# Isolated GitHub Actions Docker host only. Exercise the real Docker PID namespace.
set -euo pipefail
base=http://127.0.0.1:8090
cookie=/tmp/cbu.cookies
fixture="$(mktemp -d)"
export COMPOSE_PROJECT_NAME=cbu-ci-pid
name="$COMPOSE_PROJECT_NAME"
cleanup() {
  # Stop namespace users first on the restored stack too.
  for svc in backend spool-guard collector; do
    docker ps -aq --filter label=cbu.project.name="$name-restored" --filter label=com.docker.compose.service="$svc" | xargs -r docker rm -f >/dev/null 2>&1 || true
  done
  if [[ -f "$fixture/plan.json" ]]; then
    jq -r '.members[].target_image // empty' "$fixture/plan.json" | grep -- '-restored-' | xargs -r docker image rm >/dev/null 2>&1 || true
  fi
  docker network rm "${name}_default-restored" >/dev/null 2>&1 || true
  docker volume rm "${name}_flow_spool-restored" >/dev/null 2>&1 || true
  docker compose -f "$fixture/compose.yaml" kill -s SIGCONT collector >/dev/null 2>&1 || true
  docker compose -f "$fixture/compose.yaml" down -v >/dev/null 2>&1 || true
  rm -rf "$fixture"
}
trap cleanup EXIT
cat > "$fixture/compose.yaml" <<'YAML'
services:
  collector:
    image: alpine:3.20
    command: ["sh","-c","trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done","cbu-collector-pid-owner"]
    volumes:
      - flow_spool:/data
  backend:
    image: alpine:3.20
    command: ["sh","-c","trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
    pid: "service:collector"
    volumes:
      - flow_spool:/data
  spool-guard:
    image: alpine:3.20
    command: ["sh","-c","trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
    pid: "service:collector"
    volumes:
      - flow_spool:/data:ro
volumes:
  flow_spool:
YAML
docker compose -f "$fixture/compose.yaml" up -d --wait --wait-timeout 60
collector="$(docker compose -f "$fixture/compose.yaml" ps -q collector)"
backend="$(docker compose -f "$fixture/compose.yaml" ps -q backend)"
guard="$(docker compose -f "$fixture/compose.yaml" ps -q spool-guard)"
docker exec "$collector" sh -c 'echo flow-spool-fixture >/data/flow'
docker exec "$backend" sh -c 'echo backend-layer >/backend-layer'
check_namespace() {
  local owner="$1" user="$2"
  [[ "$(docker inspect -f '{{.HostConfig.PidMode}}' "$user")" == "container:$owner" ]]
  [[ "$(docker exec "$owner" readlink /proc/1/ns/pid)" == "$(docker exec "$user" readlink /proc/1/ns/pid)" ]]
  docker exec "$user" sh -c 'tr "\000" " " </proc/1/cmdline | grep -q cbu-collector-pid-owner'
}
check_namespace "$collector" "$backend"
check_namespace "$collector" "$guard"
# A NetFlow guard may suspend the owner. CBU must resume it before stopping it.
docker kill --signal=SIGSTOP "$collector"
curl -fsS -b "$cookie" "$base/api/projects/preflight?name=$name" | jq -e '(.errors|length)==0 and (.members|length)==3 and (.startup_order[0]|endswith("-collector-1"))'
jid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' -d "{\"name\":\"$name\",\"confirmed\":true}" "$base/api/projects/backups" | jq -r '.id')"
for attempt in $(seq 1 150); do
  curl -fsS -b "$cookie" "$base/api/backups" | jq -e --arg id "$jid" '.items[]|select(.id==$id)' > "$fixture/job.json"
  status="$(jq -r '.status' "$fixture/job.json")"
  if [[ "$status" == completed ]]; then break; fi
  if [[ "$status" == failed ]]; then cat "$fixture/job.json"; exit 1; fi
  sleep 3
done
[[ "$status" == completed ]]
check_namespace "$collector" "$backend"
check_namespace "$collector" "$guard"
curl -fsS -b "$cookie" "$base/api/backups/$jid/download" -o "$fixture/project.cbp"
iid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/octet-stream' -H 'X-CBU-Request: 1' -H "X-CBU-Archive-Password: ${CBU_ARCHIVE_PASSWORD:?Set CI archive password}" --data-binary @"$fixture/project.cbp" "$base/api/restores/imports?filename=project.cbp" | jq -r '.id')"
curl -fsS -b "$cookie" "$base/api/projects/imports/$iid/plan" > "$fixture/plan.json"
jq -e '(.errors|length)==0 and .name=="cbu-ci-pid-restored" and (.members|length)==3 and .members[0].service=="collector" and (.members[0].index as $owner | all(.members[1:][]; .pid_target_index==$owner))' "$fixture/plan.json"
# Deliberately rename the owner: namespace references must not use source names/IDs.
jq '.confirmed=true | (.members[]|select(.service=="collector")|.name)="cbu-ci-pid-new-collector"' "$fixture/plan.json" > "$fixture/request.json"
rid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' --data-binary @"$fixture/request.json" "$base/api/projects/imports/$iid/start" | jq -r '.id')"
for attempt in $(seq 1 150); do
  curl -fsS -b "$cookie" "$base/api/restores" | jq -e --arg id "$rid" '.jobs[]|select(.id==$id)' > "$fixture/restore.json"
  status="$(jq -r '.status' "$fixture/restore.json")"
  if [[ "$status" == completed ]]; then break; fi
  if [[ "$status" == failed ]]; then cat "$fixture/restore.json"; exit 1; fi
  sleep 3
done
[[ "$status" == completed ]]
new_owner="$(jq -r '.members[]|select(.service=="collector").id' "$fixture/restore.json")"
new_backend="$(jq -r '.members[]|select(.service=="backend").id' "$fixture/restore.json")"
new_guard="$(jq -r '.members[]|select(.service=="spool-guard").id' "$fixture/restore.json")"
[[ "$new_owner" != "$collector" ]]
check_namespace "$new_owner" "$new_backend"
check_namespace "$new_owner" "$new_guard"
[[ "$(docker exec "$new_owner" readlink /proc/1/ns/pid)" != "$(docker exec "$collector" readlink /proc/1/ns/pid)" ]]
for cid in "$new_owner" "$new_backend" "$new_guard"; do
  [[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$cid")" == "$name-restored" ]]
  [[ "$(docker exec "$cid" cat /data/flow)" == flow-spool-fixture ]]
done
[[ "$(docker exec "$new_backend" cat /backend-layer)" == backend-layer ]]
docker exec "$new_backend" sh -c 'echo restored-only >/data/restored'
[[ "$(docker exec "$new_guard" cat /data/restored)" == restored-only ]]
docker exec "$collector" test ! -e /data/restored
curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/restores/imports/$iid/delete"
curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/backups/$jid/delete"
echo "PID project migration passed: dependency order, owner resume, new PID namespace, isolated shared data and source recovery."
