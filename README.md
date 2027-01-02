# Anhome CTV rental assistant

Run one FastAPI process on a Windows VPS or a Linux VPS with Docker. The dashboard, background jobs, SQLite database and Playwright browser profiles share one working directory. Start with [the VPS setup guide](docs/VPS_SETUP.md) for unattended operation, remote access and recovery.

## Windows quick start

Use Python 3.11 and a dedicated Windows account. Run these commands in PowerShell from the project folder.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
.\start.bat
```

The first launch creates `.venv`, installs the dependencies and downloads Chromium. Open [the dashboard](http://127.0.0.1:8000/) on the same machine. The default listener is `127.0.0.1:8000`. Set `DASHBOARD_ADMIN_PASSWORD` before using a non-loopback address. A password is optional on loopback outside Docker.

For unattended operation, stop the first process and run `.\start_vps.bat` under the same account. It restarts a crashed server after 5 seconds, backs off up to 5 minutes, halts after 8 consecutive failures, and stops immediately on setup errors (exit code 86). `data\logs\watchdog.log` rotates at 1 MiB. Only one instance can run per data directory: a second process fails at startup on the `data\bot.lock` lock.

## Linux with Docker

Create `.env` from `.env.example`, set a strong admin password and make `./data` writable by UID 1000. Run `docker compose up -d --build`. Compose binds port 8000 to the host loopback interface. Use an SSH tunnel to sign in and open `/vnc/` for interactive browser access. Keep ports 5900 and 6080 private.

## Operator workflow

1. Check the emergency pause and automation switches before signing in. An existing database retains its settings and approved work. Start 7ssCode / OpenCode locally for AI consultations. Open the login windows for Zalo, Facebook and Nhatrovn as needed. Muse Web also requires a login window when selected. Complete QR codes and security checks manually.
2. Configure your contact details and destination Facebook groups in Settings. Import from [selected Zalo groups](docs/ZALO_GROUP_SCRAPER.md) or add a caption, address and multiple JPEG, PNG or WebP photos manually. Check the inferred price, address, photos and destination groups. Clear the all-matching-groups checkbox to specify a count.
3. Review the queue. The dry run under the secondary actions menu opens the composer and prepares images and text. It stops before submission. Disable automatic posting first to prevent a scheduled post during review. Immediate publishing and scheduled approval are separate actions with real effects.
4. For customer inquiries, the bot ranks available rooms by location and budget. A verified Zalo stranger can send up to two recent room photos or screenshots for a consultation. OpenCode and Muse Web support those attachments when available to the selected model. Review your permissions before processing customer information. Greetings alone do not qualify an unverified Zalo inbox preview. Personal Messenger excludes friends and group conversations.
5. Review contact details, exact location and viewing time before approving a lead. Enable portal submission, coordinator notifications or follow-ups only when ready. Review viewing outcomes and commissions in the dashboard.

## One-time Facebook group sync

Stop the bot and its watchdog, back up the database, then run this once from the project root against an initialized database.

```powershell
.\.venv\Scripts\python.exe -m app.services.phongtro_club
```

The command reads `config/phongtro_club_groups.json` locally. It adds missing FREE groups, keeps existing regular and VIP groups, and schedules eligible destinations in **FREE → regular → VIP** order for each room. Within each tier, district matches come first. Existing out-of-zone posts keep their status and go last. Running it again on unchanged data preserves the schedule. The command never opens Facebook.

When publishing, a missing composer can lead to a real join request. The running worker allows six attempts per calendar day. Restarting it resets that in-memory count. Pending requests, new attempts and the daily cap defer publishing by 24 hours. The bot leaves membership questions unanswered. Dry runs never join or post.

## Operations

- 7ssCode / OpenCode local is the default provider, using `opencode/deepseek-v4.1-flash-free` at `http://127.0.0.1:28894`. Start the local service separately. The bot reads its password from `service.json` or the API Key setting. Set `OPENCODE_SERVICE_JSON` to override the file location. The shared model field accepts a custom model. A blank value or the legacy `gpt-4o-mini` value uses the OpenCode default.
- Muse Web, Ollama and OpenAI-Compatible remain selectable in Settings. Existing databases retain their selected provider. Muse browser access is serialized across channels. Website selectors live in `config/selectors.yaml`. Docker users must configure an AI service reachable from inside the container or select Muse Web.
- `GET /api/health` reports uptime, scheduler state, open browser count and daily post usage. This public check does not verify individual account sessions.
- Protect `.env` and `data/`. Back up the entire data directory with the app stopped. It contains private messages, login profiles, room photos and the SQLite database. The application rotates `data/logs/bot.log` and removes temporary incoming and variant images older than 48 hours every six hours.

## Verification

Run from the project root after installing the dependencies and Chromium. Tests use local fixtures and simulated external services.

```powershell
.\.venv\Scripts\python.exe -m compileall -q app tests
.\.venv\Scripts\python.exe -m pytest -v -W error
```
