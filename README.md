# Mover

A self-hosted **tiered cache file mover** for Linux servers (built for setups like SSD cache + spinning HDD arrays underneath mergerfs).

Move folders between physical storage locations manually or on automated schedules, with SHA-256 verification, staggered HDD wake-up, cache watermarks, lock pinning, and persistent task history. Zero external runtime dependencies — pure Python standard library, SQLite, and vanilla HTML/CSS/JS.

---

## What it does

- **Tiered storage management:** Label physical drives as **Cache**, **Cold storage**, or **Unassigned** and route data explicitly or automatically to the cold drive with the most free space.
- **Safe by default:** Never operates through a mergerfs union. Copies to temporary files via pinned directory descriptors, verifies SHA-256 hashes before publishing and again before cleanup, merges non-overlapping directories, and never overwrites existing files.
- **Spindown-friendly:** Dashboard polling reads cached inventory without waking sleeping HDDs. When moving or rescanning, drives wake **1 at a time by default** (configurable) to avoid PSU spin-up current spikes, and background copies use best-effort low Linux I/O priority.
- **Smart automated schedules:** Independent routes with oldest-first eviction, cache high/low usage watermarks (`min_fill_pct` / `target_fill_pct`), active-write quiet windows (`quiet_minutes`), minimum file age, free-space margins, and projected multi-drive balancing.
- **Pinning & audit trail:** Pin folders or entire categories with `.mvlock`, preview batches or schedules before queueing, inspect searchable timelines in Activity, and cancel safely without losing source data.

---

## Quick local demo

Requires Linux and Python 3.12+.

```bash
python3 scripts/seed_demo.py
MOVER_DEMO=1 MOVER_PORT=8090 python3 -m app.server
```

Open **http://localhost:8090**.

`seed_demo.py` creates small sample folders under `~/Desktop/mover-test-{ssd1,drive1,drive2}/data/Media` without overwriting existing files. Demo mode binds to `127.0.0.1`, skips mount/token checks, and shares your host filesystem's capacity numbers — keep it local.

---

## Production setup (Docker Compose)

Requires Docker Compose with `bind.create_host_path: false` support.

### 1. Prepare `.env` and state directory

```bash
cp .env.example .env
mkdir -p state
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Edit `.env`:
- Paste the generated token into `MOVER_TOKEN` (minimum 24 characters).
- Set `MOVER_UID` / `MOVER_GID` to the user that owns your media files (needs read/write/delete on media and write access to `./state`).
- Point `MOVER_INCOMING_PATH` and `MOVER_LIBRARY_PATH` at the **physical category-containing directories** on each disk (not the disk root, and **never** a mergerfs union):

```text
/mnt/drive1/data/Media/     <-- bind-mount this path
├── Anime/
│   └── Frieren/
├── Movies/
│   └── Arrival/
└── TV/
    └── Severance/
```

### 2. Verify mounts and label each physical disk (one-time)

> **Why volume IDs are required:** Inside a container, a Docker bind mount always looks mounted — even if the underlying HDD failed to mount on the host and Docker accidentally mounted an empty directory on your OS boot SSD. Stamping a `.mover-volume-id` onto each verified disk and recording it in `.env` guarantees Mover fails closed instead of moving your cache onto your boot drive or a swapped disk.

Verify each host path is on the physical disk you expect:

```bash
findmnt --target /mnt/ssd1/data/Media -o SOURCE,FSTYPE,TARGET
findmnt --target /mnt/drive1/data/Media -o SOURCE,FSTYPE,TARGET
```

Label each verified media directory once:

```bash
python3 scripts/label_volume.py /mnt/ssd1/data/Media
python3 scripts/label_volume.py /mnt/drive1/data/Media
```

Paste the printed IDs into `MOVER_INCOMING_VOLUME_ID` and `MOVER_LIBRARY_VOLUME_ID` in `.env`. (`label_volume.py` refuses to overwrite an existing `.mover-volume-id`; never copy a marker file between disks.)

### 3. Start the container

```bash
docker compose up -d --build
```

Open **http://localhost:8080** and enter your `MOVER_TOKEN` (stored in browser tab session storage). The sample Compose file binds to `127.0.0.1:8080` only — put it behind an authenticated HTTPS reverse proxy or SSH tunnel for remote access.

The container runs non-root with a read-only root filesystem, `cap_drop: ALL`, and `no-new-privileges`.

### 4. Configure tiers & schedules in Settings

Open **Settings** in the UI:
1. Assign each drive a role (**Cache**, **Cold storage**, or **Unassigned**). Names don't imply roles; `Auto · Cold storage` only selects locations marked **Cold storage**.
2. Set your manual **free-space margin (GB)**, **HDD wake-up concurrency** (default `1` drive at a time), and **Low I/O priority**.
3. Add any **Automated Schedules** you want (with optional cache fill thresholds and a quiet window like `15`–`30` minutes so active downloads aren't touched).

### Adding more drives

Add another bind mount (with `bind.create_host_path: false`) and add its label/path/ID to `MOVER_ROOTS` and `MOVER_VOLUME_IDS` in [compose.yaml](compose.yaml):

```yaml
environment:
  MOVER_ROOTS: '{"Cache":"/media/cache","Bay1":"/media/bay1","Bay2":"/media/bay2"}'
  MOVER_VOLUME_IDS: '{"Cache":"<cache-id>","Bay1":"<bay1-id>","Bay2":"<bay2-id>"}'
