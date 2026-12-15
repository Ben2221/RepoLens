#!/bin/sh
# Dump the database to deploy/backups/ and keep the newest 14 dumps. For cron:
#   15 3 * * * sh /opt/repolens/deploy/backup.sh
# The dumps contain indexed code, private repositories included: copy them somewhere safe.
set -eu
cd "$(dirname "$0")"
umask 077
mkdir -p backups
file="backups/repolens-$(date -u +%Y%m%dT%H%M%SZ).dump"
docker compose -f compose.yml exec -T db pg_dump -U repolens -Fc repolens >"$file.part"
mv "$file.part" "$file" # only complete dumps get the final name
ls -1t backups/*.dump | tail -n +15 | while read -r old; do rm -- "$old"; done
echo "$file"
