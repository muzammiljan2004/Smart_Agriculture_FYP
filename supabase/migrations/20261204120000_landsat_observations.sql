-- Landsat 8/9 Collection 2 Level 2 observations, one row per farm per date.
--
-- A NEW TABLE rather than new columns on satellite_features, so the Sentinel-2
-- table, its upsert key and every reader of it are untouched. Written only by
-- the ml-service (GET /farms/{id}/landsat?refresh=true) with the service_role
-- key; farmers read their own rows, exactly like satellite_features.
--
-- Apply by hand in Studio -> SQL Editor. Idempotent.

create table if not exists public.landsat_observations (
  id          uuid primary key default gen_random_uuid(),
  farm_id     uuid not null references public.farms (id) on delete cascade,
  date        date not null,
  ndvi        double precision check (ndvi is null or ndvi between -1 and 1),
  ndwi        double precision check (ndwi is null or ndwi between -1 and 1),  -- McFeeters (green/NIR)
  ndmi        double precision check (ndmi is null or ndmi between -1 and 1),  -- Gao (NIR/SWIR1)
  evi         double precision,
  lst_k       double precision check (lst_k is null or lst_k between 250 and 345),
  lst_c       double precision check (lst_c is null or lst_c between -23.15 and 71.85),
  cloud_pct   double precision check (cloud_pct is null or cloud_pct between 0 and 100),
  valid_px    integer check (valid_px is null or valid_px >= 0),
  spacecraft  text check (spacecraft is null or spacecraft in ('LANDSAT_8', 'LANDSAT_9')),
  fetched_at  timestamptz not null default now(),
  unique (farm_id, date)
);

-- The unique constraint already indexes (farm_id, date); /predict reads a
-- date range for one farm, which that index serves.

alter table public.landsat_observations enable row level security;

-- Same shape as "own farm features readable" on satellite_features after
-- 20260923210707_advisor_fixes.sql: `to authenticated`, and auth.uid()
-- wrapped in a sub-select so it is evaluated once, not per row.
drop policy if exists "own farm landsat readable" on public.landsat_observations;
create policy "own farm landsat readable" on public.landsat_observations
  for select to authenticated using (exists (
    select 1 from public.farms f
    where f.id = farm_id and f.owner_id = (select auth.uid())
  ));

-- No insert/update/delete policy: like satellite_features, only service_role
-- writes here, and RLS denies everyone else by default.
revoke all on public.landsat_observations from anon;
