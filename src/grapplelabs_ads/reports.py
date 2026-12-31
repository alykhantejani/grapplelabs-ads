"""The reports: /status (what's running), /week (the weekly review), /terms, /tracking, /ask.

Numbers are computed here, not by Claude. Claude only adds the recommendations, picks negative
keywords and answers questions, and its suggested changes come back as proposals for approval.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import date, timedelta

from . import account, ads, changes, claude, leads
from .account import Stats
from .config import DATA, Config
from .fmt import b, clip, esc, i, table

log = logging.getLogger(__name__)


def money(x: float | None, dp: int = 2) -> str:
    return "–" if x is None else f"£{x:,.{dp}f}"


def pct(x: float | None) -> str:
    return "–" if x is None else f"{x:.1%}"


def nice(enum: str) -> str:
    return {"TARGET_SPEND": "Maximise clicks", "MAXIMIZE_CONVERSIONS": "Maximise conversions",
            "MAXIMIZE_CONVERSION_VALUE": "Maximise conversion value", "MANUAL_CPC": "Manual CPC",
            "TARGET_CPA": "Target CPA", "PRESENCE": "people in the area",
            "PRESENCE_OR_INTEREST": "people in, or interested in, the area (wider)"}.get(enum, enum.replace("_", " ").lower())


# ---- /status -------------------------------------------------------------------------
def status_report(cfg: Config, today: date) -> str:
    start, end = account.last_days(30, today)
    cust = account.customer()
    camps = account.campaigns(start, end, cfg.get("campaign_groups"))
    groups = account.ad_groups()
    kws = account.keywords(start, end)
    ad_list = account.ads_running()
    lines = [b("📣 What's running in Google Ads"),
             i(f"{cust['name'] or 'Account'} · {cust['currency']} · last 30 days ({start:%-d %b}–{end:%-d %b})"), ""]
    if not camps:
        return "\n".join(lines + ["No campaigns in this account."])
    for c in camps:
        s = c.stats
        lines.append(f"{'🟢' if c.status == 'ENABLED' else '⏸'} {b(c.name)} ({c.group}, {c.status.lower()})")
        lines.append(f"  {nice(c.bidding)}"
                     + (f", max CPC {money(c.cpc_cap)}" if c.cpc_cap else "")
                     + (f", budget {money(c.budget)}/day (~{money((c.budget or 0) * 30.4, 0)}/month)" if c.budget else ""))
        if c.locations:
            lines.append(f"  Where: {esc(clip(', '.join(c.locations), 160))}; shown to {nice(c.geo_type)}")
        lines.append(f"  When: {esc(', '.join(c.schedule)) if c.schedule else 'all day, every day'}")
        lines.append(f"  30 days: {money(s.cost)} · {s.clicks:.0f} clicks · CTR {pct(s.ctr)} · CPC {money(s.cpc)}"
                     f" · {s.conversions:g} conversions" + (f" ({money(s.per_conversion)} each)" if s.conversions else ""))
        ag = [g for g in groups if g["campaign_id"] == c.id]
        live_kw = [k for k in kws if k["campaign"] == c.name and k["status"] == "ENABLED" and not k["negative"]]
        live_ads = [a for a in ad_list if a["campaign"] == c.name and a["status"] == "ENABLED"]
        lines.append(f"  {len(ag)} ad group(s), {len(live_kw)} active keywords, {len(live_ads)} active ads")
        lines.append("")
    top = [k for k in kws if k["stats"].cost > 0][:8]
    if top:
        lines.append(b("Keywords with spend (30 days)"))
        lines.append(table([("keyword", "match", "£", "clk", "QS")] + [
            (clip(k["text"], 16), k["match"][:3].lower(), f"{k['stats'].cost:.0f}", f"{k['stats'].clicks:.0f}",
             k["quality"] or "–") for k in top], "llrrr"))
    for a in [a for a in ad_list if a["status"] == "ENABLED"][:3]:
        lines.append(f"Ad ({esc(a['ad_group'])}): {esc(' | '.join(a['headlines'][:3]))}")
        if a["final_urls"]:
            lines.append(f"  → {esc(a['final_urls'][0])}" + ("" if a["approval"] in ("APPROVED", "") else
                                                             f" ({a['approval'].lower()})"))
    lines += ["", f"Auto-tagging: {'on' if cust['auto_tagging'] else 'OFF (needed to track clicks)'} · "
              f"conversion tracking: {cust['conversion_tracking'].replace('_', ' ').lower()} · /tracking for detail"]
    return "\n".join(lines)


# ---- /terms ----------------------------------------------------------------------------
def terms_report(cfg: Config, today: date, days: int = 30) -> str:
    start, end = account.last_days(days, today)
    terms = account.search_terms(start, end, 40)
    if not terms:
        return f"No search terms with clicks or spend in the last {days} days."
    total = sum(t["stats"].cost for t in terms)
    rows = [("search term", "£", "clk", "conv")] + [
        (clip(t["term"], 20), f"{t['stats'].cost:.2f}", f"{t['stats'].clicks:.0f}", f"{t['stats'].conversions:g}")
        for t in terms[:25]]
    return "\n".join([b(f"🔎 Search terms, last {days} days"), i(f"Top {min(25, len(terms))} by cost, £{total:.2f} in all"),
                      table(rows, "lrrr"),
                      "Add a negative with /negative words (it's proposed for approval first)."])


# ---- /tracking -------------------------------------------------------------------------
def tracking_facts(today: date) -> dict:
    start, end = account.last_days(30, today)
    return {"customer": account.customer(), "conversion_actions": account.conversion_actions(),
            "recorded_last_30_days": {k: {"conversions": v[0], "all_conversions": v[1]}
                                      for k, v in account.conversions_by_action(start, end).items()}}


def tracking_report(cfg: Config, today: date) -> str:
    f = tracking_facts(today)
    cust, acts, rec = f["customer"], f["conversion_actions"], f["recorded_last_30_days"]
    lines = [b("🎯 Conversion tracking"), ""]
    lines.append(f"Auto-tagging (gclid on ad clicks): {'✅ on' if cust['auto_tagging'] else '❌ off'}")
    lines.append(f"Account conversion tracking: {cust['conversion_tracking'].replace('_', ' ').lower()}")
    if not acts:
        lines.append("❌ No conversion actions: Google Ads can't tell which clicks booked a trial.")
    for a in acts:
        got = rec.get(a["name"], {})
        flag = "✅" if a["status"] == "ENABLED" and a["primary"] else "⚠️"
        lines.append(f"{flag} {esc(a['name'])}: {a['type'].replace('_', ' ').lower()}, {a['category'].lower()}, "
                     f"{'primary' if a['primary'] else 'secondary'}, counts {a['counting'].replace('_', ' ').lower()}, "
                     f"{a['status'].lower()} · 30 days: {got.get('all_conversions', 0):g}")
    try:
        d = claude.parse(claude.ask(claude.TRACKING, f"Today is {today:%-d %B %Y}.\n\n<data>\n"
                                    f"{json.dumps(f, indent=1, default=str)}\n</data>", cfg.get("claude.model", "")))
        lines += ["", esc(str(d.get("answer", "")).strip())]
    except claude.ClaudeError as e:
        lines += ["", i(f"(No advice from Claude: {e})")]
    return "\n".join(lines)


# ---- /week -----------------------------------------------------------------------------
def _week_bounds(today: date) -> tuple[date, date]:
    """Last full Monday–Sunday week."""
    end = today - timedelta(days=today.weekday() + 1)
    return end - timedelta(days=6), end


def week_numbers(cfg: Config, today: date) -> dict:
    start, end = _week_bounds(today)
    first = start - timedelta(days=28)
    rows = account.daily(first, end, cfg.get("campaign_groups"))
    per: dict[str, dict[str, Stats]] = defaultdict(lambda: defaultdict(Stats))   # group -> "this"/"prev"/"4wk"
    for r in rows:
        bucket = "this" if r["date"] >= start else ("prev" if r["date"] >= start - timedelta(days=7) else None)
        for g in (r["group"], "All"):
            s = per[g]
            fake = {"metrics": {"cost_micros": r["cost"] * 1e6, "clicks": r["clicks"],
                                "impressions": r["impressions"], "conversions": r["conversions"]}}
            if bucket:
                s[bucket].add(fake)
            if r["date"] < start:
                s["4wk"].add(fake)
    return {"start": start, "end": end, "groups": per}


def _line(name: str, s: dict[str, Stats]) -> list[str]:
    t, p, f = s["this"], s["prev"], s["4wk"]
    avg_cost, avg_conv = f.cost / 4, f.conversions / 4
    return [f"{b(name)}: {money(t.cost)} · {t.clicks:.0f} clicks · {t.conversions:g} trials"
            + (f" · {money(t.per_conversion)} per trial" if t.conversions else ""),
            i(f"  last week {money(p.cost)} / {p.conversions:g} trials · 4-week avg {money(avg_cost)} / {avg_conv:.1f}")]


def weekly_review(cfg: Config, today: date) -> tuple[str, list[changes.Proposal]]:
    w = week_numbers(cfg, today)
    start, end = w["start"], w["end"]
    lines = [b(f"📣 Google Ads week, {start:%-d %b}–{end:%-d %b}"), ""]
    for g in sorted(k for k in w["groups"] if k != "All") + ["All"]:
        if g == "All" and len(w["groups"]) <= 2:
            continue                                             # one group: "All" repeats it
        lines += _line(g, w["groups"][g])
    lead = leads.week_summary(start, end)
    if lead:
        lines += ["", lead]
    data = {"week": f"{start}..{end}", "numbers": {g: {k: v.__dict__ for k, v in s.items()}
                                                   for g, s in w["groups"].items()}}
    try:
        data["campaigns"] = [{**c.__dict__, "stats": c.stats.__dict__} for c in account.campaigns(start, end, cfg.get("campaign_groups"))]
        data["search_terms"] = [{**t, "stats": t["stats"].__dict__} for t in account.search_terms(start - timedelta(days=21), end, 60)]
        data["keywords"] = [{**k, "stats": k["stats"].__dict__} for k in account.keywords(start - timedelta(days=21), end)[:40]]
        data["by_hour_4wk"] = account.by_hour(start - timedelta(days=21), end)
    except ads.AdsError as e:
        log.warning("weekly extras failed: %s", e)
    try:
        data["locations_4wk"] = [{"place": x["place"], **x["stats"].__dict__}
                                 for x in account.locations_performance(start - timedelta(days=21), end)[:15]]
    except ads.AdsError as e:
        log.info("locations unavailable: %s", e)
    data["last_test"] = _last_test()
    data["changes_applied_recently"] = [p.label for p in _recent_applied(14)]
    proposals: list[changes.Proposal] = []
    try:
        d = claude.parse(claude.ask(claude.WEEKLY, f"Today is {today:%A %-d %B %Y}.\n\n<data>\n"
                                    f"{json.dumps(data, default=str)}\n</data>", cfg.get("claude.model", "")))
        negs = [n for n in d.get("negatives") or [] if isinstance(n, dict)][:10]
        if negs:
            lines += ["", b("Search terms to block")]
            for n in negs:
                lines.append(f"• “{esc(n.get('text', ''))}”: {money(_f(n.get('wasted_gbp')))} wasted. {esc(n.get('reason', ''))}")
            made, _ = changes.from_claude(cfg, [{"kind": "add_negative", "params": {
                "campaign_id": n.get("campaign_id"), "text": n.get("text"), "match": n.get("match", "PHRASE")},
                "reason": n.get("reason", "")} for n in negs], "weekly")
            proposals += made
        recs = [r for r in d.get("recommendations") or [] if isinstance(r, dict)][:3]
        if recs:
            lines += ["", b("Recommended changes")]
            for k, r in enumerate(recs, 1):
                lines.append(f"{k}. {esc(r.get('text', ''))}")
            made, dropped = changes.from_claude(cfg, [r["proposal"] for r in recs if isinstance(r.get("proposal"), dict)],
                                                "weekly")
            proposals += made
            if dropped:
                lines.append(i("(Couldn't turn into a change: " + esc("; ".join(dropped)) + ")"))
        if d.get("last_test"):
            lines += ["", b("Last week's test"), esc(d["last_test"])]
        if d.get("next_test"):
            lines += ["", b("This week's test"), esc(d["next_test"])]
            _save_test(str(d["next_test"]), today)
    except claude.ClaudeError as e:
        lines += ["", i(f"(No recommendations this week: {e})")]
    if proposals:
        lines += ["", f"{len(proposals)} change(s) below, each waiting for ✅ Approve."]
    return "\n".join(lines), proposals


def _f(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _last_test(name: str = "tests.json") -> str:
    try:
        return json.loads((DATA / name).read_text())[-1]["test"]
    except (FileNotFoundError, ValueError, IndexError, KeyError):
        return ""


def _save_test(text: str, today: date, name: str = "tests.json") -> None:
    f = DATA / name
    try:
        hist = json.loads(f.read_text())
    except (FileNotFoundError, ValueError):
        hist = []
    hist.append({"week_of": str(today), "test": text})
    DATA.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(hist[-26:], indent=1))


def _recent_applied(days: int) -> list[changes.Proposal]:
    try:
        d = json.loads((DATA / "proposals.json").read_text())
    except (FileNotFoundError, ValueError):
        return []
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    return [changes.Proposal(**v) for v in d.values() if v["status"] == "applied" and v["created"] >= cutoff]


# ---- /ask ------------------------------------------------------------------------------
def answer(cfg: Config, question: str, today: date) -> tuple[str, list[changes.Proposal]]:
    start, end = account.last_days(30, today)
    camps = account.campaigns(start, end, cfg.get("campaign_groups"))
    context = {"campaigns_last_30_days": [{**c.__dict__, "stats": c.stats.__dict__} for c in camps]}
    prompt = (f"Today is {today:%A %-d %B %Y}.\n\n<account>\n{json.dumps(context, default=str)}\n</account>\n\n"
              f"Question: {question}")
    for _ in range(3):
        d = claude.parse(claude.ask(claude.ASK, prompt, cfg.get("claude.model", "")))
        qs = claude.queries_in(d)
        if "answer" in d or not qs:
            made, dropped = changes.from_claude(cfg, d.get("proposals") or [], "ask")
            text = esc(str(d.get("answer", "")).strip() or "(no answer)")
            if dropped:
                text += "\n\n" + i("Couldn't propose: " + esc("; ".join(dropped)))
            return text, made
        results = []
        for q in qs:
            try:
                rows = ads.query(q, who="claude")
                results.append({"query": q, "rows": rows[:150], "row_count": len(rows)})
            except ads.AdsError as e:
                results.append({"query": q, "error": str(e)})
        prompt += "\n\n<results>\n" + json.dumps(results, default=str)[:60000] + "\n</results>"
    return "Claude didn't reach an answer in 3 rounds of queries. Try a narrower question.", []
