#!/bin/bash
# ---------------------------------------------------------------------------
# Tracelet -- least privilege on a cluster initialised by an earlier 01- script
# (ERRORS E105). Idempotent. Runs automatically on an empty volume (after 02-), and on an
# existing one with:   ./scripts/tl db-setup
#
# tracelet_app was a member of pg_read_all_stats "for the System Health page", but nothing
# in the application reads pg_stat_*, and the membership lets it read every session's
# current query text. Revoking membership needs the superuser, so it lives here rather
# than in a migration (tracelet_migrate cannot do it).
# ---------------------------------------------------------------------------
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<-'SQL'
	REVOKE pg_read_all_stats FROM tracelet_app;
SQL

echo "least privilege: tracelet_app holds no pg_read_all_stats"
