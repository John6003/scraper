import os
import sys
import csv
import subprocess
import zipfile
from datetime import datetime, timezone

import psycopg2
from dotenv import load_dotenv

load_dotenv()

CONN_STR = os.getenv("SUPABASE_PG_URL")
if not CONN_STR:
    print("CRITICAL ERROR: SUPABASE_PG_URL environment variable is missing!")
    sys.exit(1)

GITHUB_REPO = os.getenv("GITHUB_REPOSITORY", "John6003/scraper")
SIZE_THRESHOLD_MB = 400
SIZE_THRESHOLD_BYTES = SIZE_THRESHOLD_MB * 1024 * 1024
BATCH_LIMIT = 100000

TABLE_PAIRS = [
    ("oddsapi", "odds_snapshots", "match_registry"),
    ("betexplorer", "betexplorer_odds_snapshots", "betexplorer_match_registry"),
]


def check_db_size(cursor, table_name):
    cursor.execute(f"SELECT pg_total_relation_size('{table_name}');")
    return cursor.fetchone()[0]


def ensure_release_exists(tag):
    """Create the yearly GitHub Release (e.g. `archive-2026`) if it doesn't exist yet."""
    view = subprocess.run(
        ["gh", "release", "view", tag, "--repo", GITHUB_REPO],
        capture_output=True,
        text=True,
    )
    if view.returncode == 0:
        return True
    create = subprocess.run(
        [
            "gh", "release", "create", tag,
            "--repo", GITHUB_REPO,
            "--title", f"Tennis Odds Archive ({tag.replace('archive-', '')})",
            "--notes", f"Automated lossless yearly archive for {tag.replace('archive-', '')} (Odds API & BetExplorer).",
        ],
        capture_output=True,
        text=True,
    )
    if create.returncode != 0:
        print(f"Failed to create GitHub Release {tag}: {create.stderr or create.stdout}")
        return False
    print(f"Created GitHub Release {tag}.")
    return True


def upload_to_release(tag, zip_path):
    """Upload ZIP asset to the yearly GitHub Release. Returns True only on exit code 0."""
    if not ensure_release_exists(tag):
        return False
    res = subprocess.run(
        ["gh", "release", "upload", tag, zip_path, "--repo", GITHUB_REPO, "--clobber"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        print(f"Failed to upload {zip_path} to {tag}: {res.stderr or res.stdout}")
        return False
    print(f"Uploaded {zip_path} to GitHub Release {tag} successfully.")
    return True


def archive_table_pair(conn, cursor, source_label, odds_tbl, reg_tbl):
    size = check_db_size(cursor, odds_tbl)
    print(f"[{odds_tbl}] Current size: {size / (1024*1024):.2f} MB")

    if size < SIZE_THRESHOLD_BYTES:
        print(f"[{odds_tbl}] Below {SIZE_THRESHOLD_MB} MB limit. No archiving needed.")
        return

    print(f"[{odds_tbl}] Size threshold exceeded! Fetching oldest {BATCH_LIMIT:,} completed rows...")
    cursor.execute(f"""
        SELECT os.*
        FROM {odds_tbl} os
        JOIN {reg_tbl} mr ON os.match_id = mr.api_event_id
        WHERE mr.winner_name IS NOT NULL
        ORDER BY os.scraped_at ASC
        LIMIT {BATCH_LIMIT};
    """)
    rows = cursor.fetchall()

    if not rows:
        print(f"[{odds_tbl}] No completed records found.")
        return

    colnames = [desc[0] for desc in cursor.description]
    id_idx = colnames.index("snapshot_id") if "snapshot_id" in colnames else 0
    ts_idx = colnames.index("scraped_at") if "scraped_at" in colnames else None

    # Partition by the year of the oldest row in this batch (e.g. archive-2026 / archive-2027)
    if ts_idx is not None and rows[0][ts_idx] is not None:
        archive_year = str(rows[0][ts_idx])[:4]
    else:
        archive_year = str(datetime.now(timezone.utc).year)
    tag = f"archive-{archive_year}"

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    csv_filename = f"{source_label}_{archive_year}_{odds_tbl}_{timestamp}.csv"
    zip_filename = f"{source_label}_{archive_year}_{odds_tbl}_{timestamp}.zip"

    print(f"[{odds_tbl}] Writing {len(rows):,} rows to {csv_filename} (release tag: {tag})...")
    with open(csv_filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(colnames)
        writer.writerows(rows)

    try:
        with zipfile.ZipFile(zip_filename, "w", zipfile.ZIP_DEFLATED) as zipf:
            zipf.write(csv_filename, arcname=csv_filename)
        zip_mb = os.path.getsize(zip_filename) / (1024 * 1024)
        print(f"[{odds_tbl}] Compression complete! ZIP size: {zip_mb:.2f} MB")
    except Exception as e:
        print(f"[{odds_tbl}] Compression failed: {e}")
        if os.path.exists(csv_filename):
            os.remove(csv_filename)
        return

    if upload_to_release(tag, zip_filename):
        print(f"[{odds_tbl}] Deleting archived rows from Supabase...")
        snapshot_ids = [r[id_idx] for r in rows]
        chunk_size = 10000
        deleted_count = 0
        for i in range(0, len(snapshot_ids), chunk_size):
            chunk = snapshot_ids[i:i + chunk_size]
            cursor.execute(f"DELETE FROM {odds_tbl} WHERE snapshot_id = ANY(%s);", (chunk,))
            conn.commit()
            deleted_count += len(chunk)
            print(f"[{odds_tbl}] Deleted {deleted_count:,} / {len(snapshot_ids):,} records.")
        print(f"[{odds_tbl}] Archiving complete!")
    else:
        print(f"[{odds_tbl}] Upload failed — aborting delete to prevent data loss.")

    if os.path.exists(csv_filename):
        os.remove(csv_filename)
    if os.path.exists(zip_filename):
        os.remove(zip_filename)


def run_archive():
    print("Connecting to DB...")
    try:
        conn = psycopg2.connect(CONN_STR)
        cursor = conn.cursor()
    except Exception as e:
        print(f"Failed to connect to DB: {e}")
        sys.exit(1)

    for source_label, odds_tbl, reg_tbl in TABLE_PAIRS:
        try:
            archive_table_pair(conn, cursor, source_label, odds_tbl, reg_tbl)
        except Exception as e:
            conn.rollback()
            print(f"[{odds_tbl}] Archive error: {e}")

    cursor.close()
    conn.close()


if __name__ == "__main__":
    run_archive()
