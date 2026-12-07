"""Proposed changes to the account, applied only after an approver taps ✅ Approve.

A proposal is one change of a known kind (KINDS) with checked parameters. Anything Claude
suggests is turned into a proposal here or dropped: Claude never sends anything to Google.
When a proposal is made, the bot records what the account looks like now (`before`); on
approval it reads the account again and refuses if that has changed (someone edited it in the
Google Ads app meanwhile). The change goes to Google with validate_only first, then for real,
and every step is logged to data/changes.log. Budget, CPC cap and pause/enable changes get an
↩️ Undo button, which is itself a proposal needing approval.
"""
from __future__ import annotations

import json
import re
import secrets
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime

from . import ads
from .ads import gbp, get, num
from .config import DATA, Config

FILE = DATA / "proposals.json"
_lock = threading.Lock()
MATCH = ("EXACT", "PHRASE", "BROAD")

# kind -> (required params, what it does)
KINDS = {
    "add_negative": (("campaign_id", "text", "match"), "add a negative keyword to a campaign"),
    "add_keyword": (("ad_group_id", "text", "match"), "add a keyword to an ad group"),
    "pause_keyword": (("ad_group_id", "criterion_id"), "pause a keyword"),
    "enable_keyword": (("ad_group_id", "criterion_id"), "re-enable a paused keyword"),
    "set_budget": (("campaign_id", "daily_gbp"), "change a campaign's daily budget"),
    "set_cpc_cap": (("campaign_id", "max_cpc_gbp"), "change the Maximise clicks max CPC"),
    "pause_campaign": (("campaign_id",), "pause a campaign"),
    "enable_campaign": (("campaign_id",), "re-enable a paused campaign"),
    "set_location_mode": (("campaign_id", "mode"),
                          "who sees the ads: PRESENCE (people in the area) or PRESENCE_OR_INTEREST (also people "
                          "searching about it from elsewhere)"),
    "set_ad_url": (("ad_id", "url"), "change an ad's landing page (only the gym's own website)"),
    "use_max_clicks": (("campaign_id", "max_cpc_gbp"), "switch a campaign's bidding to Maximise clicks with a max CPC"),
    "use_max_conversions": (("campaign_id",), "switch a campaign's bidding to Maximise conversions"),
    "set_campaign_goal": (("campaign_id", "category", "origin", "biddable"),
                          "choose whether a conversion goal (category + origin) is one the campaign bids for"),
    "add_booking_conversion": (("name",), "create a website conversion action for booked trials"),
    "set_ad_text": (("ad_id", "headlines", "descriptions"),
                    "replace a responsive search ad's headlines (3-15, up to 30 characters) and descriptions "
                    "(2-4, up to 90 characters)"),
    "stop_auto_text": (("campaign_id",), "stop Google writing its own headlines and descriptions for a campaign"),
    "add_callout": (("campaign_id", "text"), "add a callout (up to 25 characters) to a campaign"),
    "add_snippet": (("campaign_id", "header", "values"),
                    "add a structured snippet (header from Google's list, 3-10 values up to 25 characters)"),
    "add_sitelink": (("campaign_id", "link_text", "url", "line1", "line2"),
                     "add a sitelink (text up to 25 characters, two lines up to 35) to a campaign"),
    "remove_campaign_asset": (("campaign_id", "asset_id", "field_type"),
                              "remove a callout, structured snippet, sitelink or image from a campaign"),
    "add_image": (("campaign_id", "file"),
                  "add an image to a campaign: a JPEG or PNG already saved in data/images on the Pi, "
                  "landscape 1.91:1, square or portrait 4:5"),
}
ASSET_FIELDS = ("CALLOUT", "STRUCTURED_SNIPPET", "SITELINK", "AD_IMAGE")
IMAGES = DATA / "images"
# Google's image sizes: (ratio, minimum width, minimum height)
IMAGE_SHAPES = {"landscape": (1.91, 600, 314), "square": (1.0, 300, 300), "portrait": (0.8, 480, 600)}
SNIPPET_HEADERS = ("Amenities", "Brands", "Courses", "Degree programs", "Destinations", "Featured hotels",
                   "Insurance coverage", "Models", "Neighborhoods", "Service catalog", "Shows", "Styles", "Types")
AD_TEXT = r"[\w\s'&+.,!?£%:()/–—-]+"
MODES = ("PRESENCE", "PRESENCE_OR_INTEREST")
GOAL_CATEGORIES = ("BOOK_APPOINTMENT", "PAGE_VIEW", "GET_DIRECTIONS", "ENGAGEMENT", "SUBMIT_LEAD_FORM", "CONTACT",
                   "SIGNUP", "PHONE_CALL_LEAD", "REQUEST_QUOTE", "QUALIFIED_LEAD", "CONVERTED_LEAD")
GOAL_ORIGINS = ("WEBSITE", "GOOGLE_HOSTED", "CALL_FROM_ADS", "APP", "STORE")


class ChangeError(ValueError):
    pass


@dataclass
class Proposal:
    id: str
    kind: str
    params: dict
    reason: str = ""
    source: str = "manual"            # manual / weekly / ask / undo
    created: str = ""
    status: str = "pending"           # pending / applied / rejected / failed / stale
    before: dict = field(default_factory=dict)
    label: str = ""                   # human description, filled in when proposed
    result: str = ""
    decided_by: str = ""


