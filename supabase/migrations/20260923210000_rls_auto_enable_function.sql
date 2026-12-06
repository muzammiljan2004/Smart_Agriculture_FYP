-- Audit finding 1: the repo could not rebuild its own schema.
--
-- 20260923210707_advisor_fixes.sql revokes execute on public.rls_auto_enable(),
-- a function the live project already had (installed outside this migration
-- history) but that no migration here creates. A fresh replay -- `supabase db
-- reset`, a new branch, a new environment -- therefore failed at that line.
--
-- Timestamped BEFORE advisor_fixes on purpose, so a replay creates the
-- function first. Guarded, so applying it to the live project, where the
-- function already exists, changes nothing: the live definition is kept.
--
-- The body enables RLS on any table created in `public`, which is what the
-- name and the research migrations' comments describe. Only the FUNCTION is
-- created here; attaching it as an event trigger needs superuser and is left
-- to the platform. Every table in this repo enables RLS explicitly anyway
-- (tests/test_migrations_static.py checks that).

do $outer$
begin
  if not exists (
    select 1 from pg_proc p join pg_namespace n on n.oid = p.pronamespace
    where n.nspname = 'public' and p.proname = 'rls_auto_enable'
  ) then
    execute $fn$
      create function public.rls_auto_enable() returns event_trigger
      language plpgsql security definer set search_path = pg_catalog as $body$
      declare obj record;
      begin
        for obj in
          select * from pg_event_trigger_ddl_commands()
          where command_tag in ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO')
            and object_type = 'table' and schema_name = 'public'
        loop
          execute format('alter table %s enable row level security', obj.object_identity);
        end loop;
      end
      $body$
    $fn$;
  end if;
end
$outer$;
