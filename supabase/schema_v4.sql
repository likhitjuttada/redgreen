-- RedGreen schema v4 — persist regression-gate stats per agent.
-- Run once in Supabase SQL Editor after v3. Idempotent.
--
-- Phase 3 of the tournament runs the repo's existing tests against each
-- candidate's patched snapshot and reports which pre-existing tests broke.
-- Surfacing regressions_broken lets the plugin show "GREEN + 4/4 peer +
-- 0 regressions" (or amber "WARN 2 regressions") — the demo beat that
-- proves the fourth gate is earning its keep.

alter table agents add column if not exists regressions_broken int not null default 0;
alter table agents add column if not exists regressions_list   text[];

-- No backfill needed — pre-v4 rows keep 0 / NULL, which the plugin renders
-- as "no regression data" without decorating the row.
