#!/usr/bin/env bash
# Run only on an isolated CI Docker host, after CBU is started and logged in.
set -euo pipefail
fixture="$(mktemp -d)"
base=http://127.0.0.1:8090
cookie=/tmp/cbu.cookies
snapshot=''
cleanup() {
  docker rm -f cbu-ci-source >/dev/null 2>&1 || true
  docker volume rm cbu-ci-volume >/dev/null 2>&1 || true
  if [[ -n "$snapshot" ]]; then docker image rm "$snapshot" >/dev/null 2>&1 || true; fi
  rm -rf "$fixture"
}
trap cleanup EXIT
printf 'bind-fixture\n' > "$fixture/config.txt"
docker volume create cbu-ci-volume >/dev/null
docker run -d --name cbu-ci-source --env TEST_VALUE=ci-marker \
  --mount type=volume,src=cbu-ci-volume,dst=/persistent \
  --mount "type=bind,src=$fixture/config.txt,dst=/config.txt,readonly" \
  alpine:3.20 sh -c 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
docker exec cbu-ci-source sh -c 'printf "volume-fixture\n" >/persistent/hello.txt; printf "writable-fixture\n" >/writable.txt; chmod 640 /persistent/hello.txt'
container_id="$(docker inspect -f '{{.Id}}' cbu-ci-source)"
curl -fsS -b "$cookie" "$base/api/backups/preflight/$container_id" | jq -e '.consistent_available and (.mounts|length==2)'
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
python - "$fixture" <<'PY'
import hashlib,io,json,pathlib,shutil,sys,tarfile
root=pathlib.Path(sys.argv[1])
job=json.loads((root/'job.json').read_text())
assert hashlib.sha256((root/'backup.cbu').read_bytes()).hexdigest()==job['sha256']
with tarfile.open(root/'backup.cbu','r:gz') as f:
    manifest=json.load(f.extractfile('manifest.json'))
    assert manifest['format_version']==1 and manifest['mode']=='consistent'
    for name,meta in manifest['files'].items():
        blob=f.extractfile(name).read()
        assert hashlib.sha256(blob).hexdigest()==meta['sha256']
        assert len(blob)==meta['size']
    config=json.load(f.extractfile('container.json'))
    assert 'TEST_VALUE=ci-marker' in config['Config']['Env']
    for entry in manifest['mounts']:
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
docker load -i "$fixture/image.tar"
[[ "$(docker run --rm "$snapshot" cat /writable.txt)" == writable-fixture ]]
curl -fsS -b "$cookie" -H 'X-CBU-Request: 1' -X POST "$base/api/backups/$job/delete"
echo "Docker backup smoke test passed: image load, writable layer, volume, bind file, metadata, SHA-256, cleanup, source restarted."
