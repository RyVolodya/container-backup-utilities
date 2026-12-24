#!/usr/bin/env bash
# Run only on an isolated CI Docker host, after CBU is started and logged in.
set -euo pipefail
fixture="$(mktemp -d)"
base=http://127.0.0.1:8090
cookie=/tmp/cbu.cookies
snapshot=''
restored_tag=''
cleanup() {
  docker rm -f cbu-ci-source-restored >/dev/null 2>&1 || true
  docker rm -f cbu-ci-source >/dev/null 2>&1 || true
  docker volume rm cbu-ci-volume-restored >/dev/null 2>&1 || true
  docker volume rm cbu-ci-volume >/dev/null 2>&1 || true
  if [[ -n "$restored_tag" ]]; then docker image rm "$restored_tag" >/dev/null 2>&1 || true; fi
  if [[ -n "$snapshot" ]]; then docker image rm "$snapshot" >/dev/null 2>&1 || true; fi
  rm -rf "$fixture"
}
trap cleanup EXIT
printf 'bind-fixture\n' > "$fixture/config.txt"
docker volume create cbu-ci-volume >/dev/null
docker run -d --name cbu-ci-source --env TEST_VALUE=ci-marker -p 127.0.0.1:18088:80 \
  --mount type=volume,src=cbu-ci-volume,dst=/persistent \
  --mount "type=bind,src=$fixture/config.txt,dst=/config.txt,readonly" \
  --mount type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock,readonly \
  alpine:3.20 sh -c 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
docker exec cbu-ci-source sh -c 'printf "volume-fixture\n" >/persistent/hello.txt; printf "writable-fixture\n" >/writable.txt; chmod 640 /persistent/hello.txt'
source_image="$(docker image inspect -f '{{.Id}}' alpine:3.20)"
container_id="$(docker inspect -f '{{.Id}}' cbu-ci-source)"
curl -fsS -b "$cookie" "$base/api/backups/preflight/$container_id" | jq -e '.consistent_available and (.mounts|length==3)'
job="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' \
  -d "{\"container_id\":\"$container_id\",\"mode\":\"consistent\",\"confirmed\":true}" "$base/api/backups" | jq -r '.id')"
for attempt in $(seq 1 120); do
  curl -fsS -b "$cookie" "$base/api/backups" | jq -e --arg id "$job" '.items[]|select(.id==$id)' > "$fixture/job.json"
  state="$(jq -r '.status' "$fixture/job.json")"
  if [[ "$state" == completed ]]; then break; fi
  if [[ "$state" == failed ]]; then cat "$fixture/job.json"; exit 1; fi
  sleep 3
done
[[ "$state" == completed ]]
[[ "$(docker inspect -f '{{.State.Running}}' cbu-ci-source)" == true ]]
[[ -z "$(docker ps -a --filter "label=cbu.internal.helper=$job" -q)" ]]
[[ -z "$(docker images -q "cbu-snapshot:$job")" ]]
curl -fsS -b "$cookie" "$base/api/backups/$job/download" -o "$fixture/backup.cbu"
# Decrypt only inside isolated CI's temporary fixture, after validating ciphertext hash.
docker compose exec -T cbu python -c 'import sys; from cbu.archive_crypto import decrypt_stream,load_password; from cbu.archive_file import read_header; read_header(sys.stdin.buffer); decrypt_stream(sys.stdin.buffer,sys.stdout.buffer,load_password("/data"))' < "$fixture/backup.cbu" > "$fixture/plain.cbu"
python - "$fixture" <<'PY'
import hashlib,io,json,pathlib,shutil,sys,tarfile
root=pathlib.Path(sys.argv[1])
job=json.loads((root/'job.json').read_text())
assert hashlib.sha256((root/'backup.cbu').read_bytes()).hexdigest()==job['sha256']
assert (root/'backup.cbu').read_bytes().startswith(b'CBUFILE\x01')
with tarfile.open(root/'plain.cbu','r:gz') as f:
    manifest=json.load(f.extractfile('manifest.json'))
    assert manifest['format_version']==2 and manifest['mode']=='consistent'
    for name,meta in manifest['files'].items():
        blob=f.extractfile(name).read()
        assert hashlib.sha256(blob).hexdigest()==meta['sha256']
        assert len(blob)==meta['size']
    config=json.load(f.extractfile('container.json'))
    assert 'TEST_VALUE=ci-marker' in config['Config']['Env']
    for entry in manifest['mounts']:
        if entry['kind']=='external':
            assert entry['mount']['Source']=='/var/run/docker.sock'
            assert entry['archive'] is None
            continue
        archive=f.extractfile(entry['archive']).read()
        with tarfile.open(fileobj=io.BytesIO(archive),mode='r:') as mount:
            if entry['mount']['Type']=='volume':
                assert mount.getmember('./hello.txt').mode==0o640
                assert mount.extractfile('./hello.txt').read()==b'volume-fixture\n'
            else:
                assert mount.extractfile('cbu-source').read()==b'bind-fixture\n'
    with (root/'image.tar').open('wb') as out:
        shutil.copyfileobj(f.extractfile(manifest['image']['archive']),out)
    (root/'snapshot-tag').write_text(manifest['image']['tag'])
