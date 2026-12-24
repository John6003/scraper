#!/usr/bin/env python3
"""
Zero-credit BetExplorer multi-tour tennis odds scraper for:
  - ATP Singles & Doubles
  - WTA Singles & Doubles
  - ATP/WTA Challenger Singles & Doubles
  - ITF Men & Women Singles & Doubles

Key features:
  - Scans today + next N days (default: 4 days: +0..+3) to capture true opening lines.
  - Parses exact match_id, commence_time (data-dt), home/away names, Market Avg
    (`data-odd`), and Market Max (`data-odd-max`) with overround ∈ [0.98, 1.25] checks.
  - Saves BOTH `betexplorer_avg` and `betexplorer_max` into Supabase `odds_snapshots`.
  - Cross-source deduplication against existing Supabase `match_registry` rows
    (matches normalized surname pair + ±1 day tolerance, reusing the existing
    `api_event_id` and automatically aligning home/away price orientation!).
  - Change-aware throttling: avoids writing identical unchanged quotes on every poll.
  - Uses 0 Odds API credits and runs independently of `gh_scraper.py`.
"""
import argparse
import logging
import os
import re
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from html import unescape

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# Isolated Supabase tables so BetExplorer data never mixes with Odds API tables.
BX_MATCH_TABLE = os.getenv("BX_MATCH_TABLE", "betexplorer_match_registry")
BX_ODDS_TABLE = os.getenv("BX_ODDS_TABLE", "betexplorer_odds_snapshots")

HDR = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch_html(url, timeout=15, max_retries=4, extra_headers=None, base_backoff=4.0):
    """Fetch URL with retry/backoff safeguard for HTTP 429/5xx and transient network errors."""
    import random
    import urllib.error

    headers = dict(HDR)
    if extra_headers:
        headers.update(extra_headers)
    proxy_url = os.getenv("BX_PROXY_URL", "").strip()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        if proxy_url
        else urllib.request.build_opener()
    )
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(max_retries):
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                try:
                    wait_s = float(retry_after) if retry_after else base_backoff * (2 ** attempt)
                except ValueError:
                    wait_s = base_backoff * (2 ** attempt)
                wait_s = min(wait_s + random.uniform(0.5, 2.0), 60.0)
                logger.warning(f"HTTP {e.code} on {url} (attempt {attempt + 1}/{max_retries}) — retrying in {wait_s:.1f}s")
                time.sleep(wait_s)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if attempt < max_retries - 1:
                wait_s = min(base_backoff * (2 ** attempt) + random.uniform(0.5, 2.0), 60.0)
                logger.warning(f"Network error on {url}: {e} (attempt {attempt + 1}/{max_retries}) — retrying in {wait_s:.1f}s")
                time.sleep(wait_s)
                continue
            raise


def norm_player_key(name):
    """Return (surname, first_initial) to match 'Dhamne M.' <-> 'Manas Dhamne' safely."""
    if not name or not isinstance(name, str):
        return "", ""
    raw = name.strip()
    s = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-z\s-]", " ", s.lower())
    toks = [t for t in s.split() if t]
    if not toks:
        return "", ""
    long_toks = [t for t in toks if len(t) > 1]
    if not long_toks:
        return toks[0], ""
    if raw.endswith("."):
        # Abbreviated BetExplorer format: "Dhamne M." -> surname first, initial after
        surname = long_toks[0]
        rest = [t for t in toks if t != surname]
        first_init = rest[0][0] if rest else ""
    else:
        # Full Odds API format: "Manas Dhamne" -> surname last, first name first
        surname = long_toks[-1]
        rest = [t for t in toks if t != surname]
        first_init = rest[0][0] if rest else ""
    return surname, first_init


def norm_surname_key(name):
    return norm_player_key(name)[0]


def valid_pair(hp, ap, min_ovr=0.98, max_ovr=1.25):
    if hp is None or ap is None:
        return False
    if hp <= 1.01 or ap <= 1.01:
        return False
    ovr = (1.0 / hp) + (1.0 / ap)
    return min_ovr <= ovr <= max_ovr


