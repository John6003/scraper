#!/usr/bin/env python3
"""
Zero-credit BetExplorer PER-BOOKMAKER closing-odds backfiller (H2H + O/U + AH).

Scans completed tennis results for the last N days (default: 2) on:
  https://www.betexplorer.com/results/tennis/?year=YYYY&month=MM&day=DD

For each completed match not yet backfilled, calls BetExplorer's direct JSON endpoint:
  https://www.betexplorer.com/match-odds/{raw_mid}/0/{tab}/odds/?lang=en
for `ha` (h2h), `ou` (totals:<line>), and `ah` (spreads:<line>), saving EVERY
individual bookmaker row with a `_close` suffix (e.g. `1xbet_close`,
`betinasia_close`, `unibet_close`) so backfilled closing odds never collide
with live pre-match snapshots.

Writes strictly to the isolated BetExplorer Supabase tables:
  - BX_MATCH_TABLE (default: betexplorer_match_registry)
  - BX_ODDS_TABLE  (default: betexplorer_odds_snapshots)
"""
import argparse
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html import unescape

from betexplorer_derivatives import DEFAULT_TABS, fetch_tab_odds
from betexplorer_scraper import (
    BX_MATCH_TABLE,
    BX_ODDS_TABLE,
    fetch_html,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def parse_result_matches(html):
    """Extract completed match IDs, players, sport_key, commence_time, and URL from results HTML."""
    now_iso = datetime.now(timezone.utc).isoformat()
    matches = []

    link_pat = re.compile(
        r'href="(/tennis/([^"/]+)/([^"/]+)/([^"/]+)/([A-Za-z0-9]+)/)"[^>]*class="[^"]*table-main__teamsLink[^"]*"',
        re.S | re.I,
    )
    home_pat = re.compile(r'table-main__teamLine--home[^>]*>(.*?)</span>', re.S | re.I)
    away_pat = re.compile(r'table-main__teamLine--away[^>]*>(.*?)</span>', re.S | re.I)
    dt_pat = re.compile(r'data-dt="(\d+),(\d+),(\d+),(\d+),(\d+)"')

    seen_ids = set()
    for row_match in re.finditer(r"<tr([^>]*)>(.*?)</tr>", html, re.S | re.I):
        attrs, row_html = row_match.groups()
        lm = link_pat.search(row_html)
        if not lm:
            continue
        rel_url, category, tourney, _slug, mid = lm.groups()
        if mid in seen_ids:
            continue

        hm = home_pat.search(row_html)
        am = away_pat.search(row_html)
        if hm and am:
            home_p = unescape(re.sub(r"<[^>]+>", "", hm.group(1))).strip()
            away_p = unescape(re.sub(r"<[^>]+>", "", am.group(1))).strip()
        else:
            lm_text = re.search(
                r'class="[^"]*table-main__teamsLink[^"]*"[^>]*>(.*?)</a>',
                row_html,
                re.S | re.I,
            )
            if not lm_text:
                continue
            plain = unescape(re.sub(r"<[^>]+>", " ", lm_text.group(1)))
            parts = [p.strip() for p in re.split(r"\s+-\s+", plain) if p.strip()]
            if len(parts) < 2:
                continue
            home_p, away_p = parts[0], parts[1]

        if not home_p or not away_p:
            continue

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
            "match_id": f"bx_{mid}",
            "raw_mid": mid,
            "sport_key": f"tennis_{category.replace('-', '_')}",
            "tournament": tourney,
            "commence_time": commence_iso,
            "home_player": home_p,
            "away_player": away_p,
            "url": f"https://www.betexplorer.com{rel_url}",
            "scraped_at": now_iso,
        })
    return matches


def load_already_backfilled_ids(db, match_ids):
    """Return set of match_id that already have any `*_close` row in BX_ODDS_TABLE."""
    done = set()
    if not match_ids:
        return done
    chunk = 100
    for i in range(0, len(match_ids), chunk):
        sub = match_ids[i:i + chunk]
        res = (
            db.table(BX_ODDS_TABLE)
            .select("match_id, bookmaker")
            .in_("match_id", sub)
            .like("bookmaker", "%_close")
            .execute()
        )
        for r in (res.data or []):
            done.add(r["match_id"])
    return done


