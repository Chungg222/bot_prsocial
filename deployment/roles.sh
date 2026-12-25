#!/bin/sh
set -eu
# Invoked by the official Postgres entrypoint only on an empty data volume.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v gateway="$GATEWAY_PASSWORD" -v worker="$WORKER_PASSWORD" \
  -v portal="$PORTAL_PASSWORD" -v delivery="$DELIVERY_PASSWORD" <<'SQL'
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE ROLE bot_gateway LOGIN PASSWORD :'gateway';
CREATE ROLE bot_worker LOGIN PASSWORD :'worker';
CREATE ROLE bot_portal LOGIN PASSWORD :'portal';
CREATE ROLE bot_delivery LOGIN PASSWORD :'delivery';
SQL
