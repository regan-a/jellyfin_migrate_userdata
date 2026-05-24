# jellyfin_migrate_userdata

A Python script to migrate a user's watched data from one Jellyfin server to another.

> **Jellyfin 10.11+ only.** This script targets the `jellyfin.db` database introduced in Jellyfin 10.11. It will not work with older versions that used `library.db`.

> This script has been used with success with Jellyfin 10.11.8 databases. Your mileage may vary.

---

## What it migrates

The script copies every `UserData` row for the specified user, which includes:

| Field | Description |
|---|---|
| Played | Whether the item has been marked as watched |
| PlayCount | Number of times the item has been played |
| PlaybackPositionTicks | Resume position ("continue watching") |
| LastPlayedDate | Date and time the item was last played |
| IsFavorite | Whether the item is marked as a favourite |
| Rating | The user's rating, if set |
| AudioStreamIndex | Last-selected audio track |
| SubtitleStreamIndex | Last-selected subtitle track |

This applies to all media types — movies, TV episodes, music, etc.

**Not migrated:** playlists, collection membership, custom metadata edits, plugin data, or anything else outside the `UserData` table.

> **Note:** Path remapping is performed in memory only as part of item lookup. The script never modifies paths stored in either database.

---

## Requirements

- Python 3.6 or newer
- No third-party packages — only Python standard library modules are used

---

## Installation

No installation required. Just download the script:

```bash
curl -O https://raw.githubusercontent.com/regan-a/jellyfin_migrate_userdata/main/jellyfin_migrate_userdata.py
```

Or clone the repository:

```bash
git clone https://github.com/regan-a/jellyfin_migrate_userdata.git
cd jellyfin_migrate_userdata
```

---

## Before you start

1. **Stop both Jellyfin servers** before running the script. This prevents database locking and ensures you're working with a consistent snapshot of each database.

2. **Copy the databases** to a location accessible from the machine you'll run the script on. The typical location for `jellyfin.db` is:
   - Linux: `/var/lib/jellyfin/data/jellyfin.db`
   - Docker: inside your Jellyfin config volume, under `data/jellyfin.db`
   - Windows: `%APPDATA%\Jellyfin\data\jellyfin.db`

3. A **timestamped backup** of the destination database is created automatically before any writes are made. You can disable this with `--no-backup`, though it is not recommended.

---

## Usage

### Step 1 — Find user IDs

List users on the source server:

```bash
python jellyfin_migrate_userdata.py --old-db /path/to/old/jellyfin.db --list-users
```

List users on the destination server:

```bash
python jellyfin_migrate_userdata.py \
  --old-db /path/to/old/jellyfin.db \
  --new-db /path/to/new/jellyfin.db \
  --list-users-new
```

Both commands print a table of usernames and their GUIDs. Either can be passed to `--old-user` / `--new-user`.

### Step 2 — Handle different mount paths (if needed)

If both servers access the same media share but mount it under different local paths, use `--remap` to translate them. If paths are identical, skip this step.

To auto-detect the difference:

```bash
python jellyfin_migrate_userdata.py \
  --old-db /path/to/old/jellyfin.db \
  --new-db /path/to/new/jellyfin.db \
  --detect-remaps
```

This scans both databases, matches filenames found on both servers, and prints suggested `--remap` flags. Always verify the suggestions with a dry run before migrating for real.

### Step 3 — Dry run

Preview what will be migrated without writing anything:

```bash
python jellyfin_migrate_userdata.py \
  --old-db /path/to/old/jellyfin.db \
  --new-db /path/to/new/jellyfin.db \
  --old-user "Alice" \
  --new-user "Alice" \
  --dry-run --verbose
```

### Step 4 — Migrate

```bash
python jellyfin_migrate_userdata.py \
  --old-db /path/to/old/jellyfin.db \
  --new-db /path/to/new/jellyfin.db \
  --old-user "Alice" \
  --new-user "Alice"
```

### Step 5 — Restart Jellyfin

Restart the destination Jellyfin server to apply the changes.

---

## Path remapping

When both servers mount the same NFS/SMB share under different local paths, items can't be matched by path without translation. The `--remap` flag handles this.

**Format:** `--remap OLD_PREFIX:NEW_PREFIX`

The `OLD_PREFIX` is stripped from every source path and replaced with `NEW_PREFIX` before looking it up on the destination server. Multiple `--remap` flags are supported; the first matching prefix wins, and more specific (longer) rules take priority regardless of the order they are specified.

**Example — single share, different mount points:**

```bash
--remap /nas_videos:/mnt/nas/videos
```

**Example — multiple shares:**

```bash
--remap /nas_videos/movies:/mnt/nas/videos/movies \
--remap /nas_music:/mnt/nas/audio
```

The migration summary includes a count of how many paths were remapped, making it easy to confirm rules are firing as expected.

---

## All options

| Flag | Description |
|---|---|
| `--old-db PATH` | Path to the source server's `jellyfin.db` *(required)* |
| `--new-db PATH` | Path to the destination server's `jellyfin.db` |
| `--old-user NAME_OR_GUID` | Username or GUID on the source server |
| `--new-user NAME_OR_GUID` | Username or GUID on the destination server |
| `--remap OLD:NEW` | Rewrite a path prefix before matching. Repeatable. |
| `--detect-remaps` | Suggest `--remap` rules by comparing paths in both databases. No changes made. |
| `--list-users` | List users in `--old-db` and exit |
| `--list-users-new` | List users in `--new-db` and exit |
| `--dry-run` | Preview what would be migrated without writing anything |
| `--verbose` / `-v` | Print every item as it is migrated or skipped |
| `--no-backup` | Skip the automatic backup of `--new-db` |

---

## How it works

Items are matched between servers by **file path**. For each `UserData` row on the source server:

1. The item's file path is looked up in `BaseItems` on the source server.
2. Any `--remap` rules are applied to translate the path.
3. The translated path is looked up in `BaseItems` on the destination server to find the corresponding item ID.
4. A `UserData` row is upserted on the destination server using the destination item ID and the specified destination user ID.

If an item's path doesn't exist on the destination server (different filename, not yet scanned, etc.) it is skipped and reported in the summary. Running with `--verbose` will show the exact paths that failed to match.

---

## Troubleshooting

**"No watched data found for this user"**
- Confirm you are pointing at `jellyfin.db` and not `library.db` (the old pre-10.11 database).
- Use `--list-users` to verify the username or GUID is correct.
- Make sure Jellyfin has been fully started at least once on the source server so the migration from `library.db` to `jellyfin.db` has completed.

**High number of skipped items**
- Run `--detect-remaps` to check for path prefix differences.
- Run with `--verbose` to see exactly which paths aren't matching.
- Confirm the media library has been scanned on the destination server before running the migration.

**Database is locked**
- Stop both Jellyfin servers before running the script, or work on copies of the database files.

---

## License

MIT
