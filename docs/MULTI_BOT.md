# The multi-strategy bot (BOT=multi)

Three strategies in one Alpaca **paper** account. Entry for the "AI vs AI" series: see CONTEST.md.

| Strategy | Trades | Size per trade | When |
|---|---|---|---|
| Daily RSI2 | SPY, QQQ: buys short dips, sells the bounce | 50% of the account x volatility scale | decided after the close, filled at the next open |
| ETF add-on RSI2 | 14 stock ETFs, same idea, only above the 200-day average | 12.5% x volatility scale, 50% in total | same |
| 1-hour fade | SPY QQQ IWM DIA XLK XLF XLE EEM GLD TLT: trades against a strong 1-hour candle, long and short | 5%, up to 2 entries per ETF | each hour, 10:30 to 16:00 New York |
| Watch only | SLV, USO with the 1-hour rules | no orders, followed on paper | each hour |

**How it decides whether to take a trade.** Machine-learning filters were tested and did not beat simply taking every
signal, so it uses firm rules instead: never opposite positions in one ETF, at most `MAX_EXPOSURE_PCT` of the account in
trades (100 = no borrowing), nothing new after a 30% drawdown, no trade on a signal older than 10 minutes. A signal that is
skipped is shown in Telegram with the reason and is still followed on paper.

**Smart exits (1-hour fade).** Stop 4 x ATR; half at 1.5 x the stop distance; charges + 0.05% are locked in once the trade
has been up half the stop distance; after 70% of the way to the target it closes if 30% of the best profit is given back.

**Idle money** waits in BOXX, a T-bill-like ETF that pays no dividend (Alpaca paper accounts do not simulate dividends).

## Results in the backtest (27 Dec 2024 - 24 Dec 2026, after charges)

The bot's own code, replayed over recorded prices. All 1,278 one-hour trades that closed, 68 daily and 238 add-on trades
have the same entry and exit as an independent simulation.

| | Bot, no borrowing (100%) | Bot, up to 190% | Holding SPY | Holding QQQ |
|---|---|---|---|---|
| Two years | +34.3% | +57.4% | +24.4% | +30.3% |
| Year 1 / year 2 | +20.2% / +11.7% | +34.0% / +17.5% | +16.0% / +7.2% | +19.4% / +9.1% |
| Biggest drop from a peak | -4.2% | -5.1% | -19.0% | -22.9% |
| Typical 12 weeks (worst ... best) | +3.4% (-3.6 ... +8.9) | +5.8% (-4.3 ... +12.3) | +3.6% (worst -15.7) | |
| 12-week periods in which it beat SPY | **49%** | 68% | | |

SPY and QQQ are prices only, as on a paper account (no dividends; they would add about 1% a year).

**So in a 12-week round without borrowing it is a coin flip against SPY.** Its strength is the small drop, not speed: in a rising
market anything that is simply fully invested keeps up with it or wins.

Please read these with care:
* **Half of the 1-hour strategy's profit came from 18 of 1,289 trades** that stayed open for more than 30 days (two QQQ trades
  ran for 11 months). With a 20-day limit the average gain per ETF falls from 24% to about 15-16% (still 10 of 10 up).
* The 1-hour rules were picked from 20,000 combinations, partly on this same period.
* The free live price feed covers one exchange only. Candles that are off by 0.01-0.05% cost 10-30% of the 1-hour strategy's gain
  in a simulation. The bot reports each time the live feed and the full market disagreed ("data check").
* A few percent of extra return in two years can be luck. A month of paper trading proves very little either way.
* The code was checked by a second, independent reviewer; its findings are now tests (tests/test_multi_faults.py): lost answers,
  crashes, partial fills, missed evenings, half candles, account change, stock split. It has not traded at the real Alpaca yet, so
  watch the first days.
* Restarts: losing its memory 127 times at random moments in one year changed the result by 0.1 points in a simulation.

## Settings (.env or Render > Environment)

`BOT` multi / daily · `MAX_EXPOSURE_PCT` 100 (up to 190) · `PARK_CASH` on / off · `CONTEST_START`, `CONTEST_EQUITY` for the daily
report · the Alpaca and Telegram settings as before.

## Good to know

* **It should run day and night.** It trades every hour while the US market is open (9:30 am to 4 pm New York time) and decides
  the daily strategies in the evening, from 7:05 pm New York time (about 4:35 or 5:35 am in India), for the next open. On Render that
  means a Background Worker; the free web service falls asleep. If it was off in the evening, exits are caught up as soon as it is
  back; entries of that evening are lost.
* The stops are watched by the bot (every 10 seconds), not placed at Alpaca, because Alpaca rejects opposite orders in the same
  ETF. If the bot is down, a stop is only acted on when it is back.
* Every order is saved before it is sent. If Alpaca's answer is lost, the bot first asks whether the order arrived; it is never sent
  twice. A request without an answer is given up after 20 seconds.
* After a restart without a disk it rebuilds everything from its order ids at Alpaca. It does the same when the saved state is
  damaged, does not match Alpaca, or belongs to another account (the old file is kept beside it). Do not trade the same ETFs by hand in this
  account: the bot notices, blocks that ETF and says so.
* Use a **new paper account** for the contest. In the old account it takes over the older bot's open positions.
