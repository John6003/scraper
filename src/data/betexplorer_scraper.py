#!/usr/bin/env python3
"""
Zero-credit BetExplorer tennis odds scraper for:
  - WTA Singles
  - WTA Challenger 125 Women Singles
  - ITF Women Singles
  - Upcoming/Next Tennis Matches

Runs completely independently of gh_scraper.py (uses 0 Odds API credits).
Supports:
  --dry-run   : Parse live pages and print summary without touching Supabase.
  --write-db  : Upsert discovered matches and H2H odds snapshots into Supabase.
"""
import argparse
import logging
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from html import unescape

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

HDR = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

FEEDS = {
    "betexplorer_next": "https://www.betexplorer.com/next/tennis/",
    "betexplorer_atp": "https://www.betexplorer.com/tennis/atp-singles/",
    "betexplorer_wta": "https://www.betexplorer.com/tennis/wta-singles/",
    "betexplorer_chall_m": "https://www.betexplorer.com/tennis/challenger-men-singles/",
    "betexplorer_chall_w": "https://www.betexplorer.com/tennis/challenger-women-singles/",
    "betexplorer_itf_m": "https://www.betexplorer.com/tennis/itf-men-singles/",
    "betexplorer_itf_w": "https://www.betexplorer.com/tennis/itf-women-singles/",
}


def fetch_html(url, timeout=15):
    req = urllib.request.Request(url, headers=HDR)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_match_rows(html, feed_key):
    """Extract upcoming/listed matches and decimal H2H avg + max odds from BetExplorer HTML."""
    now_iso = datetime.now(timezone.utc).isoformat()
    matches = []

    row_pat = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
    link_pat = re.compile(
        r'href="(/tennis/([^"/]+)/([^"/]+)/([^"/]+)/([A-Za-z0-9]+)/)"[^>]*class="[^"]*table-main__teamsLink[^"]*"',
        re.S | re.I,
    )
    home_pat = re.compile(r'table-main__teamLine--home[^>]*>(.*?)</span>', re.S | re.I)
    away_pat = re.compile(r'table-main__teamLine--away[^>]*>(.*?)</span>', re.S | re.I)
    odd_pat = re.compile(r'data-odd="([0-9]+(?:\.[0-9]+)?)"')
    odd_max_pat = re.compile(r'data-odd-max="([0-9]+(?:\.[0-9]+)?)"')
    dt_pat = re.compile(r'data-dt="(\d+),(\d+),(\d+),(\d+),(\d+)"')

    seen_ids = set()
    for row_tag_and_body in re.finditer(r"<tr([^>]*)>(.*?)</tr>", html, re.S | re.I):
        attrs, row_html = row_tag_and_body.groups()
        lm = link_pat.search(row_html)
        if not lm:
            continue
        rel_url, category, tourney, slug, mid = lm.groups()
        if mid in seen_ids:
            continue
        hm = home_pat.search(row_html)
        am = away_pat.search(row_html)
        if not (hm and am):
            continue
        home_p = unescape(re.sub(r"<[^>]+>", "", hm.group(1))).strip()
        away_p = unescape(re.sub(r"<[^>]+>", "", am.group(1))).strip()
        if not home_p or not away_p:
            continue

        odds = [float(x) for x in odd_pat.findall(row_html)]
        odds_max = [float(x) for x in odd_max_pat.findall(row_html)]
        home_price = odds[0] if len(odds) >= 2 else None
        away_price = odds[1] if len(odds) >= 2 else None
        home_max = odds_max[0] if len(odds_max) >= 2 else None
        away_max = odds_max[1] if len(odds_max) >= 2 else None

        if home_price is not None and away_price is not None:
            if home_price <= 1.01 or away_price <= 1.01:
                home_price, away_price = None, None
            else:
                ovr = (1.0 / home_price) + (1.0 / away_price)
                if not (0.98 <= ovr <= 1.25):
                    home_price, away_price = None, None

        commence_iso = now_iso
        dtm = dt_pat.search(attrs)
        if dtm:
            dd, mm, yyyy, hh, mi = [int(x) for x in dtm.groups()]
            try:
                commence_iso = datetime(yyyy, mm, dd, hh, mi, tzinfo=timezone.utc).isoformat()
            except ValueError:
                pass

        seen_ids.add(mid)
        matches.append({
            "feed": feed_key,
            "match_id": f"bx_{mid}",
            "sport_key": f"tennis_{category.replace('-', '_')}",
            "tournament": tourney,
            "commence_time": commence_iso,
            "home_player": home_p,
            "away_player": away_p,
            "home_price": home_price,
            "away_price": away_price,
            "home_max": home_max,
            "away_max": away_max,
            "url": f"https://www.betexplorer.com{rel_url}",
            "scraped_at": now_iso,
        })
    return matches


