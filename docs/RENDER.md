# Running the bot on Render

Run the bot in **one place only**. Before it starts on Render, stop it on your PC (`scripts\stop_bots.bat`, or
Docker Desktop > stop `daily-bot`) and pause it on Koyeb if you used Koyeb. Since 24 Dec 2026 the bot also checks
Alpaca just before every order and refuses to send one that a second copy has already sent (the log says
`NOT sent ... Is the bot running in two places?`). That is a safety net, not a reason to run two copies.

## Use a Background Worker, not a Web Service

The bot opens no website, so on Render it belongs in a **Background Worker**. As a **Web Service**:
* Render waits for an open port. (The bot now answers on `$PORT` when Render sets it, so the
  "No open ports detected" error is gone either way.)
* On the **Free** plan Render puts it to sleep after 15 minutes without web visits, and then the bot cannot trade.
  The bot warns about this in its log and in Telegram when it sees it is a Render web service.

Background Workers have no Free plan on Render. The smallest paid instance (0.5 CPU, 512 MB) is enough.
See render.com/pricing for the current price.

## Set it up (Blueprint, recommended)

1. Delete the Web Service you created (Render dashboard > the service > Settings > Delete), so two copies never run.
2. Render dashboard > **New > Blueprint** > connect the GitHub repository `Legacy164/Trade-bot`. Render reads
   `render.yaml` and creates the worker `trade-bot` (Docker, Virginia, 1 instance).
3. It asks for three values once: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` (paper keys, PK...) and
   `TELEGRAM_BOT_TOKEN` (a new token from @BotFather; the bot must be an admin of the channel).
4. Apply. Every push to `main` redeploys it.

Without the Blueprint: New > **Background Worker** > the repository > Language **Docker**, and add the variables
from `render.yaml` under Environment.

## The multi-strategy bot (default since 28 Dec 2026)

Nothing has to be added: `BOT` is `multi` unless you set it. Useful variables: `MAX_EXPOSURE_PCT` (100 = no borrowing),
`PARK_CASH` (on / off), `CONTEST_START` and `CONTEST_EQUITY` (for the daily report). `BOT=daily` brings the older bot back.

**It needs to be awake day and night**: it decides every hour while the US market is open, watches its stops itself, and decides the
daily strategies in the evening (from 7:05 pm New York time). A sleeping free service misses trades. Use a Background Worker.

For a contest use a **new Alpaca paper account**: put its two keys into `ALPACA_API_KEY` and `ALPACA_SECRET_KEY` here.

## What to expect in Telegram

A "Bot started" card, a "Still running" card every 30 minutes, a card for every order, fill and skipped signal, and a report 20
minutes after the close. (The older daily bot shows its own cards.)

Render's disk is not kept between deploys, so at every deploy or restart the bot rebuilds its open positions and
waiting orders from Alpaca (see docs/KOYEB.md, "What happens to the bot's memory", which applies here too).
Trade history is in Telegram and in the Alpaca dashboard.

## Settings

Render dashboard > trade-bot > **Environment**: `TELEGRAM_ADMINS` (who may send /start /pause /stop),
`ADDON_MODE` (daily bot only: off / on / busy), `TELEGRAM_LEVEL` (INFO / WARNING), `TELEGRAM_HEARTBEAT_HOURS`, `TELEGRAM_TZ`,
`BOT_NAME`. Saving restarts the bot.

If you keep the Web Service you already created (not the Blueprint), add this variable there by hand:
`TELEGRAM_ADMINS` = `1124015097,1123135015`.
