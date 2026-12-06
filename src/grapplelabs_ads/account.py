"""Read the account: the GAQL behind /status, /week, /terms and /tracking.

Everything here goes through ads.query(), so it can only read.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from . import ads
from .ads import gbp, get, num


def query(gaql: str) -> list[dict]:
    return ads.query(gaql)


def between(start: date, end: date) -> str:
    return f"segments.date BETWEEN '{start:%Y-%m-%d}' AND '{end:%Y-%m-%d}'"


def last_days(days: int, today: date) -> tuple[date, date]:
    """The `days` full days before today (today's numbers are still coming in)."""
    return today - timedelta(days=days), today - timedelta(days=1)


@dataclass
class Stats:
    cost: float = 0.0          # £
    clicks: float = 0.0
    impressions: float = 0.0
    conversions: float = 0.0

    def add(self, row: dict) -> None:
        self.cost += gbp(num(row, "metrics.cost_micros"))
        self.clicks += num(row, "metrics.clicks")
        self.impressions += num(row, "metrics.impressions")
        self.conversions += num(row, "metrics.conversions")

    @property
    def cpc(self) -> float | None:
        return self.cost / self.clicks if self.clicks else None

    @property
    def ctr(self) -> float | None:
        return self.clicks / self.impressions if self.impressions else None

    @property
    def per_conversion(self) -> float | None:
        return self.cost / self.conversions if self.conversions else None


@dataclass
class Campaign:
    id: str
    name: str
    status: str
    channel: str = ""
    bidding: str = ""
    cpc_cap: float | None = None        # £, Maximise clicks ceiling
    budget: float | None = None         # £ a day
    budget_id: str = ""
    budget_shared: bool = False
    geo_type: str = ""                  # PRESENCE / PRESENCE_OR_INTEREST
    stats: Stats = field(default_factory=Stats)
    locations: list[str] = field(default_factory=list)
    schedule: list[str] = field(default_factory=list)
    group: str = "Adults"


def customer() -> dict:
    rows = query("SELECT customer.id, customer.descriptive_name, customer.currency_code, customer.time_zone, "
                 "customer.auto_tagging_enabled, customer.conversion_tracking_setting.conversion_tracking_status "
                 "FROM customer")
    r = rows[0] if rows else {}
    return {"id": get(r, "customer.id", ""), "name": get(r, "customer.descriptive_name", ""),
            "currency": get(r, "customer.currency_code", ""), "time_zone": get(r, "customer.time_zone", ""),
            "auto_tagging": bool(get(r, "customer.auto_tagging_enabled", False)),
            "conversion_tracking": get(r, "customer.conversion_tracking_setting.conversion_tracking_status",
                                       "UNKNOWN")}


def group_of(name: str, groups: dict | None) -> str:
    """Adults or Kids (or whatever config's campaign_groups says) for a campaign name."""
    for g, names in (groups or {}).items():
        if any(n.lower() in name.lower() for n in names or []):
            return g
    return "Kids" if any(w in name.lower() for w in ("kid", "junior", "child", "teen", "youth")) else "Adults"


def campaigns(start: date, end: date, groups: dict | None = None, with_targeting: bool = True) -> list[Campaign]:
    out: dict[str, Campaign] = {}
    for r in query("SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
                   "campaign.bidding_strategy_type, campaign.target_spend.cpc_bid_ceiling_micros, "
                   "campaign.geo_target_type_setting.positive_geo_target_type, campaign_budget.id, "
                   "campaign_budget.amount_micros, campaign_budget.explicitly_shared "
                   "FROM campaign WHERE campaign.status != 'REMOVED'"):
        cid = str(get(r, "campaign.id"))
        cap = num(r, "campaign.target_spend.cpc_bid_ceiling_micros")
        out[cid] = Campaign(
            id=cid, name=get(r, "campaign.name", ""), status=get(r, "campaign.status", ""),
            channel=get(r, "campaign.advertising_channel_type", ""),
            bidding=get(r, "campaign.bidding_strategy_type", ""),
            cpc_cap=gbp(cap) if cap else None,
            budget=gbp(num(r, "campaign_budget.amount_micros")) or None,
            budget_id=str(get(r, "campaign_budget.id", "")),
            budget_shared=bool(get(r, "campaign_budget.explicitly_shared", False)),
            geo_type=get(r, "campaign.geo_target_type_setting.positive_geo_target_type", ""),
            group=group_of(get(r, "campaign.name", ""), groups))
    for r in query("SELECT campaign.id, metrics.cost_micros, metrics.clicks, metrics.impressions, "
                   f"metrics.conversions FROM campaign WHERE {between(start, end)}"):
        c = out.get(str(get(r, "campaign.id")))
        if c:
            c.stats.add(r)
    if with_targeting and out:
        _targeting(out)
    return sorted(out.values(), key=lambda c: (c.status != "ENABLED", -c.stats.cost, c.name))


DAYS = {"MONDAY": "Mon", "TUESDAY": "Tue", "WEDNESDAY": "Wed", "THURSDAY": "Thu", "FRIDAY": "Fri",
        "SATURDAY": "Sat", "SUNDAY": "Sun"}


def _targeting(by_id: dict[str, Campaign]) -> None:
    rows = query("SELECT campaign.id, campaign_criterion.type, campaign_criterion.negative, "
                 "campaign_criterion.location.geo_target_constant, campaign_criterion.proximity.radius, "
                 "campaign_criterion.proximity.radius_units, campaign_criterion.proximity.address.postal_code, "
                 "campaign_criterion.proximity.address.city_name, campaign_criterion.ad_schedule.day_of_week, "
                 "campaign_criterion.ad_schedule.start_hour, campaign_criterion.ad_schedule.end_hour "
                 "FROM campaign_criterion WHERE campaign_criterion.type IN ('LOCATION', 'PROXIMITY', 'AD_SCHEDULE') "
                 "AND campaign_criterion.status != 'REMOVED'")
    geo = geo_names([get(r, "campaign_criterion.location.geo_target_constant") for r in rows
                     if get(r, "campaign_criterion.location.geo_target_constant")])
    for r in rows:
        c = by_id.get(str(get(r, "campaign.id")))
        if not c:
            continue
        kind = get(r, "campaign_criterion.type")
        neg = "not " if get(r, "campaign_criterion.negative") else ""
        if kind == "LOCATION":
            rn = get(r, "campaign_criterion.location.geo_target_constant")
            c.locations.append(neg + geo.get(rn, rn))
        elif kind == "PROXIMITY":
            where = (get(r, "campaign_criterion.proximity.address.postal_code")
                     or get(r, "campaign_criterion.proximity.address.city_name") or "a point")
            units = "mi" if "MILE" in str(get(r, "campaign_criterion.proximity.radius_units", "")) else "km"
            c.locations.append(f"{neg}{num(r, 'campaign_criterion.proximity.radius'):g} {units} around {where}")
        elif kind == "AD_SCHEDULE":
            d = DAYS.get(get(r, "campaign_criterion.ad_schedule.day_of_week", ""), "?")
            c.schedule.append(f"{d} {int(num(r, 'campaign_criterion.ad_schedule.start_hour')):02d}–"
                              f"{int(num(r, 'campaign_criterion.ad_schedule.end_hour')):02d}")


def geo_names(resource_names: list[str]) -> dict[str, str]:
    names = sorted({n for n in resource_names if n and n.startswith("geoTargetConstants/")})
    if not names:
        return {}
    quoted = ", ".join(f"'{n}'" for n in names[:100])
    rows = query("SELECT geo_target_constant.resource_name, geo_target_constant.canonical_name "
                 f"FROM geo_target_constant WHERE geo_target_constant.resource_name IN ({quoted})")
    return {get(r, "geo_target_constant.resource_name"): get(r, "geo_target_constant.canonical_name", "")
            for r in rows}


def daily(start: date, end: date, groups: dict | None = None) -> list[dict]:
    """One row per campaign per day: date, campaign, group, cost, clicks, impressions, conversions."""
    out = []
    for r in query("SELECT campaign.id, campaign.name, segments.date, metrics.cost_micros, metrics.clicks, "
                   f"metrics.impressions, metrics.conversions FROM campaign WHERE {between(start, end)}"):
        out.append({"date": date.fromisoformat(get(r, "segments.date")), "campaign": get(r, "campaign.name", ""),
                    "group": group_of(get(r, "campaign.name", ""), groups),
                    "cost": gbp(num(r, "metrics.cost_micros")), "clicks": num(r, "metrics.clicks"),
                    "impressions": num(r, "metrics.impressions"), "conversions": num(r, "metrics.conversions")})
    return out


def ad_groups() -> list[dict]:
    return [{"id": str(get(r, "ad_group.id")), "name": get(r, "ad_group.name", ""),
             "status": get(r, "ad_group.status", ""), "campaign": get(r, "campaign.name", ""),
             "campaign_id": str(get(r, "campaign.id"))}
            for r in query("SELECT ad_group.id, ad_group.name, ad_group.status, campaign.id, campaign.name "
                           "FROM ad_group WHERE ad_group.status != 'REMOVED' AND campaign.status != 'REMOVED'")]


def keywords(start: date, end: date) -> list[dict]:
    out: dict[tuple[str, str], dict] = {}
    for r in query("SELECT ad_group.id, ad_group.name, campaign.name, ad_group_criterion.criterion_id, "
                   "ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, "
                   "ad_group_criterion.status, ad_group_criterion.negative, "
                   "ad_group_criterion.quality_info.quality_score FROM ad_group_criterion "
                   "WHERE ad_group_criterion.type = 'KEYWORD' AND ad_group_criterion.status != 'REMOVED' "
                   "AND campaign.status != 'REMOVED' AND ad_group.status != 'REMOVED'"):
        key = (str(get(r, "ad_group.id")), str(get(r, "ad_group_criterion.criterion_id")))
        out[key] = {"ad_group_id": key[0], "criterion_id": key[1], "ad_group": get(r, "ad_group.name", ""),
                    "campaign": get(r, "campaign.name", ""), "text": get(r, "ad_group_criterion.keyword.text", ""),
                    "match": get(r, "ad_group_criterion.keyword.match_type", ""),
                    "status": get(r, "ad_group_criterion.status", ""),
                    "negative": bool(get(r, "ad_group_criterion.negative", False)),
                    "quality": get(r, "ad_group_criterion.quality_info.quality_score"), "stats": Stats()}
    for r in query("SELECT ad_group.id, ad_group_criterion.criterion_id, metrics.cost_micros, metrics.clicks, "
                   f"metrics.impressions, metrics.conversions FROM keyword_view WHERE {between(start, end)}"):
        k = out.get((str(get(r, "ad_group.id")), str(get(r, "ad_group_criterion.criterion_id"))))
        if k:
            k["stats"].add(r)
    return sorted(out.values(), key=lambda k: -k["stats"].cost)


def ads_running() -> list[dict]:
    out = []
    for r in query("SELECT campaign.name, ad_group.name, ad_group_ad.ad.id, ad_group_ad.status, ad_group_ad.ad.type, "
                   "ad_group_ad.ad.final_urls, ad_group_ad.ad.responsive_search_ad.headlines, "
                   "ad_group_ad.ad.responsive_search_ad.descriptions, ad_group_ad.policy_summary.approval_status "
                   "FROM ad_group_ad WHERE ad_group_ad.status != 'REMOVED' AND campaign.status != 'REMOVED'"):
        rsa = get(r, "ad_group_ad.ad.responsive_search_ad", {}) or {}
        out.append({"campaign": get(r, "campaign.name", ""), "ad_group": get(r, "ad_group.name", ""),
                    "status": get(r, "ad_group_ad.status", ""), "type": get(r, "ad_group_ad.ad.type", ""),
                    "approval": get(r, "ad_group_ad.policy_summary.approval_status", ""),
                    "final_urls": get(r, "ad_group_ad.ad.final_urls", []) or [],
                    "headlines": [h.get("text", "") for h in rsa.get("headlines", [])],
                    "descriptions": [d.get("text", "") for d in rsa.get("descriptions", [])]})
    return out


def search_terms(start: date, end: date, limit: int = 60) -> list[dict]:
    rows = query("SELECT search_term_view.search_term, search_term_view.status, campaign.id, campaign.name, "
                 "ad_group.name, metrics.cost_micros, metrics.clicks, metrics.impressions, metrics.conversions "
                 f"FROM search_term_view WHERE {between(start, end)} ORDER BY metrics.cost_micros DESC LIMIT {limit}")
    out = []
    for r in rows:
        s = Stats()
        s.add(r)
        out.append({"term": get(r, "search_term_view.search_term", ""), "status": get(r, "search_term_view.status", ""),
                    "campaign_id": str(get(r, "campaign.id")), "campaign": get(r, "campaign.name", ""),
                    "ad_group": get(r, "ad_group.name", ""), "stats": s})
    return out


def by_hour(start: date, end: date) -> list[dict]:
    return [{"day": DAYS.get(get(r, "segments.day_of_week", ""), "?"), "hour": int(num(r, "segments.hour")),
             "cost": gbp(num(r, "metrics.cost_micros")), "clicks": num(r, "metrics.clicks"),
             "conversions": num(r, "metrics.conversions")}
            for r in query("SELECT segments.day_of_week, segments.hour, metrics.cost_micros, metrics.clicks, "
                           f"metrics.conversions FROM campaign WHERE {between(start, end)}")]


def locations_performance(start: date, end: date) -> list[dict]:
    rows = query("SELECT segments.geo_target_most_specific_location, metrics.cost_micros, metrics.clicks, "
                 f"metrics.conversions FROM user_location_view WHERE {between(start, end)}")
    names = geo_names([get(r, "segments.geo_target_most_specific_location") for r in rows])
    agg: dict[str, Stats] = {}
    for r in rows:
        rn = get(r, "segments.geo_target_most_specific_location", "?")
        agg.setdefault(names.get(rn, rn), Stats()).add(r)
    return sorted(({"place": k, "stats": v} for k, v in agg.items()), key=lambda x: -x["stats"].cost)


def conversion_actions() -> list[dict]:
    return [{"id": str(get(r, "conversion_action.id")), "name": get(r, "conversion_action.name", ""),
             "status": get(r, "conversion_action.status", ""), "type": get(r, "conversion_action.type", ""),
             "category": get(r, "conversion_action.category", ""),
             "counting": get(r, "conversion_action.counting_type", ""),
             "primary": bool(get(r, "conversion_action.primary_for_goal", False)),
             "in_conversions": bool(get(r, "conversion_action.include_in_conversions_metric", False))}
            for r in query("SELECT conversion_action.id, conversion_action.name, conversion_action.status, "
                           "conversion_action.type, conversion_action.category, conversion_action.counting_type, "
                           "conversion_action.primary_for_goal, conversion_action.include_in_conversions_metric "
                           "FROM conversion_action WHERE conversion_action.status != 'REMOVED'")]


def conversions_by_action(start: date, end: date) -> dict[str, tuple[float, float]]:
    """conversion action name -> (conversions, all_conversions)."""
    out: dict[str, tuple[float, float]] = {}
    for r in query("SELECT segments.conversion_action_name, metrics.conversions, metrics.all_conversions "
                   f"FROM customer WHERE {between(start, end)}"):
        name = get(r, "segments.conversion_action_name", "?")
        c, a = out.get(name, (0.0, 0.0))
        out[name] = (c + num(r, "metrics.conversions"), a + num(r, "metrics.all_conversions"))
    return out
