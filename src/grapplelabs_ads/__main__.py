"""grapplelabs-ads [bot | check | status | week | meta | metaweek | auth]"""
from __future__ import annotations

import argparse
import logging
import os
import re
from datetime import date
from pathlib import Path


def auth(env_file: Path) -> None:
    """Sign in to Google once (on a computer with a browser) and save the refresh token in .env.
    The token is written to the file, never printed."""
    from dotenv import load_dotenv
    from google_auth_oauthlib.flow import InstalledAppFlow

    load_dotenv(env_file)
    cid, secret = os.environ.get("GOOGLE_ADS_CLIENT_ID"), os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
    if not (cid and secret):
        raise SystemExit(f"Put GOOGLE_ADS_CLIENT_ID and GOOGLE_ADS_CLIENT_SECRET in {env_file} first.")
    flow = InstalledAppFlow.from_client_config(
        {"installed": {"client_id": cid, "client_secret": secret,
                       "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                       "token_uri": "https://oauth2.googleapis.com/token"}},
        scopes=["https://www.googleapis.com/auth/adwords"])
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        raise SystemExit("Google didn't return a refresh token. Remove the app's access at "
                         "myaccount.google.com/permissions and run this again.")
    text = env_file.read_text() if env_file.exists() else ""
    line = f"GOOGLE_ADS_REFRESH_TOKEN={creds.refresh_token}"
    text = (re.sub(r"(?m)^GOOGLE_ADS_REFRESH_TOKEN=.*$", line, text) if "GOOGLE_ADS_REFRESH_TOKEN=" in text
            else text.rstrip("\n") + "\n" + line + "\n")
    env_file.write_text(text)
    env_file.chmod(0o600)
    print(f"Saved the refresh token to {env_file}.")


def main() -> None:
    p = argparse.ArgumentParser(prog="grapplelabs-ads")
    p.add_argument("--config", help="path to config.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("bot", help="run the Telegram bot")
    sub.add_parser("check", help="check the Google Ads credentials and the Claude sandbox")
    sub.add_parser("status", help="print what's running in the account")
    sub.add_parser("week", help="print the weekly review (proposals are saved, not applied)")
    sub.add_parser("meta", help="print what's running on Facebook and Instagram")
    sub.add_parser("metaweek", help="print the Facebook and Instagram weekly review")
    a = sub.add_parser("auth", help="sign in to Google and save the refresh token to .env")
    a.add_argument("--env", default=".env", help="the .env file to update (default ./.env)")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.cmd == "auth":
        return auth(Path(args.env))

    from .config import load
    from .fmt import plain

    cfg = load(args.config)
    if args.cmd == "bot":
        from .bot import AdsBot

        AdsBot(cfg).run()
    elif args.cmd == "check":
        from . import account, ads, claude, meta

        print(ads.configured() or "Google Ads credentials: set")
        if not ads.configured():
            try:
                c = account.customer()
                print(f"Google Ads: OK, account {c['name']} ({c['id']}), {c['currency']}")
            except Exception as e:
                print(f"Google Ads: {e}")
        try:
            print(meta.configured() or f"Meta ads: OK, account {meta.get(meta._account(cfg), fields='name')['name']}")
        except meta.MetaError as e:
            print(e)
        print(claude.ready() or "Claude sandbox: OK")
    elif args.cmd == "status":
        from . import reports

        print(plain(reports.status_report(cfg, date.today())))
    elif args.cmd in ("meta", "metaweek"):
        from . import meta

        print(plain((meta.status_report if args.cmd == "meta" else meta.weekly_review)(cfg, date.today())))
    elif args.cmd == "week":
        from . import reports

        text, props = reports.weekly_review(cfg, date.today())
        print(plain(text))
        for pr in props:
            print(f"- proposed ({pr.id}): {pr.label}")


if __name__ == "__main__":
    main()
