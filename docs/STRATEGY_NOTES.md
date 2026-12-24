> History and strategy notes from the old `sweepbot` folder. File and folder names here are the old ones:
> `bot_data` is now `data`, the .bat files are in `scripts`, the Python files in `src`. Keys now go in `.env`.

# Changes on 12 Dec 2026 (read first)

Tested on the last two years (Dec 2024 - Dec 2026) after choosing every setting on 2009-2024 data only:

- **Sweep bot (run.py): switched off.** It lost before and after fees in 2023-2024 and again in 2025-2026
  (-$13,299 on $50k over the last two years). None of 24 fee fixes worked. `start_bots.bat` now stops and removes
  its container. To run it anyway: `docker compose --profile sweep up -d`.
- **BTC MACD leg: switched off** (`"enabled": False` in config.py). It lost $12,245 on 17 trades over the last
  two years; every one of 16 crypto alternatives also lost there. If it still holds BTC, it sells on its normal exit
  signal and opens nothing new.
- **SPY and QQQ RSI(2): new settings.** Buy when RSI(2) <= 15 (was 5), sell when RSI(2) > 70 (was close above the
  5-day average), no 200-day filter. Picked as the best of 192 versions on 2009-2024, then tested once on the last
  two years: +15.8% vs +6.7% for the old settings, worst drop -11%, about 0.65 trades a week (was 0.2).
  Over the same two years, simply holding SPY made +16.3% with a -19% worst drop.
- **Add-on: unchanged** (switch with addon_on.bat / addon_off.bat). With it on, the last two years made +24.9%,
  worst drop -12%, about 2.6 trades a week. This combination was not part of the pre-set test.
- **Add-on BUSY mode (new, 13 Dec):** `addon_busy.bat` switches the add-on on with looser settings (14 ETFs,
  RSI(2) <= 15, no 200-day filter, 10% slots, up to 80% of the account in total) for about 21 trades a month for the
  whole bot (13-38 a month over the last two years). Last two years: +20.7%, worst drop -17%; normal add-on: +23.4%,
  -12%, about 11 a month. On 2009-2024 its worst drop was -28% (normal -20%). More trades, somewhat less return per
  unit of risk. `addon_on.bat` goes back to normal mode, `addon_off.bat` turns the add-on off.

# Sweep bot (Alpaca paper trading)

**Running in Docker on your PC:** see [DOCKER.md](DOCKER.md). **24/7 on a cloud server:** see [SERVER.md](SERVER.md).

Trades your liquidity-sweep setup on **BTC/USD and ETH/USD** in your Alpaca **paper** account:
a sweep of the previous-day high/low or the Asia/London session high/low, a fast move that left a 5-minute
fair value gap, entry on the 1-minute close back inside the level, target at the gap, and your trailing stop
(breakeven at +1R, then trailing 1R behind the best price). Exit after 120 minutes at the latest.

The signal code is the exact code that was backtested (`strategy/`), and a test replays two weeks of history
minute by minute through the live loop to prove it takes the same trades.

**What to expect.** The backtest (2023-2026) found this setup loses about 0.08R per trade before fees and
about 1R per trade after Alpaca's 0.25% fee. This bot is for forward-testing on live prices and for building
the tooling, not for making money. Alpaca's paper account may not charge fees, so read the
`model_R_net_alpaca` column in the journal for the realistic result.

## Long and short trades

Alpaca cannot short crypto. Long setups (sweeps of a low) are placed as real paper orders. Short setups
(sweeps of a high) are recorded as **shadow trades**: the bot follows them with the same rules and writes the
result to the journal, but sends no order.

## Safety built in

- Paper only: the bot refuses to start unless it is connected to a paper account (`PA...`).
- Risk 1% of equity per trade, capped at 45% of equity per position (crypto has no margin on Alpaca).
  With this setup's tight stops (often 0.3-0.6% of price) the cap usually binds, so the real risk per trade
  is more like 0.15-0.3% of equity. The log shows it on every entry.
- Every real position gets a stop-limit order on Alpaca right away, and the bot moves it as the trailing
  stop moves, so a position stays protected if your PC sleeps or the bot stops.
