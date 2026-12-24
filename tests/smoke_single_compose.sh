#!/usr/bin/env bash
# Run only on an isolated GitHub Actions Docker host.
set -euo pipefail
base=http://127.0.0.1:8090
cookie=/tmp/cbu.cookies
name=cbu-ci-single-source
fixture="$(mktemp -d "${CBU_PROJECTS_HOST_DIR:?}/cbu-single.XXXXXX")"
temp="$(mktemp -d)"
rid=''
iid=''
jid=''
cleanup() {
  docker ps -aq --filter "label=cbu.project.name=$name-restored" | xargs -r docker rm -f >/dev/null 2>&1 || true
  if [[ -f "$temp/restore.json" ]]; then
    jq -r '.resources.volumes[]?' "$temp/restore.json" | xargs -r docker volume rm >/dev/null 2>&1 || true
    jq -r '.resources.networks[]?' "$temp/restore.json" | xargs -r docker network rm >/dev/null 2>&1 || true
  fi
  if [[ -f "$temp/plan.json" ]]; then
    jq -r '.target_image // empty' "$temp/plan.json" | grep -- '-restored-' | xargs -r docker image rm >/dev/null 2>&1 || true
  fi
  docker compose -p "$name" -f "$fixture/compose.yaml" down -v >/dev/null 2>&1 || true
  if [[ -n "$iid" ]]; then curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/restores/imports/$iid/delete" >/dev/null 2>&1 || true; fi
  if [[ -n "$jid" ]]; then curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/backups/$jid/delete" >/dev/null 2>&1 || true; fi
  rm -rf "$fixture" "$temp"
}
trap cleanup EXIT
cat > "$fixture/compose.yaml" <<'YAML'
services:
  source:
    image: alpine:3.20
    command: ["sh","-c","trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
    environment:
      SAMPLE: ${SAMPLE}
    volumes:
      - data:/data
volumes:
  data:
YAML
printf 'SAMPLE=source-single-secret-fixture\n' > "$fixture/.env"
chmod 700 "$fixture"
chmod 600 "$fixture/.env"
docker compose --env-file "$fixture/.env" -p "$name" -f "$fixture/compose.yaml" up -d
source_id="$(docker compose --env-file "$fixture/.env" -p "$name" -f "$fixture/compose.yaml" ps -q source)"
docker exec "$source_id" sh -c 'echo single-volume-fixture >/data/message'
curl -fsS -b "$cookie" "$base/api/backups/preflight/$source_id" | jq -e '.source_files.available and .source_files.method=="isolated-helper" and any(.source_files.files[]; .path==".env") and any(.source_files.files[]; .path=="compose.yaml")'
jid="$(curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -H 'Content-Type: application/json' --data "$(jq -nc --arg id "$source_id" '{container_id:$id,mode:"consistent",confirmed:true}')" "$base/api/backups" | jq -er .id)"
for attempt in $(seq 1 150); do
  curl -fsS -b "$cookie" "$base/api/backups" | jq -e --arg id "$jid" '.items[]|select(.id==$id)' > "$temp/backup.json"
  status="$(jq -r '.status' "$temp/backup.json")"
  [[ "$status" != failed ]] || { cat "$temp/backup.json"; exit 1; }
  [[ "$status" != completed ]] || break
  sleep 3
done
[[ "$status" == completed ]]
jq -e '.source_files_included and .encrypted' "$temp/backup.json"
curl -fsS -b "$cookie" "$base/api/backups/$jid/download" -o "$temp/source.cbu"
iid="$(curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -H 'Content-Type: application/octet-stream' -H "X-CBU-Archive-Password: ${CBU_ARCHIVE_PASSWORD:?}" --data-binary @"$temp/source.cbu" "$base/api/restores/imports?filename=source.cbu" | jq -er .id)"
curl -fsS -b "$cookie" "$base/api/restores/imports/$iid/plan" > "$temp/plan.json"
jq -e '.source_export.enabled and .source_export.management_available and (.errors|length)==0 and .source_files.file_count>=2 and .stack_name=="cbu-ci-single-source-restored"' "$temp/plan.json"
! grep -q 'source-single-secret-fixture' "$temp/plan.json"
jq --arg folder "single-$iid" '.confirmed=true | .restore_source_files=true | .source_folder=$folder' "$temp/plan.json" > "$temp/request.json"
rid="$(curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -H 'Content-Type: application/json' --data-binary @"$temp/request.json" "$base/api/restores/imports/$iid/start" | jq -er .id)"
for attempt in $(seq 1 150); do
  curl -fsS -b "$cookie" "$base/api/restores" | jq -e --arg id "$rid" '.jobs[]|select(.id==$id)' > "$temp/restore.json"
  status="$(jq -r '.status' "$temp/restore.json")"
  [[ "$status" != failed ]] || { cat "$temp/restore.json"; exit 1; }
  [[ "$status" != completed ]] || break
  sleep 3
done
[[ "$status" == completed ]]
target="$(jq -er .container_id "$temp/restore.json")"
directory="$(jq -er '.resources.project_files|select(.status=="completed")|.directory' "$temp/restore.json")"
management="$(jq -er '.resources.project_files|select(.management_status=="completed")|.management_file' "$temp/restore.json")"
sudo cmp "$fixture/.env" "$directory/original-source/.env"
sudo cmp "$fixture/compose.yaml" "$directory/original-source/compose.yaml"
[[ "$(sudo stat -c '%a' "$directory/original-source/.env")" == 600 ]]
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$target")" == "$management" ]]
[[ "$(docker exec "$target" cat /data/message)" == single-volume-fixture ]]
[[ "$(docker exec "$target" printenv SAMPLE)" == source-single-secret-fixture ]]
[[ "$management" == "$directory/compose.yaml" ]]
sudo test ! -e "$directory/.env"
# Invoke standard Compose commands in the restored working directory.
compose_restore() { sudo sh -c 'cd "$1"; shift; unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES; exec docker compose "$@"' sh "$directory" "$@"; }
compose_restore config --quiet
[[ "$(compose_restore ps -aq)" == "$target" ]]
compose_restore up -d --no-recreate --pull never --no-build
[[ "$(compose_restore ps -aq)" == "$target" ]]
compose_restore stop
[[ "$(docker inspect -f '{{.State.Running}}' "$target")" == false ]]
compose_restore start
[[ "$(docker inspect -f '{{.State.Running}}' "$target")" == true ]]
compose_restore down
[[ -z "$(compose_restore ps -aq)" ]]
compose_restore up -d --pull never --no-build
new_id="$(compose_restore ps -q source)"
[[ -n "$new_id" && "$new_id" != "$target" ]]
[[ "$(docker exec "$new_id" cat /data/message)" == single-volume-fixture ]]
[[ "$(docker exec "$new_id" printenv SAMPLE)" == source-single-secret-fixture ]]
[[ "$(docker inspect -f '{{.State.Running}}' "$source_id")" == true ]]
compose_restore down
echo "Single .cbu Compose source capture and management passed."
