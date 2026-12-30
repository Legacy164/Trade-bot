"""Telegram cards: one tidy message per bot event instead of raw log lines.

Each card is rendered twice:
  * rich_html()    for Telegram's rich messages (Bot API 10.1+, sendRichMessage): heading, table, footer,
                   collapsible details
  * classic_html() for the ordinary sendMessage with parse_mode HTML (fallback if a rich message is refused)
All values are escaped here, so log text can never break the markup.
"""
import html
import os
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:                                   # pragma: no cover
    ZoneInfo = None


def esc(x):
    return html.escape(str(x), quote=False)


def _tz():
    name = os.environ.get("TELEGRAM_TZ", "Asia/Kolkata").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


def stamp(ts=None, with_utc=True):
    """'24 Dec 18:46 IST (13:16 UTC)' in TELEGRAM_TZ (India by default)."""
    ts = datetime.now().timestamp() if ts is None else ts
    loc = datetime.fromtimestamp(ts, _tz())
    utc = datetime.fromtimestamp(ts, timezone.utc)
    s = f"{loc:%d %b %H:%M} {loc.tzname() or ''}".strip()
    if with_utc and loc.utcoffset():
        s += f" ({utc:%H:%M} UTC)"
    return s


def money(x, sign=False):
    if x is None:
        return "-"
    s = f"{abs(x):,.2f}"
    return (("+" if x >= 0 else "-") if sign else ("-" if x < 0 else "")) + "$" + s


def pct(x, sign=True):
    return "-" if x is None else (f"{x:+.2f}%" if sign else f"{x:.1f}%")


def mask_account(a):
    a = str(a or "")
    return a if len(a) <= 7 else f"{a[:4]}…{a[-3:]}"


class Card:
    def __init__(self, emoji, title, rows=None, lines=None, details=None, when=None, note=None):
        self.emoji, self.title = emoji, title
        self.rows = [(k, v) for k, v in (rows or []) if v not in (None, "")]
        self.lines = list(lines or [])
        self.details = details            # (summary, text) shown collapsed
        self.when = when
        self.note = note                  # one short line in italics under the table

    def rich_html(self):
        out = [f"<h3>{esc(self.emoji)} {esc(self.title)}</h3>"]
        if self.rows:
            out.append("<table bordered compact>" + "".join(
                f"<tr><td>{esc(k)}</td><td><b>{esc(v)}</b></td></tr>" for k, v in self.rows) + "</table>")
        for ln in self.lines:
            out.append(f"<p>{esc(ln)}</p>")
        if self.note:
            out.append(f"<p><i>{esc(self.note)}</i></p>")
        if self.details:
            out.append(f"<details><summary>{esc(self.details[0])}</summary><pre>{esc(self.details[1])}</pre></details>")
        out.append(f"<footer>{esc(stamp(self.when))}</footer>")
        return "".join(out)

    def classic_html(self):
        out = [f"<b>{esc(self.emoji)} {esc(self.title)}</b>"]
        if self.rows:
            out.append("\n".join(f"{esc(k)}: <b>{esc(v)}</b>" for k, v in self.rows))
        if self.lines:
            out.append("\n".join(esc(ln) for ln in self.lines))
        if self.note:
            out.append(f"<i>{esc(self.note)}</i>")
        if self.details:
            out.append(f"<blockquote expandable>{esc(self.details[0])}\n{esc(self.details[1])}</blockquote>")
        out.append(f"<i>{esc(stamp(self.when))}</i>")
        return "\n\n".join(out)

    def plain(self):
        out = [f"{self.emoji} {self.title}"] + [f"{k}: {v}" for k, v in self.rows] + self.lines
        if self.note:
            out.append(self.note)
        if self.details:
            out += [self.details[0], self.details[1]]
        return "\n".join(out + [stamp(self.when)])


# ---------------------------------------------------------------- the bot's events
def startup(parts, when=None):
    p = parts
    rows = [("Where", p.get("host")), ("Account", mask_account(p.get("account")) + " · paper" if p.get("account") else None),
            ("Equity", money(p.get("equity")) if p.get("equity") is not None else None),
            ("Mode", MODE_TEXT.get(p.get("mode"), p.get("mode"))),
            ("Commands", f"on, {p['admins']} admin(s)" if p.get("admins") else ("off" if "admins" in p else None)),
            ("Strategy", p.get("legs")), ("Size", p.get("size")), ("Add-on", p.get("addon")),
            ("Web port", f"{p['port']} (answers \"ok\")" if p.get("port") else None)]
    lines = []
    if "open" in p:
        lines.append("Open positions: " + (", ".join(p["open"]) if p["open"] else "none"))
    if p.get("rebuilt"):
        lines.append(f"No saved state, so positions and orders were read from Alpaca. "
                     f"Peak equity {money(p.get('peak'))}.")
    if p.get("others"):
        lines.append("Not the bot's, left alone: " + ", ".join(p["others"]))
    note = None
    if p.get("render_web"):
        note = ("⚠️ Running as a Render web service: on Render's Free plan it sleeps after 15 minutes "
                "without web visits and cannot trade. Use a Background Worker.")
    title = "Bot started" if p.get("started") else "Bot starting"
    return Card("🟢" if p.get("started") else "⏳", title, rows, lines, when=when, note=note)


