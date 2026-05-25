#!/usr/bin/env python3
"""
Jellyfin 10.11+ Watched Data Migration Script
==============================================
Migrates a specific user's watched/playback data between two Jellyfin 10.11+
servers by reading from and writing to their jellyfin.db SQLite databases.

Items are matched between servers by file path. If the two servers mount the
same NFS/SMB share under different local paths, use --remap to translate them.

Requirements: Python 3.6+, no third-party packages needed.

Typical workflow:
  1. Stop both Jellyfin servers (strongly recommended to avoid DB locking).

  2. List users on both servers:
       python migrate_jellyfin_watched.py --old-db /old/jellyfin.db --list-users
       python migrate_jellyfin_watched.py --new-db /new/jellyfin.db --list-users-new

  3. Preview the path remapping (no DB writes):
       python migrate_jellyfin_watched.py \\
         --old-db /old/jellyfin.db --new-db /new/jellyfin.db \\
         --remap /nas_videos:/mnt/nas/videos \\
         --old-user Alice --new-user Alice \\
         --dry-run --verbose

  4. Migrate:
       python migrate_jellyfin_watched.py \\
         --old-db /old/jellyfin.db --new-db /new/jellyfin.db \\
         --remap /nas_videos:/mnt/nas/videos \\
         --old-user Alice --new-user Alice

Path remapping (--remap):
  Format:  --remap OLD_PREFIX:NEW_PREFIX
  The OLD_PREFIX is stripped from every source path and replaced with
  NEW_PREFIX before looking it up on the new server.
  Multiple --remap flags are supported and are applied in order; the first
  matching prefix wins.

  Examples:
    --remap /nas_videos:/mnt/nas/videos
    --remap /old/movies:/new/media/movies --remap /old/tv:/new/media/tv

Auto-detect remapping (--detect-remaps):
  Scans paths from both databases and suggests remap rules automatically.
  No changes are made; use the output as a starting point for --remap flags.
"""

import sqlite3
import argparse
import os
import sys
import shutil
from datetime import datetime


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def open_db(path: str, label: str = "") -> sqlite3.Connection:
    if not os.path.exists(path):
        print(f"ERROR: {label} database not found: {path}")
        sys.exit(1)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def verify_schema(conn: sqlite3.Connection, label: str):
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {row["name"] for row in cursor.fetchall()}
    required = {"BaseItems", "UserData", "Users"}
    missing = required - tables
    if missing:
        print(f"  WARNING [{label}]: missing tables: {missing}")
        print("  This may not be a Jellyfin 10.11+ jellyfin.db.")
    else:
        print(f"  Schema OK [{label}]: BaseItems, UserData, Users found.")


# ---------------------------------------------------------------------------
# Path remapping
# ---------------------------------------------------------------------------

def parse_remaps(remap_args: list) -> list:
    """
    Parse a list of "OLD:NEW" strings into a list of (old_prefix, new_prefix)
    tuples, sorted longest-first so more specific rules win.
    """
    rules = []
    for arg in (remap_args or []):
        # Support both "OLD:NEW" and "OLD=NEW" separators for convenience.
        # Split on the first colon that isn't part of a Windows drive letter.
        # Strategy: find the first ':' that is NOT at index 1 (drive letter).
        sep = None
        for i, ch in enumerate(arg):
            if ch == ":" and i != 1:
                sep = i
                break
            if ch == "=":
                sep = i
                break
        if sep is None:
            print(f"ERROR: Invalid --remap value '{arg}'. Expected OLD_PREFIX:NEW_PREFIX")
            sys.exit(1)
        old_p = arg[:sep].rstrip("/")
        new_p = arg[sep + 1:].rstrip("/")
        rules.append((old_p, new_p))

    # Longest prefix first so more specific rules take priority.
    rules.sort(key=lambda r: len(r[0]), reverse=True)
    return rules


def apply_remaps(path: str, rules: list) -> str:
    """
    Apply the first matching remap rule to a path.
    Returns the (possibly rewritten) path unchanged if no rule matches.
    """
    if not rules or not path:
        return path
    for old_p, new_p in rules:
        if path == old_p or path.startswith(old_p + "/"):
            return new_p + path[len(old_p):]
    return path


