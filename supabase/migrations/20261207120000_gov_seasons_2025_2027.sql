-- Two new agricultural years for the government portal.
--
-- Same May-to-April convention as 20261003100200_gov_portal_seed.sql. These
-- seasons have no PBS yields yet (PBS publishes after harvest), so they are
-- filled by ml-service/scripts/refresh_gov_season.py with satellite composites,
-- model forecasts and risk alerts only. gov_yield_actuals stays empty for them
-- until the official figures are loaded.
--
-- Apply this, THEN run the refresh script: the portal opens on the newest
-- season, so until the script has run it would open on an empty one.

insert into public.gov_seasons (label, start_date, end_date) values
  ('2025-26', '2025-05-01', '2026-04-30'),
  ('2026-27', '2026-05-01', '2027-04-30')
on conflict (label) do update
  set start_date = excluded.start_date, end_date = excluded.end_date;
