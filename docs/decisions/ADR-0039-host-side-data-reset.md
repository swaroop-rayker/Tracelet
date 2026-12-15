# ADR-0039 — A one-time, host-side data reset (`tl reset`)

**Status:** Accepted (2026-12-15). Requested by the repository owner ("I want to start fresh:
remove the account I have, or an option to delete the account and purge all data linked to
it"); the host-side command and a final off-box backup chosen by the owner from the options
offered.
**Deciders:** repository owner
**Amends:** SPEC F12.AC12, adds F12.AC15 (SPEC §11 row 47); RUNBOOK §9a
**Relates to:** F8.AC13 (an owner always exists), F12.AC8 (purges), F12.AC9-AC11 (backups),
CLAUDE.md invariant 9

---

## Context

The owner wants to begin again with no admins, links or visits from the test period. Nothing
in the product does that:

- **F8.AC13** forbids deleting the last owner, in the database itself (a deferred constraint
  trigger), and the owner is the only admin.
- **F12.AC12** says `admins`, `links`, `geofences`, `audit_log` and others must never be lost.
- Retention purges (F12.AC8) remove old visits only.

A web control that erases everything was considered and declined: a stolen session or a
cross-site mistake could then erase the whole system, and the result -- no admin at all --
can only be recovered on the host anyway (`tracelet admin bootstrap`).

## Decision

`./scripts/tl reset` on the VM, run by someone with shell access:

1. **Confirms by typing.** It prints what will be erased and kept and requires the word
   `ERASE` typed at the prompt; with no terminal it refuses.
2. **Takes a final backup first.** `pg_dump -Fc` as the PostgreSQL superuser to
   `~/tracelet-final-<UTC stamp>.dump`, mode 0600, outside the checkout and outside every
   volume, then prints its SHA-256 and the `gcloud compute scp` line that copies it to a PC.
   If the dump fails, nothing is erased. Restoring it needs `ip_key` from the password-manager
   note, as every backup does (RUNBOOK §6).
3. **Stops the api** (and with it the scheduler), so nothing writes during the reset. Caddy
   keeps running: until the api is back, the fallback pages (ADR-0029) still redirect.
4. **Erases in one transaction** (`db/reset.sql`, run as the superuser): every table in
   `public` **except** the system tables below is emptied. Rows in kept tables that point at
   an erased row (`updated_by`, `created_by`) are set to NULL first. The transaction runs
   with `session_replication_role = replica`, which suspends triggers, including F8.AC13's
   owner trigger: with every admin erased there is deliberately no owner until step 6. A kept
   table with a non-null reference into an erased table aborts the whole transaction.
5. **Empties the backup volume** (every old dump holds the erased data) and writes the reset
   into the new `audit_log` (`system.data_reset`, with the row counts erased per table).
6. **Starts the api and creates a new owner**: `tracelet admin bootstrap --email <address>`
   prints a one-time enrolment link (F8.AC15).

**Kept** (how the system runs; nothing about a person): `alembic_version`, `geo_databases`,
`geo_database_settings`, `asn_profiles`, `rdns_city_codes`, `inference_settings`,
`retention_policy`, `app_settings`. Also kept, outside the database: `.env` and every secret,
`ip_key`, the Origin CA certificate, the geo database files, Caddy's state.

**Erased** -- everything else, which is everything an admin or a visitor created:
admins, their sessions, recovery codes, challenges, tokens, email records and rate-limit
buckets; links, visits, candidates, rollups and the geo cache; geofences, annotations, saved
views, the outbox and link places; ground-truth labels and accuracy runs; backups and restore
checks; and the audit log. A table added later is erased unless added to the kept list, which
is the safe default for anything holding personal data.

## Consequences

- F12.AC12 gains one exception: the owner's deliberate `tl reset`, which keeps a final copy.
- The reset is all or nothing; a failure leaves the database as it was (the backup aside).
- Every share link stops working at once; the fallback pages for erased links are removed when
  the api restarts (it rewrites the fallback directory from the live links).
- The new audit log starts with the reset itself, not with nothing.
- The final backup is the only copy of the erased data; the owner deletes it when they choose.

## Considered and declined

- **A "delete everything" button in Team or System Health** (see Context).
- **Dropping the database volume.** Simpler, but it also drops the geo database records, the
  ASN profiles (a 6.5-minute rebuild that slows every request, ERRORS E79) and the tuning, and
  re-downloads about 480 MB.
- **Deleting only the owner's admin row.** F8.AC13 forbids it, and links, visits and the
  audit log would remain.
