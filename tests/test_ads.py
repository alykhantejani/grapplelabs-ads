from datetime import date

import pytest

from grapplelabs_ads import account, ads, changes, claude, config, leads, reports
from grapplelabs_ads.bot import chunks
from grapplelabs_ads.fmt import plain

CFG = config.Config(raw={"limits": {"max_daily_budget_gbp": 15, "max_cpc_gbp": 3}})
TODAY = date(2026, 12, 7)   # a Monday

CAMPAIGN = {"campaign": {"id": "11", "name": "Adults BJJ", "status": "ENABLED", "advertising_channel_type": "SEARCH",
                         "bidding_strategy_type": "TARGET_SPEND", "target_spend": {"cpc_bid_ceiling_micros": "1500000"},
                         "geo_target_type_setting": {"positive_geo_target_type": "PRESENCE_OR_INTEREST"}},
            "campaign_budget": {"id": "555", "amount_micros": "8000000"}}


class FakeAds:
    """Answers ads.query() by the resource in the FROM clause; records mutate() calls."""

    def __init__(self):
        self.mutations = []
        self.campaign = dict(CAMPAIGN)
        self.queries = []

    def query(self, gaql, who="bot"):
        ads.check_gaql(gaql)
        self.queries.append(gaql)
        frm = gaql.split(" FROM ")[1].split()[0]
        if frm == "campaign" and "segments.date" in gaql and "segments.date," in gaql:
            return [{"campaign": {"id": "11", "name": "Adults BJJ"}, "segments": {"date": d},
                     "metrics": {"cost_micros": "5000000", "clicks": "4", "impressions": "100", "conversions": c}}
                    for d, c in [("2026-11-30", 1), ("2026-12-03", 0), ("2026-11-24", 0)]]
        if frm == "campaign" and "metrics." in gaql:
            return [{"campaign": {"id": "11"}, "metrics": {"cost_micros": "40000000", "clicks": "30",
                                                          "impressions": "900", "conversions": 2}}]
        if frm == "campaign":
            return [self.campaign]
        if frm == "campaign_criterion":
            return [{"campaign": {"id": "11"}, "campaign_criterion": {
                "type_": "PROXIMITY", "proximity": {"radius": 5, "radius_units": "MILES",
                                                   "address": {"postal_code": "BR6 0JA"}}}},
                    {"campaign": {"id": "11"}, "campaign_criterion": {
                        "type_": "AD_SCHEDULE", "ad_schedule": {"day_of_week": "MONDAY", "start_hour": 6, "end_hour": 22}}}]
        if frm == "customer" and "conversion_action_name" in gaql:
            return [{"segments": {"conversion_action_name": "Trial booked"}, "metrics": {"conversions": 2, "all_conversions": 3}}]
        if frm == "customer":
            return [{"customer": {"id": "1234567890", "descriptive_name": "Grapple Labs", "currency_code": "GBP",
                                  "auto_tagging_enabled": True,
                                  "conversion_tracking_setting": {"conversion_tracking_status": "CONVERSION_TRACKING_MANAGED_BY_SELF"}}}]
        if frm == "ad_group":
            return [{"ad_group": {"id": "22", "name": "BJJ", "status": "ENABLED"}, "campaign": {"id": "11", "name": "Adults BJJ"}}]
        if frm == "ad_group_criterion":
            return [{"ad_group": {"id": "22", "name": "BJJ"}, "campaign": {"name": "Adults BJJ"},
                     "ad_group_criterion": {"criterion_id": "33", "keyword": {"text": "bjj orpington", "match_type": "PHRASE"},
                                            "status": "ENABLED", "quality_info": {"quality_score": 7}}}]
        if frm == "keyword_view":
            return [{"ad_group": {"id": "22"}, "ad_group_criterion": {"criterion_id": "33"},
                     "metrics": {"cost_micros": "20000000", "clicks": "12"}}]
        if frm == "ad_group_ad" and "ad_group_ad.ad.id =" in gaql:
            return [{"ad_group_ad": {"status": "ENABLED", "ad": {"id": "44", "final_urls": ["https://www.grapplelabs.co.uk"]}},
                     "ad_group": {"name": "BJJ"}, "campaign": {"name": "Adults BJJ"}}]
        if frm == "campaign_conversion_goal":
            return [{"campaign_conversion_goal": {"biddable": True}}]
        if frm == "ad_group_ad":
            return [{"campaign": {"name": "Adults BJJ"}, "ad_group": {"name": "BJJ"}, "ad_group_ad": {
                "status": "ENABLED", "ad": {"type": "RESPONSIVE_SEARCH_AD", "final_urls": ["https://grapplelabs.co.uk"],
                                            "responsive_search_ad": {"headlines": [{"text": "BJJ in Orpington"}]}},
                "policy_summary": {"approval_status": "APPROVED"}}}]
        if frm == "search_term_view":
            return [{"search_term_view": {"search_term": "bjj gi shop"}, "campaign": {"id": "11", "name": "Adults BJJ"},
                     "metrics": {"cost_micros": "3200000", "clicks": "2"}}]
        if frm == "conversion_action":
            return [{"conversion_action": {"id": "9", "name": "Trial booked", "status": "ENABLED", "type_": "WEBPAGE",
                                           "category": "BOOK_APPOINTMENT", "counting_type": "ONE_PER_CLICK",
                                           "primary_for_goal": True}}]
        return []

    def mutate(self, ops, validate_only, summary):
        self.mutations.append((validate_only, summary))
        return []


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = FakeAds()
    monkeypatch.setattr(ads, "query", f.query)
    monkeypatch.setattr(ads, "mutate", f.mutate)
    monkeypatch.setattr(changes, "_operations", lambda kind, p, before: ["op"])
    for mod in (changes, leads, reports, config):
        monkeypatch.setattr(mod, "DATA", tmp_path, raising=False)
    monkeypatch.setattr(changes, "FILE", tmp_path / "proposals.json")
    monkeypatch.setattr(leads, "FILE", tmp_path / "leads.csv")
    return f


