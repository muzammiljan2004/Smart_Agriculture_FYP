-- Field boundaries: an optional drawn polygon per farm, and the masking
-- provenance of every satellite row.
--
-- Apply by hand in Studio -> SQL Editor, AFTER 20261204120000_landsat_observations.sql.
-- Idempotent. The ml-service and the farmer portal both need this applied
-- before they are deployed: they select the new columns.
--
-- POINT FARMS ARE UNCHANGED. polygon is nullable, boundary_source defaults to
-- 'point', and every existing satellite_features row is marked 'point'.
--
-- CONVENTIONS, since nothing before this read or wrote geometry through
-- PostgREST:
--   * PostGIS lives in the `extensions` schema (20260923210707_advisor_fixes),
--     so types and functions are schema-qualified or reached via search_path.
--   * WRITE through public.set_farm_boundary(farm, geojson), an RPC that
--     validates and explains. A trigger derives area_ha, the centroid and
--     boundary_source on EVERY write, so a direct PATCH of `polygon` cannot
--     store a forged area or a stale centroid either.
--   * READ through the computed field public.polygon_geojson(farms):
--     select=*,polygon_geojson returns the boundary as a GeoJSON object.
--
-- The numbers below are mirrored in ml-service/app/boundary.py and
-- frontend/src/lib/boundary.js; tests/test_field_boundary.py checks all three.

-- ------------------------------------------------------------------ farms

alter table public.farms
  add column if not exists polygon         extensions.geometry(Polygon, 4326),
  add column if not exists area_ha         numeric,
  add column if not exists boundary_source text not null default 'point';

create index if not exists farms_polygon_gist on public.farms using gist (polygon);

alter table public.farms drop constraint if exists farms_boundary_source_check;
alter table public.farms add constraint farms_boundary_source_check
  check (boundary_source in ('point', 'drawn'));

alter table public.farms drop constraint if exists farms_boundary_consistent;
alter table public.farms add constraint farms_boundary_consistent
  check ((boundary_source = 'drawn') = (polygon is not null));

alter table public.farms drop constraint if exists farms_area_ha_range;
alter table public.farms add constraint farms_area_ha_range
  check (area_ha is null or area_ha between 0.05 and 500);

-- Punjab envelope: the PUNJAB_BBOX of frontend/src/lib/fieldloc.js.
alter table public.farms drop constraint if exists farms_polygon_in_punjab;
alter table public.farms add constraint farms_polygon_in_punjab
  check (polygon is null or extensions.st_coveredby(
    polygon, extensions.st_makeenvelope(69.0, 27.5, 75.5, 34.2, 4326)));

alter table public.farms drop constraint if exists farms_polygon_valid;
alter table public.farms add constraint farms_polygon_valid
  check (polygon is null or (extensions.st_isvalid(polygon)
                             and extensions.st_nrings(polygon) = 1
                             and extensions.st_npoints(polygon) <= 201));

-- Derive, never trust. Runs as the caller (SECURITY INVOKER is the default);
-- it only rewrites the row being written, which RLS has already admitted.
create or replace function public.farms_boundary_derive()
returns trigger
language plpgsql
set search_path = public, extensions, pg_temp
as $$
begin
  if new.polygon is not null then
    new.polygon         := st_setsrid(new.polygon, 4326);
    new.area_ha         := round((st_area(new.polygon::geography) / 10000)::numeric, 4);
    new.gps_lat         := st_y(st_centroid(new.polygon));
    new.gps_lng         := st_x(st_centroid(new.polygon));
    new.boundary_source := 'drawn';
    -- area_hectares sized the old point circle and is still read by the
    -- point path and the UI; the measured area replaces the farmer's guess.
    new.area_hectares   := least(new.area_ha, 10000);
  else
    new.boundary_source := 'point';
    new.area_ha         := null;
  end if;
  return new;
end;
$$;

-- EVERY insert and update, not just `update of polygon`: otherwise a PATCH of
-- area_ha or gps_lat alone would skip the trigger and store a forged area or
-- a centroid that is not the polygon's. On a point farm it only pins
-- boundary_source='point' and area_ha=null, which is cheap.
drop trigger if exists farms_boundary_derive on public.farms;
create trigger farms_boundary_derive
  before insert or update on public.farms
  for each row execute function public.farms_boundary_derive();

-- The write path. SECURITY INVOKER: the UPDATE below runs under the caller's
-- own RLS, so it can only touch a farm the "own farms updatable" policy
-- admits. A farm that is not theirs is simply not found.
create or replace function public.set_farm_boundary(p_farm_id uuid, p_boundary jsonb)
returns jsonb
language plpgsql
security invoker
set search_path = public, extensions, pg_temp
as $$
declare
  g    geometry;
  a_ha numeric;
  out  jsonb;
