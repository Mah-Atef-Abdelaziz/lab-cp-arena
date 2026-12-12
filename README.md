---
title: Lab CP Arena
emoji: 🏆
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
---

# Lab CP Arena

A lightweight single-process web app for two labs (**Lab A** and **Lab B**) practicing competitive programming together on top of Codeforces.

- **Stack:** Python, FastAPI, SQLite (WAL mode), Jinja2 templates, HTMX
- **Time zone & week cycle:** Weeks reset every **Saturday 00:00 `Africa/Cairo`**
- **Background sync:** In-process worker polls `user.status` and respects Codeforces' `>= 2s` API rate limit across all API calls

---

## Features

1. **Sign up & Handle Verification (`/signup`, `/verify`, `/login`)**
   - Users register with name, lab (`A` or `B`), Codeforces handle, and password.
   - Ownership is verified by submitting a `COMPILATION_ERROR` to an assigned problem within 10 minutes, checked via the Codeforces API.
   - The admin handle is configured via `ADMIN_HANDLE`.
2. **Background Sync & Scoring**
   - On a user's first sync, their full submission history is loaded as a baseline (`0` points) so old solves never score.
   - Team submissions (`teamId` / multiple members) are ignored.
   - Only the first `OK` submission per problem counts.
   - Points compare the problem rating against the user's rating at the start of the week (`800` if unrated):
     - More than 100 below: **1 pt**
     - Within ±100: **2 pts**
     - More than 100 above: **3 pts**
     - Unrated problem: **1 pt**
3. **Lab Score (`/`)**
   - Weekly lab score = `(solve points + help reward points) / verified lab members`.
4. **"I'm Stuck" Help Requests (`/help`)**
   - Post a Codeforces problem link and optional note.
   - Verified solvers of that problem (excluding self-help) can offer help.
   - When the asker confirms a helper, the helper earns **2 points** (capped at one reward per `(helper, asker, problem)`).
5. **Weekly Sheet (`/sheet`)**
   - Admin (`ADMIN_HANDLE`) adds/searches problems from the Codeforces public problemset and removes problems from a week's sheet.
   - Members see their solved progress and expected point values.
6. **Lab Display Board (`/board`)**
   - Full-screen, auto-refreshing (`every 20s` via HTMX) display showing Lab A vs. Lab B scores, the last 20 scored solves, and open help requests.

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `ADMIN_HANDLE` | `admin` | Codeforces handle granted admin controls on `/sheet` (case-insensitive) |
| `DB_PATH` | `app.db` | Path to the SQLite database file (used when `DATABASE_URL` is unset) |
| `DATABASE_URL` | *(empty)* | Optional PostgreSQL URL (e.g. from Neon) for persistent free cloud hosting |
| `CF_API_BASE` | `https://codeforces.com/api` | Base URL for Codeforces API |
| `CF_MIN_INTERVAL_SECONDS` | `2.1` | Minimum delay between Codeforces API calls (clamped to `>= 2.0`) |
| `SYNC_INTERVAL_SECONDS` | `30.0` | Seconds between background sync cycles |
| `ENABLE_BACKGROUND_SYNC` | `1` | Set to `0` to disable the background sync loop |
| `SESSION_TTL_DAYS` | `30` | Login session cookie lifetime in days |

---

## Running Locally

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

Set your admin Codeforces handle (already configured as `ADMIN_HANDLE=Almda7` in `.env`, or override in your shell) and start the app (single worker process):

```bash
# Linux/macOS
export ADMIN_HANDLE="Almda7"
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

```powershell
# Windows PowerShell
$env:ADMIN_HANDLE = "Almda7"
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` (or `http://127.0.0.1:8000/board` for the lab TV display).

---

## Running Tests

All scoring rules, Codeforces sync pagination/filtering, signup verification, board, help rewards, and weekly sheet flows are tested with the Codeforces API mocked:

```bash
pytest -v
```

---

## Free Cloud Deployment (No Credit Card: Hugging Face Spaces + Neon Postgres)

Hugging Face Spaces (Docker SDK) gives a free container (`2 vCPU`, `16 GB RAM`) with **no credit card required**, paired with **Neon** (permanently free PostgreSQL over HTTPS):

1. Create a free PostgreSQL project at [neon.tech](https://neon.tech) and copy its `DATABASE_URL`.
2. Create a new **Docker** Space at [huggingface.co/new-space](https://huggingface.co/new-space) and push this repository to it.
3. In the Space's **Settings -> Variables and secrets**, add:
   - Secret `DATABASE_URL` = your Neon `postgresql://...` URL
   - Variable `ADMIN_HANDLE` = `Almda7`

---

## Free Cloud Deployment (Render + Neon Postgres)

Render's free web tier wipes local files on restart and Render's free PostgreSQL expires after 30 days, so pairing **Render** (free web service) with **Neon** (permanently free PostgreSQL) keeps your data safe at \$0/month:

1. Create a free PostgreSQL project at [neon.tech](https://neon.tech) and copy its `DATABASE_URL` (`postgresql://...`).
2. Push this repository to GitHub.
3. In [render.com](https://render.com), click **New + -> Blueprint** (uses [render.yaml](render.yaml)), connect the repo, and paste your Neon `DATABASE_URL` when prompted (`ADMIN_HANDLE` defaults to `Almda7`).
4. *(Optional)* Add a free monitor (e.g. UptimeRobot) pinging `https://<your-app>.onrender.com/healthz` every 5–10 minutes so the background Codeforces sync stays awake during practice.

---

## Deployment Notes (Self-Hosted VPS)

Because the background sync worker runs inside the FastAPI lifespan and SQLite is a single-file database:

1. **Run exactly 1 Uvicorn worker** (`--workers 1`, the default) so you don't run duplicate sync loops or exceed Codeforces' 1-request-per-2-seconds limit.
2. **Persist the database path** via `DB_PATH` (e.g. `/var/lib/lab-cp/app.db` on a mounted volume).
3. Put a reverse proxy (Caddy or Nginx) in front for HTTPS if exposed beyond the lab LAN.

Example `systemd` service unit:

```ini
[Unit]
Description=Lab CP Arena
After=network.target

[Service]
WorkingDirectory=/opt/lab-cp-arena
Environment="ADMIN_HANDLE=coach_handle"
Environment="DB_PATH=/var/lib/lab-cp-arena/app.db"
ExecStart=/opt/lab-cp-arena/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```
