#!/usr/bin/env bash
# Restore an encrypted backup into a new Compose project.
# Existing containers and volumes are never changed or removed.
set -Eeuo pipefail
umask 077

usage() {
  cat >&2 <<'EOF'
Usage
  SETTLEBOT_PROJECT=NEW_NAME SETTLEBOT_ENV_FILE=/path/to/new.env \
    bash deploy/restore.sh AGE_IDENTITY_FILE BACKUP_FILE

Both environment variables are required.
The project name must have no existing containers or volumes.
EOF
  exit 2
}

die() {
  printf 'Restore stopped. %s\n' "$*" >&2
  exit 1
}

[[ $# -eq 2 ]] || usage
[[ -n ${SETTLEBOT_PROJECT:-} && -n ${SETTLEBOT_ENV_FILE:-} ]] || usage

identity=$1
bundle=$2
project=$SETTLEBOT_PROJECT
env_file=$SETTLEBOT_ENV_FILE
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"

for tool in docker age tar sha256sum flock mktemp sort cmp; do
  command -v "$tool" >/dev/null 2>&1 || die "Install $tool first."
done

[[ $project =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "SETTLEBOT_PROJECT is not a valid project name."
[[ -f $env_file && -r $env_file ]] || die "Cannot read the env file at $env_file."
[[ -f $identity && -r $identity ]] || die "Cannot read the age identity file."
[[ -f $bundle && -r $bundle ]] || die "Cannot read the backup file."

# Shell variables would override the env file, so clear them here.
unset POSTGRES_PASSWORD PUBLIC_ORIGIN SITE_ADDRESS ALLOW_SIGNUP HTTP_BIND HTTPS_BIND SETTLEBOT_TAG
unset COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_PROFILES COMPOSE_ENV_FILES

compose() {
  docker compose --project-directory "$root" -f "$root/compose.yaml" \
    -p "$project" --env-file "$env_file" "$@"
}

exec 9<"$env_file"
flock -n 9 || die "Another backup or restore is using this env file."

compose config --quiet || die "The Compose settings are not valid."

containers="$(docker ps -aq --filter "label=com.docker.compose.project=$project")"
[[ -z $containers ]] || die "Project $project already has containers. Choose a new name."
volumes="$(docker volume ls -q --filter "label=com.docker.compose.project=$project")"
[[ -z $volumes ]] || die "Project $project already has volumes. Choose a new name."
for volume in pgdata app_data caddy_data caddy_config; do
  if docker volume inspect "${project}_${volume}" >/dev/null 2>&1; then
    die "Volume ${project}_${volume} already exists. Choose a new name."
  fi
done

work="$(mktemp -d "${TMPDIR:-/tmp}/settlebot-restore.XXXXXXXX")"
started=0

finish() {
  local status=$?
  trap - EXIT
  trap '' INT TERM HUP
  set +e
  rm -rf -- "$work"
  if (( status != 0 && started )); then
    printf 'Project %s is incomplete. Do not use it.\n' "$project" >&2
    printf 'Fix the cause, then restore again under another new project name.\n' >&2
  fi
  exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

printf 'Checking the backup.\n'
expected=$'SHA256SUMS\ndatabase.dump.age\nfiles.tar.gz.age\nformat.txt'
members="$(tar -tf - <"$bundle" | LC_ALL=C sort)"
[[ $members == "$expected" ]] || die "The backup has unexpected contents."
tar -C "$work" --no-same-owner -xf - \
  SHA256SUMS database.dump.age files.tar.gz.age format.txt <"$bundle"

for part in SHA256SUMS database.dump.age files.tar.gz.age format.txt; do
  [[ -f $work/$part && ! -L $work/$part ]] || die "The backup contains an invalid entry."
done
[[ "$(<"$work/format.txt")" == 'settlebot-backup-1' ]] || die "This backup format is not supported."
(
  cd -- "$work"
  sha256sum database.dump.age files.tar.gz.age | cmp -s - SHA256SUMS
) || die "The checksums do not match."

# Decrypt both parts in full before creating anything.
age -d -i "$identity" "$work/database.dump.age" >/dev/null \
  || die "The database part could not be decrypted."
age -d -i "$identity" "$work/files.tar.gz.age" | tar -tzf - >/dev/null \
  || die "The workspace part could not be read."

printf 'Building the app image.\n'
compose build app

printf 'Starting a new database.\n'
started=1
compose up --detach --wait --wait-timeout 180 db

tables="$(compose exec -T db psql -U settlebot -d settlebot -At -v ON_ERROR_STOP=1 -c \
  "select count(*) from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public'" \
  </dev/null)"
[[ $tables == 0 ]] || die "The target database is not empty."

printf 'Restoring the database.\n'
age -d -i "$identity" "$work/database.dump.age" \
  | compose exec -T db pg_restore -U settlebot -d settlebot \
      --no-owner --no-privileges --exit-on-error --single-transaction

printf 'Restoring the workspace files.\n'
age -d -i "$identity" "$work/files.tar.gz.age" \
  | compose run --rm --no-deps -T --entrypoint sh app -c '
      set -eu
      if [ -n "$(ls -A /var/lib/settlebot)" ]; then
        echo "The target volume is not empty." >&2
        exit 1
      fi
      tar -C /var/lib/settlebot --no-same-owner -xpzf -
      test -s /var/lib/settlebot/.cookie-key
    '

printf 'Starting the app.\n'
compose up --detach --no-build --wait --wait-timeout 180 app

printf 'Restore complete in project %s. The app is healthy.\n' "$project"
printf 'The proxy is still off. Start it with this command from the repository root.\n'
printf '  docker compose -p %q --env-file %q up --detach --wait\n' "$project" "$env_file"
