"""1-minute crypto bars from Alpaca (free real-time crypto data)."""
import pandas as pd

COLS = ["open", "high", "low", "close", "volume"]


class AlpacaData:
    def __init__(self, key=None, secret=None):
        from alpaca.data.historical import CryptoHistoricalDataClient
        self.c = CryptoHistoricalDataClient(key, secret)

    def bars(self, symbols, start, end=None):
        """Completed 1m bars with start <= t < end, per symbol, UTC index = bar start."""
        from alpaca.data.requests import CryptoBarsRequest
        from alpaca.data.timeframe import TimeFrame
        req = CryptoBarsRequest(symbol_or_symbols=list(symbols), timeframe=TimeFrame.Minute,
                                start=start.to_pydatetime(), end=None if end is None else end.to_pydatetime())
        df = self.c.get_crypto_bars(req).df
        out = {}
        for s in symbols:
            if len(df) and s in df.index.get_level_values(0):
                x = df.xs(s, level=0)[COLS].astype(float)
                x.index = pd.DatetimeIndex(x.index).tz_convert("UTC")
                if end is not None:
                    x = x[x.index < end]
                out[s] = x.sort_index()
            else:
                out[s] = pd.DataFrame(columns=COLS, index=pd.DatetimeIndex([], tz="UTC"), dtype=float)
        return out
