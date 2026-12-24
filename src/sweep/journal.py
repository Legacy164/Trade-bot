"""Trade journal: one CSV row per finished trade (real or shadow)."""
import csv
import os

import config as C

FIELDS = ["signal_time_utc", "symbol", "side", "type", "level", "window", "entry", "stop", "target", "target_R",
          "exit_time_utc", "model_exit", "model_exit_reason", "model_R_gross", "model_R_net_alpaca",
          "qty", "fill_entry", "fill_exit", "actual_exit_reason", "actual_R_gross", "actual_pnl_usd",
          "est_fees_usd", "note"]


class Journal:
    def __init__(self, data_dir=None):
        data_dir = data_dir or C.DATA_DIR
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "trades.csv")
        if not os.path.exists(self.path):
            with open(self.path, "w", newline="") as fh:
                csv.writer(fh).writerow(FIELDS)

    def trade(self, tr):
        fee_r = 2 * C.FEE_PER_SIDE * tr.entry / tr.risk
        real = tr.real and tr.fill_entry is not None and tr.fill_exit is not None
        pnl = (tr.fill_exit - tr.fill_entry) * tr.qty if real else None
        row = {
            "signal_time_utc": tr.t_sig, "symbol": tr.sym, "side": tr.side, "type": "real" if tr.real else "shadow",
            "level": tr.level, "window": tr.window, "entry": round(tr.entry, 2), "stop": round(tr.stop0, 2),
            "target": round(tr.target, 2), "target_R": round(tr.target_r, 3), "exit_time_utc": tr.exit_time,
            "model_exit": None if tr.exit_px is None else round(tr.exit_px, 2), "model_exit_reason": tr.why,
            "model_R_gross": round(tr.model_r, 4), "model_R_net_alpaca": round(tr.model_r - fee_r, 4),
            "qty": tr.qty if tr.real else "", "fill_entry": tr.fill_entry if tr.real else "",
            "fill_exit": tr.fill_exit if tr.real else "", "actual_exit_reason": tr.actual_why if tr.real else "",
            "actual_R_gross": round((tr.fill_exit - tr.fill_entry) / tr.risk, 4) if real else "",
            "actual_pnl_usd": round(pnl, 2) if real else "",
            "est_fees_usd": round(C.FEE_PER_SIDE * (tr.fill_entry + tr.fill_exit) * tr.qty, 2) if real else "",
            "note": tr.note,
        }
        with open(self.path, "a", newline="") as fh:
            csv.DictWriter(fh, FIELDS).writerow(row)
