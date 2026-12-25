#!/usr/bin/env python3
"""
Zero-credit BetExplorer per-bookmaker odds scraper (H2H + O/U Totals + AH Spreads).

Skips `betting-type-tabs.php` (which geo-filters tabs on US runners) and calls
BetExplorer's direct JSON endpoint with gentle pacing and full retry/backoff
safeguards (HTTP 429, Retry-After, 5xx, network errors):
  https://www.betexplorer.com/match-odds/{raw_mid}/0/{tab}/odds/?lang=en

Saves EVERY individual bookmaker row (e.g. `1xbet`, `888sport`, `betinasia`,
`bets.io`, `betsson`, `bwin`, `cloudbet`, `megapari`, `rainbet`, `unibet`,
`william_hill`) into the isolated `betexplorer_odds_snapshots` table (`BX_ODDS_TABLE`)
using the exact same `market_type` format as `gh_scraper.py`:
  - h2h             (home_price = Home, away_price = Away)
  - totals:<line>   (home_price = Over, away_price = Under)
  - spreads:<line>  (home_price = Home at handicap, away_price = Away at -handicap)

Mirrors `gh_scraper.py` / `betexplorer_scraper.py` Alpha-Zone timing:
  - New match (no snapshot yet)            -> capture opening immediately
  - 2–12h before start                     -> re-poll every ~5 hours
  - 0–2h before start                      -> re-poll every ~30 minutes
  - >12h (already opened) or <0h (started) -> skip
"""
import argparse
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from html import unescape

