#!/usr/bin/env bash
# Build verification only: all storage is temporary and removed on exit.
set -euo pipefail
image=${1:?Usage: smoke_container.sh IMAGE}
smoke_dir=$(mktemp -d)
container_id=''
cleanup() {
  if [[ -n "$container_id" ]]; then
    docker logs "$container_id" || true
    docker exec --user 99:100 "$container_id" chmod -R a+rwX /library/.curaitor || true
    docker rm -f "$container_id" >/dev/null || true
  fi
  rm -rf "$smoke_dir"
}
trap cleanup EXIT
mkdir -p "$smoke_dir/library" "$smoke_dir/host"
chmod 777 "$smoke_dir" "$smoke_dir/library" "$smoke_dir/host"
container_id=$(docker run -d \
  --cap-drop ALL --cap-add CHOWN --cap-add SETUID --cap-add SETGID \
  --security-opt no-new-privileges:true \
  -e PUID=99 -e PGID=100 \
  -p 127.0.0.1::8487 \
  -v "$smoke_dir/library:/library" \
  -v "$smoke_dir/host:/hosts/test-gpu" "$image")
port=$(docker port "$container_id" 8487/tcp | cut -d: -f2)
base_url="http://127.0.0.1:$port"
ready=false
for attempt in {1..30}; do
  if curl --fail --silent "$base_url/health" > "$smoke_dir/health.json"; then
    ready=true
    break
  fi
  sleep 1
done
[[ "$ready" == true ]]
curl --fail --silent "$base_url/" > "$smoke_dir/index.html"
curl --fail --silent "$base_url/api/library/status" > "$smoke_dir/status.json"
curl --fail --silent "$base_url/api/models/" > "$smoke_dir/models.json"
python3 - "$smoke_dir" <<'PY'
import json
import pathlib
import sys
root = pathlib.Path(sys.argv[1])
assert '<html' in (root / 'index.html').read_text().lower(), 'Frontend HTML was not served'
assert json.loads((root / 'status.json').read_text())['initialized'] is True
assert (root / 'library/.curaitor/config.json').is_file()
print('Container health, frontend, and initialized-library API checks passed')
PY
docker exec "$container_id" sh -c 'test "$(id -u appuser)" = 99 && test "$(id -g appuser)" = 100'
# The application process, not just the account, must run as the configured user.
docker exec "$container_id" sh -c 'test "$(awk "/^Uid:/ {print \$2}" /proc/1/status)" = 99'
echo 'Configured UID/GID and non-root application process checks passed'
