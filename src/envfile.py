"""Load settings from the project's .env file into the environment.

Values already set in the environment win (Koyeb, Docker and Windows environment variables are never
overwritten), so the same code runs on your PC and on Koyeb. No extra package needed.
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(path=None):
    path = path or os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return False
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            elif " #" in v:                      # inline comment after an unquoted value
                v = v.split(" #", 1)[0].rstrip()
            if k and not os.environ.get(k):
                os.environ[k] = v
    return True
