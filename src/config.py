"""Settings. The strategy numbers are the ones that were backtested; change them only if you re-test.

Credentials and a few run settings come from the environment (the .env file on your PC, the service's
variables and secrets on Koyeb), never from this file. See .env.example.
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the project folder (tradebot)

# ---- markets ----------------------------------------------------------------------------------
SYMBOLS = {"BTC/USD": {"tick": 1.0}, "ETH/USD": {"tick": 0.1}}

# ---- strategy (identical to the backtest: fvg_bt.py, setup S2 with the trailing stop X2) -----
SETUP = "S2 sweep+FVG 5m, 1m entry"
# The strategy code counts days from 18:00 on a fixed UTC-6 clock, so 18:00 local = 00:00 UTC.
CLOCK = "Etc/GMT+6"
WINDOWS = (("London", "02:00", "05:00"),   # 08:00-11:00 UTC
           ("NY", "08:00", "10:30"))       # 14:00-16:30 UTC
WEEKDAYS_ONLY = True
SLIP_FRAC = 0.0002                         # model slippage per fill (backtest value)

# ---- risk and safety --------------------------------------------------------------------------
PAPER_ONLY = True                          # the broker refuses to start if this is not True
RISK_PCT = 0.01                            # risk per trade, fraction of account equity
MAX_POSITION_PCT = 0.45                    # max position value per symbol, fraction of equity
                                           # (Alpaca crypto has no margin, so tight stops are capped here)
MAX_ORDER_NOTIONAL = 190_000               # Alpaca caps crypto orders at $200k
DAILY_LOSS_LIMIT_PCT = 0.03                # stop new real entries for the UTC day after this realised loss
PROTECT_LIMIT_OFFSET = 0.005               # protective stop-limit: limit price this far below the stop
FEE_PER_SIDE = 0.0025                      # Alpaca tier-1 taker fee, used for the journal's net figures

# ---- running ----------------------------------------------------------------------------------
BACKFILL_DAYS = 120                        # history loaded at start (daily ATR needs a long run-in)
KEEP_DAYS = 400
POLL_SECONDS_AFTER_MINUTE = 5
DATA_DIR = os.environ.get("BOT_DATA_DIR") or os.path.join(ROOT, "data")   # journal, state and logs
STOP_FILE = "STOP"                         # create this file to close bot positions and exit

# ---- daily strategies (daily_bot.py) ---------------------------------------------------------
# Long only. RSI2 = Connors RSI(2) pullback; MACD = MACD trend with a 200-day filter (both backtested).
DAILY_LEGS = [
    # RSI(2) settings picked 2026-12-12 on 2009-2024 out of 192 versions (best Sharpe), then tested once on
    # Dec 2024 - Dec 2026: +15.4% vs +6.7% for the old settings (RSI <= 5, exit close > SMA5, SMA200 filter).
    {"symbol": "SPY", "strategy": "RSI2", "asset": "stock", "vol_sizing": True,
     "rsi_level": 15, "exit": "rsi70", "trend_filter": False},
    {"symbol": "QQQ", "strategy": "RSI2", "asset": "stock", "vol_sizing": True,
     "rsi_level": 15, "exit": "rsi70", "trend_filter": False},
    # Switched off 2026-12-12: lost $12,245 on 17 trades (3 winners) over Dec 2024 - Dec 2026 while BTC fell 54%.
    {"symbol": "BTC/USD", "strategy": "MACD", "asset": "crypto", "enabled": False},
    # Gold and silver ETFs: tested 2026-11-06 and did NOT pass (positive, but not distinguishable from random
    # entries with 56-68 trades in 20 years). Off by default; set "enabled": True to paper-trade them anyway.
    {"symbol": "GLD", "strategy": "RSI2", "asset": "stock", "enabled": False},   # +0.51%/trade, t 2.1, p 0.10
    {"symbol": "SLV", "strategy": "RSI2", "asset": "stock", "enabled": False},   # +0.90%/trade, t 2.7, p 0.09
]
# "vol_sizing": position = DAILY_ALLOC x (normal volatility / current volatility), 0.25x to 2x. It improved
# risk-adjusted results for RSI(2) on SPY and QQQ but hurt MACD on BTC, so it is on for the RSI(2) legs only.
DAILY_ALLOC = 0.50               # share of equity per position. 0.33 = no margin ever needed; 0.50 can reach
                                 # 150% when all three are open (stocks use Alpaca margin; crypto must be cash)
DAILY_MAX_DRAWDOWN_HALT = 0.30   # stop opening new positions if equity falls 30% below its peak
DAILY_STOCK_AFTER_ET = "19:05"   # Alpaca queues market-on-open orders sent after 7 pm New York time...
DAILY_STOCK_BEFORE_ET = "09:20"  # ...and rejects them between 9:28 am and 7 pm
DAILY_CRYPTO_AFTER_UTC = "00:05" # BTC's daily candle closes at 00:00 UTC
DAILY_HISTORY_DAYS = 420

# ---- experimental add-on (daily_bot.py) --------------------------------------------------------
# NOT a validated strategy. Tested 2026-11-11: the RSI(2) rule with a looser trigger (<= 10) on these 14 extra
# stock ETFs averaged +0.35% a trade since 2009 but narrowly FAILED the pre-registered bar (p 0.029 vs 0.017),
# and it does not improve return per unit of risk. It exists to collect paper trades faster (about 2 a week
# instead of 1 every 3 weeks). Its trades are tagged group = "addon" in data\daily_trades.csv.
# Switch: the ADDON_MODE setting (off / on / busy) in .env or on Koyeb. When ADDON_MODE is empty, a file named
# ADDON_ON (and ADDON_BUSY) in the data folder switches it instead (scripts\addon_on.bat etc.; the running bot
# notices within a minute, no restart needed).
# Switching it off stops new add-on entries; add-on positions already open are still closed by the exit rule.
ADDON_ENABLED = False
ADDON_SWITCH_FILE = "ADDON_ON"
ADDON_SYMBOLS = ["IWM", "DIA", "MDY", "XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY", "EFA", "EEM"]
ADDON_RSI_LEVEL = 10             # entry: close > SMA200 and RSI(2) <= 10; exit: close > SMA5 (as the main legs)
ADDON_ALLOC = 0.125              # share of equity per add-on position (x the volatility scale, 0.25-2)
ADDON_MAX_TOTAL = 0.50           # all add-on positions together: at most this share of equity
# BUSY mode (addon_busy.bat creates data/ADDON_BUSY): about 21 trades a month for the whole bot instead of 11.
# Picked 2026-12-13 as the best version averaging 18-27 trades a month on 2009-2024 (Sharpe 0.80, worst drop -28%,
# vs 0.93 / -20% for the normal add-on); on Dec 2024 - Dec 2026: +20.7%, worst drop -17% (normal add-on +23.4%, -12%).
ADDON_BUSY_FILE = "ADDON_BUSY"
ADDON_BUSY = {"rsi_level": 15, "exit": "sma5", "trend_filter": False, "alloc": 0.10, "max_total": 0.80}
# The main legs are always decided first; add-on signals on the same day are taken lowest RSI(2) first.

# ---- multi-strategy bot (multi_bot.py) ---------------------------------------------------------
# Three strategies in one account (research/MULTI_STRATEGY.md): D = daily RSI(2) on SPY/QQQ, A = the 14-ETF add-on,
# B = the 1-hour candle fade with smart exits (strategy/fade.py). Never opposite positions in one ETF.
MULTI_FADE_SYMBOLS = ["SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "XLE", "EEM", "GLD", "TLT"]
MULTI_WATCH_SYMBOLS = ["SLV", "USO"]     # fade signals followed on paper only, no orders (not proven yet)
MULTI_FADE_ALLOC = 0.05                  # share of equity per 1-hour entry (up to 2 entries per ETF)
MULTI_MAX_EXPOSURE = 1.00                # all open trades together, share of equity. 1.00 = no borrowing.
                                         # Override with MAX_EXPOSURE_PCT (up to 190) in .env / on Render.
MULTI_PARK_SYMBOL = "BOXX"               # idle money waits in this T-bill-like ETF (it pays no dividend, which
MULTI_PARK_BUFFER = 0.05                 # matters: Alpaca paper accounts do not simulate dividends). PARK_CASH=off
                                         # switches it off. The buffer stays in cash.
MULTI_SIGNAL_MAX_AGE_MIN = 10            # a 1-hour signal older than this is not traded any more
MULTI_WEAK_TRADES = 60                   # heads-up when a strategy's last 60 trades lose money on average