PY
snapshot="$(cat "$fixture/snapshot-tag")"
# Import via the public Restore API, not docker load. The existing source name,
# volume and port must all be detected and mapped without replacing anything.
iid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/octet-stream' -H 'X-CBU-Request: 1' -H "X-CBU-Archive-Password: ${CBU_ARCHIVE_PASSWORD:?Set CI archive password}" --data-binary @"$fixture/backup.cbu" "$base/api/restores/imports?filename=backup.cbu" | jq -r '.id')"
curl -fsS -b "$cookie" "$base/api/restores/imports/$iid/plan" > "$fixture/plan.json"
jq -e '.errors|length==0' "$fixture/plan.json"
jq -e '.name=="cbu-ci-source-restored" and (.ports[0].host_port=="") and ([.mounts[]|select(.type=="volume")][0].target=="cbu-ci-volume-restored")' "$fixture/plan.json"
jq -e '.stack_name=="" and .source_export.management_available and .source_export.management_enabled and (.target_image|startswith("alpine:3.20-restored-"))' "$fixture/plan.json"
restored_tag="$(jq -r '.target_image' "$fixture/plan.json")"
jq --arg folder "standalone-$iid" '.confirmed=true | .start=true | .generate_compose=true | .source_folder=$folder' "$fixture/plan.json" > "$fixture/restore.json"
rid="$(curl -fsS -b "$cookie" -H 'Content-Type: application/json' -H 'X-CBU-Request: 1' --data-binary @"$fixture/restore.json" "$base/api/restores/imports/$iid/start" | jq -r '.id')"
for attempt in $(seq 1 120); do
  curl -fsS -b "$cookie" "$base/api/restores" | jq -e --arg id "$rid" '.jobs[]|select(.id==$id)' > "$fixture/restore-job.json"
  state="$(jq -r '.status' "$fixture/restore-job.json")"
  if [[ "$state" == completed ]]; then break; fi
  if [[ "$state" == failed ]]; then cat "$fixture/restore-job.json"; exit 1; fi
  sleep 3
done
[[ "$state" == completed ]]
[[ "$(docker inspect -f '{{.Config.Image}}' cbu-ci-source-restored)" == "$restored_tag" ]]
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' cbu-ci-source-restored)" == cbu-ci-source-restored ]]
[[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' cbu-ci-source-restored)" == cbu-ci-source-restored ]]
[[ "$(docker image inspect -f '{{.Id}}' alpine:3.20)" == "$source_image" ]]
[[ "$(docker exec cbu-ci-source-restored cat /writable.txt)" == writable-fixture ]]
[[ "$(docker exec cbu-ci-source-restored cat /persistent/hello.txt)" == volume-fixture ]]
[[ "$(docker exec cbu-ci-source-restored cat /config.txt)" == bind-fixture ]]
[[ "$(docker exec cbu-ci-source-restored printenv TEST_VALUE)" == ci-marker ]]
[[ "$(docker exec cbu-ci-source-restored stat -c '%a' /persistent/hello.txt)" == 640 ]]
[[ "$(docker inspect -f '{{.State.Running}}' cbu-ci-source)" == true ]]
[[ "$(docker inspect -f '{{.State.Running}}' cbu-ci-source-restored)" == true ]]
[[ "$(docker port cbu-ci-source-restored 80/tcp)" != "127.0.0.1:18088" ]]
docker inspect cbu-ci-source-restored | jq -e '.[0].Mounts[]|select(.Destination=="/var/run/docker.sock")|.Source=="/var/run/docker.sock" and .RW==false'
directory="$(jq -er '.resources.project_files|select(.management_status=="completed")|.directory' "$fixture/restore-job.json")"
[[ "$(jq -er .resources.project_files.management_file "$fixture/restore-job.json")" == "$directory/compose.yaml" ]]
compose_restore() { sudo sh -c 'cd "$1"; shift; unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES; exec docker compose "$@"' sh "$directory" "$@"; }
compose_restore config --quiet
[[ "$(compose_restore ps -q)" == "$(docker inspect -f '{{.Id}}' cbu-ci-source-restored)" ]]
compose_restore stop
[[ "$(docker inspect -f '{{.State.Running}}' cbu-ci-source-restored)" == false ]]
compose_restore start
[[ "$(docker inspect -f '{{.State.Running}}' cbu-ci-source-restored)" == true ]]
compose_restore down
[[ -z "$(compose_restore ps -aq)" ]]
compose_restore up -d --pull never --no-build
[[ "$(docker exec cbu-ci-source-restored cat /persistent/hello.txt)" == volume-fixture ]]
[[ "$(docker exec cbu-ci-source-restored cat /writable.txt)" == writable-fixture ]]
[[ "$(docker exec cbu-ci-source-restored cat /config.txt)" == bind-fixture ]]
[[ "$(docker inspect -f '{{.State.Running}}' cbu-ci-source)" == true ]]
compose_restore down
curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/restores/imports/$iid/delete"
curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/backups/$job/delete"
echo "Docker backup/restore smoke test passed: image import, writable layer, volume, bind file, external socket, config, port/name/volume conflicts, original running."
