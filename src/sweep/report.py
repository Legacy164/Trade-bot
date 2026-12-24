"""Summarise the journal:  python report.py"""
import os

import pandas as pd

import config as C


def main():
    p = os.path.join(C.DATA_DIR, "trades.csv")
    if not os.path.exists(p):
        print("No trades yet.")
        return
    t = pd.read_csv(p)
    if t.empty:
        print("No trades yet.")
        return
    pd.set_option("display.width", 200)
    g = t.groupby(["type", "side"])
    out = pd.DataFrame({
        "trades": g.size(),
        "win %": g["model_R_gross"].apply(lambda r: (r > 0).mean() * 100).round(0),
        "avg R (model, before fees)": g["model_R_gross"].mean().round(3),
        "avg R (model, after Alpaca fees)": g["model_R_net_alpaca"].mean().round(3),
        "total R (after fees)": g["model_R_net_alpaca"].sum().round(2),
    })
    print(out.to_string())
    real = t[t["type"] == "real"].copy()
    if len(real):
        print(f"\nReal paper trades: {len(real)}, P&L ${real['actual_pnl_usd'].sum():.2f} before fees, "
              f"estimated fees ${real['est_fees_usd'].sum():.2f}")
        print(f"Average actual R before fees {real['actual_R_gross'].mean():.3f} vs model {real['model_R_gross'].mean():.3f} "
              "(the gap is real-world slippage and timing)")
    n = len(t)
    print(f"\n{n} trades so far. The backtest expectation for this setup is about -0.08R before fees "
          "and -1R after Alpaca fees per trade. Judge it after 50+ trades, not before.")


if __name__ == "__main__":
    main()