begin
  if p_boundary is null then
    update public.farms set polygon = null where id = p_farm_id;
    if not found then
      raise exception 'No farm % for this account.', p_farm_id using errcode = 'P0002';
    end if;
    return jsonb_build_object('farm_id', p_farm_id, 'boundary_source', 'point');
  end if;

  begin
    g := st_setsrid(st_geomfromgeojson(p_boundary::text), 4326);
  exception when others then
    raise exception 'The boundary is not valid GeoJSON.' using errcode = '22023';
  end;

  if geometrytype(g) <> 'POLYGON' then
    raise exception 'The boundary must be a single polygon, not %.', geometrytype(g)
      using errcode = '22023';
  end if;
  if st_nrings(g) <> 1 then
    raise exception 'The boundary must be one outline with no holes.' using errcode = '22023';
  end if;
  if st_npoints(g) > 201 then
    raise exception 'The boundary has % corners; the limit is 200.', st_npoints(g) - 1
      using errcode = '22023';
  end if;
  if not st_isvalid(g) then
    raise exception 'The boundary crosses itself or is malformed (%).', st_isvalidreason(g)
      using errcode = '22023';
  end if;
  if not st_coveredby(g, st_makeenvelope(69.0, 27.5, 75.5, 34.2, 4326)) then
    raise exception 'The field is outside Punjab.' using errcode = '22023';
  end if;
  a_ha := st_area(g::geography) / 10000;
  if a_ha < 0.05 or a_ha > 500 then
    raise exception 'The field is % ha; it must be between 0.05 and 500 ha.', round(a_ha, 3)
      using errcode = '22023';
  end if;

  update public.farms set polygon = g where id = p_farm_id
    returning jsonb_build_object(
      'farm_id', id, 'area_ha', area_ha, 'gps_lat', gps_lat, 'gps_lng', gps_lng,
      'boundary_source', boundary_source,
      'polygon_geojson', st_asgeojson(polygon)::jsonb)
    into out;
  if out is null then
    raise exception 'No farm % for this account.', p_farm_id using errcode = 'P0002';
  end if;
  return out;
end;
$$;

revoke execute on function public.set_farm_boundary(uuid, jsonb) from public, anon;
grant  execute on function public.set_farm_boundary(uuid, jsonb) to authenticated;

-- The read path: a PostgREST computed field. Same RLS as the row it is
-- called on, because it only reads that row.
create or replace function public.polygon_geojson(f public.farms)
returns jsonb
language sql
stable
set search_path = public, extensions, pg_temp
as $$
  select case when f.polygon is null then null else st_asgeojson(f.polygon)::jsonb end
$$;

revoke execute on function public.polygon_geojson(public.farms) from public, anon;
grant  execute on function public.polygon_geojson(public.farms) to authenticated, service_role;

-- No new farms policy: the four existing ones ("own farms readable /
-- insertable / updatable / deletable", `to authenticated`, owner_id =
-- (select auth.uid())) are row policies and already cover these columns.

-- --------------------------------------------------- satellite provenance

alter table public.satellite_features
  add column if not exists feature_geometry     text not null default 'point',
  add column if not exists masking_version      text,
  add column if not exists valid_pixel_fraction double precision,
  add column if not exists effective_area_ha    double precision,
  add column if not exists px_ndvi_median       double precision,
  add column if not exists px_ndvi_tmean        double precision,
  add column if not exists px_outlier_frac      double precision;

alter table public.satellite_features drop constraint if exists satellite_features_geometry_marker;
alter table public.satellite_features add constraint satellite_features_geometry_marker
  check ((feature_geometry = 'point' and masking_version is null)
         or feature_geometry = 'polygon:' || masking_version);

alter table public.satellite_features drop constraint if exists satellite_features_mask_ranges;
alter table public.satellite_features add constraint satellite_features_mask_ranges
  check ((valid_pixel_fraction is null or valid_pixel_fraction between 0 and 1)
         and (effective_area_ha is null or effective_area_ha >= 0)
         and (px_ndvi_median is null or px_ndvi_median between -1 and 1)
         and (px_ndvi_tmean is null or px_ndvi_tmean between -1 and 1)
         and (px_outlier_frac is null or px_outlier_frac between 0 and 1));

-- Same treatment for Landsat rows (table from 20261204120000).
alter table public.landsat_observations
  add column if not exists feature_geometry     text not null default 'point',
  add column if not exists masking_version      text,
  add column if not exists valid_pixel_fraction double precision,
  add column if not exists effective_area_ha    double precision;

alter table public.landsat_observations drop constraint if exists landsat_observations_geometry_marker;
alter table public.landsat_observations add constraint landsat_observations_geometry_marker
  check ((feature_geometry = 'point' and masking_version is null)
         or feature_geometry = 'polygon:' || masking_version);

-- No new satellite_features policy: "own farm features readable" is a row
-- policy, and these are columns of the same rows. Only service_role writes.

-- ------------------------------------------------------ mask preview cache

-- One cached preview per farm. Keyed by a hash of the boundary + masking
-- version + window, so reopening the page serves this row instead of
-- re-running Earth Engine, and an edited boundary invalidates it by itself.
create table if not exists public.field_mask_previews (
  farm_id              uuid primary key references public.farms (id) on delete cascade,
  cache_key            text not null,
  png_base64           text not null check (char_length(png_base64) <= 400000),
  bounds               jsonb not null,
  valid_pixel_fraction double precision check (valid_pixel_fraction between 0 and 1),
  effective_area_ha    double precision check (effective_area_ha >= 0),
  meta                 jsonb not null default '{}'::jsonb,
  created_at           timestamptz not null default now()
);

alter table public.field_mask_previews enable row level security;

drop policy if exists "own farm mask preview readable" on public.field_mask_previews;
create policy "own farm mask preview readable" on public.field_mask_previews
  for select to authenticated using (exists (
    select 1 from public.farms f
    where f.id = farm_id and f.owner_id = (select auth.uid())
  ));

revoke all on public.field_mask_previews from anon;