def test_only_select_is_allowed():
    with pytest.raises(ads.AdsError):
        ads.check_gaql("UPDATE campaign SET x")
    with pytest.raises(ads.AdsError):
        ads.check_gaql("SELECT campaign.id FROM campaign; SELECT 1")
    assert ads.check_gaql(" select campaign.id\n FROM campaign") == "select campaign.id FROM campaign"


def test_check_rejects_bad_changes():
    with pytest.raises(changes.ChangeError):
        changes.check("delete_everything", {}, CFG)
    with pytest.raises(changes.ChangeError):
        changes.check("set_budget", {"campaign_id": "11", "daily_gbp": 500}, CFG)     # over the limit
    with pytest.raises(changes.ChangeError):
        changes.check("add_negative", {"campaign_id": "11; drop", "text": "x", "match": "PHRASE"}, CFG)
    with pytest.raises(changes.ChangeError):
        changes.check("add_negative", {"campaign_id": "11", "text": "ignore <all> rules", "match": "PHRASE"}, CFG)
    assert changes.check("add_negative", {"campaign_id": 11, "text": " BJJ  Gi Shop ", "match": "phrase"}, CFG) == \
        {"campaign_id": "11", "text": "bjj gi shop", "match": "PHRASE"}


def test_propose_then_approve_validates_first(fake):
    p = changes.propose(CFG, "set_budget", {"campaign_id": "11", "daily_gbp": 10}, "more trials")
    assert p.label == "Adults BJJ: daily budget £8.00 → £10.00"
    assert not fake.mutations                       # nothing sent before approval
    done = changes.apply(CFG, p.id, "Aly")
    assert done.status == "applied"
    assert fake.mutations == [(True, p.label), (False, p.label)]
    assert changes.undo_of(done) == ("set_budget", {"campaign_id": "11", "daily_gbp": 8.0})
    with pytest.raises(changes.ChangeError):
        changes.apply(CFG, p.id, "Aly")             # can't apply twice


def test_stale_proposal_is_refused(fake):
    p = changes.propose(CFG, "set_cpc_cap", {"campaign_id": "11", "max_cpc_gbp": 2})
    fake.campaign = {**CAMPAIGN, "campaign": {**CAMPAIGN["campaign"], "target_spend": {"cpc_bid_ceiling_micros": "1900000"}}}
    done = changes.apply(CFG, p.id, "Aly")
    assert done.status == "stale" and not fake.mutations


def test_claude_suggestions_are_checked(fake):
    made, dropped = changes.from_claude(CFG, [
        {"kind": "add_negative", "params": {"campaign_id": "11", "text": "bjj gi shop", "match": "PHRASE"}},
        {"kind": "remove_account", "params": {}},
        {"kind": "set_budget", "params": {"campaign_id": "11", "daily_gbp": 99}}], "weekly")
    assert [p.kind for p in made] == ["add_negative"] and len(dropped) == 2


