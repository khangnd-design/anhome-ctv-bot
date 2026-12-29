---
title: Anhome CTV Console
emoji: 🏠
colorFrom: green
colorTo: gray
sdk: docker
app_port: 7860
---

# Anhome / Nhatrovn CTV Automation & AI Chatbot

Local Windows end-to-end automation and AI consultation console built for **Anhome / Nhatrovn.vn** rental collaborators (CTV) across Ho Chi Minh City, Hanoi, Binh Duong, Can Tho, and Da Nang.

## Core Capabilities

1. **Step 1 — Source Group Scraping & Safe Group Posting**
   - Scrapes room listings from source Facebook groups, deduplicates into a local SQLite inventory, replaces contact phone numbers and `zalo.me` links with the CTV's phone number, lightly spins captions via AI, generates unique image hashes (EXIF strip + micro-crop), and posts to target rental groups with randomized delays (15–45 min) and daily limits.
2. **Step 1B & 2 — Multi-Channel AI Consultation & Lead Submission**
   - Monitors personal Facebook Messenger and Zalo Web via persistent Playwright browser profiles.
   - Uses **Muse Web UI** (default, via dedicated persistent browser tab with serialized `asyncio.Lock` queue) — with optional fallback to local Ollama or any OpenAI-compatible API — to consult renters naturally, extract phone numbers and viewing schedules, and hand off edge cases to a human operator.
   - Submits approved leads to the **Nhatrovn.vn** CTV web portal and notifies the coordinator on Zalo Web.
3. **Step 3 — Viewing Outcome Sync, Follow-up & Commission Tracking**
   - Syncs viewing outcomes from Nhatrovn.vn, schedules polite post-viewing follow-up messages with alternative room suggestions when a customer has not closed, and calculates weekly Wednesday payouts using the official Anhome tiered commission table (10% PIT deduction, 09:00 AM Wednesday cutoff, contracts ≥ 6 months).
4. **Safety & Human-in-the-Loop Controls**
   - Defaults to **Safe Mode** (manual approval on the Web Dashboard) for group posting, Nhatrovn submission, coordinator alerts, and follow-ups, with per-step toggles and an Emergency Pause button.
   - Never bypasses login walls or CAPTCHAs; pauses and notifies the operator on the Dashboard to resolve manually in the browser window.

## Quick Start (Windows)

```powershell
cd "D:\GEMINI folder\anhome-ctv-bot"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
copy .env.example .env
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open **http://127.0.0.1:8000** in your browser:
1. Go to **Settings**, enter your CTV phone number, coordinator Zalo name, source/target Facebook groups, and Muse Web URL.
2. Click **Open login browser** for `MUSE_WEB`, `FACEBOOK`, `ZALO`, and `NHATROVN` to sign in once and persist your browser profiles under `data/browser_profiles/`.
3. Adjust any website DOM selectors in `config/selectors.yaml` if needed without modifying Python code.

## Running Tests

```powershell
pytest -v
```