- Daily loss limit of 3%: no new real entries for the rest of that UTC day.
- One position per coin at a time; only the first setup per coin per session window.
- Positions you opened yourself are left alone.

## Setup on Windows (once)

1. Install Python 3.10 or newer (your Anaconda works: use the **Anaconda Prompt**).
2. Unzip this folder somewhere, for example `C:\Users\<you>\Projects\sweepbot`.
3. In the prompt:
   ```
   cd C:\Users\<you>\Projects\sweepbot
   pip install -r requirements.txt
   ```
4. Get **paper** API keys: Alpaca dashboard → make sure the account switcher shows **Paper** →
   API Keys → Generate. (If your Alpaca connector in Claude already uses paper keys, those work too.)
5. Enter them once (never paste keys into a chat):
   ```
   python alpaca_keys.py
   ```
   It asks for the Key ID and the Secret (the secret stays hidden while you paste it), checks them with
   Alpaca, and saves them in Windows Credential Manager, outside the bot folder so OneDrive never syncs them.
   Both bots then find them on their own. To change keys later: `python alpaca_keys.py --reset`.
   (If you skip this step, the first bot you start asks for them instead. Environment variables
   ALPACA_API_KEY / ALPACA_SECRET_KEY still work and take priority if set.)

## Running

Try it first without sending anything to Alpaca (live prices, simulated fills):
```
python run.py --dry-run
```
Then for real paper orders:
```
python run.py
```
On start it loads 120 days of 1-minute history (a minute or two), then checks every minute.

**When it trades** (weekdays, UTC): London 08:00-11:00 and New York 14:00-16:30.
In Adelaide that is **18:30-21:30 and 00:30-03:00** while Adelaide is on daylight time (until 4 April 2027),
then 17:30-20:30 and 23:30-02:00. Your PC must be on and awake then: Settings → System → Power → set Sleep
to Never while plugged in. Trades can last up to 2 hours past the window start.

**Stopping**
- `Ctrl+C`: the bot stops; open positions keep their stop orders on Alpaca. Start it again and it picks them
  up where it left off.
- Create a file named `STOP` in this folder (`type nul > STOP`): the bot closes its own positions, then exits.

## Results