def detect_remaps(old_conn: sqlite3.Connection, new_conn: sqlite3.Connection):
    """
    Compare path prefixes in both databases and print suggested --remap flags.
    Uses a simple heuristic: collect the top-level path components (up to
    depth 3) from each server, then find filename-based matches to suggest
    a prefix mapping.
    """
    print("\n" + "=" * 60)
    print("  Auto-detecting path differences")
    print("=" * 60)

    def get_paths(conn):
        c = conn.cursor()
        c.execute("SELECT Path FROM BaseItems WHERE Path IS NOT NULL LIMIT 5000")
        return [r["Path"] for r in c.fetchall() if r["Path"]]

    old_paths = get_paths(old_conn)
    new_paths = get_paths(new_conn)

    if not old_paths or not new_paths:
        print("  Not enough path data to auto-detect remaps.\n")
        return

    # Build a dict of { filename -> [full_path, ...] } for new server
    from collections import defaultdict
    new_by_filename = defaultdict(list)
    for p in new_paths:
        new_by_filename[os.path.basename(p)].append(p)

    # For each old path, try to find its filename on the new server
    # and record (old_dir, new_dir) pairs
    prefix_votes = defaultdict(int)
    for old_path in old_paths:
        fname = os.path.basename(old_path)
        if fname and fname in new_by_filename:
            matches = new_by_filename[fname]
            if len(matches) == 1:
                new_path = matches[0]
                # Find common suffix length (the part after the prefix)
                old_parts = old_path.split("/")
                new_parts = new_path.split("/")
                # Walk backwards to find matching suffix
                common = 0
                for a, b in zip(reversed(old_parts), reversed(new_parts)):
                    if a == b:
                        common += 1
                    else:
                        break
                if common > 0:
                    old_prefix = "/".join(old_parts[: len(old_parts) - common])
                    new_prefix = "/".join(new_parts[: len(new_parts) - common])
                    if old_prefix != new_prefix:
                        prefix_votes[(old_prefix, new_prefix)] += 1

    if not prefix_votes:
        print("  Could not find matching filenames to derive remaps.")
        print("  Paths may be completely different, or both servers have the same paths.")
        print("  If paths are identical, no --remap flags are needed.\n")
        return

    # Show the top candidates sorted by vote count
    candidates = sorted(prefix_votes.items(), key=lambda x: x[1], reverse=True)
    print("  Suggested --remap flags (based on matching filenames):\n")
    seen_old = set()
    for (old_p, new_p), votes in candidates[:5]:
        if old_p not in seen_old:
            print(f"    --remap {old_p}:{new_p}   (matched {votes} files)")
            seen_old.add(old_p)
    print()
    print("  Verify these suggestions before using them.")
    print("  Re-run with --dry-run --verbose to confirm matches.\n")


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

