#!/usr/bin/env bash
# Isolated GitHub Actions Docker host only.
set -euo pipefail
base=http://127.0.0.1:8090
cookie=/tmp/cbu.cookies
fixture="$(mktemp -d "${CBU_PROJECTS_HOST_DIR:-/tmp}/cbu-project.XXXXXX")"
name=cbu-ci-project
export COMPOSE_PROJECT_NAME="$name"
cleanup() {
  docker ps -aq --filter label=cbu.project.name=cbu-ci-project-restored | xargs -r docker rm -f >/dev/null 2>&1 || true
  if [[ -f "$fixture/plan.json" ]]; then
    jq -r '.members[].target_image // empty' "$fixture/plan.json" | grep -- '-restored-' | xargs -r docker image rm >/dev/null 2>&1 || true
  fi
  docker network rm cbu-ci-project_default-restored >/dev/null 2>&1 || true
  docker volume rm cbu-ci-project_shared-restored cbu-ci-project_private-restored >/dev/null 2>&1 || true
  docker compose -f "$fixture/compose.yaml" down -v >/dev/null 2>&1 || true
  rm -rf "$fixture"
}
trap cleanup EXIT
cat > "$fixture/compose.yaml" <<'YAML'
services:
  db:
    image: alpine:3.20
    command: ["sh","-c","trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
    healthcheck:
      test: ["CMD", "true"]
      interval: 1s
      timeout: 1s
      retries: 5
    volumes:
      - shared:/shared
      - private:/private
      - ./postgres.conf:/etc/project.conf:ro
  web:
    image: alpine:3.20
    command: ["sh","-c","trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
    depends_on:
      db:
        condition: service_healthy
    ports:
      - "127.0.0.1:18089:80"
    volumes:
      - shared:/shared
volumes:
  shared:
  private:
YAML
printf "postgres-config-fixture\n" > "$fixture/postgres.conf"
printf 'SAMPLE_ENV=source-fixture\n' > "$fixture/.env"
# Reproduce protected non-root project folders. CBU itself has no DAC
# bypass capability; the isolated source reader must handle them.
chmod 700 "$fixture"
chmod 600 "$fixture/.env"
docker compose -f "$fixture/compose.yaml" up -d --wait --wait-timeout 60
db="$(docker compose -f "$fixture/compose.yaml" ps -q db)"
web="$(docker compose -f "$fixture/compose.yaml" ps -q web)"
docker exec "$db" sh -c 'echo shared-project-fixture >/shared/message; echo private-data >/private/message; echo db-layer >/db-layer'
docker exec "$web" sh -c 'echo web-layer >/web-layer'
curl -fsS -b "$cookie" "$base/api/projects/preflight?name=$name" | jq -e '(.errors|length)==0 and (.members|length)==2'
if [[ -n "${CBU_PROJECTS_HOST_DIR:-}" ]]; then
  # The application process cannot read the protected source directly.
  docker exec container-backup-utilities sh -c 'test ! -r "$1"' sh "/project-source/$(basename "$fixture")/.env"
  curl -fsS -b "$cookie" "$base/api/projects/preflight?name=$name" | jq -e '.source_files.method=="isolated-helper" and .source_files.available and any(.source_files.files[]; .path==".env") and any(.source_files.files[]; .path=="compose.yaml")'
fi
jid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' -d "{\"name\":\"$name\",\"confirmed\":true}" "$base/api/projects/backups" | jq -r '.id')"
for attempt in $(seq 1 150); do
  curl -fsS -b "$cookie" "$base/api/backups" | jq -e --arg id "$jid" '.items[]|select(.id==$id)' > "$fixture/job.json"
  status="$(jq -r '.status' "$fixture/job.json")"
  if [[ "$status" == completed ]]; then break; fi
  if [[ "$status" == failed ]]; then cat "$fixture/job.json"; exit 1; fi
  sleep 3
done
[[ "$status" == completed ]]
docker exec container-backup-utilities sh -c 'test -z "$(ls -A /data/backups/backup-project)" && test -z "$(ls -A /data/backups/backup-container)"'
[[ "$(docker inspect -f '{{.State.Running}}' "$db")" == true ]]
[[ "$(docker inspect -f '{{.State.Running}}' "$web")" == true ]]
curl -fsS -b "$cookie" "$base/api/backups/$jid/download" -o "$fixture/project.cbp"
iid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/octet-stream' -H 'X-CBU-Request: 1' -H "X-CBU-Archive-Password: ${CBU_ARCHIVE_PASSWORD:?Set CI archive password}" --data-binary @"$fixture/project.cbp" "$base/api/restores/imports?filename=project.cbp" | jq -r '.id')"
curl -fsS -b "$cookie" "$base/api/projects/imports/$iid/plan" > "$fixture/plan.json"
if [[ -n "${CBU_PROJECTS_HOST_DIR:-}" ]]; then
  jq -e '.source_files.file_count>=3' "$fixture/plan.json"
  curl -fsS -b "$cookie" "$base/api/projects/imports/$iid/files" | jq -e 'any(.files[]; .path==".env") and any(.files[]; .path=="compose.yaml")'
  # Source file contents must remain confidential even to an authenticated admin.
  for source_file in .env compose.yaml postgres.conf; do
    code="$(curl -sS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' -d "{\"path\":\"$source_file\"}" -o "$fixture/read-denied.json" -w '%{http_code}' "$base/api/projects/imports/$iid/files/read")"
    [[ "$code" == 403 ]]
    ! grep -q 'source-fixture\|postgres-config-fixture' "$fixture/read-denied.json"
  done
  source_path="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' -d "{\"folder\":\"restored-$iid\",\"confirmed\":true}" "$base/api/projects/imports/$iid/files/export" | jq -er .folder)"
  sudo cmp "$fixture/.env" "$source_path/.env"
  sudo cmp "$fixture/compose.yaml" "$source_path/compose.yaml"
fi

jq -e '(.errors|length)==0 and .name=="cbu-ci-project-restored" and (.members|length)==2 and .members[0].service=="db" and .members[1].service=="web" and (([.members[0].mounts[]|select(.key=="volume:cbu-ci-project_shared")|.target])==([.members[1].mounts[]|select(.key=="volume:cbu-ci-project_shared")|.target])) and (.members[0].mounts|length)==3 and (.members[0].networks[0].name==.members[1].networks[0].name) and .members[1].ports[0].host_port==""' "$fixture/plan.json"
jq --arg folder "automatic-$iid" '.confirmed=true | .restore_source_files=(.source_files != null) | .source_folder=$folder' "$fixture/plan.json" > "$fixture/request.json"
rid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' --data-binary @"$fixture/request.json" "$base/api/projects/imports/$iid/start" | jq -r '.id')"
for attempt in $(seq 1 150); do
  curl -fsS -b "$cookie" "$base/api/restores" | jq -e --arg id "$rid" '.jobs[]|select(.id==$id)' > "$fixture/restore.json"
  status="$(jq -r '.status' "$fixture/restore.json")"
  if [[ "$status" == completed ]]; then break; fi
  if [[ "$status" == failed ]]; then cat "$fixture/restore.json"; exit 1; fi
  sleep 3
done
[[ "$status" == completed ]]
if [[ -n "${CBU_PROJECTS_HOST_DIR:-}" ]]; then
  automatic_path="$(jq -er '.resources.project_files | select(.status=="completed") | .directory' "$fixture/restore.json")"
  sudo cmp "$fixture/.env" "$automatic_path/original-source/.env"
  sudo cmp "$fixture/compose.yaml" "$automatic_path/original-source/compose.yaml"
fi
rest_db="$(jq -r '.members[]|select(.service=="db").id' "$fixture/restore.json")"
rest_web="$(jq -r '.members[]|select(.service=="web").id' "$fixture/restore.json")"
# Portainer groups containers by standard Compose identity labels.
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$rest_db")" == "$name-restored" ]]
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$rest_web")" == "$name-restored" ]]
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$rest_db")" == db ]]
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$rest_web")" == web ]]
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$db")" == "$name" ]]
if [[ -n "${CBU_PROJECTS_HOST_DIR:-}" ]]; then
  management_path="$(jq -er '.resources.project_files | select(.management_status=="completed") | .management_file' "$fixture/restore.json")"
  [[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$rest_db")" == "$management_path" ]]
  [[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$rest_web")" == "$automatic_path" ]]
  [[ "$(sudo stat -c '%a' "$management_path")" == 600 ]]
  # Compose must recognize the actual restored containers, not create new ones.
  [[ "$management_path" == "$automatic_path/compose.yaml" ]]
  sudo test ! -e "$automatic_path/.env"
  compose_restore() { sudo sh -c 'cd "$1"; shift; unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES; exec docker compose "$@"' sh "$automatic_path" "$@"; }
  compose_restore config --quiet
  before="$(printf '%s\n' "$rest_db" "$rest_web" | sort)"
  [[ "$(compose_restore ps -aq | sort)" == "$before" ]]
  compose_restore up -d --no-recreate --pull never --no-build
  [[ "$(compose_restore ps -aq | sort)" == "$before" ]]
  compose_restore stop
  [[ "$(docker inspect -f '{{.State.Running}}' "$rest_db")" == false ]]
  compose_restore start
  [[ "$(docker inspect -f '{{.State.Running}}' "$rest_db")" == true ]]
  curl -fsS -b "$cookie" "$base/api/projects/preflight?name=$name-restored" | jq -e '.source_files.available and any(.source_files.files[]; .path=="compose.yaml")'
