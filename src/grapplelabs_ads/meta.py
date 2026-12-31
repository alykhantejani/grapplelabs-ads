"""Meta (Facebook and Instagram) ads: /meta, /metaweek, /metaask and the Monday review. Read-only.

This module only sends GET requests, so it can't change the account. Numbers are worked out here;
Claude adds the suggestions as text, for a person to act on. The token goes in a header, never a URL.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import requests

from . import claude, leads
from .config import Config
from .fmt import b, clip, esc, i, table
from .reports import _last_test, _save_test, money

log = logging.getLogger(__name__)
API = "https://graph.facebook.com/v27.0/"
ACCOUNT = "2613554802399958"                  # Grapple Labs Ltd; override with meta.ad_account in config.yaml
TESTS = "meta_tests.json"
BUSY = {4, 17, 613, 80000, 80004}             # Meta's "too many requests" codes
FIELDS = "ad_id,ad_name,campaign_name,spend,impressions,reach,inline_link_clicks,actions"


class MetaError(RuntimeError):
    pass


def configured() -> str:
    return "" if os.environ.get("META_ADS_TOKEN") else "META_ADS_TOKEN is not set (see .env.example)."


def get(path: str, tries: int = 3, wait: float = 35, **params) -> dict:
    """One GET. Waits and tries again when Meta says there were too many requests."""
    head = {"Authorization": f"Bearer {os.environ.get('META_ADS_TOKEN', '')}"}
    params = {k: v if isinstance(v, str) else json.dumps(v) for k, v in params.items()}
    for n in range(tries):
        try:
            r = requests.get(API + path, params=params, headers=head, timeout=60)
            d = r.json()
        except (requests.RequestException, ValueError) as e:
            raise MetaError(f"Meta unreachable ({e.__class__.__name__})") from e
        err = d.get("error")
        if not err:
            return d
        if err.get("code") in BUSY and n < tries - 1:
            time.sleep(wait)
            continue
        raise MetaError(f"Meta: {err.get('error_user_msg') or err.get('message')} (code {err.get('code')})")
    raise MetaError("Meta: no answer")


def rows(path: str, **params) -> list[dict]:
    out, after = [], None
    for _ in range(20):
        d = get(path, limit="200", **params, **({"after": after} if after else {}))
        out += d.get("data", [])
        page = d.get("paging", {})
        after = page.get("cursors", {}).get("after") if page.get("next") else None
        if not after:
            break
    return out


@dataclass
class Stats:
    spend: float = 0.0
    impressions: int = 0
    reach: int = 0
    clicks: int = 0          # taps on the link, not likes or "see more"
    visits: int = 0          # the page loaded and the person accepted cookies
    leads: int = 0           # trial bookings Meta could match to an ad

    @classmethod
    def of(cls, r: dict) -> "Stats":
        acts = {a["action_type"]: int(float(a["value"])) for a in r.get("actions") or []}
        return cls(float(r.get("spend", 0)), int(r.get("impressions", 0)), int(r.get("reach", 0)),
                   int(r.get("inline_link_clicks", 0)), acts.get("landing_page_view", 0),
                   # "lead" repeats the pixel's leads, so it's only a fallback
                   acts.get("offsite_conversion.fb_pixel_lead", acts.get("lead", 0)))

    @property
    def ctr(self) -> float | None:
        return self.clicks / self.impressions if self.impressions else None

    @property
    def cpc(self) -> float | None:
        return self.spend / self.clicks if self.clicks else None

    @property
    def frequency(self) -> float | None:
        return self.impressions / self.reach if self.reach else None

    def line(self) -> str:
        return (f"{money(self.spend)} · {self.reach:,} people · {self.clicks} link clicks"
                + (f" ({money(self.cpc)} each)" if self.clicks else ""))

    def data(self) -> dict:
        return {**self.__dict__, "ctr": self.ctr, "cost_per_click": self.cpc, "times_seen_each": self.frequency}


def _account(cfg: Config) -> str:
    return f"act_{cfg.get('meta.ad_account', ACCOUNT)}"


def insights(cfg: Config, start: date, end: date, level: str = "account", breakdowns: str = "") -> list[dict]:
    extra = {"breakdowns": breakdowns} if breakdowns else {}
    fields = FIELDS if level == "ad" else FIELDS.replace("ad_id,ad_name,campaign_name,", "")
    return rows(_account(cfg) + "/insights", level=level, fields=fields,
                time_range={"since": str(start), "until": str(end)}, **extra)


def total(cfg: Config, start: date, end: date) -> Stats:
    got = insights(cfg, start, end)
    return Stats.of(got[0]) if got else Stats()


def by_ad(cfg: Config, start: date, end: date) -> dict[str, Stats]:
    return {r["ad_id"]: Stats.of(r) for r in insights(cfg, start, end, "ad")}


def ads_list(cfg: Config) -> list[dict]:
    return rows(_account(cfg) + "/ads", fields=(
        "name,effective_status,issues_info,ad_review_feedback,"
        "campaign{id,name,effective_status,spend_cap,created_time},adset{id,name,daily_budget,end_time}"))


def _end(ad: dict) -> date | None:
    t = ad.get("adset", {}).get("end_time")
    return datetime.strptime(t, "%Y-%m-%dT%H:%M:%S%z").date() if t else None


def campaigns(cfg: Config, today: date, ads: list[dict]) -> list[dict]:
    """Each campaign's money: spent so far, its cap, and how long it has left."""
    out = {}
    for a in ads:
        c = a.get("campaign", {})
        if not c or c["id"] in out:
            continue
        got = rows(c["id"] + "/insights", date_preset="maximum", fields="spend,impressions,reach,inline_link_clicks,actions")
        end = _end(a)
        out[c["id"]] = {"id": c["id"], "name": c["name"], "status": c["effective_status"],
                        "cap": int(c["spend_cap"]) / 100 if c.get("spend_cap") else None,
                        "daily": int(a["adset"]["daily_budget"]) / 100 if a.get("adset", {}).get("daily_budget") else None,
                        "end": end, "days_left": max(0, (end - today).days + 1) if end else None,
                        "started": c.get("created_time", "")[:10], "stats": Stats.of(got[0]) if got else Stats()}
    return list(out.values())