def diagnose(conn: sqlite3.Connection, identifier: str, label: str):
    """
    Print detailed diagnostic information to help debug why no watched data
    is being found for a user.
    """
    cursor = conn.cursor()
    sep = "=" * 60

    print(f"\n{sep}")
    print(f"  Diagnostics for {label} database")
    print(sep)

    # 1. All tables present
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    tables = [r["name"] for r in cursor.fetchall()]
    print(f"\n  Tables found ({len(tables)}):")
    for t in tables:
        print(f"    {t}")

    # 2. UserData schema
    print("\n  UserData table schema:")
    try:
        cursor.execute("PRAGMA table_info(UserData)")
        cols = cursor.fetchall()
        if cols:
            for c in cols:
                print(f"    col {c['cid']:>2}: {c['name']}  ({c['type']})"
                      + ("  NOT NULL" if c["notnull"] else "")
                      + ("  PK" if c["pk"] else ""))
        else:
            print("    (no columns returned — table may not exist)")
    except sqlite3.OperationalError as e:
        print(f"    ERROR: {e}")

    # 3. BaseItems schema (just Id and Path columns)
    print("\n  BaseItems table — Id and Path columns:")
    try:
        cursor.execute("PRAGMA table_info(BaseItems)")
        cols = cursor.fetchall()
        relevant = [c for c in cols if c["name"] in ("Id", "Path", "id", "path")]
        if relevant:
            for c in relevant:
                print(f"    col {c['cid']:>2}: {c['name']}  ({c['type']})")
        else:
            print("    WARNING: Could not find Id or Path columns in BaseItems.")
            print("    All columns:", [c["name"] for c in cols])
    except sqlite3.OperationalError as e:
        print(f"    ERROR: {e}")

    # 4. Row counts
    print("\n  Row counts:")
    for table in ("UserData", "BaseItems", "Users"):
        if table in tables:
            try:
                cursor.execute(f"SELECT COUNT(*) FROM \"{table}\"")
                count = cursor.fetchone()[0]
                print(f"    {table:<15} {count:>8} rows")
            except sqlite3.OperationalError as e:
                print(f"    {table:<15} ERROR: {e}")
        else:
            print(f"    {table:<15} (table not found)")

    # 5. Sample raw UserData rows (no user filter)
    print("\n  Sample UserData rows (up to 5, unfiltered):")
    try:
        cursor.execute("SELECT * FROM UserData LIMIT 5")
        rows = cursor.fetchall()
        if rows:
            keys = rows[0].keys()
            print(f"    Columns: {list(keys)}")
            for i, row in enumerate(rows, 1):
                print(f"    Row {i}: { {k: row[k] for k in keys} }")
        else:
            print("    (UserData table is empty)")
    except sqlite3.OperationalError as e:
        print(f"    ERROR reading UserData: {e}")

    # 6. Distinct UserId values in UserData
    print("\n  Distinct UserId values in UserData:")
    try:
        cursor.execute("SELECT DISTINCT UserId FROM UserData")
        user_ids = [r[0] for r in cursor.fetchall()]
        if user_ids:
            for uid in user_ids:
                print(f"    {uid}")
        else:
            print("    (none — UserData table is empty)")
    except sqlite3.OperationalError as e:
        print(f"    ERROR: {e}")

    # 7. Users table contents
    print("\n  Users table contents:")
    try:
        cursor.execute("SELECT * FROM Users")
        rows = cursor.fetchall()
        if rows:
            keys = rows[0].keys()
            for row in rows:
                print(f"    { {k: row[k] for k in keys} }")
        else:
            print("    (Users table is empty)")
    except sqlite3.OperationalError as e:
        print(f"    ERROR reading Users: {e}")

    # 8. Try to resolve the user identifier and show match attempt
    if identifier:
        print(f"\n  Attempting to resolve user '{identifier}':")
        norm_input = identifier.lower().replace("-", "")
        try:
            cursor.execute("SELECT Id, Username FROM Users")
            users = cursor.fetchall()
            matched = False
            for u in users:
                uid_norm = str(u["Id"]).lower().replace("-", "")
                uname_match = u["Username"].lower() == identifier.lower()
                guid_match = uid_norm == norm_input
                print(f"    Username='{u['Username']}'  Id='{u['Id']}'  "
                      f"guid_match={guid_match}  name_match={uname_match}")
                if guid_match or uname_match:
                    matched = True
                    resolved_id = str(u["Id"])
                    print(f"    ✓ Would resolve to Id: {resolved_id}")
                    # Check if that ID actually has UserData rows
                    norm_id = resolved_id.lower().replace("-", "")
                    cursor.execute(
                        "SELECT COUNT(*) FROM UserData WHERE "
                        "LOWER(REPLACE(CAST(UserId AS TEXT), '-', '')) = ?",
                        (norm_id,)
                    )
                    ud_count = cursor.fetchone()[0]
                    print(f"    UserData rows for this Id: {ud_count}")
            if not matched:
                print(f"    ✗ No match found for '{identifier}'")
        except sqlite3.OperationalError as e:
            print(f"    ERROR: {e}")

    print(f"\n{sep}\n")

def resolve_user(conn: sqlite3.Connection, identifier: str, label: str) -> tuple:
    """Return (user_id_str, username) for a given username or GUID."""
    cursor = conn.cursor()
    norm = identifier.lower().replace("-", "")

    cursor.execute("SELECT Id, Username FROM Users")
    rows = cursor.fetchall()

    for row in rows:
        if str(row["Id"]).lower().replace("-", "") == norm:
            return str(row["Id"]), row["Username"]

    for row in rows:
        if row["Username"].lower() == identifier.lower():
            return str(row["Id"]), row["Username"]

    print(f"\nERROR: User '{identifier}' not found in {label} database.")
    print("Use --list-users / --list-users-new to see available users.\n")
    sys.exit(1)


