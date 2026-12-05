-- The role the Pane reads the Run Record with: it can select what the Pane
-- draws from and nothing else. It cannot log in; the Install makes a login
-- user and grants it this role (README.md, "Read-only role"). Where the
-- service's own user may not create roles, the Install creates the role first
-- (an operator-managed role, for instance) and this file only grants.
-- Until that role exists the service still starts, and the grants below are
-- skipped with a notice; the migrator runs this file again on every start, so
-- they apply on the first start after the role appears.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'run_record_reader') THEN
        BEGIN
            CREATE ROLE run_record_reader NOLOGIN;
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE NOTICE 'run_record_reader does not exist and this user may not create it: the Install creates it';
        END;
    END IF;
END
$$;

-- PostgreSQL 14 and older let everyone create tables in public, which would let
-- this role make tables of its own and write to them. The Run Record has a
-- database of its own, so nothing else needs that.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'run_record_reader') THEN
        REVOKE ALL ON heads, entries, attempts FROM run_record_reader;
        GRANT USAGE ON SCHEMA public TO run_record_reader;
        GRANT SELECT ON heads, entries, attempts TO run_record_reader;
    END IF;
END
$$;
