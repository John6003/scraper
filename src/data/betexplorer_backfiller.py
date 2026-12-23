#!/usr/bin/env python3
"""
Zero-credit BetExplorer closing-odds backfiller.

Scans completed tennis results for the last N days (default: 2) on:
  https://www.betexplorer.com/results/tennis/?year=YYYY&month=MM&day=DD

Writes strictly to the isolated BetExplorer Supabase tables:
  - BX_MATCH_TABLE (default: betexplorer_match_registry)
  - BX_ODDS_TABLE  (default: betexplorer_odds_snapshots)

Uses distinct bookmaker labels (`betexplorer_avg_close`, `betexplorer_max_close`)
so backfilled closing lines never collide with live pre-match snapshots.
Idempotent: skips any match_id that already has closing rows stored.
"""
import argparse
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html import unescape

from betexplorer_scraper import (
    BX_MATCH_TABLE,
    BX_ODDS_TABLE,
    fetch_html,
    valid_pair,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def parse_result_rows(html, feed_key):
    """Extract completed matches and final pre-match avg + max odds from BetExplorer results HTML."""
    now_iso = datetime.now(timezone.utc).isoformat()
    matches = []

    link_pat = re.compile(
        r'href="(/tennis/([^"/]+)/([^"/]+)/([^"/]+)/([A-Za-z0-9]+)/)"[^>]*class="[^"]*table-main__teamsLink[^"]*"',
        re.S | re.I,
    )
    # Results pages can use either teamLine spans or in-match participant tags
    home_pat = re.compile(r'table-main__teamLine--home[^>]*>(.*?)</span>', re.S | re.I)
    away_pat = re.compile(r'table-main__teamLine--away[^>]*>(.*?)</span>', re.S | re.I)
    odd_pat = re.compile(r'data-odd="([0-9]+(?:\.[0-9]+)?)"')
    odd_max_pat = re.compile(r'data-odd-max="([0-9]+(?:\.[0-9]+)?)"')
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
            # Fallback: extract text inside teamsLink split by " - "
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

        odds = [float(x) for x in odd_pat.findall(row_html)]
        odds_max = [float(x) for x in odd_max_pat.findall(row_html)]
        home_avg = odds[0] if len(odds) >= 2 else None
        away_avg = odds[1] if len(odds) >= 2 else None
        home_max = odds_max[0] if len(odds_max) >= 2 else None
        away_max = odds_max[1] if len(odds_max) >= 2 else None

        if not valid_pair(home_avg, away_avg):
            home_avg, away_avg = None, None
        if not valid_pair(home_max, away_max, min_ovr=0.90, max_ovr=1.25):
            home_max, away_max = None, None
        if home_avg is None and home_max is None:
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
            "feed": feed_key,
            "match_id": f"bx_{mid}",
            "sport_key": f"tennis_{category.replace('-', '_')}",
            "tournament": tourney,
            "commence_time": commence_iso,
            "home_player": home_p,
            "away_player": away_p,
            "home_avg": home_avg,
            "away_avg": away_avg,
            "home_max": home_max,
            "away_max": away_max,
            "scraped_at": now_iso,
        })
    return matches


def load_existing_close_keys(db, match_ids):
    """Return set of (match_id, bookmaker) already backfilled in BX_ODDS_TABLE."""
    existing = set()
    if not match_ids:
        return existing
    chunk = 100
    for i in range(0, len(match_ids), chunk):
        sub = match_ids[i:i + chunk]
        res = (
            db.table(BX_ODDS_TABLE)
            .select("match_id, bookmaker")
            .in_("match_id", sub)
            .in_("bookmaker", ["betexplorer_avg_close", "betexplorer_max_close"])
            .execute()
        )
        for r in (res.data or []):
            existing.add((r["match_id"], r["bookmaker"]))
    return existing


def run(days_back=2, write_db=False, sleep_s=2.0):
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
        feed_key = f"betexplorer_results_{d.isoformat()}"
        try:
            html = fetch_html(url)
            n_fetch_ok += 1
            parsed = parse_result_rows(html, feed_key)
            logger.info(f"[{feed_key}] HTTP 200 | parsed={len(parsed):,} matches with closing odds")
            all_rows.extend(parsed)
        except Exception as e:
            logger.warning(f"[{feed_key}] Failed: {e}")
        time.sleep(sleep_s)

    if n_fetch_ok == 0:
        raise RuntimeError("All BetExplorer results fetches failed (likely HTTP 429 / IP block).")

    uniq = {r["match_id"]: r for r in all_rows}
    rows = list(uniq.values())
    logger.info(f"Total unique completed BetExplorer matches (0..-{days_back}d): {len(rows):,}")

    if not write_db:
        for r in rows[:5]:
            logger.info(
                f"  SAMPLE | {r['sport_key']} | {r['commence_time'][:16]} | "
                f"{r['home_player']} vs {r['away_player']} | "
                f"close_avg=({r['home_avg']}, {r['away_avg']}) close_max=({r['home_max']}, {r['away_max']})"
            )
        return rows

    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")
    if not (supabase_url and supabase_key):
        logger.warning("SUPABASE_URL / SUPABASE_KEY missing — skipping DB write.")
        return rows

    from supabase import create_client
    db = create_client(supabase_url, supabase_key)

    reg_list = [
        {
            "api_event_id": r["match_id"],
            "sport_key": r["sport_key"],
            "commence_time": r["commence_time"],
            "home_player": r["home_player"],
            "away_player": r["away_player"],
        }
        for r in rows
    ]
    for i in range(0, len(reg_list), 200):
        db.table(BX_MATCH_TABLE).upsert(reg_list[i:i + 200], on_conflict="api_event_id").execute()

    match_ids = sorted(uniq.keys())
    existing_close = load_existing_close_keys(db, match_ids)

    odds_batch = []
    for r in rows:
        for bk, h_val, a_val in (
            ("betexplorer_avg_close", r["home_avg"], r["away_avg"]),
            ("betexplorer_max_close", r["home_max"], r["away_max"]),
        ):
            if h_val is None or a_val is None:
                continue
            if (r["match_id"], bk) in existing_close:
                continue
            odds_batch.append({
                "match_id": r["match_id"],
                "scraped_at": r["scraped_at"],
                "bookmaker": bk,
                "market_type": "h2h",
                "home_price": h_val,
                "away_price": a_val,
                "home_liquidity": None,
                "away_liquidity": None,
                "last_update": r["commence_time"],
            })

    if odds_batch:
        for i in range(0, len(odds_batch), 250):
            db.table(BX_ODDS_TABLE).insert(odds_batch[i:i + 250]).execute()

    logger.info(
        f"Backfill complete: upserted {len(reg_list):,} {BX_MATCH_TABLE} rows, "
        f"inserted {len(odds_batch):,} new closing snapshots into {BX_ODDS_TABLE}."
    )
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days-back", type=int, default=2, help="Days back to scan (0..N)")
    parser.add_argument("--write-db", action="store_true", help="Write closing odds to Supabase")
    args = parser.parse_args()
    run(days_back=args.days_back, write_db=args.write_db)


if __name__ == "__main__":
    main()
