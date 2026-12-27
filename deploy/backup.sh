#!/usr/bin/env bash
# Create one encrypted backup of the database and the workspace volume.
# The app pauses while both are copied, then resumes.
# Only encrypted data is written to disk.
set -Eeuo pipefail
umask 077

usage() {
  cat >&2 <<'EOF'
Usage
  bash deploy/backup.sh RECIPIENTS_FILE OUTPUT_DIR

RECIPIENTS_FILE holds one or more age public keys.
OUTPUT_DIR must already exist.

Optional environment variables
  SETTLEBOT_ENV_FILE  defaults to /etc/settlebot/settlebot.env
  SETTLEBOT_PROJECT   defaults to settlebot
EOF
  exit 2
}

die() {
  printf 'Backup stopped. %s\n' "$*" >&2
  exit 1
}

[[ $# -eq 2 ]] || usage

recipients=$1
output_dir=$2
project=${SETTLEBOT_PROJECT:-settlebot}
env_file=${SETTLEBOT_ENV_FILE:-/etc/settlebot/settlebot.env}
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"

for tool in docker age tar sha256sum flock mktemp date grep; do
  command -v "$tool" >/dev/null 2>&1 || die "Install $tool first."
done

[[ $project =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "SETTLEBOT_PROJECT is not a valid project name."
[[ -f $env_file && -r $env_file ]] || die "Cannot read the env file at $env_file."
[[ -f $recipients && -r $recipients ]] || die "Cannot read the recipients file."
[[ -d $output_dir && -w $output_dir ]] || die "The output directory must exist and be writable."
if grep -q 'AGE-SECRET-KEY' -- "$recipients"; then
  die "The recipients file contains a private key. Supply public keys only."
fi
output_dir="$(cd -- "$output_dir" && pwd -P)"

# Shell variables would override the env file, so clear them here.
unset POSTGRES_PASSWORD PUBLIC_ORIGIN SITE_ADDRESS ALLOW_SIGNUP HTTP_BIND HTTPS_BIND SETTLEBOT_TAG
unset COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_PROFILES COMPOSE_ENV_FILES

compose() {
  docker compose --project-directory "$root" -f "$root/compose.yaml" \
    -p "$project" --env-file "$env_file" "$@"
}

# One backup or restore at a time for each env file.
exec 9<"$env_file"
flock -n 9 || die "Another backup or restore is using this env file."

for volume in pgdata app_data; do
  docker volume inspect "${project}_${volume}" >/dev/null 2>&1 \
    || die "Volume ${project}_${volume} was not found."
done

running="$(compose ps --status running --services)"
grep -qx 'db' <<<"$running" || die "The db service must be running."

work=''
resume=0

resume_app() {
  compose up --detach --no-deps --no-build --no-recreate \
    --wait --wait-timeout 180 app >&2 || return 1
  resume=0
}

finish() {
  local status=$?
  trap - EXIT
  trap '' INT TERM HUP
  set +e
  if (( resume )); then
    if ! resume_app; then
      printf 'The app did not become healthy. Check its logs now.\n' >&2
      status=1
    fi
  fi
  if [[ -n $work ]]; then
    rm -rf -- "$work"
  fi
  exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
final="$output_dir/$project-$stamp.settlebot-backup.tar"
[[ ! -e $final ]] || die "The target file already exists."
work="$(mktemp -d "$output_dir/.settlebot-backup.XXXXXXXX")"

printf 'Pausing the app.\n'
if grep -qx 'app' <<<"$running"; then
  resume=1
fi
compose stop app >&2

still_running="$(docker ps -q \
  --filter "label=com.docker.compose.project=$project" \
  --filter "label=com.docker.compose.service=app")"
[[ -z $still_running ]] || die "An app container is still running."

printf 'Encrypting the database.\n'
compose exec -T db pg_dump -U settlebot -d settlebot \
  --format=custom --no-owner --no-privileges </dev/null \
  | age -R "$recipients" -o "$work/database.dump.age"

printf 'Encrypting the workspace files.\n'
compose run --rm --no-deps -T --entrypoint sh app -c \
  'test -s /var/lib/settlebot/.cookie-key && exec tar -C /var/lib/settlebot -czf - .' </dev/null \
  | age -R "$recipients" -o "$work/files.tar.gz.age"

if (( resume )); then
  printf 'Resuming the app.\n'
  resume_app || die "The copy finished, but the app did not become healthy."
fi

[[ -s $work/database.dump.age && -s $work/files.tar.gz.age ]] || die "An encrypted part is empty."

printf 'settlebot-backup-1\n' >"$work/format.txt"
(
  cd -- "$work"
  sha256sum database.dump.age files.tar.gz.age >SHA256SUMS
  tar -cf bundle.partial SHA256SUMS database.dump.age files.tar.gz.age format.txt
)

[[ ! -e $final ]] || die "The target file already exists."
mv -- "$work/bundle.partial" "$final"

printf 'Backup saved to %s\n' "$final"
printf 'Copy it to another machine and test a restore.\n'
