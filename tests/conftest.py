"""Make src/ and src/sweep/ importable and keep the tests independent of your .env and environment."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "tests"), os.path.join(ROOT, "src", "sweep"), os.path.join(ROOT, "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

for k in ("ADDON_MODE", "BOT_DATA_DIR", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ADMINS",
          "MAX_EXPOSURE_PCT", "PARK_CASH", "CONTEST_START", "CONTEST_EQUITY"):
    os.environ.pop(k, None)