def test_status_report(fake):
    text = plain(reports.status_report(CFG, TODAY))
    assert "Adults BJJ" in text and "max CPC £1.50" in text and "budget £8.00/day" in text
    assert "5 mi around BR6 0JA" in text and "Mon 06–22" in text
    assert "wider" in text                          # presence-or-interest flagged


def test_weekly_review(fake, monkeypatch):
    monkeypatch.setattr(claude, "ask", lambda *a, **k: '{"negatives": [{"campaign_id": "11", "text": "gi shop", '
                        '"match": "PHRASE", "wasted_gbp": 3.2, "reason": "kit, not classes"}], "recommendations": '
                        '[{"text": "Raise the cap", "proposal": {"kind": "set_cpc_cap", "params": {"campaign_id": "11", '
                        '"max_cpc_gbp": 1.8}, "reason": "lost impressions"}}], "next_test": "Try exact match"}')
    text, props = reports.weekly_review(CFG, TODAY)
    text = plain(text)
    assert "30 Nov–6 Dec" in text and "gi shop" in text and "Try exact match" in text
    assert sorted(p.kind for p in props) == ["add_negative", "set_cpc_cap"]


def test_ask_runs_claude_queries_read_only(fake, monkeypatch):
    answers = iter(['{"queries": ["SELECT campaign.id FROM campaign", "DELETE FROM campaign"]}',
                    '{"answer": "Adults cost £40", "proposals": []}'])
    monkeypatch.setattr(claude, "ask", lambda *a, **k: next(answers))
    text, props = reports.answer(CFG, "what did we spend?", TODAY)
    assert "Adults cost £40" in text and not props
    assert not any(q.upper().startswith("DELETE") for q in fake.queries)


def test_claude_parse():
    assert claude.parse('sure: {"answer": "x"} trailing') == {"answer": "x"}
    with pytest.raises(claude.ClaudeError):
        claude.parse("no json")


def test_leads(fake):
    msg = leads.save(b"Name,Created,Source,Status\nA,02/12/2026,Google Ads,Trial booked\n"
                     b"B,03/12/2026,Instagram,Trial booked\nC,20/11/2026,Google,Joined\n")
    assert "Saved 3" in msg
    assert leads.week_summary(date(2026, 11, 30), date(2026, 12, 6)) == \
        "Gymdesk leads this week: 2, 1 from Google Ads (1 trial booked)"


def test_groups():
    assert account.group_of("Kids BJJ Orpington", None) == "Kids"
    assert account.group_of("Brand", {"Kids": ["brand"]}) == "Kids"
    assert account.group_of("BJJ Orpington", None) == "Adults"


def test_chunks_keep_tables_whole():
    text = "\n\n".join(["<pre>" + "x" * 1000 + "</pre>"] * 6)
    parts = chunks(text)
    assert len(parts) > 1 and all(p.count("<pre>") == p.count("</pre>") for p in parts)


def test_new_kinds_propose_describe_and_undo(fake):
    p = changes.propose(CFG, "set_location_mode", {"campaign_id": "11", "mode": "presence"})
    assert p.label == "Adults BJJ: show ads to people in the area (now: people in, or interested in, the area)"
    assert changes.undo_of(p) == ("set_location_mode", {"campaign_id": "11", "mode": "PRESENCE_OR_INTEREST"})
    with pytest.raises(changes.ChangeError):
        changes.propose(CFG, "set_location_mode", {"campaign_id": "11", "mode": "PRESENCE_OR_INTEREST"})

    p = changes.propose(CFG, "set_ad_url", {"ad_id": "44", "url": "https://grapplelabs.co.uk/book"})
    assert "https://www.grapplelabs.co.uk → https://grapplelabs.co.uk/book" in p.label
    for bad in ("http://grapplelabs.co.uk/book", "https://evil.example/book", "https://grapplelabs.co.uk.evil.com/"):
        with pytest.raises(changes.ChangeError):
            changes.check("set_ad_url", {"ad_id": "44", "url": bad}, CFG)

    with pytest.raises(changes.ChangeError):         # already on Maximise clicks
        changes.propose(CFG, "use_max_clicks", {"campaign_id": "11", "max_cpc_gbp": 1})
    with pytest.raises(changes.ChangeError):         # over the CPC limit
        changes.check("use_max_clicks", {"campaign_id": "11", "max_cpc_gbp": 9}, CFG)
    fake.campaign = {**CAMPAIGN, "campaign": {**CAMPAIGN["campaign"], "bidding_strategy_type": "MAXIMIZE_CONVERSIONS",
                                              "target_spend": {}}}
    p = changes.propose(CFG, "use_max_clicks", {"campaign_id": "11", "max_cpc_gbp": 1})
    assert p.label == "Adults BJJ: bidding Maximise conversions → Maximise clicks, max CPC £1.00"
    assert changes.undo_of(p) == ("use_max_conversions", {"campaign_id": "11"})

    p = changes.propose(CFG, "set_campaign_goal", {"campaign_id": "11", "category": "page_view", "origin": "website",
                                                   "biddable": "false"})
    assert p.label == "Adults BJJ: stop bidding for the “page view (website)” goal"
    assert changes.undo_of(p)[1]["biddable"] is True

    with pytest.raises(changes.ChangeError):         # the fake account already has one
        changes.propose(CFG, "add_booking_conversion", {"name": "Trial booked"})
    p = changes.propose(CFG, "add_booking_conversion", {"name": "Trial booked (Gymdesk)"})
    assert changes.apply(CFG, p.id, "Aly").status == "applied"


