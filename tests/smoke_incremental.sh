#!/usr/bin/env bash
# Run only on the isolated CI Docker host.
set -euo pipefail
base=http://127.0.0.1:8090
cookie=/tmp/cbu.cookies
fixture="$(mktemp -d)"
stack=cbu-ci-incremental
network="${stack}_default"
volume="${stack}_shared"
restored_stack="$stack-restored"
restored_network="$network-restored"
restored_volume="$volume-restored"
cleanup() {
  docker ps -aq --filter "label=cbu.project.name=$restored_stack" | xargs -r docker rm -f >/dev/null 2>&1 || true
  docker ps -aq --filter "label=com.docker.compose.project=$stack" | xargs -r docker rm -f >/dev/null 2>&1 || true
  docker network rm "$restored_network" "$network" >/dev/null 2>&1 || true
  docker volume rm "$restored_volume" "$volume" >/dev/null 2>&1 || true
  rm -rf "$fixture"
}
trap cleanup EXIT
docker network create --label "com.docker.compose.project=$stack" "$network"
docker volume create --label "com.docker.compose.project=$stack" "$volume"
for service in agent db server; do
  docker run -d --name "$stack-$service" --network "$network" --network-alias "$service" \
    --label "com.docker.compose.project=$stack" --label "com.docker.compose.service=$service" \
    --mount "type=volume,src=$volume,dst=/shared" alpine:3.20 \
    sh -c 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
done
docker exec "$stack-db" sh -c 'echo original >/shared/message'
# Keep all sources stopped: the three independent captures share storage.
docker stop "$stack-agent" "$stack-db" "$stack-server"
for service in agent db server; do
  cid="$(docker inspect -f '{{.Id}}' "$stack-$service")"
  jid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' -d "{\"container_id\":\"$cid\",\"mode\":\"consistent\",\"confirmed\":true}" "$base/api/backups" | jq -r '.id')"
  for attempt in $(seq 1 120); do
    curl -fsS -b "$cookie" "$base/api/backups" | jq -e --arg id "$jid" '.items[]|select(.id==$id)' > "$fixture/job.json"
    status="$(jq -r .status "$fixture/job.json")"
    if [[ "$status" == completed ]]; then break; fi
    if [[ "$status" == failed ]]; then cat "$fixture/job.json"; exit 1; fi
    sleep 2
  done
  [[ "$status" == completed ]]
  curl -fsS -b "$cookie" "$base/api/backups/$jid/download" -o "$fixture/$service.cbu"
  iid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/octet-stream' -H 'X-CBU-Request: 1' -H "X-CBU-Archive-Password: ${CBU_ARCHIVE_PASSWORD:?Set CI archive password}" --data-binary @"$fixture/$service.cbu" "$base/api/restores/imports?filename=$service.cbu" | jq -r .id)"
  curl -fsS -b "$cookie" "$base/api/restores/imports/$iid/plan" > "$fixture/plan.json"
  jq -e --arg stack "$restored_stack" --arg net "$restored_network" --arg vol "$restored_volume" \
    '(.errors|length)==0 and .stack_name==$stack and .networks[0].name==$net and .mounts[0].target==$vol' "$fixture/plan.json"
  if [[ "$service" != agent ]]; then
    jq -e '.join_stack and (.networks[0].reuse) and (.mounts[0].reuse)' "$fixture/plan.json"
  fi
  jq '.confirmed=true|.start=true' "$fixture/plan.json" > "$fixture/request.json"
  rid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' --data-binary @"$fixture/request.json" "$base/api/restores/imports/$iid/start" | jq -r .id)"
  for attempt in $(seq 1 120); do
    curl -fsS -b "$cookie" "$base/api/restores" | jq -e --arg id "$rid" '.jobs[]|select(.id==$id)' > "$fixture/restore.json"
    status="$(jq -r .status "$fixture/restore.json")"
    if [[ "$status" == completed ]]; then break; fi
    if [[ "$status" == failed ]]; then cat "$fixture/restore.json"; exit 1; fi
    sleep 2
  done
  [[ "$status" == completed ]]
  restored="$(jq -r .container_id "$fixture/restore.json")"
  [[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$restored")" == "$restored_stack" ]]
  [[ "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$restored")" == "$restored_network" ]]
  if [[ "$service" == agent ]]; then
    [[ "$(docker exec "$restored" cat /shared/message)" == original ]]
    docker exec "$restored" sh -c 'echo retained >/shared/message'
  else
    [[ "$(docker exec "$restored" cat /shared/message)" == retained ]]
  fi
  curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/restores/imports/$iid/delete"
  curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/backups/$jid/delete"
done
[[ "$(docker ps -aq --filter "label=cbu.project.name=$restored_stack"|wc -l)" == 3 ]]
docker exec "$stack-server-restored" ping -c 1 -W 3 db
[[ "$(docker network inspect "$restored_network" | jq '.[0].Containers|length')" == 3 ]]
echo 'Incremental project migration passed: one stack, one shared network, shared volume not overwritten, service DNS.'