def _problems(ads: list[dict]) -> list[str]:
    out = []
    for a in ads:
        if a["effective_status"] in ("DISAPPROVED", "WITH_ISSUES", "PENDING_BILLING_INFO"):
            why = "; ".join(x.get("error_summary", "") for x in a.get("issues_info") or [])
            why = why or "; ".join((a.get("ad_review_feedback") or {}).get("global", {}))
            out.append(f"⚠️ {esc(a['name'])}: {a['effective_status'].replace('_', ' ').lower()}"
                       + (f" ({esc(why)})" if why else ""))
    return out


def _money_line(c: dict) -> str:
    s = f"{money(c['stats'].spend)} spent" + (f" of {money(c['cap'], 0)}" if c["cap"] else "")
    if c["daily"]:
        s += f" · {money(c['daily'], 0)}/day"
    if c["end"]:
        s += f" · ends {c['end']:%-d %b} ({c['days_left']} days left)"
    return s


def _ad_table(ads: list[dict], per: dict[str, Stats]) -> str:
    live = sorted((a for a in ads if a["id"] in per), key=lambda a: -per[a["id"]].spend)
    if not live:
        return ""
    return table([("ad", "£", "clk", "CTR", "book")] + [
        (clip(a["name"], 13), f"{per[a['id']].spend:.0f}", per[a["id"]].clicks,
         f"{per[a['id']].ctr or 0:.1%}", per[a["id"]].leads) for a in live], "lrrrr")


def status_report(cfg: Config, today: date) -> str:
    ads = ads_list(cfg)
    lines = [b("📘 What's running on Facebook and Instagram"), ""]
    if not ads:
        return "\n".join(lines + ["No ads in this account."])
    for c in campaigns(cfg, today, ads):
        mine = [a for a in ads if a["campaign"]["id"] == c["id"]]
        lines += [f"{'🟢' if c['status'] == 'ACTIVE' else '⏸'} {b(c['name'])} ({c['status'].replace('_', ' ').lower()})",
                  "  " + _money_line(c), "  So far: " + c["stats"].line(),
                  f"  Trial bookings Meta counted: {c['stats'].leads}"]
        lines += [f"  {'•' if a['effective_status'] == 'ACTIVE' else '⏸'} {esc(a['name'])}: "
                  f"{a['effective_status'].replace('_', ' ').lower()}" for a in mine]
        lines.append("")
    lines += _problems(ads)
    return "\n".join(lines).rstrip()


