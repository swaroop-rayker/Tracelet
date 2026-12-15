-- ---------------------------------------------------------------------------
-- The one-time data reset (ADR-0039, SPEC F12.AC15). Run only by `tl reset`, as the
-- PostgreSQL superuser, after it has taken a final backup and stopped the api:
--
--   psql -v ON_ERROR_STOP=1 -v final_backup=<file name> -f - < db/reset.sql
--
-- Empties every table in `public` except the system tables below, in one transaction:
-- all or nothing. Triggers are suspended (session_replication_role = replica), so the
-- last-owner trigger (F8.AC13) and the foreign-key triggers do not fire; with every admin
-- erased there is deliberately no owner until `tracelet admin bootstrap` runs. Before the
-- deletes, every column of a kept table that points at an erased row is set to NULL; a
-- NOT NULL one aborts the whole reset, which is the safe failure.
--
-- Kept: how the system runs, nothing about a person. A table added later is erased unless
-- it is added here.
-- ---------------------------------------------------------------------------

BEGIN;
SET LOCAL session_replication_role = replica;
SET LOCAL lock_timeout = '10s';

CREATE TEMP TABLE tl_keep (name text PRIMARY KEY) ON COMMIT DROP;
INSERT INTO tl_keep (name) VALUES
    ('alembic_version'),
    ('geo_databases'),
    ('geo_database_settings'),
    ('asn_profiles'),
    ('rdns_city_codes'),
    ('inference_settings'),
    ('retention_policy'),
    ('app_settings');

CREATE TEMP TABLE tl_erased (name text PRIMARY KEY, row_count bigint NOT NULL) ON COMMIT DROP;

DO $reset$
DECLARE
    ref record;
    tbl record;
    erased bigint;
BEGIN
    -- 1. A kept row must not point at a person: foreign keys into erased tables, and the
    --    plain "who changed this" columns that carry an admin id without a foreign key.
    FOR ref IN
        SELECT DISTINCT kept.oid::regclass AS kept_table, col.attname AS column_name
        FROM pg_constraint con
        JOIN pg_class kept ON kept.oid = con.conrelid
        JOIN pg_namespace ns ON ns.oid = kept.relnamespace
        JOIN pg_class target ON target.oid = con.confrelid
        JOIN LATERAL unnest(con.conkey) AS k(attnum) ON true
        JOIN pg_attribute col ON col.attrelid = con.conrelid AND col.attnum = k.attnum
        WHERE con.contype = 'f'
          AND ns.nspname = 'public'
          AND kept.relname IN (SELECT name FROM tl_keep)
          AND target.relname NOT IN (SELECT name FROM tl_keep)
        UNION
        SELECT DISTINCT kept.oid::regclass, col.attname
        FROM pg_class kept
        JOIN pg_namespace ns ON ns.oid = kept.relnamespace
        JOIN pg_attribute col ON col.attrelid = kept.oid AND col.attnum > 0 AND NOT col.attisdropped
        WHERE ns.nspname = 'public'
          AND kept.relname IN (SELECT name FROM tl_keep)
          AND col.attname IN ('created_by', 'updated_by', 'requested_by', 'actor_admin_id')
    LOOP
        EXECUTE format('UPDATE %s SET %I = NULL WHERE %I IS NOT NULL',
                       ref.kept_table, ref.column_name, ref.column_name);
    END LOOP;

    -- 2. Empty every other table: base tables and partitioned parents (a parent's DELETE
    --    reaches its partitions), never a partition on its own, never an extension's table
    --    (PostGIS's spatial_ref_sys).
    FOR tbl IN
        SELECT c.oid::regclass AS table_name, c.relname
        FROM pg_class c
        JOIN pg_namespace ns ON ns.oid = c.relnamespace
        WHERE ns.nspname = 'public'
          AND c.relkind IN ('r', 'p')
          AND NOT c.relispartition
          AND c.relname NOT IN (SELECT name FROM tl_keep)
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
        ORDER BY c.relname
    LOOP
        EXECUTE format('DELETE FROM %s', tbl.table_name);
        GET DIAGNOSTICS erased = ROW_COUNT;
        INSERT INTO tl_erased (name, row_count) VALUES (tbl.relname, erased);
    END LOOP;
END
$reset$;

-- 3. The new audit log begins with the reset itself (CLAUDE.md invariant 9).
INSERT INTO audit_log (action, target_type, target_id, detail)
SELECT 'system.data_reset', 'system', NULL,
       jsonb_build_object(
           'via', 'tl reset',
           'final_backup', :'final_backup',
           'erased', (SELECT jsonb_object_agg(name, row_count) FROM tl_erased),
           'kept', (SELECT jsonb_agg(name ORDER BY name) FROM tl_keep));

SELECT name AS erased_table, row_count FROM tl_erased WHERE row_count > 0 ORDER BY name;

COMMIT;