MODE_TEXT = {"running": "▶️ running", "paused": "⏸ paused (no new positions)",
             "stopped": "⏹ stopped (no orders)"}


def control(d, when=None):
    icon = {"running": "▶️", "paused": "⏸", "stopped": "⏹"}.get(d.get("mode"), "⏯")
    rows = [("Mode", MODE_TEXT.get(d.get("mode"), d.get("mode"))), ("Was", d.get("old")), ("By", d.get("who"))]
    return Card(icon, f"Trading {str(d.get('mode', '')).upper()}", rows, [d.get("text", "")], when=when,
                note=d.get("note") or None)


def heartbeat(d, when=None):
    if "trades" in d:                                     # multi-strategy bot
        rows = [("Equity", money(d.get("equity"))), ("Open trades", d["trades"]), ("In trades", f"{d['used']:.0f}% of the account"),
                ("Holding", ", ".join(d["symbols"]) or "nothing")]
        if d.get("mode") and d["mode"] != "running":
            rows.insert(0, ("Mode", MODE_TEXT.get(d["mode"], d["mode"])))
        return Card("💓", "Still running", rows, when=when)
    legs = " · ".join(f"{s} {'IN' if held else 'flat'}" for s, held in d.get("legs", []))
    addon = d.get("addon", "")
    if d.get("addon_open"):
        addon += f" · holding {', '.join(d['addon_open'])}"
    rows = [("Equity", money(d.get("equity"))), ("Positions", legs), ("Add-on", addon)]
    if d.get("mode") and d["mode"] != "running":
        rows.insert(0, ("Mode", MODE_TEXT.get(d["mode"], d["mode"])))
    return Card("💓", "Still running", rows,
                when=when)


def order(d, when=None):
    buy = d["side"] == "buy"
    grp = " (add-on)" if d.get("group") == "addon" else ""
    rows = [("Symbol", d["symbol"]), ("Quantity", f"{d['qty']:g}"), ("Signal close", money(d.get("close"))),
            ("Signal day", d.get("signal_date"))]
    if buy:
        rows += [("Order value", money(d.get("value"))), ("Share of equity", pct(d.get("pct"), sign=False)),
                 ("Volatility scale", f"{d['scale']:.2f}" if d.get("scale") is not None else None)]
    elif d.get("entry_price"):
        rows += [("Bought at", money(d["entry_price"])),
                 ("Profit at signal close", money((d["close"] - d["entry_price"]) * d["qty"], sign=True))]
    rule = d.get("strategy", "")
    title = f"{'BUY' if buy else 'SELL'} order sent · {d['symbol']}{grp}"
    note = ("Market order, fills at the next US open." if d.get("asset") == "stock"
            else "Market order, fills right away.")
    return Card("🛒" if buy else "📤", title, rows, [f"Rule: {rule} {'entry' if buy else 'exit'}"], when=when, note=note)


def fill(d, when=None):
    if d["side"] == "buy":
        return Card("✅", f"Bought {d['symbol']}", [("Quantity", f"{d['qty']:g}"), ("Price", money(d["price"])),
                    ("Value", money(d["qty"] * d["price"])), ("Date", d.get("date"))], when=when)
    pnl, ret = d.get("pnl"), d.get("ret")
    win = pnl is not None and pnl >= 0
    rows = [("Quantity", f"{d['qty']:g}"), ("Sold at", money(d["price"])), ("Bought at", money(d.get("entry_price"))),
            ("Profit / loss", money(pnl, sign=True) + (f" ({pct(ret)})" if ret is not None else "")),
            ("Held", f"{d['days']} days" if d.get("days") is not None else None)]
    return Card("💰" if win else "🔻", f"Sold {d['symbol']} · {'profit' if win else 'loss'}", rows, when=when)