def list_users(conn: sqlite3.Connection, label: str = ""):
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT Id, Username FROM Users ORDER BY Username")
        rows = cursor.fetchall()
    except sqlite3.OperationalError as e:
        print(f"  Could not query Users table [{label}]: {e}")
        return

    print(f"\n{'='*60}")
    print(f"  Users in {label} database")
    print(f"{'='*60}")
    if rows:
        for r in rows:
            print(f"  {r['Username']:<30}  {r['Id']}")
    else:
        print("  No users found.")
    print()


# ---------------------------------------------------------------------------
# Data extraction
# ---------------------------------------------------------------------------

def extract_user_data(conn: sqlite3.Connection, user_id: str) -> list:
    """
    Fetch all UserData rows for user_id, then attach file paths from BaseItems.
    Done in two queries so each step can report progress.
    The single-query JOIN over normalised GUIDs is the slow part on large libraries.
    """
    cursor = conn.cursor()
    norm = user_id.lower().replace("-", "")

    # Step 1 — count first so the user sees something immediately
    print("  Step 1/3: Counting UserData rows for this user ...", end="", flush=True)
    cursor.execute(
        "SELECT COUNT(*) FROM UserData "
        "WHERE LOWER(REPLACE(CAST(UserId AS TEXT), '-', '')) = ?",
        (norm,)
    )
    total = cursor.fetchone()[0]
    print(f" {total} rows found.")

    if total == 0:
        return []

    # Step 2 — fetch the UserData rows (fast, no expensive JOIN)
    print("  Step 2/3: Fetching UserData rows ...", end="", flush=True)
    cursor.execute("""
        SELECT
            ItemId, UserId, CustomDataKey,
            Played, PlayCount, IsFavorite,
            PlaybackPositionTicks, LastPlayedDate,
            AudioStreamIndex, SubtitleStreamIndex, Rating
        FROM UserData
        WHERE LOWER(REPLACE(CAST(UserId AS TEXT), '-', '')) = ?
    """, (norm,))
    rows = [dict(r) for r in cursor.fetchall()]
    print(" done.")

    # Step 3 — build a { normalised_id -> (path, type) } map and attach
    print("  Step 3/3: Loading BaseItems paths and joining ...", end="", flush=True)
    cursor.execute("SELECT Id, Path, Type FROM BaseItems")
    id_to_path = {}
    for r in cursor.fetchall():
        key = str(r["Id"]).lower().replace("-", "")
        id_to_path[key] = (r["Path"], r["Type"])

    for row in rows:
        item_norm = str(row["ItemId"]).lower().replace("-", "")
        path, itype = id_to_path.get(item_norm, (None, None))
        row["Path"] = path
        row["Type"] = itype
    print(" done.")

    return rows


def build_path_index(conn: sqlite3.Connection) -> dict:
    """{ path -> item_id } for every item on the new server."""
    cursor = conn.cursor()
    print("  Counting items on new server ...", end="", flush=True)
    cursor.execute("SELECT COUNT(*) FROM BaseItems WHERE Path IS NOT NULL")
    total = cursor.fetchone()[0]
    print(f" {total} items.")
    print("  Loading path index ...", end="", flush=True)
    cursor.execute("SELECT Id, Path FROM BaseItems WHERE Path IS NOT NULL")
    index = {row["Path"]: str(row["Id"]) for row in cursor.fetchall()}
    print(" done.")
    return index


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------

