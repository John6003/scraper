-- Run this once in the Supabase SQL Editor to create isolated BetExplorer tables
-- with the exact same schema, constraints, and indexes as the Odds API tables.

CREATE TABLE IF NOT EXISTS public.betexplorer_match_registry
  (LIKE public.match_registry INCLUDING ALL);

CREATE TABLE IF NOT EXISTS public.betexplorer_odds_snapshots
  (LIKE public.odds_snapshots INCLUDING ALL);