from betexplorer_scraper import (
    BX_MATCH_TABLE,
    BX_ODDS_TABLE,
    fetch_html,
    parse_match_rows,
    should_poll_alpha_zone,
    valid_pair,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# Market tabs to fetch directly from /match-odds/{raw_mid}/0/{tab}/odds/?lang=en
DEFAULT_TABS = ("ha", "ou", "ah")


def normalize_bookmaker_name(raw_name):
    """Normalize bookmaker display name (e.g. '1xBet' -> '1xbet', 'William Hill' -> 'william_hill')."""
    s = unescape(str(raw_name or "")).strip().lower()
    s = re.sub(r"[^a-z0-9.]+", "_", s).strip("_")
    return s or "unknown"


def parse_bookmaker_rows(html, tab_type):
    """Parse individual bookmaker odds rows from BetExplorer /match-odds/ HTML.

    Returns list of (market_type, bookmaker_slug, home_price, away_price).
    """
    out = []
    name_pat = re.compile(r'in-bookmaker-logo-link--primary[^>]*>(?:<[^>]+>)*([^<]+)</a>', re.I)
    odd_pat = re.compile(r'data-odd="([0-9]+(?:\.[0-9]+)?)"')
    line_pat = re.compile(
        r'(?:data-handicap|data-total|table-main__doubleparameter)[^>]*>?\s*([+-]?\d+(?:\.\d+)?)',
        re.I,
    )

    for row in re.findall(r"<tr[^>]*>.*?</tr>", html, re.S | re.I):
        if "data-odd" not in row:
            continue
        nm = name_pat.search(row)
        if not nm:
            continue
        bk = normalize_bookmaker_name(nm.group(1))
        odds = [float(x) for x in odd_pat.findall(row)]
        if len(odds) < 2:
            continue
        hp, ap = odds[0], odds[1]
        if not valid_pair(hp, ap, min_ovr=0.95, max_ovr=1.30):
            continue

        if tab_type == "ha":
            mtype = "h2h"
        else:
            lm = line_pat.search(row)
            if not lm:
                continue
            try:
                line = float(lm.group(1))
            except ValueError:
                continue
            mtype = f"totals:{line:g}" if tab_type == "ou" else f"spreads:{line:+g}"

        out.append((mtype, bk, hp, ap))
    return out


def fetch_tab_odds(raw_mid, tab, referer_url):
    url = f"https://www.betexplorer.com/match-odds/{raw_mid}/0/{tab}/odds/?lang=en"
    extra = {"Referer": referer_url, "X-Requested-With": "XMLHttpRequest"}
    body = fetch_html(url, extra_headers=extra)
    try:
        html = json.loads(body).get("odds", "")
    except Exception:
        html = body
    parsed = parse_bookmaker_rows(html, tab)
    logger.info(f"[{raw_mid}:{tab}] fetched len={len(html):,} -> parsed={len(parsed):,} bookmaker rows")
    return parsed


def load_recent_snapshot_map(db, match_ids):
    """Fetch latest snapshot per (match_id, bookmaker) for Alpha-Zone throttling."""
    latest = {}
    if not match_ids:
        return latest
    chunk = 100
    for i in range(0, len(match_ids), chunk):
        sub = match_ids[i:i + chunk]
        res = (
            db.table(BX_ODDS_TABLE)
            .select("match_id, bookmaker, market_type, home_price, away_price, scraped_at")
            .in_("match_id", sub)
            .order("scraped_at", desc=True)
            .execute()
        )
        for r in (res.data or []):
            key = (r["match_id"], r["bookmaker"])
            if key not in latest:
                latest[key] = (r["home_price"], r["away_price"], r["scraped_at"])
    return latest


def run(max_matches=20, sleep_s=10.0, write_db=False, tabs=DEFAULT_TABS):
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    html = fetch_html("https://www.betexplorer.com/next/tennis/")
    rows = parse_match_rows(html, "betexplorer_next_today")
    logger.info(f"Found {len(rows):,} upcoming BetExplorer matches today.")

    if not write_db:
        sample = rows[:max(1, min(max_matches, 2))]
        for r in sample:
            raw_mid = r["match_id"].replace("bx_", "", 1)
            for tab in tabs:
                time.sleep(sleep_s)
                try:
                    parsed = fetch_tab_odds(raw_mid, tab, r["url"])
                    logger.info(f"  DRY-RUN | {r['match_id']}:{tab} | rows={len(parsed)} | sample={parsed[:3]}")
                except Exception as e:
                    logger.warning(f"  DRY-RUN | {r['match_id']}:{tab} failed: {e}")
        return

    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")
    if not (supabase_url and supabase_key):
        logger.warning("SUPABASE_URL / SUPABASE_KEY missing — skipping DB write.")
        return

    from supabase import create_client
    db = create_client(supabase_url, supabase_key)

    target_ids = [r["match_id"] for r in rows]
    latest_map = load_recent_snapshot_map(db, target_ids)

    due = []
    for r in rows:
        # Check whether this match has any prior snapshot across any bookmaker
        has_recent = any(
            not should_poll_alpha_zone(latest_map, m_id, bk, r["commence_time"], now_dt)
            for (m_id, bk) in latest_map
            if m_id == r["match_id"]
        )
        if not has_recent:
            due.append(r)
        if len(due) >= max_matches:
            break

    logger.info(f"Alpha-Zone due for per-bookmaker odds: {len(due):,} (capped at {max_matches}).")

    odds_batch = []
    for r in due:
        raw_mid = r["match_id"].replace("bx_", "", 1)
        for tab in tabs:
            time.sleep(sleep_s)
            try:
                parsed = fetch_tab_odds(raw_mid, tab, r["url"])
            except Exception as e:
                logger.warning(f"[{r['match_id']}:{tab}] fetch failed: {e}")
                continue
            for mtype, bk, hp, ap in parsed:
                odds_batch.append({
                    "match_id": r["match_id"],
                    "scraped_at": now_iso,
                    "bookmaker": bk,
                    "market_type": mtype,
                    "home_price": hp,
                    "away_price": ap,
                    "home_liquidity": None,
                    "away_liquidity": None,
                    "last_update": now_iso,
                })

    if odds_batch:
        reg_map = {
            r["match_id"]: {
                "api_event_id": r["match_id"],
                "sport_key": r["sport_key"],
                "commence_time": r["commence_time"],
                "home_player": r["home_player"],
                "away_player": r["away_player"],
            }
            for r in due
        }
        reg_list = list(reg_map.values())
        for i in range(0, len(reg_list), 200):
            db.table(BX_MATCH_TABLE).upsert(reg_list[i:i + 200], on_conflict="api_event_id").execute()

        for i in range(0, len(odds_batch), 250):
            db.table(BX_ODDS_TABLE).insert(odds_batch[i:i + 250]).execute()

    logger.info(f"Per-bookmaker run complete: inserted {len(odds_batch):,} snapshots into {BX_ODDS_TABLE}.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-matches", type=int, default=20, help="Max matches to inspect per run")
    parser.add_argument("--sleep-s", type=float, default=10.0, help="Delay between requests (seconds)")
    parser.add_argument("--write-db", action="store_true", help="Write per-bookmaker snapshots to Supabase")
    args = parser.parse_args()
    run(max_matches=args.max_matches, sleep_s=args.sleep_s, write_db=args.write_db)


if __name__ == "__main__":
    main()
