import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from grapplelabs_ads import ads, claude, config, leads, meta, reports
from grapplelabs_ads.bot import AdsBot
from grapplelabs_ads.fmt import plain

CFG = config.Config(raw={})
TODAY = date(2027, 1, 11)   # a Monday
AD = {"campaign": {"id": "9", "name": "Free trial", "effective_status": "ACTIVE", "spend_cap": "25000"},
      "adset": {"id": "8", "name": "Orpington", "daily_budget": "800", "end_time": "2027-01-31T23:59:00+0000"}}
ADS = [{"id": "1", "name": "B | The laugh", "effective_status": "ACTIVE", **AD},
       {"id": "2", "name": "H <demo>", "effective_status": "DISAPPROVED", "issues_info": [{"error_summary": "Bad & sad"}], **AD}]
ROW = {"spend": "56.00", "impressions": "8000", "reach": "4000", "inline_link_clicks": "80",
       "actions": [{"action_type": "lead", "value": "2"}, {"action_type": "offsite_conversion.fb_pixel_lead", "value": "2"},
                   {"action_type": "landing_page_view", "value": "50"}]}


@pytest.fixture
def api(monkeypatch, tmp_path):
    calls = []

    def fake(path, tries=3, wait=35, **p):
        calls.append((path, p))
        if path.endswith("/ads"):
            return {"data": ADS}
        if p.get("level") == "ad":
            return {"data": [{**ROW, "ad_id": "1", "ad_name": "B | The laugh"}]}
        if "breakdowns" in p:
            return {"data": [{**ROW, "age": "25-34", "gender": "male"}]}
        if p.get("time_range", {}).get("since") == "2026-12-28":
            return {"data": []}
        return {"data": [ROW]}

    monkeypatch.setattr(meta, "get", fake)
    monkeypatch.setattr(reports, "DATA", tmp_path)
    monkeypatch.setattr(leads, "DATA", tmp_path)
    monkeypatch.setattr(leads, "FILE", tmp_path / "leads.csv")
    return calls


def test_stats_dont_count_a_lead_twice():
    s = meta.Stats.of(ROW)
    assert (s.leads, s.visits, s.cpc, s.frequency) == (2, 50, 0.7, 2.0)
    assert meta.Stats().ctr is None and meta.Stats().cpc is None


def test_status(api):
    text = plain(meta.status_report(CFG, TODAY))
    assert "£56.00 spent of £250 · £8/day · ends 31 Jan (21 days left)" in text
    assert "H <demo>: disapproved (Bad & sad)" in text


def test_weekly(api, monkeypatch):
    seen = {}
    monkeypatch.setattr(claude, "ask", lambda system, prompt, model="", **k: seen.update(p=prompt, s=system) or
                        '{"verdict": "Going <well>", "suggestions": ["a","b","c","d"], "next_test": "Try G"}')
    raw = meta.weekly_review(CFG, TODAY)
    text = plain(raw)
    assert "4 Jan–10 Jan" in text and "Meta counted: 2 (£28.00 each)" in text and "send me a fresh leads CSV" in text
    assert "week before £0.00" in text and "3. c" in text and "4. d" not in text
    assert "&lt;well&gt;" in raw and "UNTRUSTED" in seen["s"] and "by_placement" in seen["p"]
    assert reports._last_test(meta.TESTS) == "Try G" and reports._last_test() == ""


def test_weekly_uses_gymdesk_and_survives_no_claude(api, monkeypatch):
    def down(*a, **k):
        raise claude.ClaudeError("asleep")
    monkeypatch.setattr(claude, "ask", down)
    leads.save(b"Name,Added,Lead source,Capture form\nSecret Person,05/01/2027,Booking,Meta booking form\n"
               b"B,06/01/2027,Booking,Google booking form\nC,07/01/2027,Booking,Main booking form\nD,01/12/2026,Booking,Meta booking form\n")
    text = plain(meta.weekly_review(CFG, TODAY))
    assert "Gymdesk, Meta booking form: 1 (£56.00 each)" in text and "asleep" in text and "Secret" not in text
    assert leads.ad_counts(date(2027, 1, 4), date(2027, 1, 10)) == {"total": 3, "meta": 1, "google": 1}
    assert "3, 1 from Google Ads" in leads.week_summary(date(2027, 1, 4), date(2027, 1, 10))


def test_get_is_read_only_hides_token_and_waits(monkeypatch):
    monkeypatch.setenv("META_ADS_TOKEN", "s3cret")
    answers = [{"error": {"code": 613, "message": "slow"}}, {"data": [1]}]
    seen = []

    def fake_get(url, params, headers, timeout):
        seen.append((url, params, headers))
        return SimpleNamespace(json=lambda: answers.pop(0))
    monkeypatch.setattr(meta.requests, "get", fake_get)
    assert meta.get("x", wait=0, time_range={"since": "a"}) == {"data": [1]}
    assert "s3cret" not in str(seen[0][:2]) and seen[0][2]["Authorization"] == "Bearer s3cret"
    answers.append({"error": {"code": 190, "message": "expired"}})
    with pytest.raises(meta.MetaError, match="expired"):
        meta.get("x")


def bot():
    return AdsBot(config.Config(raw={"weekly": {"weekday": 0}}, telegram_token="1:a", allowed_chat_ids={5}))


def test_weekly_job_is_on_monday():
    job, = bot().app.job_queue.jobs()
    assert "day_of_week='mon'" in str(job.job.trigger) and "hour='8'" in str(job.job.trigger)


def test_meta_review_still_goes_out_if_google_fails(monkeypatch):
    sent = []

    async def send(chat_id, text, **k):
        sent.append(text)

    def broken(*a):
        raise RuntimeError("google down")
    monkeypatch.setattr(ads, "configured", lambda: "")
    monkeypatch.setattr(meta, "configured", lambda: "")
    monkeypatch.setattr(reports, "weekly_review", broken)
    monkeypatch.setattr(meta, "weekly_review", lambda *a: "meta fine")
    asyncio.run(bot().weekly_job(SimpleNamespace(bot=SimpleNamespace(send_message=send))))
    assert "google down" in sent[0] and sent[1] == "meta fine"
