import os
import requests
import logging
from datetime import datetime, timezone
from supabase import create_client
from dotenv import load_dotenv

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

class LiveFlashscoreSync:
    def __init__(self):
        load_dotenv()
        self.db = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "x-fsign": "SW9D1eZo"
        }
        self.SEP = chr(172)
        self.VAL = chr(247)

    def parse_fs(self, fs_str):
        if not fs_str or fs_str == '0': return {}
        data = {}
        for part in fs_str.replace('~', self.SEP).split(self.SEP):
            if self.VAL in part:
                kv = part.split(self.VAL, 1)
                data[kv[0]] = kv[1]
        return data

    def robust_match_names(self, name1, name2):
        import unicodedata
        import re

        def clean_parts(n):
            n = unicodedata.normalize('NFKD', str(n)).encode('ascii', 'ignore').decode('ascii')
            n = n.replace('.', ' ').replace(',', ' ').replace('-', ' ').lower().strip()
            return [p for p in re.split(r'\s+', n) if p]

        s1 = str(name1 or '')
        s2 = str(name2 or '')
        # Doubles: match both players' primary surnames
        if ('/' in s1) != ('/' in s2):
            return False
        if '/' in s1 and '/' in s2:
            p1a, p1b = [clean_parts(x) for x in s1.split('/', 1)]
            p2a, p2b = [clean_parts(x) for x in s2.split('/', 1)]
            def long_toks(toks): return {t for t in toks if len(t) > 2}
            la1, lb1, la2, lb2 = long_toks(p1a), long_toks(p1b), long_toks(p2a), long_toks(p2b)
            return bool(((la1 & la2) and (lb1 & lb2)) or ((la1 & lb2) and (lb1 & la2)))

        t1 = clean_parts(s1)
        t2 = clean_parts(s2)
        if not t1 or not t2:
            return False

        long1 = {t for t in t1 if len(t) > 2}
        long2 = {t for t in t2 if len(t) > 2}
        common = long1.intersection(long2)
        if not common:
            return False

        # Determine first initial from the non-matching token(s)
        def first_initial(toks, shared):
            rem = [t for t in toks if t not in shared]
            if rem:
                return rem[0][0]
            return None

        i1 = first_initial(t1, common)
        i2 = first_initial(t2, common)
        # If both names expose a first name/initial, require them to agree
        # (prevents "Maria Garcia" matching "Caroline Garcia" or "Alex Smith" matching "John Smith")
        if i1 is not None and i2 is not None:
            return i1 == i2
        return True

    def fetch_flashscore_day(self, days_ago):
        """Fetches the global tennis overview feed for a specific day offset."""
        url = f"https://global.flashscore.ninja/2/x/feed/f_2_{-days_ago}_5_en_1"
        logger.info(f"Sweeping Ninja Feed: {url}")
        
        r = requests.get(url, headers=self.headers)
        if r.status_code != 200:
            logger.error(f"Failed to fetch {url}")
            return []
            
        import re
        # Use the battle-tested regex from master_harvester
        # ~AA÷ID
        match_ids = re.findall(r"~AA" + self.VAL + r"([A-Za-z0-9]{8})", r.text)
        logger.info(f"Found {len(match_ids)} match blocks via regex.")
        
        # Split the whole feed by match blocks
        blocks = r.text.split('~AA')[1:]
        matches = []
        
        for block in blocks:
            # The Match ID is 8 characters long, but preceded by the VAL separator (chr(247))
            mid = block[1:9]
            if mid not in match_ids: continue
            
            # Use the established player boundary logic
            # In the Ninja feed, sections start with SEP (172) followed by the key
            p1_marker = self.SEP + 'AE'
            p2_marker = self.SEP + 'AF'
            
            p1_start = block.find(p1_marker)
            p2_start = block.find(p2_marker)
            
            if p1_start == -1 or p2_start == -1: continue
            
            p1_part = block[p1_start:p2_start]
            p2_part = block[p2_start:]
            
            # Use the project-standard parse_fs
            p1_data = self.parse_fs(p1_part)
            p2_data = self.parse_fs(p2_part)
            
            # Use the project-standard General parsing
            general_data = self.parse_fs(block[:p1_start])
            
            # Determine winner via AS/AZ fields as established in v2_harvester
            p1_won = "AS" in p1_data or "AZ" in p1_data
            p2_won = "AS" in p2_data or "AZ" in p2_data
            
            # Fallback
            if not p1_won and not p2_won:
                s1_val = int(general_data.get("AG") or 0)
                s2_val = int(general_data.get("AH") or 0)
                p1_won = s1_val > s2_val
                p2_won = s2_val > s1_val

            matches.append({
                "match_id": mid,
                "p1": p1_data.get("AE"),
                "p2": p2_data.get("AF"),
                "p1_won": p1_won,
                "p2_won": p2_won,
                "s1": general_data.get("AG") or p1_data.get("AG") or 0,
                "s2": general_data.get("AH") or p2_data.get("AH") or 0,
                "status": general_data.get("AC"),
                "notes": general_data.get("AM"),
            })
            
        logger.info(f"Successfully parsed {len(matches)} matches.")
        return matches
        logger.info(f"Extracted {len(matches)} global matches for offset {-days_ago}")
        return matches

    def sync_table(self, table_name, fs_cache, now):
        logger.info(f"[{table_name}] Starting Live Flashscore Sync...")
        # 1. Get started orphans
        resp = self.db.table(table_name).select('*').lt('commence_time', now.isoformat()).is_('winner_name', 'null').execute()
        orphans = resp.data

        if not orphans:
            logger.info(f"[{table_name}] No started orphans to sync.")
            return

        logger.info(f"[{table_name}] Found {len(orphans)} pending matches.")

        # 2. Categorize by days_ago and handle ghosts
        active_orphans = []
        days_to_fetch = set()

        void_count = 0
        for orphan in orphans:
            commence = datetime.fromisoformat(orphan['commence_time'].replace('Z', '+00:00'))
            days_ago = (now - commence).days

            if days_ago > 7:
                logger.info(f"[{table_name}] Voiding Ghost Match (>{days_ago} days old): {orphan['home_player']} vs {orphan['away_player']}")
                self.db.table(table_name).update({
                    "winner_name": "Void",
                    "loser_name": "Void",
                    "final_score_string": "Cancelled"
                }).eq('api_event_id', orphan['api_event_id']).execute()
                void_count += 1
            else:
                active_orphans.append(orphan)
                days_to_fetch.add(days_ago)

        if not active_orphans:
            logger.info(f"[{table_name}] Sync complete. Voided {void_count} ghost matches. No active sweeps needed.")
            return

        # 3. Fetch only uncached required days (shared across both tables)
        fs_data = []
        for d in days_to_fetch:
            if d not in fs_cache:
                fs_cache[d] = self.fetch_flashscore_day(d)
            fs_data.extend(fs_cache[d])

        # 4. Token Match and Update
        updates = 0
        for orphan in active_orphans:
            match_found = None
            for res in fs_data:
                if (self.robust_match_names(res['p1'], orphan['home_player']) and self.robust_match_names(res['p2'], orphan['away_player'])) or \
                   (self.robust_match_names(res['p1'], orphan['away_player']) and self.robust_match_names(res['p2'], orphan['home_player'])):
                    match_found = res
                    break

            if match_found:
                try:
                    self.db.table(table_name).update({
                        "flashscore_id": match_found['match_id']
                    }).eq('api_event_id', orphan['api_event_id']).execute()

                    is_finished = match_found.get('status') in ['3', '7', '8', '9']
                    if not is_finished and match_found.get('status') is None:
                        s1_val = int(match_found['s1'] or 0)
                        s2_val = int(match_found['s2'] or 0)
                        if s1_val > 0 or s2_val > 0:
                            is_finished = True

                    if is_finished:
                        if match_found['p1_won']:
                            winner, loser = match_found['p1'], match_found['p2']
                        elif match_found['p2_won']:
                            winner, loser = match_found['p2'], match_found['p1']
                        else:
                            s1, s2 = int(match_found['s1']), int(match_found['s2'])
                            winner = match_found['p1'] if s1 > s2 else match_found['p2']
                            loser = match_found['p2'] if s1 > s2 else match_found['p1']

                        score = f"{match_found['p1']} {match_found['s1']} - {match_found['s2']} {match_found['p2']}"
                        if match_found.get('status') in ('8', '9'):
                            score += " (WO)"

                        logger.info(f"[{table_name}] Synced Result: {orphan['home_player']} vs {orphan['away_player']} -> Winner: {winner}")
                        self.db.table(table_name).update({
                            "winner_name": winner,
                            "loser_name": loser,
                            "final_score_string": score
                        }).eq('api_event_id', orphan['api_event_id']).execute()
                        updates += 1
                    else:
                        logger.info(f"[{table_name}] Linked ID (Pending): {orphan['home_player']} vs {orphan['away_player']} -> {match_found['match_id']}")

                except Exception as e:
                    logger.error(f"[{table_name}] Error updating match {orphan['api_event_id']}: {e}")

        logger.info(f"[{table_name}] Live Sync complete. Voided: {void_count} | Updated: {updates}/{len(active_orphans)}")

    def run_sync(self):
        now = datetime.now(timezone.utc)
        fs_cache = {}
        bx_table = os.getenv("BX_MATCH_TABLE", "betexplorer_match_registry")
        for tbl in ("match_registry", bx_table):
            try:
                self.sync_table(tbl, fs_cache, now)
            except Exception as e:
                logger.error(f"[{tbl}] Sync failed: {e}")

if __name__ == "__main__":
    sync = LiveFlashscoreSync()
    sync.run_sync()
