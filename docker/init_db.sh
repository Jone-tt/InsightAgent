#!/bin/sh
set -eu

: "${POSTGRES_USER:?POSTGRES_USER is required}"
: "${POSTGRES_DB:?POSTGRES_DB is required}"
: "${AGENT_ADMIN_PASSWORD:?AGENT_ADMIN_PASSWORD is required}"
: "${AGENT_READONLY_PASSWORD:?AGENT_READONLY_PASSWORD is required}"

psql --username "$POSTGRES_USER" --dbname postgres --set ON_ERROR_STOP=1 <<'SQL'
SELECT 'CREATE DATABASE langfuse'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'langfuse')\gexec
SQL

psql \
    --username "$POSTGRES_USER" \
    --dbname "$POSTGRES_DB" \
    --set ON_ERROR_STOP=1 \
    --set=database_name="$POSTGRES_DB" \
    --set=agent_admin_password="$AGENT_ADMIN_PASSWORD" \
    --set=agent_readonly_password="$AGENT_READONLY_PASSWORD" \
    --file /etc/insight-agent/init_db.sql
