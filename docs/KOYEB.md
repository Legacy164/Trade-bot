# Running the bot on Koyeb

The bot runs on Koyeb as a **worker** service: no website and no port, it only makes outgoing connections to
Alpaca and Telegram. It runs day and night without your PC.

## What it costs, and why not the free instance

Koyeb's **Free** instance cannot run this bot. It can only run web services, it goes to sleep after an hour
without web visitors, and it cannot keep files. The deploy script uses an **eco-micro** instance (0.25 vCPU,
512 MB) in Washington, D.C., billed per second: about **$2.68 a month** at Koyeb's listed price. Your Koyeb account
needs a payment method. Check koyeb.com/pricing for the current prices.

## What happens to the bot's memory on Koyeb

Eco instances have no permanent disk, so on every deploy or restart the bot starts without its state file.
It then **rebuilds its state from Alpaca**: the open positions in its own symbols (SPY, QQQ and the add-on ETFs),
their entry price and date, any order still waiting, and the highest equity of the last year (for the 30%
drawdown halt). The log line says: `no saved state: rebuilt from Alpaca. Open: ...`.

Differences from your PC:
* The trade journal (`daily_trades.csv`) starts empty after each deploy. Every buy and sell is in Telegram and in
  the Alpaca dashboard, so nothing is lost.
* A position you open **by hand** in SPY, QQQ or one of the add-on ETFs would be treated as the bot's and sold by
  its exit rule. Other symbols are left alone (and listed in the start message).

## One-time setup

1. **Koyeb account**: sign up at koyeb.com and add a payment method.
2. **Koyeb CLI**: open https://github.com/koyeb/koyeb-cli/releases/latest, download the file whose name ends in
   `windows_amd64.zip`, and put the `koyeb.exe` from inside it into the `tools` folder of this project.
3. **API token**: in the Koyeb control panel, create an API access token (in the account or organization
   settings, under API). Then double-click `scripts\koyeb_login.bat` and paste the token when asked.
4. **.env**: double-click `scripts\make_env.bat` if you have not already. It checks the Alpaca keys and posts a test
   message in the Telegram channel.

## Deploy (and every update after a change)

Double-click `scripts\deploy_koyeb.bat` and type `yes`. It:
1. saves the Alpaca keys and the Telegram token as **Koyeb secrets** (encrypted on Koyeb; the `.env` file itself
   is never uploaded),
2. **stops the bot in Docker on your PC** (`docker stop daily-bot`), so the two never trade at the same time,
3. uploads only `Dockerfile`, `requirements.txt` and `src/`, builds on Koyeb and starts the service
   `tradebot/daily-bot`, replacing the old copy rather than running next to it.

The first messages in Telegram should be:
`connected to Alpaca PAPER account PA...`, `no saved state: rebuilt from Alpaca...`,
`daily bot running on Koyeb (was)...`.

Options: `scripts\deploy_koyeb.bat -Region fra` (Frankfurt) or `-InstanceType eco-small` (1 GB).

## Changing a setting

* **Add-on mode**: change `ADDON_MODE` in `.env` (off / on / busy) and run `deploy_koyeb.bat` again, or change the
  variable in the Koyeb control panel (service > Settings > Environment variables) and redeploy there.
* **New Telegram token or Alpaca keys**: `scripts\make_env.bat -NewTelegramToken` (or `-NewAlpacaKeys`), then
  `deploy_koyeb.bat`.

## Pausing and moving back to your PC

* Pause: Koyeb control panel > tradebot > daily-bot > **Pause**. Open positions stay in Alpaca.
* Back to your PC: pause (or delete) the Koyeb service **first**, then run `scripts\start_bots.bat`. The PC bot
  uses its own saved state in `data\`. If positions changed while the bot was on Koyeb, delete
  `data\daily_state.json` before starting so it rebuilds from Alpaca too.

## Logs

* Telegram channel: every line (or only warnings, with `TELEGRAM_LEVEL=WARNING`), a few seconds' worth per message.
  A heartbeat arrives every 30 minutes.
* Koyeb control panel > tradebot > daily-bot > Logs.
* If the keys are wrong or Alpaca is down at start, the bot says `could not start: ...` and tries again 5 minutes later.