else
  [[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$rest_db")" == "" ]]
fi
[[ "$(docker inspect -f '{{.Config.Image}}' "$rest_db")" == "$(jq -r '.members[]|select(.service=="db").target_image' "$fixture/plan.json")" ]]
[[ "$(docker inspect -f '{{.Config.Image}}' "$rest_web")" == "$(jq -r '.members[]|select(.service=="web").target_image' "$fixture/plan.json")" ]]
[[ "$(docker inspect -f '{{.Config.Image}}' "$rest_db")" != "$(docker inspect -f '{{.Config.Image}}' "$rest_web")" ]]
[[ "$(docker exec "$rest_db" cat /db-layer)" == db-layer ]]
[[ "$(docker exec "$rest_db" cat /private/message)" == private-data ]]
[[ "$(docker exec "$rest_db" cat /etc/project.conf)" == postgres-config-fixture ]]
[[ "$(docker exec "$rest_web" cat /web-layer)" == web-layer ]]
[[ "$(docker exec "$rest_web" cat /shared/message)" == shared-project-fixture ]]
docker exec "$rest_db" sh -c 'echo new-data >/shared/after'
[[ "$(docker exec "$rest_web" cat /shared/after)" == new-data ]]
[[ "$(docker exec "$db" sh -c 'test ! -e /shared/after && echo untouched')" == untouched ]]
docker exec "$rest_web" ping -c 1 -W 3 db
[[ "$(docker inspect -f '{{.State.Running}}' "$db")" == true ]]
[[ "$(docker inspect -f '{{.State.Running}}' "$web")" == true ]]
[[ "$(docker port "$rest_web" 80/tcp)" != "127.0.0.1:18089" ]]
curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/restores/imports/$iid/delete"
curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/backups/$jid/delete"
echo "Project migration passed: multiple mounts, shared volume, isolated network/service DNS, dependency health, source restart, image layers and port conflict."
