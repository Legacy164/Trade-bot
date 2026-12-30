# tradebot: daily RSI(2) bot on Alpaca PAPER trading

Buys SPY and QQQ after short pullbacks (RSI(2)), plus an experimental add-on on 14 more stock ETFs. Paper
trading only: the bot refuses live keys. Every log line can go to a Telegram channel.

**Since 28 Dec 2026 the default is the multi-strategy bot** (`BOT=multi`): the RSI(2) strategies plus a 1-hour ETF
strategy in one account. See [docs/MULTI_BOT.md](docs/MULTI_BOT.md) and, for the AI-vs-AI series, [docs/CONTEST.md](docs/CONTEST.md).
`BOT=daily` runs the older bot described below.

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
│   ├── run_bot.py           starts the bot chosen with BOT (multi or daily)
│   ├── multi_bot.py         multi-strategy bot: Alpaca, candles, schedule
│   ├── multi_engine.py      multi-strategy bot: decisions, sizes, orders, restarts
│   ├── daily_bot.py         the older daily bot (SPY/QQQ + add-on)
│   ├── config.py            strategy settings (the backtested numbers)
│   ├── alpaca_keys.py       finds and checks the Alpaca keys (paper only)
│   ├── telegram_log.py      sends every log line and trade to Telegram (retries if Telegram is unreachable)
│   ├── telegram_control.py  /start /pause /stop /status commands from Telegram (admins only)
│   ├── tg_cards.py          the Telegram card layouts (start, orders, fills, warnings, errors)
│   ├── envfile.py           reads .env
│   ├── health.py            "ok" page on $PORT, only for hosts that require a port (web services)
│   ├── strategy/            RSI(2) / MACD rules, the 1-hour fade (fade.py), and the sweep strategy code
│   └── sweep/               the old sweep bot (switched off since 12 Dec 2026, kept for reference)
├── scripts/             double-click tools for Windows
│   ├── make_env.bat         create / update .env (keys checked, never shown)
│   ├── deploy_koyeb.bat     deploy or update the bot on Koyeb
│   ├── koyeb_login.bat      one-time Koyeb CLI login
│   ├── start_bots.bat  stop_bots.bat  status_bots.bat      Docker on your PC
│   └── addon_on.bat  addon_busy.bat  addon_off.bat         add-on switch (PC, when ADDON_MODE is empty)
├── tools/               put koyeb.exe here (Koyeb CLI)
├── data/                PC only: state, trade journal, logs (not uploaded)
├── docs/                MULTI_BOT.md, CONTEST.md, RENDER.md, KOYEB.md, LOCAL.md, STRATEGY_NOTES.md
├── research/            backtests and their write-ups (only in the main folder, not on GitHub)
└── tests/               python -m pytest
```

## Settings (.env)

| Setting | What it is |
|---|---|
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | Alpaca **paper** keys (PK...) |
| `TELEGRAM_BOT_TOKEN` | bot token from @BotFather; the bot must be an admin of the channel |
| `TELEGRAM_CHAT_ID` | `-1005961893636` |
| `TELEGRAM_ADMINS` | user ids allowed to control the bot from Telegram: `1124015097,1123135015` |
| `TELEGRAM_LEVEL` | `INFO` = every log line and every trade; `WARNING` = trades, warnings and errors |
| `TELEGRAM_HEARTBEAT_HOURS` | `0` = a "still running" card every 30 minutes, `6` = every 6 hours, `off` = none |
| `TELEGRAM_TZ` | time zone of the times on the cards (default `Asia/Kolkata`) |
| `BOT` | `multi` (default) or `daily` |
| `MAX_EXPOSURE_PCT` | multi: all open trades together, % of the account (`100` = no borrowing, up to `190`) |
| `PARK_CASH` | multi: `on` keeps idle money in BOXX, a T-bill-like ETF |
| `CONTEST_START`, `CONTEST_EQUITY` | multi: start date and balance for the daily report |
| `ADDON_MODE` | daily bot: `off` / `on` / `busy` (empty on the PC = use the addon_*.bat switches) |
| `BOT_NAME` | shown in the first log line, so Telegram says where the bot runs |

Strategy numbers are in `src/config.py`; change them only after re-testing.

## Quick start

1. `scripts\make_env.bat`: fills in `.env` (Alpaca keys from your Windows variables, asks for the Telegram token).
2. Then one of: **Render** [docs/RENDER.md](docs/RENDER.md), **Koyeb** [docs/KOYEB.md](docs/KOYEB.md),
   or **your PC** [docs/LOCAL.md](docs/LOCAL.md).

## Controlling the bot from Telegram

Open a private chat with the bot (or add it to a group) and send a command. Only the user ids in
`TELEGRAM_ADMINS` can use them; anyone can send `/id` to see their own id.

| Command | What happens |
|---|---|
| `/status` | equity, open positions, waiting orders, mode, add-on, last daily check |
| `/pause` | no NEW positions; open positions are still sold by their exit rule |
| `/stop` | no orders at all; waiting orders are cancelled; open positions stay in Alpaca |
| `/start` | resume normal trading |

Commands typed in the log channel are not used (Telegram does not say who posted them). The bot pins its mode in
the log channel, so a pause or stop survives restarts and redeploys; give the bot the right to pin messages
(channel admin with "Edit messages of others" / "Pin messages"). Every mode change also appears as a card in the
channel.

## Tests

```
pip install -r requirements.txt pytest
python -m pytest -q
```
