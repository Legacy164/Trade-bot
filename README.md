# tradebot: daily RSI(2) bot on Alpaca PAPER trading

Buys SPY and QQQ after short pullbacks (RSI(2)), plus an experimental add-on on 14 more stock ETFs. Paper
trading only: the bot refuses live keys. Every log line can go to a Telegram channel.

Run it in **one place only**: on Render or Koyeb (the cloud, runs without your PC) **or** in Docker on your PC.
Two copies would trade the same account twice (the bot checks Alpaca before every order and refuses to send one
another copy already sent, but that is only a safety net).

## Folder layout

```
tradebot/
├── .env                 your credentials and settings (created by scripts\make_env.bat; never uploaded)
├── .env.example         the list of settings, with explanations
├── Dockerfile           the bot's container (used by Koyeb and by Docker on your PC)
├── docker-compose.yml   running it in Docker on your PC
├── render.yaml          Render Blueprint: the bot as a Background Worker
├── requirements.txt
├── src/                 the bot
│   ├── daily_bot.py         main program (SPY/QQQ + add-on)
│   ├── config.py            strategy settings (the backtested numbers)
│   ├── alpaca_keys.py       finds and checks the Alpaca keys (paper only)
│   ├── telegram_log.py      sends every log line and trade to Telegram (retries if Telegram is unreachable)
│   ├── tg_cards.py          the Telegram card layouts (start, orders, fills, warnings, errors)
│   ├── envfile.py           reads .env
│   ├── health.py            "ok" page on $PORT, only for hosts that require a port (web services)
│   ├── strategy/            RSI(2) / MACD rules, and the sweep strategy code
│   └── sweep/               the old sweep bot (switched off since 12 Dec 2026, kept for reference)
├── scripts/             double-click tools for Windows
│   ├── make_env.bat         create / update .env (keys checked, never shown)
│   ├── deploy_koyeb.bat     deploy or update the bot on Koyeb
│   ├── koyeb_login.bat      one-time Koyeb CLI login
│   ├── start_bots.bat  stop_bots.bat  status_bots.bat      Docker on your PC
│   └── addon_on.bat  addon_busy.bat  addon_off.bat         add-on switch (PC, when ADDON_MODE is empty)
├── tools/               put koyeb.exe here (Koyeb CLI)
├── data/                PC only: state, trade journal, logs (not uploaded)
├── docs/                RENDER.md, KOYEB.md, LOCAL.md, STRATEGY_NOTES.md
└── tests/               python -m pytest
```

## Settings (.env)

| Setting | What it is |
|---|---|
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | Alpaca **paper** keys (PK...) |
| `TELEGRAM_BOT_TOKEN` | bot token from @BotFather; the bot must be an admin of the channel |
| `TELEGRAM_CHAT_ID` | `-1005961893636` |
| `TELEGRAM_LEVEL` | `INFO` = every log line and every trade; `WARNING` = trades, warnings and errors |
| `TELEGRAM_HEARTBEAT_HOURS` | `0` = a "still running" card every 30 minutes, `6` = every 6 hours, `off` = none |
| `TELEGRAM_TZ` | time zone of the times on the cards (default `Asia/Kolkata`) |
| `ADDON_MODE` | `off` / `on` / `busy` (empty on the PC = use the addon_*.bat switches) |
| `BOT_NAME` | shown in the first log line, so Telegram says where the bot runs |

Strategy numbers are in `src/config.py`; change them only after re-testing.

## Quick start

1. `scripts\make_env.bat`: fills in `.env` (Alpaca keys from your Windows variables, asks for the Telegram token).
2. Then one of: **Render** [docs/RENDER.md](docs/RENDER.md), **Koyeb** [docs/KOYEB.md](docs/KOYEB.md),
   or **your PC** [docs/LOCAL.md](docs/LOCAL.md).

## Tests

```
pip install -r requirements.txt pytest
python -m pytest -q
```