def migrate(
    old_conn: sqlite3.Connection,
    new_conn: sqlite3.Connection,
    old_user_id: str,
    old_username: str,
    new_user_id: str,
    new_username: str,
    remap_rules: list,
    dry_run: bool = False,
    verbose: bool = False,
):
    print(f"\nSource : {old_username} ({old_user_id})")
    print(f"Target : {new_username} ({new_user_id})")

    if remap_rules:
        print("\nActive path remaps (applied in order, first match wins):")
        for old_p, new_p in remap_rules:
            print(f"  {old_p}  →  {new_p}")
    else:
        print("\nNo path remaps configured (paths assumed identical).")

    print("\nExtracting watched data from old server:")
    records = extract_user_data(old_conn, old_user_id)

    if not records:
        print("No watched data found for this user.")
        return

    print(f"  Total: {len(records)} UserData rows to process.")
    print("\nBuilding path index from new server:")
    path_index = build_path_index(new_conn)
    print()

    counters = {"migrated": 0, "no_path": 0, "no_match": 0, "remap_hit": 0, "error": 0}
    new_cursor = new_conn.cursor()

    for rec in records:
        original_path = rec.get("Path")

        if not original_path:
            if verbose:
                print(f"  [NO PATH]  ItemId={rec.get('ItemId','?')}  key={rec.get('CustomDataKey','?')}")
            counters["no_path"] += 1
            continue

        remapped_path = apply_remaps(original_path, remap_rules)
        was_remapped = remapped_path != original_path
        if was_remapped:
            counters["remap_hit"] += 1

        new_item_id = path_index.get(remapped_path)

        if not new_item_id:
            if verbose:
                if was_remapped:
                    print(f"  [NO MATCH] {original_path}")
                    print(f"             → {remapped_path}")
                else:
                    print(f"  [NO MATCH] {original_path}")
            counters["no_match"] += 1
            continue

        # If the CustomDataKey is the old item's GUID, remap it to the new
        # item's GUID. Other key types (TVDB IDs, IMDB IDs, etc.) are the
        # same on both servers and are left unchanged.
        old_item_norm = str(rec.get("ItemId", "")).lower().replace("-", "")
        custom_key = rec.get("CustomDataKey") or ""
        custom_key_norm = custom_key.lower().replace("-", "")
        if custom_key_norm == old_item_norm:
            # This key is the old item GUID — remap to new item GUID.
            # Lowercase to match how Jellyfin stores it natively.
            custom_data_key = new_item_id.lower()
            key_remapped = True
        else:
            # External ID (TVDB, IMDB, etc.) — leave unchanged.
            custom_data_key = custom_key
            key_remapped = False

        if verbose or dry_run:
            label = "Would migrate" if dry_run else "Migrating"
            if was_remapped:
                print(f"  [{label}] {original_path}")
                print(f"              → {remapped_path}")
            else:
                print(f"  [{label}] {original_path}")
            if key_remapped and verbose:
                print(f"              key remapped: {custom_key} → {new_item_id}")

        if dry_run:
            counters["migrated"] += 1
            continue

        try:
            new_cursor.execute(
                """
                INSERT INTO UserData
                    (ItemId, UserId, CustomDataKey,
                     Played, PlayCount, IsFavorite,
                     PlaybackPositionTicks, LastPlayedDate,
                     AudioStreamIndex, SubtitleStreamIndex, Rating)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ItemId, UserId, CustomDataKey) DO UPDATE SET
                    Played                = excluded.Played,
                    PlayCount             = excluded.PlayCount,
                    IsFavorite            = excluded.IsFavorite,
                    PlaybackPositionTicks = excluded.PlaybackPositionTicks,
                    LastPlayedDate        = excluded.LastPlayedDate,
                    AudioStreamIndex      = excluded.AudioStreamIndex,
                    SubtitleStreamIndex   = excluded.SubtitleStreamIndex,
                    Rating                = excluded.Rating
                """,
                (
                    new_item_id,
                    new_user_id,
                    custom_data_key,
                    rec.get("Played"),
                    rec.get("PlayCount"),
                    rec.get("IsFavorite"),
                    rec.get("PlaybackPositionTicks"),
                    rec.get("LastPlayedDate"),
                    rec.get("AudioStreamIndex"),
                    rec.get("SubtitleStreamIndex"),
                    rec.get("Rating"),
                ),
            )
            counters["migrated"] += 1
        except sqlite3.Error as e:
            print(f"  [ERROR] {remapped_path}: {e}")
            counters["error"] += 1

    if not dry_run:
        new_conn.commit()

    print()
    print("=" * 60)
    print("  Migration Summary")
    print("=" * 60)
    print(f"  Total rows processed       : {len(records)}")
    print(f"  {'Would migrate' if dry_run else 'Migrated'} successfully  : {counters['migrated']}")
    if remap_rules:
        print(f"  Paths remapped             : {counters['remap_hit']}")
    print(f"  Skipped — no path info     : {counters['no_path']}")
    print(f"  Skipped — no path match    : {counters['no_match']}")
    print(f"  Errors                     : {counters['error']}")
    print()

    if counters["no_match"] > 0:
        hint = (
            "  ℹ  Re-run with --detect-remaps to get suggested --remap flags,\n"
            "     or add/adjust --remap rules and re-run with --dry-run --verbose."
            if not remap_rules else
            "  ℹ  Some paths still didn't match after remapping.\n"
            "     Re-run with --verbose to inspect them and adjust --remap rules."
        )
        print(hint)
        print()

    if dry_run:
        print("  DRY RUN — no changes were written.")
    else:
        print("  Done. Restart your new Jellyfin server to apply changes.")
    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="migrate_jellyfin_watched.py",
        description="Migrate Jellyfin 10.11+ watched data between servers (jellyfin.db).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--old-db", metavar="PATH", required=True,
                        help="Path to source server's jellyfin.db")
    parser.add_argument("--new-db", metavar="PATH",
                        help="Path to destination server's jellyfin.db")
    parser.add_argument("--old-user", metavar="NAME_OR_GUID",
                        help="Username or GUID on the old server")
    parser.add_argument("--new-user", metavar="NAME_OR_GUID",
                        help="Username or GUID on the new server")
    parser.add_argument("--remap", metavar="OLD:NEW", action="append",
                        help=(
                            "Rewrite a path prefix before matching. "
                            "Format: OLD_PREFIX:NEW_PREFIX. "
                            "Repeatable for multiple rules."
                        ))
    parser.add_argument("--detect-remaps", action="store_true",
                        help=(
                            "Analyse both databases and suggest --remap rules "
                            "automatically. No changes are made."
                        ))
    parser.add_argument("--list-users", action="store_true",
                        help="List users in --old-db and exit")
    parser.add_argument("--list-users-new", action="store_true",
                        help="List users in --new-db and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview changes without writing anything")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Print every migrated/skipped item")
    parser.add_argument("--no-backup", action="store_true",
                        help="Skip the automatic backup of --new-db")
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    print(f"\nOpening old database: {args.old_db}")
    old_conn = open_db(args.old_db, "old")
    verify_schema(old_conn, "OLD")

    if args.list_users:
        list_users(old_conn, "OLD SERVER")
        if not (args.list_users_new or args.new_db):
            old_conn.close()
            return

    if args.list_users_new:
        if not args.new_db:
            print("ERROR: --new-db is required for --list-users-new")
            sys.exit(1)
        new_conn_tmp = open_db(args.new_db, "new")
        verify_schema(new_conn_tmp, "NEW")
        list_users(new_conn_tmp, "NEW SERVER")
        new_conn_tmp.close()
        old_conn.close()
        return

    if args.detect_remaps:
        if not args.new_db:
            print("ERROR: --new-db is required for --detect-remaps")
            sys.exit(1)
        new_conn_tmp = open_db(args.new_db, "new")
        detect_remaps(old_conn, new_conn_tmp)
        new_conn_tmp.close()
        old_conn.close()
        return

    if not args.new_db or not args.old_user or not args.new_user:
        print("\nERROR: --new-db, --old-user, and --new-user are required for migration.")
        print("Tip: use --list-users / --list-users-new to find usernames/GUIDs,")
        print("     and --detect-remaps to find path prefix differences.\n")
        parser.print_help()
        sys.exit(1)

    remap_rules = parse_remaps(args.remap or [])

    print(f"Opening new database: {args.new_db}")
    new_conn = open_db(args.new_db, "new")
    verify_schema(new_conn, "NEW")

    old_user_id, old_username = resolve_user(old_conn, args.old_user, "OLD")
    new_user_id, new_username = resolve_user(new_conn, args.new_user, "NEW")

    if not args.dry_run and not args.no_backup:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = f"{args.new_db}.backup_{ts}"
        print(f"\nBacking up new database → {backup}")
        shutil.copy2(args.new_db, backup)

    if args.dry_run:
        print("\nDRY RUN MODE — no changes will be written.")

    migrate(
        old_conn=old_conn,
        new_conn=new_conn,
        old_user_id=old_user_id,
        old_username=old_username,
        new_user_id=new_user_id,
        new_username=new_username,
        remap_rules=remap_rules,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )

    old_conn.close()
    new_conn.close()


if __name__ == "__main__":
    main()