```
python report.py
```
Everything is in `bot_data\`:
- `trades.csv`: one row per trade (real or shadow): levels, model exit, actual fills, R before and after fees
- `bot.log`: every signal, order, stop move and error
- `state.json`: open trades (lets the bot resume after a restart)

Judge it after at least 50 trades. Compare `actual_R_gross` with `model_R_gross` to see real-world slippage.

## Changing settings

`config.py` holds the risk settings. The strategy numbers there and in `strategy/` are the tested ones;
changing them means you are trading something untested.

## Tests

```
pip install pytest
python -m pytest tests
```
The replay test needs the Binance BTCUSDT history file used in the backtest; it is skipped elsewhere.

---

# Daily bot: RSI(2) on SPY and QQQ, MACD trend on BTC

`daily_bot.py` runs two backtested daily strategies, long only, on the same Alpaca paper account:

| Strategy | Market | Buy when (on the day's close) | Sell when |
|---|---|---|---|
| RSI(2) pullback (Connors) | SPY, QQQ | close above its 200-day average and 2-day RSI at 5 or below | close above its 5-day average |
| MACD trend | BTC/USD | MACD(12,26,9) crosses above its signal line, close above the 200-day average | MACD crosses below its signal line |

Whichever strategy triggers trades; they are on different markets, so they never block each other.

Gold (GLD) and silver (SLV) with RSI(2) are in `config.py` but switched off: they were positive in testing
(+0.51% and +0.90% per trade) but did not pass the bar against random entries. Set `"enabled": True` on their
lines to paper-trade them anyway.
Trades happen at the next day's open, exactly like the backtest:
- **SPY/QQQ** are checked after 7:05 pm New York time and sent as market-on-open orders (Alpaca only accepts
  these after 7 pm or before 9:28 am). In Adelaide that is roughly **10:35 am to 12:50 am the next night**
  (it shifts by an hour when daylight saving changes), so running the bot during your day is enough.
- **BTC/USD** is checked just after 00:00 UTC (about 10:35 am Adelaide) and bought or sold straight away.

**Size and risk** (`config.py`): each position gets `DAILY_ALLOC` of equity, 50% by default. With all three
open that is 150% of equity (stocks on Alpaca margin). Use 0.33 for no margin. New entries stop if equity
falls 30% below its peak (`DAILY_MAX_DRAWDOWN_HALT`). For the RSI(2) legs the size is also scaled by volatility
(`"vol_sizing": True`): normal volatility / current volatility, between 0.25x and 2x, so positions are bigger in
calm markets and smaller in wild ones. That improved RSI(2)'s risk-adjusted results on SPY and QQQ (it hurt MACD on
BTC, so BTC stays fixed). Stock orders are trimmed if they would exceed Alpaca's buying power. There is no stop-loss: the backtest showed it hurts
RSI(2), and MACD exits on its own signal.

**What the backtest says** (2015-2026 at 50% per position): about 28% a year with a worst drop of -24%, but
from 2021 only about 9% a year (-24% worst drop), below simply holding SPY (13% a year, -25%). Most of the
risk is the BTC leg. Paper trading will show which of those two pictures is closer to today.

Run it (keys saved as above):
```
python daily_bot.py --dry-run     # live data, orders only logged
python daily_bot.py               # paper orders
```
It can run at the same time as `run.py` (separate window); each bot only sells what it bought itself.
Stop: Ctrl+C, or create a file named `STOP_DAILY` (cancels pending orders, keeps positions; restart resumes).
Results: `bot_data\daily_trades.csv`, log in `bot_data\daily_bot.log`.

Tests replay 20+ years of SPY/QQQ and 10 years of BTC day by day through the live code and check it takes
exactly the backtest's trades (same days, same prices).

---

# Experimental add-on: more trades (off until you switch it on)

**This part is not a validated strategy.** It applies the RSI(2) pullback rule with a looser trigger (RSI(2) at
10 or below instead of 5) to 14 more stock ETFs: IWM, DIA, MDY, XLB, XLE, XLF, XLI, XLK, XLP, XLU, XLV, XLY, EFA
and EEM. Tested on 2009-2026 it averaged +0.35% a trade with 69% winners, but it narrowly missed the evidence
bar set in advance, and it does not improve the return for the risk taken. Its purpose is to collect paper
trades faster: about 2 trades a week for the whole bot instead of 1 every 3 weeks, so six months give about 50
trades to compare with the backtest.

- **Size:** 12.5% of the account per position (scaled by volatility like the main legs), and all add-on
  positions together never more than 50% of the account.
- **Order:** the main legs (SPY, QQQ, BTC) are always decided first. When several add-on ETFs signal on the same
  day, the most oversold (lowest RSI(2)) go first until the 50% is used.
- **Journal:** its trades are marked `addon` in the `group` column of `bot_data\daily_trades.csv`; the main
  legs' trades are marked `core`, so the two can be judged separately.

**Switch it on:** double-click `addon_on.bat`. **Switch it off:** `addon_off.bat`. No restart is needed: the bot
notices within a minute and writes it in the log, and every heartbeat line shows the add-on's state.
Switching it off stops new add-on positions; the ones already open are still sold by the normal exit rule.
(The switch is an empty file named `ADDON_ON` in `bot_data`; you can also create or delete it by hand.)

**What the simulation says** (same sizing rules, Alpaca's limits, costs and margin interest included):

| | Stock trades a week | Return a year | Worst drop |
|---|---|---|---|
| Main legs alone, stock part, 2009-2026 | 0.17 | +2.9% | -12% |
| With the add-on, stock part, 2009-2026 | 1.7 | +4.8% | -19% |
| Main legs alone, whole account with BTC, 2015-2026 | 0.3 | +28.0% | -26% |
| With the add-on, whole account with BTC, 2015-2026 | 1.9 | +26.9% | -32% |

More activity for about the same return per unit of risk in the stock part, and a slightly worse whole account.
Add-on positions use buying power, so now and then a main-leg position is smaller than it would have been.
These settings were chosen after seeing the test results, so treat the numbers as a guide.

A test replays every trading day since 2009 through the live code (main legs first, then the add-on) and checks
that it takes exactly the simulation's 1,623 trades: same ETFs, days, prices and share counts.
