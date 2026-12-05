# WhatsApp University Digest Bot

On-demand & scheduled Telegram bot that fetches WhatsApp group messages via **Selenium (WhatsApp Web)**, filters for **Al-Furat University** content (with thread-context linking and Arabic/Turkish/English normalization), generates Arabic summaries via **FreeLLMAPI**, and delivers formatted RTL digests to Telegram.

## Architecture

```
Layer 1 — Entry Point   (bot.py)                       Telegram UI, auth guard & daily scheduler
Layer 2 — Orchestration (orchestration/)               Time window + pipeline routing & retention
Layer 3 — Execution     (execution/)                   Selenium scraper, filter, FreeLLMAPI, Telegram
```

## Telegram Commands

| Command | Description |
|---------|-------------|
| `/start` | Welcome message & interactive Arabic group selector |
| `/furat_digest` | Select groups & summarize last 24 hours |
| `/furat_digest 48h` | Summarize last 48 hours |
| `/furat_digest since_last` | Incremental summary since each group's last processed digest |
| `/furat_digest all` | Summarize all scraped messages without time cut-off |
| `/furat_digest 2026-02-18 00:00 -> 2026-02-19 12:00` | Custom time range |
| `/last` | Show the latest saved digest instantly without launching Chrome |
| `/status` | Inspect FreeLLMAPI status, WhatsApp session, and per-group state |
| `/login_wa` | Verify WhatsApp Web session or send QR screenshot to Telegram |
| `/myid` | Display your Telegram Chat ID |

## Local Windows Quick Start

1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN`, `WHATSAPP_GROUP_NAMES`, and `FREELLMAPI_API_KEY`.
3. Make sure **FreeLLMAPI Desktop** (default `http://127.0.0.1:31415/v1`) is running, then launch the bot:
   ```powershell
   .\.venv\Scripts\python.exe bot.py
   ```

## Cloud Deployment — Azure for Students (Docker Compose)

The [`Dockerfile`](Dockerfile) and [`docker-compose.yml`](docker-compose.yml) bundle **FreeLLMAPI** + **Headless Chromium** + **Telegram Bot** with persistent volumes (`./data/`), swap support, and personal-only access control (`REQUIRE_ALLOWED_CHAT_IDS=true`).

See [`deploy/AZURE_DEPLOY.md`](deploy/AZURE_DEPLOY.md) for the complete Arabic deployment guide using your university email (`$100` free credit, no credit card) and one-command setup via `bash deploy/azure_setup.sh`.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
