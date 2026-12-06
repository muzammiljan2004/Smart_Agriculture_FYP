-- Three write paths the policies left wider than intended (audit findings 7,
-- 17 and 3). Each is closed at the database, so the browser cannot get around
-- it by talking to PostgREST directly.

-- ------------------------------------------------------------ finding 7
-- "gov managers adjudicate surveys" decides WHICH rows a manager may update,
-- but a policy cannot limit COLUMNS, so a reviewer could also rewrite
-- verified_yield, notes or officer_id -- the ground truth the model is to be
-- validated against. Column privileges do that: reviewing touches exactly
-- these three columns (frontend/src/gov/lib/queries.js), so nothing breaks.
revoke update on public.gov_field_surveys from authenticated;
grant update (status, reviewed_by, reviewed_at) on public.gov_field_surveys to authenticated;

-- ------------------------------------------------------------ finding 17
-- harvest_confirmed / actual_harvest_date are ground truth for the harvest
-- detector. POST /farms/{id}/harvest/confirm validates them (not in the
-- future, not before sowing) and writes with the service role; the farms
-- UPDATE policy let a farmer skip that and write them directly. Refused for
-- the `authenticated` role only, so ml-service (service_role) is unaffected.
create or replace function public.farms_guard_harvest_fields()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  if current_user = 'authenticated' then
    if tg_op = 'INSERT' then
      if new.harvest_confirmed or new.actual_harvest_date is not null then
        raise exception 'harvest is confirmed through the app, not set directly'
          using errcode = '42501';
      end if;
    elsif new.harvest_confirmed is distinct from old.harvest_confirmed
       or new.actual_harvest_date is distinct from old.actual_harvest_date then
      raise exception 'harvest is confirmed through the app, not set directly'
        using errcode = '42501';
    end if;
  end if;
  return new;
end;
$$;

drop trigger if exists farms_guard_harvest_fields on public.farms;
create trigger farms_guard_harvest_fields
  before insert or update on public.farms
  for each row execute function public.farms_guard_harvest_fields();

-- ------------------------------------------------------------ finding 3
-- Only ml-service creates dataset_versions rows: it validates the file and
-- writes storage_path itself. A client INSERT let a researcher choose any
-- storage_path. The portal never inserts here (uploads go through
-- POST /research/datasets), so the policy and the privilege both go.
drop policy if exists "research trainers register datasets" on public.dataset_versions;
revoke insert on public.dataset_versions from authenticated;