# ---- storage ------------------------------------------------------------------------
def _load() -> dict[str, dict]:
    try:
        return json.loads(FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _save(d: dict[str, dict]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(FILE)


def load(pid: str) -> Proposal | None:
    with _lock:
        d = _load().get(pid)
    return Proposal(**d) if d else None


def save(p: Proposal) -> None:
    with _lock:
        d = _load()
        d[p.id] = asdict(p)
        _save(d)


def pending() -> list[Proposal]:
    with _lock:
        return [Proposal(**v) for v in _load().values() if v["status"] == "pending"]


# ---- checking -----------------------------------------------------------------------
def _id(v, name: str) -> str:
    s = ads.digits(v)
    if not s or s != str(v).strip():
        raise ChangeError(f"{name} must be a numeric id, got {v!r}")
    return s


def _money(v, name: str, cap: float) -> float:
    try:
        x = round(float(v), 2)
    except (TypeError, ValueError):
        raise ChangeError(f"{name} must be a number of pounds") from None
    if not 0 < x <= cap:
        raise ChangeError(f"{name} £{x:g} is outside the allowed range (up to £{cap:g}, set in config.yaml)")
    return x


def _text(v) -> str:
    t = " ".join(str(v or "").lower().split())
    if not t or len(t) > 80 or not re.fullmatch(r"[\w\s'&+.-]+", t):
        raise ChangeError(f"keyword text {v!r} isn't allowed (letters, numbers and spaces, up to 80 characters)")
    return t


def check(kind: str, params: dict, cfg: Config) -> dict:
    """The parameters, cleaned up, or ChangeError."""
    if kind not in KINDS:
        raise ChangeError(f"unknown change {kind!r}")
    need, _ = KINDS[kind]
    missing = [k for k in need if params.get(k) in (None, "")]
    if missing:
        raise ChangeError(f"{kind} needs {', '.join(missing)}")
    out = {}
    for k in need:
        v = params[k]
        if k.endswith("_id"):
            out[k] = _id(v, k)
        elif k == "text":
            out[k] = v if kind == "add_callout" else _text(v)
        elif k == "match":
            m = str(v).upper()
            if m not in MATCH:
                raise ChangeError(f"match must be one of {', '.join(MATCH)}")
            out[k] = m
        elif k == "daily_gbp":
            out[k] = _money(v, "daily budget", float(cfg.get("limits.max_daily_budget_gbp", 20)))
        elif k == "max_cpc_gbp":
            out[k] = _money(v, "max CPC", float(cfg.get("limits.max_cpc_gbp", 4)))
        elif k == "mode":
            out[k] = _choice(v, MODES, "mode")
        elif k == "category":
            out[k] = _choice(v, GOAL_CATEGORIES, "goal category")
        elif k == "origin":
            out[k] = _choice(v, GOAL_ORIGINS, "goal origin")
        elif k == "biddable":
            if str(v).lower() not in ("true", "false", "1", "0", "yes", "no"):
                raise ChangeError("biddable must be true or false")
            out[k] = str(v).lower() in ("true", "1", "yes")
        elif k == "url":
            out[k] = _url(v, cfg)
        elif k == "name":
            out[k] = _name(v)
        elif k == "headlines":
            out[k] = _lines(v, 3, 15, 30, "headline")
        elif k == "descriptions":
            out[k] = _lines(v, 2, 4, 90, "description")
        elif k == "values":
            out[k] = _lines(v, 3, 10, 25, "snippet value")
        elif k == "header":
            h = next((x for x in SNIPPET_HEADERS if x.lower() == str(v).strip().lower()), None)
            if not h:
                raise ChangeError(f"snippet header must be one of {', '.join(SNIPPET_HEADERS)}")
            out[k] = h
        elif k == "field_type":
            out[k] = _choice(v, ASSET_FIELDS, "field type")
        elif k == "file":
            out[k], out["shape"] = _image(v)
    if kind == "add_callout":
        out["text"] = _copy(params["text"], 25, "callout")
    if kind == "add_sitelink":
        out["link_text"] = _copy(params["link_text"], 25, "sitelink text")
        out["line1"] = _copy(params["line1"], 35, "sitelink line")
        out["line2"] = _copy(params["line2"], 35, "sitelink line")
    return out


def _image(v) -> tuple[str, str]:
    """A file name in data/images that's an image of a shape Google accepts, under 5 MB."""
    from PIL import Image

    name = str(v or "").strip()
    if not re.fullmatch(r"[\w.-]{1,80}\.(jpe?g|png)", name, re.I):
        raise ChangeError(f"image must be a .jpg or .png file name in data/images, got {name!r}")
    path = IMAGES / name
    if not path.is_file():
        raise ChangeError(f"{name} isn't in data/images")
    if path.stat().st_size > 5_000_000:
        raise ChangeError(f"{name} is over Google's 5 MB limit")
    with Image.open(path) as im:
        w, h = im.size
        if im.format not in ("JPEG", "PNG"):
            raise ChangeError(f"{name} is {im.format}, not JPEG or PNG")
    for shape, (ratio, mw, mh) in IMAGE_SHAPES.items():
        if abs(w / h - ratio) <= 0.01 * ratio and w >= mw and h >= mh:
            return name, shape
    raise ChangeError(f"{name} is {w}x{h}: it must be 1.91:1, 1:1 or 4:5, and at least 600x314, 300x300 or 480x600")


def _shown(text: str) -> str:
    """What a line shows when keyword insertion falls back: {KeyWord:default} → default."""
    return re.sub(r"\{keyword:([^}]*)\}", r"\1", text, flags=re.I)


def _copy(v, limit: int, name: str) -> str:
    t = " ".join(str(v or "").split())
    shown = _shown(t)
    if not t or len(shown) > limit or not re.fullmatch(AD_TEXT, shown) or (t != shown and t.count("{") > 1):
        raise ChangeError(f"{name} {t!r} isn't allowed (up to {limit} characters, letters, numbers and punctuation)")
    return t


def _lines(v, low: int, high: int, limit: int, name: str) -> list[str]:
    if not isinstance(v, (list, tuple)):
        raise ChangeError(f"{name}s must be a list")
    out = [_copy(x, limit, name) for x in v]
    if not low <= len(out) <= high:
        raise ChangeError(f"need {low}-{high} {name}s, got {len(out)}")
    if len({x.lower() for x in out}) != len(out):
        raise ChangeError(f"{name}s must all be different")
    return out


def _choice(v, allowed: tuple, name: str) -> str:
    x = str(v).upper().strip()
    if x not in allowed:
        raise ChangeError(f"{name} must be one of {', '.join(allowed)}")
    return x


def _url(v, cfg: Config) -> str:
    from urllib.parse import urlsplit

    u = str(v or "").strip()
    parts = urlsplit(u)
    hosts = [h.lower() for h in cfg.get("limits.ad_url_hosts", ["grapplelabs.co.uk", "www.grapplelabs.co.uk"])]
    if parts.scheme != "https" or (parts.hostname or "").lower() not in hosts or len(u) > 200 or " " in u:
        raise ChangeError(f"landing page must be an https link on {', '.join(hosts)} (limits.ad_url_hosts), got {u!r}")
    return u


def _name(v) -> str:
    t = " ".join(str(v or "").split())
    if not t or len(t) > 60 or not re.fullmatch(r"[\w\s'&+.()-]+", t):
        raise ChangeError(f"name {v!r} isn't allowed (letters, numbers and spaces, up to 60 characters)")
    return t


# ---- what the account looks like now ---------------------------------------------
def _campaign_now(campaign_id: str) -> dict:
    rows = ads.query("SELECT campaign.id, campaign.name, campaign.status, campaign.bidding_strategy_type, "
                     "campaign.target_spend.cpc_bid_ceiling_micros, campaign_budget.id, "
                     "campaign_budget.amount_micros, campaign_budget.explicitly_shared, "
                     "campaign.geo_target_type_setting.positive_geo_target_type "
                     f"FROM campaign WHERE campaign.id = {campaign_id}", who="change-check")
    if not rows:
        raise ChangeError(f"campaign {campaign_id} not found")
    r = rows[0]
    return {"name": get(r, "campaign.name", ""), "status": get(r, "campaign.status", ""),
            "bidding": get(r, "campaign.bidding_strategy_type", ""),
            "cpc_cap": round(gbp(num(r, "campaign.target_spend.cpc_bid_ceiling_micros")), 2),
            "budget_id": str(get(r, "campaign_budget.id", "")),
            "budget": round(gbp(num(r, "campaign_budget.amount_micros")), 2),
            "budget_shared": bool(get(r, "campaign_budget.explicitly_shared", False)),
            "geo_type": get(r, "campaign.geo_target_type_setting.positive_geo_target_type", "")}


def _keyword_now(ad_group_id: str, criterion_id: str) -> dict:
    rows = ads.query("SELECT ad_group.name, campaign.name, ad_group_criterion.keyword.text, "
                     "ad_group_criterion.keyword.match_type, ad_group_criterion.status FROM ad_group_criterion "
                     f"WHERE ad_group.id = {ad_group_id} AND ad_group_criterion.criterion_id = {criterion_id}",
                     who="change-check")
    if not rows:
        raise ChangeError(f"keyword {ad_group_id}~{criterion_id} not found")
    r = rows[0]
    return {"text": get(r, "ad_group_criterion.keyword.text", ""),
            "match": get(r, "ad_group_criterion.keyword.match_type", ""),
            "status": get(r, "ad_group_criterion.status", ""), "ad_group": get(r, "ad_group.name", ""),
            "campaign": get(r, "campaign.name", "")}


def _ad_group_now(ad_group_id: str) -> dict:
    rows = ads.query("SELECT ad_group.name, ad_group.status, campaign.name FROM ad_group "
                     f"WHERE ad_group.id = {ad_group_id}", who="change-check")
    if not rows:
        raise ChangeError(f"ad group {ad_group_id} not found")
    return {"ad_group": get(rows[0], "ad_group.name", ""), "campaign": get(rows[0], "campaign.name", ""),
            "status": get(rows[0], "ad_group.status", "")}


def _ad_now(ad_id: str) -> dict:
    rows = ads.query("SELECT ad_group_ad.ad.id, ad_group_ad.ad.final_urls, ad_group_ad.status, ad_group.name, "
                     f"campaign.name FROM ad_group_ad WHERE ad_group_ad.ad.id = {ad_id}", who="change-check")
    if not rows:
        raise ChangeError(f"ad {ad_id} not found")
    r = rows[0]
    urls = get(r, "ad_group_ad.ad.final_urls", []) or []
    return {"url": urls[0] if urls else "", "urls": len(urls), "status": get(r, "ad_group_ad.status", ""),
            "ad_group": get(r, "ad_group.name", ""), "campaign": get(r, "campaign.name", "")}


def _goal_now(campaign_id: str, category: str, origin: str) -> dict:
    camp = _campaign_now(campaign_id)
    rows = ads.query("SELECT campaign_conversion_goal.biddable FROM campaign_conversion_goal "
                     f"WHERE campaign.id = {campaign_id} AND campaign_conversion_goal.category = '{category}' "
                     f"AND campaign_conversion_goal.origin = '{origin}'", who="change-check")
    if not rows:
        raise ChangeError(f"{camp['name']} has no {category} / {origin} goal")
    return {"name": camp["name"], "biddable": bool(get(rows[0], "campaign_conversion_goal.biddable", False))}


def _conversions_now() -> dict:
    rows = ads.query("SELECT conversion_action.name, conversion_action.status FROM conversion_action "
                     "WHERE conversion_action.status != 'REMOVED'", who="change-check")
    return {"names": sorted(get(r, "conversion_action.name", "") for r in rows)}


def _ad_text_now(ad_id: str) -> dict:
    rows = ads.query("SELECT ad_group_ad.ad.responsive_search_ad.headlines, "
                     "ad_group_ad.ad.responsive_search_ad.descriptions, ad_group.name, campaign.name "
                     f"FROM ad_group_ad WHERE ad_group_ad.ad.id = {ad_id}", who="change-check")
    if not rows:
        raise ChangeError(f"ad {ad_id} not found")
    r = rows[0]
    rsa = get(r, "ad_group_ad.ad.responsive_search_ad", {}) or {}
    return {"headlines": [h.get("text", "") for h in rsa.get("headlines", [])],
            "descriptions": [d.get("text", "") for d in rsa.get("descriptions", [])],
            "pinned": any(h.get("pinned_field") for h in rsa.get("headlines", []) + rsa.get("descriptions", [])),
            "ad_group": get(r, "ad_group.name", ""), "campaign": get(r, "campaign.name", "")}


def _assets_now(campaign_id: str) -> dict:
    camp = _campaign_now(campaign_id)
    rows = ads.query("SELECT campaign.id, asset.id, campaign_asset.field_type, campaign_asset.status, asset.name, "
                     "asset.callout_asset.callout_text, asset.sitelink_asset.link_text, "
                     "asset.structured_snippet_asset.header, asset.structured_snippet_asset.values "
                     f"FROM campaign_asset WHERE campaign.id = {campaign_id} AND campaign_asset.status != 'REMOVED' "
                     "AND campaign_asset.field_type IN ('CALLOUT', 'SITELINK', 'STRUCTURED_SNIPPET', 'AD_IMAGE')",
                     who="change-check")
    linked = {}
    for r in rows:
        text = (get(r, "asset.callout_asset.callout_text") or get(r, "asset.sitelink_asset.link_text")
                or (get(r, "asset.name") if get(r, "campaign_asset.field_type") == "AD_IMAGE" else None)
                or ((get(r, "asset.structured_snippet_asset.header") or "") + ": "
                    + ", ".join(get(r, "asset.structured_snippet_asset.values", []) or [])))
        linked[f"{get(r, 'asset.id')}~{get(r, 'campaign_asset.field_type')}"] = text
    auto = ads.query("SELECT campaign.id, campaign.asset_automation_settings FROM campaign "
                     f"WHERE campaign.id = {campaign_id}", who="change-check")
    settings = get(auto[0], "campaign.asset_automation_settings", []) if auto else []
    return {**camp, "linked": linked,
            "auto_text": sorted(f"{x.get('asset_automation_type')}={x.get('asset_automation_status')}"
                                for x in settings or [] if "TEXT" in str(x.get("asset_automation_type")))}


def snapshot(kind: str, p: dict) -> dict:
    if kind == "set_ad_text":
        return _ad_text_now(p["ad_id"])
    if kind in ("stop_auto_text", "add_callout", "add_snippet", "add_sitelink", "remove_campaign_asset", "add_image"):
        return _assets_now(p["campaign_id"])
    if kind == "set_campaign_goal":
        return _goal_now(p["campaign_id"], p["category"], p["origin"])
    if kind == "add_booking_conversion":
        return _conversions_now()
    if "ad_id" in p:
        return _ad_now(p["ad_id"])
    if "campaign_id" in p:
        return _campaign_now(p["campaign_id"])
    if "criterion_id" in p:
        return _keyword_now(p["ad_group_id"], p["criterion_id"])
    return _ad_group_now(p["ad_group_id"])


# The fields that must not have changed between proposal and approval
WATCH = {"set_budget": ("budget", "budget_id"), "set_cpc_cap": ("cpc_cap", "bidding"),
         "pause_campaign": ("status",), "enable_campaign": ("status",),
         "pause_keyword": ("status", "text"), "enable_keyword": ("status", "text"),
         "set_location_mode": ("geo_type",), "set_ad_url": ("url",), "use_max_clicks": ("bidding",),
         "use_max_conversions": ("bidding",), "set_campaign_goal": ("biddable",), "add_booking_conversion": ("names",),
         "set_ad_text": ("headlines", "descriptions"), "stop_auto_text": ("auto_text",)}

NICE_MODE = {"PRESENCE": "people in the area", "PRESENCE_OR_INTEREST": "people in, or interested in, the area"}
NICE_BIDDING = {"TARGET_SPEND": "Maximise clicks", "MAXIMIZE_CLICKS": "Maximise clicks",
                "MAXIMIZE_CONVERSIONS": "Maximise conversions"}


def describe(kind: str, p: dict, before: dict) -> str:
    camp = before.get("name") or before.get("campaign", "")
    if kind == "add_negative":
        return f"Add negative keyword “{p['text']}” ({p['match'].lower()} match) to {camp}"
    if kind == "add_keyword":
        return f"Add keyword “{p['text']}” ({p['match'].lower()} match) to {camp} › {before.get('ad_group', '')}"
    if kind in ("pause_keyword", "enable_keyword"):
        verb = "Pause" if kind == "pause_keyword" else "Re-enable"
        return f"{verb} keyword “{before.get('text', '')}” ({str(before.get('match', '')).lower()}) in {camp}"
    if kind == "set_budget":
        return f"{camp}: daily budget £{before.get('budget', 0):.2f} → £{p['daily_gbp']:.2f}"
    if kind == "set_cpc_cap":
        old = f"£{before['cpc_cap']:.2f}" if before.get("cpc_cap") else "none"
        return f"{camp}: max CPC {old} → £{p['max_cpc_gbp']:.2f}"
    if kind == "set_location_mode":
        return (f"{camp}: show ads to {NICE_MODE.get(p['mode'], p['mode'])} "
                f"(now: {NICE_MODE.get(before.get('geo_type'), before.get('geo_type') or '?')})")
    if kind == "set_ad_url":
        return f"Ad in {camp} › {before.get('ad_group', '')}: landing page {before.get('url') or '?'} → {p['url']}"
    if kind == "use_max_clicks":
        now = NICE_BIDDING.get(before.get("bidding"), before.get("bidding"))
        return f"{camp}: bidding {now} → Maximise clicks, max CPC £{p['max_cpc_gbp']:.2f}"
    if kind == "use_max_conversions":
        now = NICE_BIDDING.get(before.get("bidding"), before.get("bidding"))
        return f"{camp}: bidding {now} → Maximise conversions"
    if kind == "set_campaign_goal":
        goal = f"{p['category'].replace('_', ' ').lower()} ({p['origin'].replace('_', ' ').lower()})"
        return (f"{camp}: {'bid for' if p['biddable'] else 'stop bidding for'} the “{goal}” goal")
    if kind == "add_booking_conversion":
        return f"Create conversion action “{p['name']}” (website, book appointment, one per click, primary)"
    if kind == "set_ad_text":
        return (f"Rewrite the ad in {camp} › {before.get('ad_group', '')}:\n"
                + "Headlines:\n" + "\n".join(f"  {n}. {h}" for n, h in enumerate(p["headlines"], 1))
                + "\nDescriptions:\n" + "\n".join(f"  {n}. {d}" for n, d in enumerate(p["descriptions"], 1)))
    if kind == "stop_auto_text":
        return f"{camp}: stop Google writing its own headlines and descriptions"
    if kind == "add_callout":
        return f"{camp}: add callout “{p['text']}”"
    if kind == "add_snippet":
        return f"{camp}: add snippet {p['header']}: {', '.join(p['values'])}"
    if kind == "add_sitelink":
        return f"{camp}: add sitelink “{p['link_text']}” → {p['url']} ({p['line1']} / {p['line2']})"
    if kind == "add_image":
        return f"{camp}: add {p['shape']} image {p['file']}"
    if kind == "remove_campaign_asset":
        what = before.get("linked", {}).get(f"{p['asset_id']}~{p['field_type']}", p["asset_id"])
        return f"{camp}: remove {p['field_type'].replace('_', ' ').lower()} “{what}”"
    return f"{'Pause' if kind == 'pause_campaign' else 'Re-enable'} campaign {camp}"


def propose(cfg: Config, kind: str, params: dict, reason: str = "", source: str = "manual") -> Proposal:
    p = check(kind, params, cfg)
    before = snapshot(kind, p)
    if kind == "set_budget" and before.get("budget_shared"):
        raise ChangeError(f"{before['name']} uses a shared budget: change it in the Google Ads app")
    if kind == "set_cpc_cap" and before.get("bidding") not in ("TARGET_SPEND", "MAXIMIZE_CLICKS"):
        raise ChangeError(f"{before['name']} isn't on Maximise clicks ({before.get('bidding')}), so it has no max CPC")
    if kind == "pause_campaign" and before.get("status") != "ENABLED":
        raise ChangeError(f"{before['name']} isn't running ({before.get('status')})")
    if kind == "enable_campaign" and before.get("status") != "PAUSED":
        raise ChangeError(f"{before['name']} isn't paused ({before.get('status')})")
    if kind == "pause_keyword" and before.get("status") != "ENABLED":
        raise ChangeError(f"keyword “{before.get('text')}” isn't active ({before.get('status')})")
    if kind == "enable_keyword" and before.get("status") != "PAUSED":
        raise ChangeError(f"keyword “{before.get('text')}” isn't paused ({before.get('status')})")
    if kind == "set_location_mode" and before.get("geo_type") == p["mode"]:
        raise ChangeError(f"{before['name']} already shows ads to {NICE_MODE[p['mode']]}")
    if kind == "set_ad_url":
        if before.get("url") == p["url"]:
            raise ChangeError("that ad already lands on that page")
        if before.get("urls", 0) > 1:
            raise ChangeError("that ad has more than one landing page: change it in the Google Ads app")
    if kind == "use_max_clicks" and before.get("bidding") in ("TARGET_SPEND", "MAXIMIZE_CLICKS"):
        raise ChangeError(f"{before['name']} is already on Maximise clicks: use set_cpc_cap to change the max CPC")
    if kind == "use_max_conversions" and before.get("bidding") == "MAXIMIZE_CONVERSIONS":
        raise ChangeError(f"{before['name']} is already on Maximise conversions")
    if kind == "set_campaign_goal" and before.get("biddable") == p["biddable"]:
        raise ChangeError("that goal is already set that way")
    if kind == "add_booking_conversion" and p["name"] in before.get("names", []):
        raise ChangeError(f"a conversion action called “{p['name']}” already exists")
    if kind == "set_ad_text" and before.get("pinned"):
        raise ChangeError("that ad has pinned lines: change it in the Google Ads app")
    if kind == "stop_auto_text" and before.get("auto_text") and all(x.endswith("OPTED_OUT") for x in before["auto_text"]):
        raise ChangeError(f"{before['name']} already has Google's own text switched off")
    texts = {t.lower() for t in before.get("linked", {}).values()}
    if kind == "add_callout" and p["text"].lower() in texts:
        raise ChangeError(f"callout “{p['text']}” is already there")
    if kind == "add_image" and p["file"].lower() in texts:
        raise ChangeError(f"image {p['file']} is already on the campaign")
    if kind == "add_sitelink" and p["link_text"].lower() in texts:
        raise ChangeError(f"sitelink “{p['link_text']}” is already there")
    if kind == "remove_campaign_asset" and f"{p['asset_id']}~{p['field_type']}" not in before.get("linked", {}):
        raise ChangeError("that asset isn't on the campaign")
    prop = Proposal(id=secrets.token_hex(4), kind=kind, params=p, reason=str(reason)[:400], source=source,
                    created=datetime.now().isoformat(timespec="seconds"), before=before,
                    label=describe(kind, p, before))
    save(prop)
    return prop


# ---- applying ------------------------------------------------------------------------
def _operations(kind: str, p: dict, before: dict) -> list:
    from google.api_core import protobuf_helpers

    c = ads.client()
    cid = ads.customer_id()
    mo = c.get_type("MutateOperation")

    def mask(op, resource):
        c.copy_from(op.update_mask, protobuf_helpers.field_mask(None, type(resource).pb(resource)))

    if kind == "add_negative":
        op = c.get_type("CampaignCriterionOperation")
        cc = op.create
        cc.campaign = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        cc.negative = True
        cc.keyword.text = p["text"]
        cc.keyword.match_type = getattr(c.enums.KeywordMatchTypeEnum, p["match"])
        c.copy_from(mo.campaign_criterion_operation, op)
    elif kind == "add_keyword":
        op = c.get_type("AdGroupCriterionOperation")
        agc = op.create
        agc.ad_group = c.get_service("AdGroupService").ad_group_path(cid, p["ad_group_id"])
        agc.status = c.enums.AdGroupCriterionStatusEnum.ENABLED
        agc.keyword.text = p["text"]
        agc.keyword.match_type = getattr(c.enums.KeywordMatchTypeEnum, p["match"])
        c.copy_from(mo.ad_group_criterion_operation, op)
    elif kind in ("pause_keyword", "enable_keyword"):
        op = c.get_type("AdGroupCriterionOperation")
        agc = op.update
        agc.resource_name = c.get_service("AdGroupCriterionService").ad_group_criterion_path(
            cid, p["ad_group_id"], p["criterion_id"])
        agc.status = (c.enums.AdGroupCriterionStatusEnum.PAUSED if kind == "pause_keyword"
                      else c.enums.AdGroupCriterionStatusEnum.ENABLED)
        mask(op, agc)
        c.copy_from(mo.ad_group_criterion_operation, op)
    elif kind == "set_budget":
        op = c.get_type("CampaignBudgetOperation")
        b = op.update
        b.resource_name = c.get_service("CampaignBudgetService").campaign_budget_path(cid, before["budget_id"])
        b.amount_micros = int(round(p["daily_gbp"] * 1_000_000))
        mask(op, b)
        c.copy_from(mo.campaign_budget_operation, op)
    elif kind == "set_cpc_cap":
        op = c.get_type("CampaignOperation")
        camp = op.update
        camp.resource_name = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        camp.target_spend.cpc_bid_ceiling_micros = int(round(p["max_cpc_gbp"] * 1_000_000))
        mask(op, camp)
        c.copy_from(mo.campaign_operation, op)
    elif kind in ("pause_campaign", "enable_campaign"):
        op = c.get_type("CampaignOperation")
        camp = op.update
        camp.resource_name = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        camp.status = (c.enums.CampaignStatusEnum.PAUSED if kind == "pause_campaign"
                       else c.enums.CampaignStatusEnum.ENABLED)
        mask(op, camp)
        c.copy_from(mo.campaign_operation, op)
    elif kind == "set_location_mode":
        op = c.get_type("CampaignOperation")
        camp = op.update
        camp.resource_name = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        camp.geo_target_type_setting.positive_geo_target_type = getattr(
            c.enums.PositiveGeoTargetTypeEnum, p["mode"])
        mask(op, camp)
        c.copy_from(mo.campaign_operation, op)
    elif kind == "set_ad_url":
        op = c.get_type("AdOperation")
        ad = op.update
        ad.resource_name = c.get_service("AdService").ad_path(cid, p["ad_id"])
        ad.final_urls.append(p["url"])
        mask(op, ad)
        c.copy_from(mo.ad_operation, op)
    elif kind == "use_max_clicks":
        op = c.get_type("CampaignOperation")
        camp = op.update
        camp.resource_name = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        camp.target_spend.cpc_bid_ceiling_micros = int(round(p["max_cpc_gbp"] * 1_000_000))
        mask(op, camp)
        c.copy_from(mo.campaign_operation, op)
    elif kind == "use_max_conversions":
        op = c.get_type("CampaignOperation")
        camp = op.update
        camp.resource_name = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        camp.maximize_conversions.target_cpa_micros = 0      # no target CPA
        op.update_mask.paths.append("maximize_conversions.target_cpa_micros")
        c.copy_from(mo.campaign_operation, op)
    elif kind == "set_campaign_goal":
        op = c.get_type("CampaignConversionGoalOperation")
        g = op.update
        g.resource_name = c.get_service("CampaignConversionGoalService").campaign_conversion_goal_path(
            cid, p["campaign_id"], p["category"], p["origin"])
        g.biddable = p["biddable"]
        op.update_mask.paths.append("biddable")                # false is a default value, so name it
        c.copy_from(mo.campaign_conversion_goal_operation, op)
    elif kind == "add_booking_conversion":
        op = c.get_type("ConversionActionOperation")
        ca = op.create
        ca.name = p["name"]
        ca.type_ = c.enums.ConversionActionTypeEnum.WEBPAGE
        ca.category = c.enums.ConversionActionCategoryEnum.BOOK_APPOINTMENT
        ca.status = c.enums.ConversionActionStatusEnum.ENABLED
        ca.counting_type = c.enums.ConversionActionCountingTypeEnum.ONE_PER_CLICK
        ca.click_through_lookback_window_days = 30
        ca.primary_for_goal = True
        ca.value_settings.default_value = 0
        ca.value_settings.always_use_default_value = True
        c.copy_from(mo.conversion_action_operation, op)
    elif kind == "set_ad_text":
        op = c.get_type("AdOperation")
        ad = op.update
        ad.resource_name = c.get_service("AdService").ad_path(cid, p["ad_id"])
        for h in p["headlines"]:
            a = c.get_type("AdTextAsset")
            a.text = h
            ad.responsive_search_ad.headlines.append(a)
        for d in p["descriptions"]:
            a = c.get_type("AdTextAsset")
            a.text = d
            ad.responsive_search_ad.descriptions.append(a)
        op.update_mask.paths.extend(["responsive_search_ad.headlines", "responsive_search_ad.descriptions"])
        c.copy_from(mo.ad_operation, op)
    elif kind == "stop_auto_text":
        op = c.get_type("CampaignOperation")
        camp = op.update
        camp.resource_name = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        for t in ("TEXT_ASSET_AUTOMATION", "FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION"):
            s = c.get_type("Campaign").AssetAutomationSetting()
            s.asset_automation_type = getattr(c.enums.AssetAutomationTypeEnum, t)
            s.asset_automation_status = c.enums.AssetAutomationStatusEnum.OPTED_OUT
            camp.asset_automation_settings.append(s)
        op.update_mask.paths.append("asset_automation_settings")
        c.copy_from(mo.campaign_operation, op)
    elif kind in ("add_callout", "add_snippet", "add_sitelink", "add_image"):
        # Create the asset with a temporary id and link it to the campaign in the same request.
        temp = c.get_service("AssetService").asset_path(cid, "-1")
        aop = c.get_type("AssetOperation")
        asset = aop.create
        asset.resource_name = temp
        if kind == "add_callout":
            asset.callout_asset.callout_text = p["text"]
            field = c.enums.AssetFieldTypeEnum.CALLOUT
        elif kind == "add_snippet":
            asset.structured_snippet_asset.header = p["header"]
            asset.structured_snippet_asset.values.extend(p["values"])
            field = c.enums.AssetFieldTypeEnum.STRUCTURED_SNIPPET
        elif kind == "add_image":
            asset.name = p["file"]
            asset.type_ = c.enums.AssetTypeEnum.IMAGE
            asset.image_asset.data = (IMAGES / p["file"]).read_bytes()
            field = c.enums.AssetFieldTypeEnum.AD_IMAGE
        else:
            asset.sitelink_asset.link_text = p["link_text"]
            asset.sitelink_asset.description1 = p["line1"]
            asset.sitelink_asset.description2 = p["line2"]
            asset.final_urls.append(p["url"])
            field = c.enums.AssetFieldTypeEnum.SITELINK
        c.copy_from(mo.asset_operation, aop)
        link = c.get_type("MutateOperation")
        cop = c.get_type("CampaignAssetOperation")
        cop.create.asset = temp
        cop.create.campaign = c.get_service("CampaignService").campaign_path(cid, p["campaign_id"])
        cop.create.field_type = field
        c.copy_from(link.campaign_asset_operation, cop)
        return [mo, link]
    elif kind == "remove_campaign_asset":
        cop = c.get_type("CampaignAssetOperation")
        cop.remove = c.get_service("CampaignAssetService").campaign_asset_path(
            cid, p["campaign_id"], p["asset_id"], p["field_type"])
        c.copy_from(mo.campaign_asset_operation, cop)
    else:
        raise ChangeError(f"unknown change {kind!r}")
    return [mo]


def apply(cfg: Config, pid: str, who: str) -> Proposal:
    """Run an approved proposal. The caller has already checked that `who` may approve."""
    p = load(pid)
    if not p:
        raise ChangeError("that proposal no longer exists")
    if p.status != "pending":
        raise ChangeError(f"already {p.status}")
    p.decided_by = who
    try:
        params = check(p.kind, p.params, cfg)           # limits may have changed since
        now = snapshot(p.kind, params)
        changed = [f for f in WATCH.get(p.kind, ()) if now.get(f) != p.before.get(f)]
        if changed:
            p.status, p.result = "stale", f"the account changed since this was proposed ({', '.join(changed)})"
            save(p)
            return p
        ops = _operations(p.kind, params, now)
        ads.mutate(ops, validate_only=True, summary=p.label)
        ads.mutate(_operations(p.kind, params, now), validate_only=False, summary=p.label)
        p.status, p.result = "applied", "done"
    except (ads.AdsError, ChangeError) as e:
        p.status, p.result = "failed", str(e)
    save(p)
    return p


def reject(pid: str, who: str) -> Proposal | None:
    p = load(pid)
    if p and p.status == "pending":
        p.status, p.decided_by = "rejected", who
        save(p)
    return p


def undo_of(p: Proposal) -> tuple[str, dict] | None:
    """The change that reverses an applied proposal, if there is a simple one."""
    b = p.before
    if p.kind == "set_budget" and b.get("budget"):
        return "set_budget", {"campaign_id": p.params["campaign_id"], "daily_gbp": b["budget"]}
    if p.kind == "set_cpc_cap" and b.get("cpc_cap"):
        return "set_cpc_cap", {"campaign_id": p.params["campaign_id"], "max_cpc_gbp": b["cpc_cap"]}
    if p.kind == "pause_campaign":
        return "enable_campaign", {"campaign_id": p.params["campaign_id"]}
    if p.kind == "enable_campaign":
        return "pause_campaign", {"campaign_id": p.params["campaign_id"]}
    if p.kind == "pause_keyword":
        return "enable_keyword", dict(p.params)
    if p.kind == "enable_keyword":
        return "pause_keyword", dict(p.params)
    if p.kind == "set_location_mode" and b.get("geo_type") in MODES:
        return "set_location_mode", {"campaign_id": p.params["campaign_id"], "mode": b["geo_type"]}
    if p.kind == "set_ad_url" and b.get("url"):
        return "set_ad_url", {"ad_id": p.params["ad_id"], "url": b["url"]}
    if p.kind == "use_max_clicks" and b.get("bidding") == "MAXIMIZE_CONVERSIONS":
        return "use_max_conversions", {"campaign_id": p.params["campaign_id"]}
    if p.kind == "use_max_conversions" and b.get("bidding") in ("TARGET_SPEND", "MAXIMIZE_CLICKS") and b.get("cpc_cap"):
        return "use_max_clicks", {"campaign_id": p.params["campaign_id"], "max_cpc_gbp": b["cpc_cap"]}
    if p.kind == "set_campaign_goal":
        return "set_campaign_goal", {**p.params, "biddable": not p.params["biddable"]}
    if p.kind == "set_ad_text" and len(b.get("headlines", [])) >= 3 and len(b.get("descriptions", [])) >= 2:
        return "set_ad_text", {"ad_id": p.params["ad_id"], "headlines": b["headlines"], "descriptions": b["descriptions"]}
    return None


def from_claude(cfg: Config, items: list, source: str) -> tuple[list[Proposal], list[str]]:
    """Turn Claude's suggested changes into proposals; anything invalid is reported, not proposed."""
    made, dropped = [], []
    for it in (items or [])[: int(cfg.get("limits.max_proposals", 12))]:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind", ""))
        try:
            made.append(propose(cfg, kind, dict(it.get("params") or {}), str(it.get("reason", "")), source))
        except (ChangeError, ads.AdsError) as e:
            dropped.append(f"{kind}: {e}")
    return made, dropped
