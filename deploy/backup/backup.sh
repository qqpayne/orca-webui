#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
: "${ORCA_BACKUP_DIR:?Set ORCA_BACKUP_DIR to an independent backup filesystem}"
backup_dir=$(python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve())' "$ORCA_BACKUP_DIR")
rpo_hours=${ORCA_BACKUP_RPO_HOURS:-24}
[[ "$rpo_hours" =~ ^[1-9][0-9]*$ ]] || { echo 'Invalid backup RPO hours' >&2; exit 2; }
mkdir -p "$backup_dir"
status="$backup_dir/status"
if [[ ${1:-} == --status ]]; then
    if [[ ! -f "$status" || ! -f "$backup_dir/last-verified" ]]; then
        echo 'No verified backup'; exit 1
    fi
    cat "$status"
    verified=$(cat "$backup_dir/last-verified")
    [[ "$verified" =~ ^snapshot-[0-9]+-[0-9]+$ ]] || exit 1
    [[ -f "$backup_dir/$verified/snapshot_at" ]] || exit 1
    epoch=$(cat "$backup_dir/$verified/snapshot_at")
    echo "last_verified=$verified"
    echo "snapshot_at=$(python3 -c 'from datetime import datetime, timezone; import sys; print(datetime.fromtimestamp(int(sys.argv[1]), timezone.utc).isoformat())' "$epoch")"
    age=$(( $(date +%s) - epoch ))
    echo "age_seconds=$age"
    if (( age > rpo_hours * 3600 )); then
        echo 'overdue=true'
        exit 1
    fi
    echo 'overdue=false'
    grep -qx 'result=success' "$status"
    exit
fi
[[ $# == 0 ]] || { echo 'Usage: backup.sh [--status]' >&2; exit 2; }
exec 9>"$backup_dir/.lock"
python3 -c 'import fcntl, sys; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' || { echo 'Backup already running' >&2; exit 1; }
started=$(date +%s)
staging=$(mktemp -d "$backup_dir/.incomplete-XXXXXXXX")
app_stopped=0
success=0
write_status() {
    printf 'result=%s\nstarted_at=%s\ncompleted_at=%s\n' "$1" "$started" "$(date +%s)" > "$backup_dir/.status.tmp"
    mv "$backup_dir/.status.tmp" "$status"
}
finish() {
    rc=$?
    trap - EXIT
    if (( app_stopped )); then
        docker compose start --wait app || rc=1
    fi
    if (( success == 0 || rc != 0 )); then
        write_status failure || true
        echo 'Backup failed; previous verified snapshot retained' >&2
        [[ $rc != 0 ]] || rc=1
    fi
    if [[ -d "$staging" ]]; then rm -rf -- "$staging"; fi
    exit "$rc"
}
trap finish EXIT
write_status running
# Resolve Compose's actual mounted configuration without exposing its contents.
docker compose config --format json > "$staging/compose.json"
python3 - "$staging" <<'PY'
import json, pathlib, shutil, sys
root = pathlib.Path(sys.argv[1])
config = json.loads((root / 'compose.json').read_text())
source = next(v['source'] for v in config['services']['app']['volumes'] if v['target'] == '/run/orca/config.toml')
shutil.copyfile(source, root / 'config.toml')
PY
cp Dockerfile compose.yaml deploy/Caddyfile "$staging/"
docker compose images --format json > "$staging/images.json"
# No application writes can proceed while both DB and file volume are copied.
app_stopped=1
docker compose stop app
epoch=$(date +%s)
docker compose run --rm --no-deps -T --entrypoint python app -m orca_server.files.verify
printf '%s\n' "$epoch" > "$staging/snapshot_at"
python3 -c 'from uuid import uuid4; print(uuid4())' > "$staging/capture_id"
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$staging/db.dump"
docker compose exec -T db pg_restore --list < "$staging/db.dump" > /dev/null
python3 deploy/backup/inventory.py copy "$staging"
docker compose run --rm --no-deps -T --entrypoint tar proxy -C /data -cf - . > "$staging/tls.tar"
tar -tf "$staging/tls.tar" >/dev/null
docker compose start --wait app
app_stopped=0
printf '%s\n' "$(date +%s)" > "$staging/completed_at"
python3 deploy/backup/inventory.py write "$staging"
(cd "$staging" && find . -maxdepth 1 -type f ! -name SHA256SUMS -exec sha256sum -- {} + > SHA256SUMS && sha256sum -c SHA256SUMS >/dev/null)
snapshot="snapshot-$epoch-$$"
chmod 700 "$staging"
find "$staging" -maxdepth 1 -type f -exec chmod 600 {} +
python3 deploy/backup/inventory.py sync "$staging"
mv "$staging" "$backup_dir/$snapshot"
printf '%s\n' "$snapshot" > "$backup_dir/.last-verified.tmp"
python3 -c 'import os, sys; fd=os.open(sys.argv[1], os.O_RDONLY); os.fsync(fd); os.close(fd)' "$backup_dir/.last-verified.tmp"
mv "$backup_dir/.last-verified.tmp" "$backup_dir/last-verified"
write_status success
python3 -c 'import os, sys; fd=os.open(sys.argv[1], os.O_RDONLY); os.fsync(fd); os.close(fd)' "$backup_dir"
success=1
echo "Verified backup: $snapshot"
