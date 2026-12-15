#!/bin/sh
# Replace the database with a dump:  sh deploy/restore.sh deploy/backups/<file>.dump
# All or nothing: if anything fails, the database stays as it was.
set -eu
dump=$(realpath "$1")
cd "$(dirname "$0")"
compose="docker compose -f compose.yml"
$compose stop api worker beat
$compose up -d --wait db
# Roles belong to the server and are not part of a dump.
$compose exec -T db psql -U repolens -d repolens -v ON_ERROR_STOP=1 -q <<'SQL'
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'repolens_app') THEN
    CREATE ROLE repolens_app NOLOGIN;
  END IF;
END $$;
SQL
$compose exec -T db pg_restore -U repolens -d repolens \
  --clean --if-exists --single-transaction --exit-on-error <"$dump"
$compose up -d # migrates, in case the dump is older than the code