# ---- multi-strategy bot
def _held(a, b):
    """'3 h' or '4 days' between two ISO times."""
    try:
        s = (datetime.fromisoformat(b.replace("Z", "+00:00")) - datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds()
    except Exception:
        return None
    return f"{s / 60:.0f} min" if s < 5400 else (f"{s / 3600:.0f} hours" if s < 129600 else f"{s / 86400:.0f} days")


def trade_order(d, when=None):
    opening = d["kind"] == "E"
    icon = {"BUY": "🛒", "SHORT": "🩳", "SELL": "📤", "COVER": "📤"}[d["what"]]
    rows = [("Strategy", d["strategy"]), ("Quantity", d["qty"]), ("Price about", money(d["price"]))]
    if opening:
        rows += [("Order value", money(d.get("value"))), ("Share of account", pct(d.get("pct"), sign=False))]
        if d.get("stop"):
            rows += [("Stop", money(d["stop"])), ("Target (half)", money(d["tp"]))]
    elif d.get("entry"):
        rows += [("Entry was", money(d["entry"])), ("Result about", pct(d["side"] * (d["price"] / d["entry"] - 1) * 100))]
    note = "Fills at the next US open." if d.get("queued") else "Market order, fills right away."
    if d["kind"] == "T":
        note = "Half is sold at the target; the other half stays on its stop. " + note
    return Card(icon, f"{d['what']} order sent · {d['symbol']}", rows, when=when, note=note)


def trade_fill(d, when=None):
    if d["opening"]:
        return Card("✅", f"{'Bought' if d['side'] > 0 else 'Sold short'} {d['symbol']}",
                    [("Strategy", d["strategy"]), ("Quantity", d["qty"]), ("Price", money(d["price"])),
                     ("Value", money(d["qty"] * d["price"])), ("Stop", money(d["stop"]) if d.get("stop") else None),
                     ("Target (half)", money(d["tp"]) if d.get("tp") else None)], when=when)
    win = d["pnl"] >= 0
    rows = [("Strategy", d["strategy"]), ("Quantity", d["qty"]), ("Entry → exit", f"{money(d['entry'])} → {money(d['price'])}"),
            ("Profit / loss", f"{money(d['pnl'], sign=True)} ({pct(d['ret'])})")]
    if d["final"] and abs(d["total"] - d["pnl"]) > 0.005:
        rows.append(("Whole trade", f"{money(d['total'], sign=True)} ({pct(d['total_ret'])})"))
    rows.append(("Held", _held(d.get("t_entry"), d.get("t_exit"))) if d["final"] else ("Still open", f"{d['left']} shares"))
    return Card("💰" if win else "🔻", f"{'Closed' if d['final'] else 'Half closed'} {d['symbol']} · {'profit' if win else 'loss'}",
                rows, when=when)


def skipped(d, when=None):
    what = "BUY" if d["side"] > 0 else "SHORT"
    if d.get("watch"):
        return Card("👀", f"Watch only · {d['symbol']} {what} signal", [("Price", money(d["close"]))], when=when,
                    note="Followed on paper, no order.")
    return Card("⏭", f"Signal not traded · {d['symbol']} {what}", [("Strategy", d["strategy"]), ("Price", money(d["close"])),
                                                                  ("Why", d["why"])], when=when)


def watched(d, when=None):
    return Card("👀", f"Watch only · {d['symbol']} closed on paper", [("Entry → exit", f"{money(d['entry'])} → {money(d['price'])}"),
                                                                     ("Result", pct(d["ret"]))], when=when)


def report(d, when=None):
    rows = [("Equity", money(d["equity"])),
            ("Today", None if d.get("day") is None else f"{money(d['day'], sign=True)} ({pct(d['day_pct'])})"),
            (f"Since {d['since']}", f"{money(d['total_usd'], sign=True)} ({pct(d['total'])})"),
            ("SPY in that time", pct(d["spy"]) if d.get("spy") is not None else None),
            ("Closed today", f"{d['closed']} trades, {d['won']} won" if d["closed"] else "none"), ("Open now", d["open"])]
    lines = [f"{k}: {money(v, sign=True)}" for k, v in d["by"].items() if v]
    return Card("📊", "Daily report", rows, lines, when=when)


def addon_switch(d, when=None):
    return Card("🔀", f"Add-on switched {d.get('state', '')}", lines=[d.get("text", "")], when=when)


def stopped(when=None):
    return Card("⏹", "Bot stopped", lines=["State saved. Open positions stay in Alpaca and are picked up again "
                                          "at the next start."], when=when)


def log_lines(level, items):
    """items: [(created, text, exc_text)] of plain log lines of one kind."""
    emoji, title = {"ERROR": ("❌", "Error"), "WARNING": ("⚠️", "Warning")}.get(level, ("📋", "Log"))
    if len(items) > 1 and level != "INFO":
        title += "s"
    lines = [f"{datetime.fromtimestamp(t, _tz()):%H:%M} · {text}" for t, text, _ in items]
    tb = "\n\n".join(x for _, _, x in items if x)
    return Card(emoji, title, lines=lines, details=("Details", tb[-3000:]) if tb else None, when=items[-1][0])