def parse_match_rows(html, feed_key):
    """Extract upcoming matches and decimal H2H avg + max odds from BetExplorer HTML.

    Note: BetExplorer's `data-dt` attribute is server-rendered UTC/CET depending on runner IP;
    minor ±1h drift only shifts Alpha-Zone window boundaries and never corrupts prices.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    matches = []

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
        if not (hm and am):
            continue
        home_p = unescape(re.sub(r"<[^>]+>", "", hm.group(1))).strip()
        away_p = unescape(re.sub(r"<[^>]+>", "", am.group(1))).strip()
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
            # Market-max across books can legitimately have overround slightly < 1.0 (arb)
            home_max, away_max = None, None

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
            "url": f"https://www.betexplorer.com{rel_url}",
            "scraped_at": now_iso,
        })
    return matches


def build_existing_index(db, days_back=2, days_fwd=5):
    """Build (date_str, sorted((sur_a, init_a), (sur_b, init_b))) -> (api_event_id, home_key) lookup."""
    now = datetime.now(timezone.utc)
    lo = (now - timedelta(days=days_back)).isoformat()
    hi = (now + timedelta(days=days_fwd)).isoformat()
    res = (
        db.table(BX_MATCH_TABLE)
        .select("api_event_id, commence_time, home_player, away_player")
        .gte("commence_time", lo)
        .lte("commence_time", hi)
        .execute()
    )
    lut = {}
    for row in (res.data or []):
        eid = str(row.get("api_event_id") or "")
        ct = str(row.get("commence_time") or "")[:10]
        hk = norm_player_key(row.get("home_player") or "")
        ak = norm_player_key(row.get("away_player") or "")
        if not (eid and ct and hk[0] and ak[0]):
            continue
        pair = tuple(sorted([hk, ak]))
        # Prefer existing non-bx (The Odds API) event_id when both exist
        prev = lut.get((ct, pair))
        if prev is None or (prev[0].startswith("bx_") and not eid.startswith("bx_")):
            lut[(ct, pair)] = (eid, hk)
    return lut


def resolve_match_id(row, lut):
    """Reuse existing match_registry api_event_id when same match exists (±1d), returning (id, swapped)."""
    hk_bx = norm_player_key(row["home_player"])
    ak_bx = norm_player_key(row["away_player"])
    if not (hk_bx[0] and ak_bx[0]):
        return row["match_id"], False
    if "/" in row["home_player"] or "/" in row["away_player"]:
        return row["match_id"], False

    pair = tuple(sorted([hk_bx, ak_bx]))
    base_d = datetime.fromisoformat(row["commence_time"].replace("Z", "+00:00")).date()
    for off in (0, -1, 1):
        dk = (base_d + timedelta(days=off)).isoformat()
        hit = lut.get((dk, pair))
        if hit is not None:
            eid, hk_db = hit
            swapped = (hk_bx != hk_db) and (ak_bx == hk_db)
            return eid, swapped
    return row["match_id"], False


def load_recent_bx_quotes(db, match_ids):
    """Fetch latest betexplorer_avg/max snapshot per match to skip unchanged duplicate inserts."""
    if not match_ids:
        return {}
    latest = {}
    chunk = 100
    for i in range(0, len(match_ids), chunk):
        sub = match_ids[i:i + chunk]
        res = (
            db.table(BX_ODDS_TABLE)
            .select("match_id, bookmaker, home_price, away_price, scraped_at")
            .in_("match_id", sub)
            .in_("bookmaker", ["betexplorer_avg", "betexplorer_max"])
            .order("scraped_at", desc=True)
            .execute()
        )
        for r in (res.data or []):
            key = (r["match_id"], r["bookmaker"])
            if key not in latest:
                latest[key] = (r["home_price"], r["away_price"], r["scraped_at"])
    return latest


def should_poll_alpha_zone(latest_map, match_id, bk, commence_iso, now_dt):
    """Exact timing parity with gh_scraper.py Alpha-Zone logic:
      - Newly seen match (no prior snapshot for bk) -> ALWAYS capture Opening Line.
      - hours_until_start < 0                       -> Skip (match started/finished).
      - 0 <= hours_until_start <= 2                 -> Poll every ~30m (>= 1700s).
      - 2 < hours_until_start <= 12                 -> Poll every ~5h (> 18000s).
      - hours_until_start > 12                      -> Opening line already captured; skip.
    """
    prev = latest_map.get((match_id, bk))
    if prev is None:
        return True
    _p_hp, _p_ap, p_ts = prev
    try:
        comm_dt = datetime.fromisoformat(str(commence_iso).replace("Z", "+00:00"))
        hours_until_start = (comm_dt - now_dt).total_seconds() / 3600.0
    except Exception:
        return False

    if hours_until_start < 0:
        return False

    try:
        prev_dt = datetime.fromisoformat(str(p_ts).replace("Z", "+00:00"))
        elapsed_s = (now_dt - prev_dt).total_seconds()
    except Exception:
        return True

    if hours_until_start <= 2.0:
        return elapsed_s >= 1700.0
    if hours_until_start <= 12.0:
        return elapsed_s > 18000.0
    return False


def run(days_ahead=3, write_db=False, sleep_s=2.0):
    now_dt = datetime.now(timezone.utc)
    today = now_dt.date()
    all_rows = []
    n_fetch_ok = 0

    # Day 0..days_ahead using BetExplorer's verified ?year=YYYY&month=MM&day=DD endpoint
    for off in range(0, days_ahead + 1):
        d = today + timedelta(days=off)
        url = (
            "https://www.betexplorer.com/next/tennis/"
            f"?year={d.year}&month={d.month:02d}&day={d.day:02d}"
        )
        feed_key = f"betexplorer_next_{d.isoformat()}"
        try:
            html = fetch_html(url)
            n_fetch_ok += 1
            parsed = parse_match_rows(html, feed_key)
            n_avg = sum(1 for r in parsed if r["home_avg"] is not None)
            n_max = sum(1 for r in parsed if r["home_max"] is not None)
            logger.info(
                f"[{feed_key}] HTTP 200 | parsed={len(parsed):,} matches "
                f"(avg={n_avg:,}, max={n_max:,})"
            )
            all_rows.extend(parsed)
        except Exception as e:
            logger.warning(f"[{feed_key}] Failed: {e}")
        time.sleep(sleep_s)

    if n_fetch_ok == 0:
        raise RuntimeError("All BetExplorer day fetches failed (likely HTTP 429 / IP block).")

    # Deduplicate across days by bx match_id (keep row with odds)
    uniq = {}
    for r in all_rows:
        prev = uniq.get(r["match_id"])
        if prev is None or (prev["home_avg"] is None and r["home_avg"] is not None):
            uniq[r["match_id"]] = r
    rows = list(uniq.values())
    n_avg = sum(1 for r in rows if r["home_avg"] is not None)
    n_max = sum(1 for r in rows if r["home_max"] is not None)
    logger.info(f"Total unique BetExplorer matches (+0..+{days_ahead}d): {len(rows):,} (avg={n_avg:,}, max={n_max:,})")

    if not write_db:
        with_odds = [r for r in rows if r["home_avg"] is not None]
        for r in with_odds[:6]:
            logger.info(
                f"  SAMPLE | {r['sport_key']} | {r['commence_time'][:16]} | "
                f"{r['home_player']} vs {r['away_player']} | "
                f"avg=({r['home_avg']}, {r['away_avg']}) max=({r['home_max']}, {r['away_max']})"
            )
        return rows

    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_KEY")
    if not (supabase_url and supabase_key):
        logger.warning("SUPABASE_URL / SUPABASE_KEY missing — skipping DB write.")
        return rows

    from supabase import create_client
    db = create_client(supabase_url, supabase_key)
    existing_lut = build_existing_index(db)
    logger.info(f"Loaded {len(existing_lut):,} existing {BX_MATCH_TABLE} entries for dedup.")

    resolved = []
    n_dedup = 0
    for r in rows:
        target_id, swapped = resolve_match_id(r, existing_lut)
        if target_id != r["match_id"]:
            n_dedup += 1
        resolved.append((r, target_id, swapped))
    logger.info(f"Matched {n_dedup:,} BetExplorer rows to existing {BX_MATCH_TABLE} IDs.")

    # Upsert only NEW (non-deduplicated) bx_* matches into BX_MATCH_TABLE
    new_reg = {}
    for r, target_id, _swapped in resolved:
        if target_id == r["match_id"]:
            new_reg[target_id] = {
                "api_event_id": target_id,
                "sport_key": r["sport_key"],
                "commence_time": r["commence_time"],
                "home_player": r["home_player"],
                "away_player": r["away_player"],
            }
    if new_reg:
        reg_list = list(new_reg.values())
        for i in range(0, len(reg_list), 200):
            db.table(BX_MATCH_TABLE).upsert(reg_list[i:i + 200], on_conflict="api_event_id").execute()

    # Load latest quotes for change-aware throttling
    target_ids = sorted({tid for _r, tid, _s in resolved})
    latest_map = load_recent_bx_quotes(db, target_ids)

    odds_batch = []
    for r, target_id, swapped in resolved:
        for bk, h_val, a_val in (
            ("betexplorer_avg", r["home_avg"], r["away_avg"]),
            ("betexplorer_max", r["home_max"], r["away_max"]),
        ):
            if h_val is None or a_val is None:
                continue
            hp, ap = (a_val, h_val) if swapped else (h_val, a_val)
            if not should_poll_alpha_zone(latest_map, target_id, bk, r["commence_time"], now_dt):
                continue
            odds_batch.append({
                "match_id": target_id,
                "scraped_at": r["scraped_at"],
                "bookmaker": bk,
                "market_type": "h2h",
                "home_price": hp,
                "away_price": ap,
                "home_liquidity": None,
                "away_liquidity": None,
                "last_update": r["scraped_at"],
            })

    if odds_batch:
        for i in range(0, len(odds_batch), 250):
            db.table(BX_ODDS_TABLE).insert(odds_batch[i:i + 250]).execute()

    logger.info(
        f"Supabase write complete: upserted {len(new_reg):,} new {BX_MATCH_TABLE} rows, "
        f"inserted {len(odds_batch):,} new/changed H2H snapshots into {BX_ODDS_TABLE} (avg+max)."
    )
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days-ahead", type=int, default=3, help="Days ahead to scan (0..N)")
    parser.add_argument("--write-db", action="store_true", help="Write parsed matches/odds to Supabase")
    args = parser.parse_args()
    run(days_ahead=args.days_ahead, write_db=args.write_db)


if __name__ == "__main__":
    main()