def _facts(cfg: Config, today: date, start: date, end: date) -> tuple[dict, dict]:
    """What the review shows, and the same as plain data for Claude."""
    ads = ads_list(cfg)
    f = {"ads": ads, "campaigns": campaigns(cfg, today, ads), "this": total(cfg, start, end),
         "prev": total(cfg, start - timedelta(days=7), start - timedelta(days=1)), "per_ad": by_ad(cfg, start, end),
         "gymdesk": leads.ad_counts(start, end)}
    data = {"week": f"{start}..{end}", "this_week": f["this"].data(), "week_before": f["prev"].data(),
            "campaigns": [{**c, "stats": c["stats"].data()} for c in f["campaigns"]],
            "ads_this_week": [{"name": a["name"], "status": a["effective_status"],
                               **f["per_ad"].get(a["id"], Stats()).data()} for a in ads],
            "gymdesk_bookings_this_week": f["gymdesk"] or "not available: no recent CSV was sent to the bot"}
    for key, by in (("by_placement", "publisher_platform,platform_position"), ("by_age_gender", "age,gender")):
        try:
            data[key] = [{**{k: r.get(k) for k in by.split(",")}, **Stats.of(r).data()}
                         for r in insights(cfg, start, end, breakdowns=by)]
        except MetaError as e:
            log.info("%s unavailable: %s", key, e)
    return f, data


def weekly_review(cfg: Config, today: date) -> str:
    """The last 7 full days (so Monday to Sunday when it's sent on a Monday)."""
    start, end = today - timedelta(days=7), today - timedelta(days=1)
    f, data = _facts(cfg, today, start, end)
    t, p, gym = f["this"], f["prev"], f["gymdesk"]
    lines = [b(f"📘 Facebook and Instagram ads, {start:%-d %b}–{end:%-d %b}"), ""]
    lines += _problems(f["ads"])
    if not t.spend:
        lines.append("No spend in these 7 days.")
    else:
        lines += [t.line(), i(f"  week before {money(p.spend)} · {p.clicks} link clicks")]
        if t.frequency:
            lines.append(f"Each person saw an ad {t.frequency:.1f} times on average.")
        lines += ["", b("Trial bookings"),
                  f"Meta counted: {t.leads}" + (f" ({money(t.spend / t.leads)} each)" if t.leads else "")
                  + i(" (only people who accepted cookies)")]
        if gym:
            n = gym["meta"]
            lines.append(f"Gymdesk, Meta booking form: {n}" + (f" ({money(t.spend / n)} each)" if n else ""))
        else:
            lines.append("Gymdesk: send me a fresh leads CSV for the real count.")
        if tab := _ad_table(f["ads"], f["per_ad"]):
            lines += ["", b("By ad"), tab]
    lines += [""] + [f"{b(c['name'])}: {_money_line(c)}" for c in f["campaigns"]]
    data["last_test"] = _last_test(TESTS)
    try:
        d = claude.parse(claude.ask(claude.META_WEEKLY, f"Today is {today:%A %-d %B %Y}.\n\n<data>\n"
                                    f"{json.dumps(data, default=str)}\n</data>", cfg.get("claude.model", "")))
        if d.get("verdict"):
            lines += ["", b("How it's going"), esc(d["verdict"])]
        if recs := [str(r) for r in d.get("suggestions") or []][:3]:
            lines += ["", b("Suggestions")] + [f"{n}. {esc(r)}" for n, r in enumerate(recs, 1)]
        if d.get("last_test"):
            lines += ["", b("Last week's test"), esc(d["last_test"])]
        if d.get("next_test"):
            lines += ["", b("This week's test"), esc(d["next_test"])]
            _save_test(str(d["next_test"]), today, TESTS)
    except claude.ClaudeError as e:
        lines += ["", i(f"(No suggestions this week: {e})")]
    return "\n".join(lines)


def answer(cfg: Config, question: str, today: date) -> str:
    _, data = _facts(cfg, today, today - timedelta(days=30), today)
    data["week"] = "the last 30 days including today; every 'this_week' figure covers those 30 days"
    data["week_before"] = "not included"
    d = claude.parse(claude.ask(claude.META_ASK, f"Today is {today:%A %-d %B %Y}.\n\n<data>\n"
                                f"{json.dumps(data, default=str)}\n</data>\n\nQuestion: {question}",
                                cfg.get("claude.model", "")))
    return esc(str(d.get("answer", "")).strip() or "(no answer)")
