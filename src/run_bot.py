"""Starts the bot chosen with BOT in .env / on Render:  multi (default) = three strategies, daily = the older daily bot."""
import os


def main():
    import envfile
    envfile.load()
    which = os.environ.get("BOT", "multi").strip().lower() or "multi"
    if which == "daily":
        import daily_bot as bot
    elif which == "multi":
        import multi_bot as bot
    else:
        raise SystemExit(f"BOT={which!r} is not known: use multi or daily")
    bot.main()


if __name__ == "__main__":
    main()
