"""Alpaca paper keys: asked for once, checked, then remembered.

Where the bots look, in order:
  1. environment variables ALPACA_API_KEY / ALPACA_SECRET_KEY (or APCA_API_KEY_ID / APCA_API_SECRET_KEY):
     the .env file, Docker, or the service's secrets on Koyeb
  2. Windows Credential Manager (via the keyring package), where the first run saves them
  3. a fallback file in your user folder (~/.sweepbot/alpaca_keys.json) if Credential Manager is unavailable
If none has them, you are asked once. The keys are checked against Alpaca before anything is saved.
The bot folder never holds the keys, so OneDrive never syncs them.

    python src/alpaca_keys.py            # enter or check keys
    python src/alpaca_keys.py --reset    # forget the saved keys and enter new ones
"""
import getpass
import json
import os
import sys

SERVICE = "sweepbot-alpaca-paper"
FALLBACK = os.path.join(os.path.expanduser("~"), ".sweepbot", "alpaca_keys.json")


def _from_env():
    k = os.environ.get("ALPACA_API_KEY") or os.environ.get("APCA_API_KEY_ID")
    s = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY")
    return (k, s) if k and s else None


def _keyring():
    try:
        import keyring
        from keyring.backends import fail
        if isinstance(keyring.get_keyring(), fail.Keyring):
            return None
        return keyring
    except Exception:
        return None


def _from_store():
    kr = _keyring()
    if kr:
        try:
            k, s = kr.get_password(SERVICE, "key_id"), kr.get_password(SERVICE, "secret")
            if k and s:
                return k, s
        except Exception:
            pass
    if os.path.exists(FALLBACK):
        try:
            d = json.load(open(FALLBACK))
            return d["key_id"], d["secret"]
        except Exception:
            pass
    return None


def save(k, s):
    kr = _keyring()
    if kr:
        try:
            kr.set_password(SERVICE, "key_id", k)
            kr.set_password(SERVICE, "secret", s)
            return "Windows Credential Manager"
        except Exception:
            pass
    os.makedirs(os.path.dirname(FALLBACK), exist_ok=True)
    with open(FALLBACK, "w") as fh:
        json.dump({"key_id": k, "secret": s}, fh)
    try:
        os.chmod(FALLBACK, 0o600)
    except Exception:
        pass
    return FALLBACK


def forget():
    kr = _keyring()
    if kr:
        for name in ("key_id", "secret"):
            try:
                kr.delete_password(SERVICE, name)
            except Exception:
                pass
    if os.path.exists(FALLBACK):
        os.remove(FALLBACK)


def verify(k, s):
    """Raises with a plain reason unless these are working PAPER keys."""
    if k.startswith("AK"):
        raise ValueError("this is a LIVE-money key (it starts with AK). Switch to Paper in the Alpaca dashboard "
                         "and generate keys there; paper keys start with PK.")
    from alpaca.trading.client import TradingClient
    try:
        acct = TradingClient(k, s, paper=True).get_account()
    except Exception as e:
        raise ValueError(f"Alpaca did not accept these keys ({e}). Check you copied the whole key and secret.")
    if not str(acct.account_number).startswith("PA"):
        raise ValueError(f"account {acct.account_number} is not a paper account.")
    return acct.account_number


def ask(input_fn=input, secret_fn=getpass.getpass, verify_fn=verify, tries=3):
    print("\nAlpaca PAPER keys are needed once. They are checked, then saved securely on this PC.")
    print("Find them in the Alpaca dashboard (Paper account) > API Keys > Generate New Keys.\n")
    for _ in range(tries):
        k = input_fn("API Key ID (starts with PK): ").strip().strip('"').strip("'")
        s = secret_fn("Secret Key (hidden while you type or paste, then press Enter): ").strip().strip('"').strip("'")
        try:
            acct = verify_fn(k, s)
        except ValueError as e:
            print(f"Not saved: {e}\n")
            continue
        where = save(k, s)
        print(f"Keys work (paper account {acct}) and are saved in {where}. You won't be asked again.\n")
        return k, s
    sys.exit("Keys not saved. Run the bot again to retry.")


def get_keys(interactive=True):
    found = _from_env() or _from_store()
    if found:
        return found
    if not interactive or not sys.stdin.isatty():
        sys.exit("No Alpaca keys found. Set ALPACA_API_KEY and ALPACA_SECRET_KEY in the .env file (scripts\\make_env.bat "
                 "fills it in), or as secrets on Koyeb (docs/KOYEB.md).")
    return ask()


if __name__ == "__main__":
    import envfile
    envfile.load()
    if "--reset" in sys.argv:
        forget()
        print("Saved keys removed.")
        ask()
    else:
        k, s = get_keys()
        try:
            print(f"Keys found and working: paper account {verify(k, s)} (key {k[:4]}...{k[-2:]}).")
        except ValueError as e:
            print(f"Keys found but not working: {e}\nRun  python alpaca_keys.py --reset  to enter new ones.")