def run(days_back=2, max_matches=30, sleep_s=10.0, write_db=False, tabs=DEFAULT_TABS):
    now_dt = datetime.now(timezone.utc)
    today = now_dt.date()
    all_rows = []
    n_fetch_ok = 0

    for off in range(0, days_back + 1):
        d = today - timedelta(days=off)
        url = (
            "https://www.betexplorer.com/results/tennis/"
            f"?year={d.year}&month={d.month:02d}&day={d.day:02d}"
        )
        try:
            html = fetch_html(url)
            n_fetch_ok += 1
            parsed = parse_result_matches(html)
            logger.info(f"[results_{d.isoformat()}] HTTP 200 | parsed={len(parsed):,} completed matches")
            all_rows.extend(parsed)
        except Exception as e:
            logger.warning(f"[results_{d.isoformat()}] Failed: {e}")
        time.sleep(2.0)

    if n_fetch_ok == 0:
        raise RuntimeError("All BetExplorer results fetches failed (likely HTTP 429 / IP block).")

    uniq = {r["match_id"]: r for r in all_rows}
    rows = list(uniq.values())
    logger.info(f"Total unique completed BetExplorer matches (0..-{days_back}d): {len(rows):,}")

    if not write_db:
        sample = rows[:max(1, min(max_matches, 2))]
        for r in sample:
            for tab in tabs:
                time.sleep(sleep_s)
                try:
                    parsed = fetch_tab_odds(r["raw_mid"], tab, r["url"])
                    logger.info(f"  DRY-RUN | {r['match_id']}:{tab} | rows={len(parsed)} | sample={parsed[:3]}")
                except Exception as e:
                    logger.warning(f"  DRY-RUN | {r['match_id']}:{tab} failed: {e}")
        return rows

    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")
    if not (supabase_url and supabase_key):
        logger.warning("SUPABASE_URL / SUPABASE_KEY missing — skipping DB write.")
        return rows

    from supabase import create_client
    db = create_client(supabase_url, supabase_key)

    already_done = load_already_backfilled_ids(db, sorted(uniq.keys()))
    pending = [r for r in rows if r["match_id"] not in already_done][:max_matches]
    logger.info(f"Pending per-bookmaker closing backfill: {len(pending):,} (already done: {len(already_done):,}, cap: {max_matches}).")

    odds_batch = []
    for r in pending:
        for tab in tabs:
            time.sleep(sleep_s)
            try:
                parsed = fetch_tab_odds(r["raw_mid"], tab, r["url"])
            except Exception as e:
                logger.warning(f"[{r['match_id']}:{tab}] closing fetch failed: {e}")
                continue
            for mtype, bk, hp, ap in parsed:
                odds_batch.append({
                    "match_id": r["match_id"],
                    "scraped_at": r["scraped_at"],
                    "bookmaker": f"{bk}_close",
                    "market_type": mtype,
                    "home_price": hp,
                    "away_price": ap,
                    "home_liquidity": None,
                    "away_liquidity": None,
                    "last_update": r["commence_time"],
                })

    if odds_batch:
        reg_list = [
            {
                "api_event_id": r["match_id"],
                "sport_key": r["sport_key"],
                "commence_time": r["commence_time"],
                "home_player": r["home_player"],
                "away_player": r["away_player"],
            }
            for r in pending
        ]
        for i in range(0, len(reg_list), 200):
            db.table(BX_MATCH_TABLE).upsert(reg_list[i:i + 200], on_conflict="api_event_id").execute()

        for i in range(0, len(odds_batch), 250):
            db.table(BX_ODDS_TABLE).insert(odds_batch[i:i + 250]).execute()

    logger.info(f"Per-bookmaker closing backfill complete: inserted {len(odds_batch):,} `*_close` snapshots into {BX_ODDS_TABLE}.")
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days-back", type=int, default=2, help="Days back to scan (0..N)")
    parser.add_argument("--max-matches", type=int, default=30, help="Max completed matches per run")
    parser.add_argument("--sleep-s", type=float, default=10.0, help="Delay between requests (seconds)")
    parser.add_argument("--write-db", action="store_true", help="Write closing odds to Supabase")
    args = parser.parse_args()
    run(days_back=args.days_back, max_matches=args.max_matches, sleep_s=args.sleep_s, write_db=args.write_db)


if __name__ == "__main__":
    main()