def run(feeds=None, write_db=False, sleep_s=0.8):
    target_feeds = feeds or list(FEEDS.keys())
    all_rows = []

    for fk in target_feeds:
        url = FEEDS[fk]
        try:
            html = fetch_html(url)
            parsed = parse_match_rows(html, fk)
            n_odds = sum(1 for r in parsed if r["home_price"] is not None)
            logger.info(f"[{fk}] HTTP 200 | bytes={len(html):,} | parsed={len(parsed):,} matches ({n_odds:,} with H2H odds)")
            all_rows.extend(parsed)
        except Exception as e:
            logger.warning(f"[{fk}] Failed: {e}")
        time.sleep(sleep_s)

    # Deduplicate across feeds
    uniq = {}
    for r in all_rows:
        prev = uniq.get(r["match_id"])
        if prev is None or (prev["home_price"] is None and r["home_price"] is not None):
            uniq[r["match_id"]] = r
    rows = list(uniq.values())
    n_with_odds = sum(1 for r in rows if r["home_price"] is not None)
    logger.info(f"Total unique BetExplorer matches: {len(rows):,} ({n_with_odds:,} with valid H2H odds)")

    if not write_db:
        for r in rows[:5]:
            logger.info(
                f"  SAMPLE | {r['sport_key']} | {r['tournament']} | "
                f"{r['home_player']} vs {r['away_player']} | odds=({r['home_price']}, {r['away_price']})"
            )
        return rows

    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")
    if not (supabase_url and supabase_key):
        logger.warning("SUPABASE_URL / SUPABASE_KEY missing — skipping DB write.")
        return rows

    from supabase import create_client
    db = create_client(supabase_url, supabase_key)
    now_iso = datetime.now(timezone.utc).isoformat()
    reg_batch = []
    odds_batch = []

    for r in rows:
        reg_batch.append({
            "api_event_id": r["match_id"],
            "sport_key": r["sport_key"],
            "commence_time": now_iso,
            "home_player": r["home_player"],
            "away_player": r["away_player"],
        })
        if r["home_price"] is not None and r["away_price"] is not None:
            odds_batch.append({
                "match_id": r["match_id"],
                "scraped_at": r["scraped_at"],
                "bookmaker": "betexplorer_avg",
                "market_type": "h2h",
                "home_price": r["home_price"],
                "away_price": r["away_price"],
                "home_liquidity": None,
                "away_liquidity": None,
                "last_update": r["scraped_at"],
            })

    if reg_batch:
        db.table("match_registry").upsert(reg_batch, on_conflict="api_event_id").execute()
    if odds_batch:
        db.table("odds_snapshots").insert(odds_batch).execute()
    logger.info(f"Wrote {len(reg_batch):,} matches and {len(odds_batch):,} H2H snapshots to Supabase.")
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-db", action="store_true", help="Write parsed matches/odds to Supabase")
    parser.add_argument("--feeds", nargs="+", choices=list(FEEDS.keys()), default=None)
    args = parser.parse_args()
    run(feeds=args.feeds, write_db=args.write_db)


if __name__ == "__main__":
    main()
