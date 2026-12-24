#!/usr/bin/env python3
"""
Zero-credit BetExplorer derivative odds scraper (O/U Totals & Asian Handicaps).

Uses BetExplorer's internal AJAX endpoints with gentle pacing (~10s sleep) and
full retry/backoff safeguards (HTTP 429, Retry-After, 5xx, network errors):
  - /gres/ajax/betting-type-tabs.php?e=<match_id>
  - /match-ajax/odds/ or /gres/ajax/match-content.php (tab-driven)

Writes strictly into the SAME isolated `betexplorer_odds_snapshots` table
(`BX_ODDS_TABLE`) using the exact same `market_type` format as `gh_scraper.py`:
  - totals:<line>   (home_price = Over, away_price = Under)
  - spreads:<line>  (home_price = Home at handicap, away_price = Away at -handicap)

Mirrors `gh_scraper.py` / `betexplorer_scraper.py` Alpha-Zone timing:
  - New match (no derivative snapshot yet) -> capture opening immediately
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

AJAX_BASE = "https://www.betexplorer.com/gres/ajax"


def parse_enabled_tabs(tabs_json_str):
    """Return dict of enabled derivative tabs: {'ou': token, 'ah': token}."""
    enabled = {}
    try:
        data = json.loads(tabs_json_str)
        html = data.get("tabs", "")
    except Exception:
        html = tabs_json_str or ""

    pat = re.compile(
        r"match_change_tab\(\s*'([^']+)'\s*,\s*'(ou|ah)'\s*,\s*'([^']+)'",
        re.I,
    )
    for _mid, tab, token in pat.findall(html):
        enabled[tab.lower()] = token
    return enabled


def parse_derivative_rows(html, tab_type):
    """Parse average/max lines from BetExplorer O/U or AH odds table HTML.

    Returns list of (market_type, bk_label, home_price, away_price).
    """
    out = []
    # Match each market block header (e.g. data-line="21.5" or table row with handicap/total)
    odd_pat = re.compile(r'data-odd="([0-9]+(?:\.[0-9]+)?)"')
    line_pat = re.compile(r'(?:data-handicap|data-total|table-main__doubleparameter)[^>]*>?\s*([+-]?\d+(?:\.\d+)?)', re.I)

    for row in re.findall(r"<tr[^>]*>.*?</tr>", html, re.S | re.I):
        lm = line_pat.search(row)
        if not lm:
            continue
        try:
            line = float(lm.group(1))
        except ValueError:
            continue
        odds = [float(x) for x in odd_pat.findall(row)]
        if len(odds) < 2:
            continue
        hp, ap = odds[0], odds[1]
        if not valid_pair(hp, ap, min_ovr=0.95, max_ovr=1.30):
            continue
        if tab_type == "ou":
            mtype = f"totals:{line:g}"
        else:
            mtype = f"spreads:{line:+g}"
        out.append((mtype, "betexplorer_avg", hp, ap))
    return out


def fetch_tabs(raw_mid, referer_url):
    url = f"{AJAX_BASE}/betting-type-tabs.php?e={raw_mid}"
    extra = {"Referer": referer_url, "X-Requested-With": "XMLHttpRequest"}
    body = fetch_html(url, extra_headers=extra)
    enabled = parse_enabled_tabs(body)
    if not enabled:
        logger.info(f"[{raw_mid}] tabs empty (len={len(body)}): {body[:160]!r}")
    return enabled


def fetch_tab_odds(raw_mid, tab, token, referer_url):
    url = f"https://www.betexplorer.com/match-odds/{raw_mid}/0/{tab}/odds/?lang=en"
    extra = {"Referer": referer_url, "X-Requested-With": "XMLHttpRequest"}
    body = fetch_html(url, extra_headers=extra)
    try:
        html = json.loads(body).get("odds", "")
    except Exception:
        html = body
    parsed = parse_derivative_rows(html, tab)
    logger.info(f"[{raw_mid}:{tab}] fetched len={len(html):,} -> parsed={len(parsed):,} lines")
    return parsed


def load_recent_deriv_map(db, match_ids):
    """Fetch latest derivative snapshot per (match_id, bookmaker) for Alpha-Zone throttling."""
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
            .neq("market_type", "h2h")
            .order("scraped_at", desc=True)
            .execute()
        )
        for r in (res.data or []):
            key = (r["match_id"], r["bookmaker"])
            if key not in latest:
                latest[key] = (r["home_price"], r["away_price"], r["scraped_at"])
    return latest


def run(max_matches=20, sleep_s=10.0, write_db=False):
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    html = fetch_html("https://www.betexplorer.com/next/tennis/")
    rows = parse_match_rows(html, "betexplorer_next_today")
    logger.info(f"Found {len(rows):,} upcoming BetExplorer matches today.")

    if not write_db:
        sample = rows[:max(1, min(max_matches, 3))]
        for r in sample:
            raw_mid = r["match_id"].replace("bx_", "", 1)
            time.sleep(sleep_s)
            try:
                tabs = fetch_tabs(raw_mid, r["url"])
                logger.info(f"  DRY-RUN | {r['match_id']} | {r['home_player']} vs {r['away_player']} | tabs={list(tabs.keys())}")
            except Exception as e:
                logger.warning(f"  DRY-RUN | {r['match_id']} failed: {e}")
        return

    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")
    if not (supabase_url and supabase_key):
        logger.warning("SUPABASE_URL / SUPABASE_KEY missing — skipping DB write.")
        return

    from supabase import create_client
    db = create_client(supabase_url, supabase_key)

    target_ids = [r["match_id"] for r in rows]
    latest_map = load_recent_deriv_map(db, target_ids)

    due = [
        r for r in rows
        if should_poll_alpha_zone(latest_map, r["match_id"], "betexplorer_avg", r["commence_time"], now_dt)
    ][:max_matches]
    logger.info(f"Alpha-Zone due for derivatives: {len(due):,} (capped at {max_matches}).")

    odds_batch = []
    for r in due:
        raw_mid = r["match_id"].replace("bx_", "", 1)
        time.sleep(sleep_s)
        try:
            tabs = fetch_tabs(raw_mid, r["url"])
        except Exception as e:
            logger.warning(f"[{r['match_id']}] tab check failed: {e}")
            continue
        if not tabs:
            continue

        for tab, token in tabs.items():
            time.sleep(sleep_s)
            try:
                parsed = fetch_tab_odds(raw_mid, tab, token, r["url"])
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
        # Ensure parent match rows exist in BX_MATCH_TABLE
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

    logger.info(f"Derivatives run complete: inserted {len(odds_batch):,} snapshots into {BX_ODDS_TABLE}.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-matches", type=int, default=20, help="Max matches to inspect per run")
    parser.add_argument("--sleep-s", type=float, default=10.0, help="Delay between requests (seconds)")
    parser.add_argument("--write-db", action="store_true", help="Write derivative snapshots to Supabase")
    args = parser.parse_args()
    run(max_matches=args.max_matches, sleep_s=args.sleep_s, write_db=args.write_db)


if __name__ == "__main__":
    main()
