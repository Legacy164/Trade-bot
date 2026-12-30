# Running the bot in Docker on your PC

Use this **or** Koyeb, never both at the same time.

## One-time setup

1. Docker Desktop installed and running ("Engine running").
2. Double-click `scripts\make_env.bat`. It creates `.env` with your Alpaca paper keys (taken from your Windows
   environment variables) and asks for the Telegram bot token. Both are checked; nothing is shown on screen.

## Everyday use (double-click)

| Script | What it does |
|---|---|
| `scripts\start_bots.bat` | builds and (re)starts the bot; replaces the container from the old `sweepbot` folder |
| `scripts\status_bots.bat` | shows whether it runs, the add-on mode and the latest log lines |
| `scripts\stop_bots.bat` | stops it cleanly (positions stay in Alpaca and are picked up on the next start) |
| `scripts\addon_on.bat` / `addon_busy.bat` / `addon_off.bat` | the add-on switch, only when `ADDON_MODE` in `.env` is empty |

The bot's state and logs are in `data\`: `multi_state.json` for the multi-strategy bot (`BOT=multi`, the
default), `daily_state.json` and `daily_trades.csv` for the older one (`BOT=daily`), and `daily_bot.log` for both. For
the multi-strategy bot the PC must stay awake during US market hours (7 pm / 8 pm to 1:30 am / 2:30 am Indian time) and at 4:35 am /
5:35 am, when the daily strategies are decided. A server that is always on is the better place for it.

## Commands (in the tradebot folder)

```
docker compose up -d --build     start / update
docker compose ps                status
docker compose logs -f           live log
docker compose down              stop
```

## Good to know

* `.env` is in OneDrive's synced Desktop folder, so OneDrive uploads it to your OneDrive account like any other
  file. If you do not want that, move the `tradebot` folder somewhere outside OneDrive (for example `C:\tradebot`).
* The PC must be on and awake for the bot to trade. That is the main reason to use Koyeb instead.
