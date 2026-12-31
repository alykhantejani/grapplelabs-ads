# grapplelabs-ads

A Telegram bot for the Grapple Labs Google Ads and Meta (Facebook and Instagram) ads. It reports what's running, sends a weekly review of each every Monday at 08:00, and answers questions. **It changes Google Ads only when an approver taps ✅ Approve, and it only reads Meta.**

## Commands

| Command | What it does |
|---|---|
| `/status` | What's running: each campaign's budget, bidding and max CPC, where and when it shows, keywords and ads, and the last 30 days' spend, clicks and conversions |
| `/week` | The weekly review now: spend, trials and cost per trial (Adults and Kids, against last week and the 4-week average), Gymdesk leads, search terms to block, up to 3 recommended changes, and last week's test |
| `/terms [days]` | The top search terms by cost (default 30 days) |
| `/tracking` | How conversions are tracked (auto-tagging, conversion actions, what they recorded), with Claude's list of what to fix |
| `/ask question` | Claude reads the account (read-only GAQL that the bot checks and runs) and answers; it may suggest changes |
| `/negative words [exact\|phrase\|broad]` | Propose a negative keyword for every running campaign |
| `/changes` | Changes waiting for approval |
| `/meta` | Facebook and Instagram: what's running, money spent and left, any problems |
| `/metaweek` | The last 7 days there: spend, clicks, trial bookings, each ad, and up to 3 suggestions |
| `/metaask question` | Claude answers from the last 30 days of Meta data |
| `/leads` + a CSV | A Gymdesk leads export. It's kept on the Pi; reports use counts only |
| `/whoami` | The chat id and your user id, for `.env` |

## How changes are guarded

- **Reading:** every query goes through `ads.query()`. Anything that isn't a single `SELECT` is refused before it's sent, and each query is logged to `data/queries.log`.
- **Changing:** only `changes.apply()` calls `ads.mutate()`, and only after an approver taps ✅ Approve. Approvers are the Telegram users in `TELEGRAM_APPROVER_IDS`; anyone else gets "Only approvers can do that".
- **Allowed changes:** only these kinds, each with checked parameters:
  - add a negative keyword, add a keyword, pause or re-enable a keyword;
  - change a daily budget or the max CPC, up to the caps in `config.yaml` (`limits`);
  - pause or re-enable a campaign;
  - who sees the ads: people in the area, or also people interested in it;
  - an ad's landing page, only on the sites in `limits.ad_url_hosts`;
  - bidding: Maximise clicks (with a max CPC under the cap) or Maximise conversions;
  - which conversion goals a campaign bids for, and creating a "booked trial" conversion action.
  - an ad's headlines and descriptions (Google's length limits checked), and switching off Google's own text;
  - adding callouts, structured snippets and sitelinks (links only to `limits.ad_url_hosts`), and removing them.
  Claude's suggestions are turned into one of these or dropped. Shared budgets are refused.
- **Stale proposals:** when a change is proposed, the bot records what the account looks like then. On approval it reads the account again, and refuses if someone changed it in the meantime.
- **Applying:** each change is sent with `validate_only` first, then for real. It's logged to `data/changes.log`. Budget, CPC, pause/enable, area, landing page, bidding and goal changes get an ↩️ Undo button, which also needs approval.
- **Claude:** runs in `claude-sandbox` (from grapplelabs-ops): no tools, and it can only reach api.anthropic.com. It never holds Google credentials. Search terms and ad text are given to it as untrusted data.

## Meta ads

`meta.py` only sends GET requests, so it can't change the account. It needs `META_ADS_TOKEN` in `.env`. Meta counts bookings only from people who accept cookies. For the real number, send a fresh Gymdesk leads CSV: bookings from Meta ads have "Meta booking form" as their form.

## Setting up Google Ads access (once)

1. **Developer token:** Google Ads (a manager account) → Admin → API Center. Explorer access is enough: it works on the live account with a daily operations cap.
2. **OAuth client:** in a Google Cloud project, enable the *Google Ads API*. Then go to APIs & Services → Credentials → Create OAuth client ID → *Desktop app*.
   - On the OAuth consent screen, set publishing status to **In production**. In "Testing", refresh tokens expire after 7 days.
   - An unverified app is fine for your own account; you'll click through a warning when you sign in.
3. **`.env`:** put `GOOGLE_ADS_DEVELOPER_TOKEN`, `GOOGLE_ADS_CLIENT_ID`, `GOOGLE_ADS_CLIENT_SECRET` and `GOOGLE_ADS_CUSTOMER_ID` (the Grapple Labs account) in `.env` on the Mac. Add `GOOGLE_ADS_LOGIN_CUSTOMER_ID` too if you reach the account through a manager account.
4. **Refresh token:** run `grapplelabs-ads auth` on the Mac. It opens a browser; sign in as the Google user who can access the ads account. It writes `GOOGLE_ADS_REFRESH_TOKEN` into `.env` without printing it.
5. **Check:** `grapplelabs-ads check` should print the account name.

## Telegram

1. Create a bot with @BotFather. Put its token in `TELEGRAM_BOT_TOKEN`, then add the bot to the owners' group.
2. Send `/whoami` in the group. Put the chat id in `TELEGRAM_ALLOWED_CHAT_IDS` and Aly's user id in `TELEGRAM_APPROVER_IDS`.

## Running on the Pi

The `grapplelabs-ops` stack must be running, since it provides `claude-sandbox` on the `grapplelabs-sandbox` network.

```sh
cd ~/workspace/grapplelabs-ads && cp config.example.yaml config.yaml   # first time; .env copied from the Mac
docker compose up -d --build && docker compose logs --tail 50
docker compose exec grapplelabs-ads grapplelabs-ads check
```

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest -q
```
