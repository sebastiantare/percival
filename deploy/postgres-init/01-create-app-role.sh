#!/bin/sh
# Runs once on first container start (empty data dir). Creates the ordinary
# NOSUPERUSER role the app connects as -- superusers bypass row-level
# security entirely, so the app must never run as one (design.md D6; same
# pattern as scripts/devstack.ps1). FORCE ROW LEVEL SECURITY in the
# migrations covers the table-owner bypass, so `percival` owning the
# database is fine.
set -e

psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres <<-EOSQL
	CREATE ROLE percival LOGIN PASSWORD '${PERCIVAL_DB_PASSWORD}' NOSUPERUSER;
	CREATE DATABASE percival OWNER percival;
EOSQL
