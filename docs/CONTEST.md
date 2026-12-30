# AI vs AI: which model builds the best trading bot?

## Rules (the same for every model)

1. **Money:** one Alpaca paper account per bot, same starting balance, same first trading day. Alpaca allows three paper accounts
   per person, so three bots fit: delete old ones first.
2. **Markets:** anything Alpaca paper trading offers, unless the round names a sector (see below).
3. **Borrowing:** none. All open trades together at most 100% of the account. (Or allow it for all, never for one.)
4. **No hands:** no manual trades and no help once the round has started. Bug fixes only if the bot cannot run, and noted down.
   Strategy changes only between rounds.
5. **Same material:** every model gets the brief below, the same time and the same number of follow-up messages. The Claude bot
   was built over many sessions with backtests; to be fair, give the others the same chance to test and improve.
6. **Length:** at least 12 weeks per round, longer is better. Over two or four weeks the ranking is mostly luck; even over 12
   weeks the Claude bot beat SPY in only about half of the periods in its backtest.

## Scoring

| | How |
|---|---|
| Winner | highest account value on the last day |
| Also shown | biggest drop from a peak, number of trades, share of winners |
| Reality check | the same money in SPY. A bot that wins the round but loses to SPY has not shown much |

Highest account value alone rewards the biggest gamble: one all-in bet that happens to work beats every careful bot. If you want
to show skill, name a second winner: gain divided by biggest drop. **Decide this before the start**, not after seeing results.

## Rounds by sector (idea)

Round 1 ETFs · Round 2 big US shares · Round 3 crypto (0.25% fee per side at Alpaca) · Round 4 gold, silver and oil ETFs ·
Final: everything allowed.

## The brief for every model

> Build an automated trading bot in Python for an Alpaca paper trading account with $[BALANCE]. It competes with bots built by
> other AI models from [DATE] to [DATE]; the highest account value wins. Rules: no borrowing (all open trades together at most 100%
> of the account), no manual help after the start, paper trading only. Markets: [SECTOR]. You choose the strategy. Backtest it on
> the last two years including fees, tell me honestly what could go wrong, then write the bot so that it runs all day in Docker,
> reads its keys from environment variables, survives restarts, and reports every trade to Telegram. Alpaca facts: free data plan
> (live prices from the IEX exchange only, full market data 15 minutes late), stocks and ETFs without commission, crypto 0.25% per
> side and no short selling, short selling of stocks in whole shares only, paper accounts do not pay dividends.