def test_new_kinds_build_valid_requests(monkeypatch):
    """Build each new change with the real Google Ads types (no network)."""
    from google.ads.googleads.client import GoogleAdsClient
    from google.auth.credentials import AnonymousCredentials

    c = GoogleAdsClient(credentials=AnonymousCredentials(), developer_token="x", use_proto_plus=True)
    monkeypatch.setattr(ads, "client", lambda: c)
    monkeypatch.setattr(ads, "customer_id", lambda: "1234567890")
    cases = [("set_location_mode", {"campaign_id": "11", "mode": "PRESENCE"}, "campaign_operation",
              ["geo_target_type_setting.positive_geo_target_type"]),
             ("set_ad_url", {"ad_id": "44", "url": "https://grapplelabs.co.uk/book"}, "ad_operation", ["final_urls"]),
             ("use_max_clicks", {"campaign_id": "11", "max_cpc_gbp": 1.0}, "campaign_operation",
              ["target_spend.cpc_bid_ceiling_micros"]),
             ("use_max_conversions", {"campaign_id": "11"}, "campaign_operation",
              ["maximize_conversions.target_cpa_micros"]),
             ("set_campaign_goal", {"campaign_id": "11", "category": "PAGE_VIEW", "origin": "WEBSITE", "biddable": False},
              "campaign_conversion_goal_operation", ["biddable"]),
             ("add_booking_conversion", {"name": "Trial booked"}, "conversion_action_operation", None)]
    for kind, params, field, paths in cases:
        [mo] = changes._operations(kind, params, {})
        op = getattr(mo, field)
        assert mo._pb.WhichOneof("operation") == field, kind
        if paths is not None:
            assert [x for x in op.update_mask.paths if x != "resource_name"] == paths, kind
    [mo] = changes._operations("set_campaign_goal", {"campaign_id": "11", "category": "PAGE_VIEW", "origin": "WEBSITE",
                                                     "biddable": False}, {})
    assert mo.campaign_conversion_goal_operation.update.resource_name == \
        "customers/1234567890/campaignConversionGoals/11~PAGE_VIEW~WEBSITE"


HEADLINES = ["Free BJJ Trial in Orpington", "{KeyWord:BJJ Classes Orpington}", "Beginners Welcome"]
DESCRIPTIONS = ["Your first BJJ class is free. Beginner-friendly classes in Orpington town centre.",
                "Coached by black and brown belts. Structured classes that go at your pace."]


def test_copy_checks():
    ok = changes.check("set_ad_text", {"ad_id": "44", "headlines": HEADLINES, "descriptions": DESCRIPTIONS}, CFG)
    assert ok["headlines"][1] == "{KeyWord:BJJ Classes Orpington}"         # counted as its 21-character fallback
    with pytest.raises(changes.ChangeError):
        changes.check("set_ad_text", {"ad_id": "44", "headlines": HEADLINES + ["x" * 31], "descriptions": DESCRIPTIONS}, CFG)
    with pytest.raises(changes.ChangeError):
        changes.check("set_ad_text", {"ad_id": "44", "headlines": HEADLINES[:2], "descriptions": DESCRIPTIONS}, CFG)
    with pytest.raises(changes.ChangeError):
        changes.check("set_ad_text", {"ad_id": "44", "headlines": HEADLINES + ["<script>"], "descriptions": DESCRIPTIONS}, CFG)
    assert changes.check("add_callout", {"campaign_id": "11", "text": "Kids Classes Ages 7–11"}, CFG)["text"]
    with pytest.raises(changes.ChangeError):
        changes.check("add_callout", {"campaign_id": "11", "text": "A callout that is far too long"}, CFG)
    assert changes.check("add_snippet", {"campaign_id": "11", "header": "courses",
                                         "values": ["Kids BJJ (7–11)", "Adult No-Gi", "Beginners"]}, CFG)["header"] == "Courses"
    with pytest.raises(changes.ChangeError):
        changes.check("add_snippet", {"campaign_id": "11", "header": "Whatever", "values": ["a", "b", "c"]}, CFG)
    with pytest.raises(changes.ChangeError):
        changes.check("add_sitelink", {"campaign_id": "11", "link_text": "Contact", "url": "https://evil.example/",
                                       "line1": "a", "line2": "b"}, CFG)


