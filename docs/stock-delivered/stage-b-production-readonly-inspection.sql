-- ============================================================================
-- Stock Delivered - Stage B: production metadata inspection (READ ONLY)
-- ============================================================================
-- Target   : Render resource ayushwellness-oms-db
-- Database : ayushwellness_oms (PostgreSQL 17)
-- Status   : FOR REVIEW. This script has not been executed or tested anywhere.
--
-- What it does
--   * Reads PostgreSQL system catalogs only (pg_catalog).
--   * Reads no rows from any application table.
--   * Contains no INSERT, UPDATE, DELETE, TRUNCATE, CREATE, ALTER, DROP,
--     GRANT, REVOKE, COPY, DO block or migration.
--   * Calls only built-in catalog, information and privilege-check functions.
--   * Runs in one READ ONLY transaction and ends with ROLLBACK.
--   * Does not print passwords, connection strings, function source, view
--     definitions, column defaults, policy expressions, foreign-server options
--     or the values of custom settings (any of these could hold a secret).
--   (SET LOCAL below changes timeouts for this transaction only.)
--
-- ----------------------------------------------------------------------------
-- HOW TO RUN IT MANUALLY
-- ----------------------------------------------------------------------------
-- 1. Review the whole file first.
--
-- 2. Use psql. The script relies on psql commands (\set, \qecho), so it will
--    not run unchanged in pgAdmin, DBeaver or the Render web UI.
--
-- 3. Use whichever existing login you are authorised to use for a manual
--    inspection. The system catalogs queried here are normally readable by any
--    login. If that login can write (for example the database owner), the
--    read-only settings below prevent accidents but are NOT a security
--    boundary: the same login could switch them off. Run only this reviewed
--    file, with -f, and type nothing else into that session.
--
-- 4. In a new PowerShell window, from the repository root. Take the host, port
--    and user name from the Render dashboard (external connection). Do NOT
--    paste the connection URL or the password into a command: both can be
--    saved in shell history. -W makes psql prompt for the password.
--
--      $env:PGOPTIONS = '-c default_transaction_read_only=on'
--      $env:PGSSLMODE = 'require'
--      New-Item -ItemType Directory -Force "$HOME\oms-inspection" | Out-Null
--      psql -X -W -h <host> -p <port> -U <user> -d ayushwellness_oms `
--        -v ON_ERROR_STOP=1 `
--        -f docs\stock-delivered\stage-b-production-readonly-inspection.sql `
--        -o "$HOME\oms-inspection\stage-b-result.txt"
--      Remove-Item Env:PGOPTIONS, Env:PGSSLMODE
--
--    -X          ignores any personal psqlrc file.
--    PGOPTIONS   makes the session read-only before the first statement.
--    -o          writes the results to a file outside the repository.
--
--    PGSSLMODE=require encrypts the connection but does not verify the server's
--    certificate. Use verify-full instead if your psql has a trusted root
--    certificate configured.
--
-- 5. Check section 0 of the output before trusting the run:
--      current_database       = ayushwellness_oms
--      server_version         = 17.x
--      transaction_read_only  = on
--      session_default_read_only = on
--    The script stops at the first error. If it stops, do not edit statements
--    inside the live session; send back the error text with any host name
--    removed.
--
-- 6. Before sharing the result file, look through it. It has no customer data
--    or passwords, but it does list role, table and function names, which is
--    sensitive security information. Share it privately and do not commit it.
-- ============================================================================

\set ON_ERROR_STOP on
\pset pager off
\pset null '(null)'

-- Name pattern used only to HIGHLIGHT possibly relevant tables. Section 2 lists
-- every table, so nothing is hidden if a name does not match.
\set relevant '(ship|track|awb|order|item|product|variant|courier|carrier|warehouse|user|role|permission|integration|inventory|stock|ledger|ims|alembic)'

BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
SET LOCAL lock_timeout = '2s';
SET LOCAL idle_in_transaction_session_timeout = '60s';
SET LOCAL search_path = pg_catalog;


\qecho
\qecho ===== 0. Safety check =====
SELECT current_database()                              AS current_database,
       current_setting('server_version')               AS server_version,
       current_setting('transaction_read_only')        AS transaction_read_only,
       current_setting('default_transaction_read_only') AS session_default_read_only,
       current_user                                    AS "current_user",
       session_user                                    AS "session_user",
       now()                                           AS inspected_at;


\qecho
\qecho ===== 1a. Database: owner and size =====
SELECT d.datname,
       pg_get_userbyid(d.datdba)          AS owner,
       pg_encoding_to_char(d.encoding)    AS encoding,
       d.datconnlimit                     AS connection_limit,
       pg_size_pretty(pg_database_size(d.oid)) AS size
  FROM pg_database d
 WHERE d.datname = current_database();

\qecho ===== 1b. Schemas =====
SELECT n.nspname AS schema_name, pg_get_userbyid(n.nspowner) AS owner
  FROM pg_namespace n
 WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 ORDER BY 1;

\qecho ===== 1c. Installed extensions (some, such as dblink, can bypass read-only intent) =====
SELECT e.extname, e.extversion, n.nspname AS schema_name
  FROM pg_extension e
  JOIN pg_namespace n ON n.oid = e.extnamespace
 ORDER BY 1;

\qecho ===== 1d. Foreign servers (names only; options are not shown) =====
SELECT s.srvname, w.fdwname, pg_get_userbyid(s.srvowner) AS owner
  FROM pg_foreign_server s
  JOIN pg_foreign_data_wrapper w ON w.oid = s.srvfdw
 ORDER BY 1;


\qecho
\qecho ===== 2. All tables, views and sequences outside system schemas =====
SELECT n.nspname AS schema_name,
       c.relname AS object_name,
       CASE c.relkind WHEN 'r' THEN 'table'
                      WHEN 'p' THEN 'partitioned table'
                      WHEN 'v' THEN 'view'
                      WHEN 'm' THEN 'materialized view'
                      WHEN 'f' THEN 'foreign table'
                      WHEN 'S' THEN 'sequence' END AS object_type,
       pg_get_userbyid(c.relowner) AS owner,
       c.relrowsecurity            AS rls_enabled,
       c.relforcerowsecurity       AS rls_forced,
       CASE WHEN c.relkind = 'v'
            THEN coalesce(c.reloptions::text ~* 'security_invoker=(true|on|1)', false)
       END                         AS view_security_invoker
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 ORDER BY 1, 3, 2;


\qecho
\qecho ===== 3a. Possibly relevant tables (name match; confirm manually) =====
SELECT n.nspname AS schema_name,
       c.relname AS table_name,
       c.relkind AS kind,
       c.reltuples::bigint AS planner_row_estimate
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
   AND c.relname ~* :'relevant'
 ORDER BY 1, 2;

\qecho ===== 3b. Columns of possibly relevant tables (defaults are not shown) =====
SELECT n.nspname AS schema_name,
       c.relname AS table_name,
       a.attnum  AS position,
       a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS data_type,
       NOT a.attnotnull AS nullable
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
 WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
   AND c.relname ~* :'relevant'
 ORDER BY 1, 2, 3;

\qecho ===== 3c. Primary, unique and foreign keys of possibly relevant tables =====
SELECT n.nspname  AS schema_name,
       c.relname  AS table_name,
       k.conname  AS constraint_name,
       CASE k.contype WHEN 'p' THEN 'primary key'
                      WHEN 'u' THEN 'unique'
                      WHEN 'f' THEN 'foreign key' END AS constraint_type,
       (SELECT string_agg(a.attname, ', ' ORDER BY u.ord)
          FROM unnest(k.conkey) WITH ORDINALITY AS u(attnum, ord)
          JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.attnum) AS columns,
       CASE WHEN k.contype = 'f' THEN k.confrelid::regclass::text END AS referenced_table
  FROM pg_constraint k
  JOIN pg_class c ON c.oid = k.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE k.contype IN ('p', 'u', 'f')
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
   AND c.relname ~* :'relevant'
 ORDER BY 1, 2, 4, 3;

\qecho ===== 3d. Row-level security policies (expressions are not shown) =====
SELECT n.nspname AS schema_name,
       c.relname AS table_name,
       p.polname AS policy_name,
       p.polcmd  AS command,
       p.polpermissive AS permissive,
       (SELECT string_agg(CASE WHEN r = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(r)::text END, ', ')
          FROM unnest(p.polroles) AS r) AS applies_to
  FROM pg_policy p
  JOIN pg_class c ON c.oid = p.polrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 ORDER BY 1, 2, 3;


\qecho
\qecho ===== 4a. Roles and attributes (includes built-in pg_ roles) =====
SELECT r.rolname,
       r.rolcanlogin    AS can_login,
       r.rolsuper       AS superuser,
       r.rolcreatedb    AS create_db,
       r.rolcreaterole  AS create_role,
       r.rolinherit     AS inherit_default,
       r.rolreplication AS replication,
       r.rolbypassrls   AS bypass_rls,
       r.rolconnlimit   AS connection_limit,
       r.rolvaliduntil  AS valid_until
  FROM pg_roles r
 ORDER BY (r.rolname ~ '^pg_'), r.rolname;

\qecho ===== 4b. Per-role and per-database settings (most values hidden) =====
SELECT coalesce(r.rolname::text, '(all roles)')   AS role_name,
       coalesce(d.datname::text, '(all databases)') AS database_name,
       split_part(cfg, '=', 1) AS setting,
       CASE WHEN split_part(cfg, '=', 1) IN
                 ('default_transaction_read_only', 'statement_timeout',
                  'idle_in_transaction_session_timeout', 'lock_timeout')
            THEN substr(cfg, strpos(cfg, '=') + 1)
            ELSE '(hidden)' END AS value
  FROM pg_db_role_setting s
  LEFT JOIN pg_roles r    ON r.oid = s.setrole
  LEFT JOIN pg_database d ON d.oid = s.setdatabase
 CROSS JOIN LATERAL unnest(s.setconfig) AS cfg
 WHERE s.setdatabase = 0
    OR s.setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())
 ORDER BY 1, 2, 3;


\qecho
\qecho ===== 5a. Explicit and default table/view/sequence grants (owner rows included) =====
SELECT n.nspname AS schema_name,
       c.relname AS object_name,
       c.relkind AS kind,
       CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee)::text END AS grantee,
       string_agg(x.privilege_type || CASE WHEN x.is_grantable THEN ' (grantable)' ELSE '' END,
                  ', ' ORDER BY x.privilege_type) AS privileges
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 CROSS JOIN LATERAL aclexplode(coalesce(
         c.relacl,
         acldefault(CASE WHEN c.relkind = 'S' THEN 's'::"char" ELSE 'r'::"char" END, c.relowner)
       )) AS x
 WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 GROUP BY 1, 2, 3, 4
 ORDER BY 1, 2, 4;

\qecho ===== 5b. Column-level grants =====
SELECT n.nspname AS schema_name,
       c.relname AS table_name,
       a.attname AS column_name,
       CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee)::text END AS grantee,
       x.privilege_type,
       x.is_grantable
  FROM pg_attribute a
  JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 CROSS JOIN LATERAL aclexplode(a.attacl) AS x
 WHERE a.attacl IS NOT NULL AND NOT a.attisdropped
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 ORDER BY 1, 2, 3, 4, 5;

\qecho ===== 5c. Default privileges for objects created in future =====
SELECT pg_get_userbyid(d.defaclrole) AS for_objects_created_by,
       coalesce(n.nspname::text, '(all schemas)') AS schema_name,
       d.defaclobjtype AS object_type,
       CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee)::text END AS grantee,
       x.privilege_type,
       x.is_grantable
  FROM pg_default_acl d
  LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
 CROSS JOIN LATERAL aclexplode(d.defaclacl) AS x
 ORDER BY 1, 2, 3, 4, 5;

\qecho ===== 5d. Effective table access per role (counts; includes PUBLIC and inherited) =====
SELECT r.rolname,
       r.rolcanlogin AS can_login,
       count(*) AS objects_checked,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'SELECT'))     AS can_select,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'INSERT')
                           OR has_any_column_privilege(r.oid, c.oid, 'INSERT')) AS can_insert,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'UPDATE')
                           OR has_any_column_privilege(r.oid, c.oid, 'UPDATE')) AS can_update,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'DELETE'))     AS can_delete,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'TRUNCATE'))   AS can_truncate,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'REFERENCES')) AS can_reference,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'TRIGGER'))    AS can_trigger,
       count(*) FILTER (WHERE has_table_privilege(r.oid, c.oid, 'MAINTAIN'))   AS can_maintain
  FROM pg_roles r
 CROSS JOIN pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE r.rolname !~ '^pg_'
   AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 GROUP BY r.rolname, r.rolcanlogin
 ORDER BY 1;

\qecho ===== 5e. Effective sequence write access per role =====
SELECT r.rolname,
       count(*) AS sequences_checked,
       count(*) FILTER (WHERE CASE WHEN c.relkind = 'S'
                                   THEN has_sequence_privilege(r.oid, c.oid, 'USAGE') END)  AS can_use,
       count(*) FILTER (WHERE CASE WHEN c.relkind = 'S'
                                   THEN has_sequence_privilege(r.oid, c.oid, 'UPDATE') END) AS can_update
  FROM pg_roles r
 CROSS JOIN pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE r.rolname !~ '^pg_'
   AND c.relkind = 'S'
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 GROUP BY r.rolname
 ORDER BY 1;


\qecho
\qecho ===== 6a. Explicit and default schema grants =====
SELECT n.nspname AS schema_name,
       CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee)::text END AS grantee,
       x.privilege_type,
       x.is_grantable
  FROM pg_namespace n
 CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl, acldefault('n'::"char", n.nspowner))) AS x
 WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 ORDER BY 1, 2, 3;

\qecho ===== 6b. Effective schema privileges per role =====
SELECT r.rolname,
       n.nspname AS schema_name,
       has_schema_privilege(r.oid, n.oid, 'USAGE')  AS has_usage,
       has_schema_privilege(r.oid, n.oid, 'CREATE') AS has_create
  FROM pg_roles r
 CROSS JOIN pg_namespace n
 WHERE r.rolname !~ '^pg_'
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 ORDER BY 1, 2;

\qecho ===== 6c. Explicit and default database grants (PUBLIC often has TEMPORARY) =====
SELECT CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee)::text END AS grantee,
       x.privilege_type,
       x.is_grantable
  FROM pg_database d
 CROSS JOIN LATERAL aclexplode(coalesce(d.datacl, acldefault('d'::"char", d.datdba))) AS x
 WHERE d.datname = current_database()
 ORDER BY 1, 2;

\qecho ===== 6d. Effective database privileges per role =====
SELECT r.rolname,
       has_database_privilege(r.oid, current_database(), 'CONNECT')   AS can_connect,
       has_database_privilege(r.oid, current_database(), 'CREATE')    AS can_create,
       has_database_privilege(r.oid, current_database(), 'TEMPORARY') AS can_temp
  FROM pg_roles r
 WHERE r.rolname !~ '^pg_'
 ORDER BY 1;


\qecho
\qecho ===== 7a. Direct role memberships (PostgreSQL 16+ grant options) =====
SELECT pg_get_userbyid(m.member)  AS member,
       pg_get_userbyid(m.roleid)  AS member_of,
       pg_get_userbyid(m.grantor) AS granted_by,
       m.admin_option,
       m.inherit_option,
       m.set_option
  FROM pg_auth_members m
 ORDER BY 1, 2, 3;

\qecho ===== 7b. Direct and indirect memberships =====
-- privileges_inherited : every step in the path has INHERIT, so the member
--                        holds the role's privileges automatically.
-- can_set_role         : every step in the path has SET, so the member can
--                        switch to the role with SET ROLE.
-- Several rows for one pair mean there are several paths.
WITH RECURSIVE membership AS (
    SELECT m.member, m.roleid,
           m.inherit_option AS privileges_inherited,
           m.set_option     AS can_set_role,
           ARRAY[m.member, m.roleid] AS path
      FROM pg_auth_members m
    UNION ALL
    SELECT w.member, m.roleid,
           w.privileges_inherited AND m.inherit_option,
           w.can_set_role AND m.set_option,
           w.path || m.roleid
      FROM membership w
      JOIN pg_auth_members m ON m.member = w.roleid
     WHERE NOT m.roleid = ANY (w.path)
)
SELECT DISTINCT
       pg_get_userbyid(member) AS member,
       pg_get_userbyid(roleid) AS member_of,
       privileges_inherited,
       can_set_role,
       (SELECT string_agg(pg_get_userbyid(p.role_oid)::text, ' -> ' ORDER BY p.ord)
          FROM unnest(path) WITH ORDINALITY AS p(role_oid, ord)) AS membership_path
  FROM membership
 ORDER BY 1, 2, 5;


\qecho
\qecho ===== 8a. SECURITY DEFINER functions and procedures outside system schemas =====
SELECT n.nspname AS schema_name,
       p.proname AS routine_name,
       pg_get_function_identity_arguments(p.oid) AS arguments,
       CASE p.prokind WHEN 'f' THEN 'function' WHEN 'p' THEN 'procedure'
                      WHEN 'a' THEN 'aggregate' WHEN 'w' THEN 'window' END AS routine_type,
       pg_get_userbyid(p.proowner) AS runs_as,
       l.lanname AS language,
       CASE p.provolatile WHEN 'i' THEN 'immutable' WHEN 's' THEN 'stable'
                          WHEN 'v' THEN 'volatile' END AS volatility,
       p.prorettype = 'trigger'::regtype AS is_trigger_function,
       (SELECT cfg FROM unnest(p.proconfig) AS cfg WHERE cfg LIKE 'search_path=%') AS fixed_search_path,
       EXISTS (SELECT 1 FROM pg_depend d
                WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                  AND d.deptype = 'e') AS belongs_to_extension
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
  JOIN pg_language l  ON l.oid = p.prolang
 WHERE p.prosecdef
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 ORDER BY 1, 2, 3;

\qecho ===== 8b. Explicit and default EXECUTE grants on those routines =====
SELECT n.nspname AS schema_name,
       p.proname AS routine_name,
       pg_get_function_identity_arguments(p.oid) AS arguments,
       CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee)::text END AS grantee,
       x.is_grantable
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f'::"char", p.proowner))) AS x
 WHERE p.prosecdef
   AND x.privilege_type = 'EXECUTE'
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
 ORDER BY 1, 2, 3, 4;

\qecho ===== 8c. Which roles can effectively execute them (also needs schema USAGE) =====
SELECT r.rolname,
       n.nspname AS schema_name,
       p.proname AS routine_name,
       pg_get_function_identity_arguments(p.oid) AS arguments,
       has_schema_privilege(r.oid, n.oid, 'USAGE') AS has_schema_usage
  FROM pg_roles r
 CROSS JOIN pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE r.rolname !~ '^pg_'
   AND p.prosecdef
   AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
   AND has_function_privilege(r.oid, p.oid, 'EXECUTE')
 ORDER BY 1, 2, 3, 4;


ROLLBACK;
\qecho
\qecho ===== Inspection finished. Transaction rolled back. =====