```

Restart the container after changing `MOVER_ROOTS`.

---

## How it works day-to-day

### Manual & batch moves
- Click a drive card on **Storage** to filter folders to that drive.
- Click any row's **Move** button for a quick single move, or select up to 100 rows (Shift-click supported), choose a destination inline, and click **Move selected**.
- Every move runs a preflight review checking collisions across *all* physical branches (to prevent mergerfs shadow duplicates), free space + margin, locks, and unsafe file types.
- Moving a folder that already partially exists on the destination **merges** it if no relative file paths overlap. Existing files (even byte-identical ones) are treated as collisions and never overwritten.

### Locks (`.mvlock`)
- Drop a `.mvlock` file inside a folder (or toggle the lock button in the UI) to prevent schedules from moving it.
- Drop `.mvlock` in a category directory to lock the entire category.
- Manual moves require an explicit one-off **Override move locks** checkbox (the `.mvlock` file stays in place).

### Schedules, watermarks & quiet windows
- Schedules run sequentially through a single worker queue and support **daily**, **selected weekdays**, or **monthly (days 1–28)** in any IANA timezone.
- **Oldest-first eviction:** Candidate folders are ordered by newest regular-file `mtime` (oldest first), ignoring the folder's own timestamp and `atime` (`noatime` mounts work normally). Empty folders are skipped by schedules.
- **Cache watermarks:** Set `Source usage threshold %` (e.g. `80`) and optional `Stop moving below %` (e.g. `50`) to only offload when cache is filling up and stop once enough space is freed.
- **Quiet window:** Set `Quiet window (minutes)` to skip folders whose files were modified recently.
- **Preview & Run now:** Preview creates a 5-minute, one-use token so **Run now** queues *only* the exact folders and resolved destinations you reviewed.
- Missed runs are skipped; DST repeated clock times fire at most once per local day; interrupted jobs after a restart are never auto-retried.

### Sleeping disks & spindown
- Status polling reads cached scan data without touching disks. Click **Rescan** to refresh inventory; mutations (moves/locks) refresh automatically.
- If a disk is unavailable or a scan fails, Mover keeps the last known inventory marked **unverified**, displays a warning, and disables move/lock actions until a clean rescan succeeds.
- Mover does **not** force HDD spindown after moves — let your host's idle spindown daemon (`hd-idle` / `hdparm -S`) spin drives down after genuine system-wide inactivity.

### Important safety notes
- **Pause active writers** (downloaders/unpackers) and **disable any legacy mover script** before moving folders.
- Hard-linked files (`st_nlink > 1`), symlinks, special files, and nested filesystems inside media roots are refused by design.
- If a move fails or is cancelled mid-cleanup, no rollback is attempted — inspect both branches before retrying. See [docs/safety.md](docs/safety.md) for full details and recovery steps.

---

## Configuration reference

| Variable | Default | Description |
|---|---|---|
| `MOVER_ROOTS` | unset | JSON map of location names to absolute category-containing paths (overrides legacy defaults; `auto` is reserved) |
| `MOVER_VOLUME_IDS` | required in prod | JSON map of every location name to its `.mover-volume-id` |
| `MOVER_TOKEN` | required in prod | Random access token (at least 24 characters) |
| `MOVER_STATE` | `.state` (local) / `/state` (image) | SQLite database and single-instance lock directory |
| `MOVER_BIND` | `127.0.0.1` (local) / `0.0.0.0` (image) | HTTP listen address |
| `MOVER_PORT` | `8080` | HTTP port (keep `8080` inside the container for the built-in healthcheck) |
| `MOVER_DEMO` | `0` | Set `1` for local demo mode (ordinary directories, no token) |
| `MOVER_SSD1` / `MOVER_DRIVE1` / `MOVER_DRIVE2` | `/mnt/{name}/data/Media` | Legacy fallback paths when `MOVER_ROOTS` is unset |

### Running directly on the host (without Docker)

Each configured media path must be a mountpoint in production (bind-mount a subdirectory if needed):

```bash
export MOVER_ROOTS='{"Cache":"/mnt/ssd1/data/Media","Bay1":"/mnt/drive1/data/Media"}'
export MOVER_VOLUME_IDS='{"Cache":"<cache-id>","Bay1":"<bay1-id>"}'
export MOVER_TOKEN='your-random-token-at-least-24-characters'
python3 -m app.server
```

---

## Development & testing

Run the full backend/HTTP test suite (no third-party packages required):

```bash
python3 -m unittest discover -s tests -v
```

175 backend tests, headless Chromium UI checks, and Python 3.12 non-root/read-only container tests pass. See [docs/verification.md](docs/verification.md) for browser and container smoke test commands.

### Project layout

```text
app/                    Backend engine, HTTP API, scheduler, and static UI
scripts/label_volume.py One-time physical volume marker tool
scripts/seed_demo.py    Additive local demo fixture generator
tests/                  Backend, adversarial, safety, browser, and container tests
docs/                   Safety model (safety.md) and verification notes (verification.md)
compose.yaml            Production Docker Compose example
.env.example            Environment template
```

### Exporting an offline container image

```bash
mkdir -p artifacts
docker image save mover:local -o artifacts/mover-image.tar
```

Load on the target server with `docker image load -i mover-image.tar`, configure `.env` and volume IDs, then run `docker compose up -d --no-build`.
