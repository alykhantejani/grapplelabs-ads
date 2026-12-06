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
}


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
            out[k] = _text(v)
        elif k == "match":
            m = str(v).upper()
            if m not in MATCH:
                raise ChangeError(f"match must be one of {', '.join(MATCH)}")
            out[k] = m
        elif k == "daily_gbp":
            out[k] = _money(v, "daily budget", float(cfg.get("limits.max_daily_budget_gbp", 20)))
        elif k == "max_cpc_gbp":
            out[k] = _money(v, "max CPC", float(cfg.get("limits.max_cpc_gbp", 4)))
    return out


# ---- what the account looks like now ---------------------------------------------
def _campaign_now(campaign_id: str) -> dict:
    rows = ads.query("SELECT campaign.id, campaign.name, campaign.status, campaign.bidding_strategy_type, "
                     "campaign.target_spend.cpc_bid_ceiling_micros, campaign_budget.id, "
                     "campaign_budget.amount_micros, campaign_budget.explicitly_shared "
                     f"FROM campaign WHERE campaign.id = {campaign_id}", who="change-check")
    if not rows:
        raise ChangeError(f"campaign {campaign_id} not found")
    r = rows[0]
    return {"name": get(r, "campaign.name", ""), "status": get(r, "campaign.status", ""),
            "bidding": get(r, "campaign.bidding_strategy_type", ""),
            "cpc_cap": round(gbp(num(r, "campaign.target_spend.cpc_bid_ceiling_micros")), 2),
            "budget_id": str(get(r, "campaign_budget.id", "")),
            "budget": round(gbp(num(r, "campaign_budget.amount_micros")), 2),
            "budget_shared": bool(get(r, "campaign_budget.explicitly_shared", False))}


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


def snapshot(kind: str, p: dict) -> dict:
    if "campaign_id" in p:
        return _campaign_now(p["campaign_id"])
    if "criterion_id" in p:
        return _keyword_now(p["ad_group_id"], p["criterion_id"])
    return _ad_group_now(p["ad_group_id"])


# The fields that must not have changed between proposal and approval
WATCH = {"set_budget": ("budget", "budget_id"), "set_cpc_cap": ("cpc_cap", "bidding"),
         "pause_campaign": ("status",), "enable_campaign": ("status",),
         "pause_keyword": ("status", "text"), "enable_keyword": ("status", "text")}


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