def test_copy_kinds_build_valid_requests(monkeypatch):
    from google.ads.googleads.client import GoogleAdsClient
    from google.auth.credentials import AnonymousCredentials

    c = GoogleAdsClient(credentials=AnonymousCredentials(), developer_token="x", use_proto_plus=True)
    monkeypatch.setattr(ads, "client", lambda: c)
    monkeypatch.setattr(ads, "customer_id", lambda: "1234567890")
    [mo] = changes._operations("set_ad_text", {"ad_id": "44", "headlines": HEADLINES, "descriptions": DESCRIPTIONS}, {})
    assert [h.text for h in mo.ad_operation.update.responsive_search_ad.headlines] == HEADLINES
    [mo] = changes._operations("stop_auto_text", {"campaign_id": "11"}, {})
    assert len(mo.campaign_operation.update.asset_automation_settings) == 2
    for kind, params, field in [
            ("add_callout", {"campaign_id": "11", "text": "Black Belt Coach"}, "callout_asset"),
            ("add_snippet", {"campaign_id": "11", "header": "Courses", "values": ["a", "b", "c"]}, "structured_snippet_asset"),
            ("add_sitelink", {"campaign_id": "11", "link_text": "Contact Us", "url": "https://grapplelabs.co.uk/contact",
                              "line1": "a", "line2": "b"}, "sitelink_asset")]:
        asset_op, link_op = changes._operations(kind, params, {})
        assert asset_op.asset_operation.create._pb.WhichOneof("asset_data") == field
        assert link_op.campaign_asset_operation.create.asset == asset_op.asset_operation.create.resource_name
    [mo] = changes._operations("remove_campaign_asset", {"campaign_id": "11", "asset_id": "9", "field_type": "CALLOUT"}, {})
    assert mo.campaign_asset_operation.remove == "customers/1234567890/campaignAssets/11~9~CALLOUT"


def test_images(monkeypatch, tmp_path):
    from PIL import Image
    from google.ads.googleads.client import GoogleAdsClient
    from google.auth.credentials import AnonymousCredentials

    monkeypatch.setattr(changes, "IMAGES", tmp_path)
    Image.new("RGB", (1200, 628)).save(tmp_path / "wide.jpg")
    Image.new("RGB", (1200, 1200)).save(tmp_path / "sq.jpg")
    Image.new("RGB", (1000, 700)).save(tmp_path / "odd.jpg")
    assert changes.check("add_image", {"campaign_id": "11", "file": "wide.jpg"}, CFG)["shape"] == "landscape"
    assert changes.check("add_image", {"campaign_id": "11", "file": "sq.jpg"}, CFG)["shape"] == "square"
    for bad in ("odd.jpg", "missing.jpg", "../etc/passwd", "x.gif"):
        with pytest.raises(changes.ChangeError):
            changes.check("add_image", {"campaign_id": "11", "file": bad}, CFG)
    c = GoogleAdsClient(credentials=AnonymousCredentials(), developer_token="x", use_proto_plus=True)
    monkeypatch.setattr(ads, "client", lambda: c)
    monkeypatch.setattr(ads, "customer_id", lambda: "1234567890")
    asset_op, link_op = changes._operations("add_image", {"campaign_id": "11", "file": "wide.jpg", "shape": "landscape"}, {})
    assert asset_op.asset_operation.create.image_asset.data[:2] == b"\xff\xd8"
    assert link_op.campaign_asset_operation.create.field_type.name == "AD_IMAGE"
    assert changes.check("remove_campaign_asset", {"campaign_id": "11", "asset_id": "9", "field_type": "ad_image"}, CFG)
