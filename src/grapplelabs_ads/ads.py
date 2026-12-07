"""The Google Ads API, two doors.

- `query()` runs GAQL through GoogleAdsService.search_stream. GAQL can only read, and anything that
  isn't a SELECT is refused before it's sent. Every query is logged to data/queries.log.
- `mutate()` is the only code path that changes the account. Only changes.apply() calls it, and
  changes.apply() runs only after an approver taps ✅ Approve in Telegram. Each change is sent
  with validate_only first, then for real.

Credentials come from .env (never the repo): GOOGLE_ADS_DEVELOPER_TOKEN, GOOGLE_ADS_CLIENT_ID,
GOOGLE_ADS_CLIENT_SECRET, GOOGLE_ADS_REFRESH_TOKEN, GOOGLE_ADS_CUSTOMER_ID and, when the account
sits under a manager account, GOOGLE_ADS_LOGIN_CUSTOMER_ID.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime

from .config import DATA

log = logging.getLogger(__name__)

ENV = ["GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID", "GOOGLE_ADS_CLIENT_SECRET",
       "GOOGLE_ADS_REFRESH_TOKEN", "GOOGLE_ADS_CUSTOMER_ID"]
SELECT = re.compile(r"^\s*SELECT\s", re.I)
MAX_ROWS = 2000

_client = None
_lock = threading.Lock()


class AdsError(RuntimeError):
    pass


def configured() -> str:
    """'' when every credential is set, otherwise what's missing."""
    missing = [k for k in ENV if not os.environ.get(k)]
    return f"Google Ads isn't set up: {', '.join(missing)} missing in .env" if missing else ""


def digits(s: str | int | None) -> str:
    return re.sub(r"\D", "", str(s or ""))


def customer_id() -> str:
    return digits(os.environ.get("GOOGLE_ADS_CUSTOMER_ID"))


def client():
    global _client
    with _lock:
        if _client is None:
            if why := configured():
                raise AdsError(why)
            from google.ads.googleads.client import GoogleAdsClient

            settings = {
                "developer_token": os.environ["GOOGLE_ADS_DEVELOPER_TOKEN"],
                "client_id": os.environ["GOOGLE_ADS_CLIENT_ID"],
                "client_secret": os.environ["GOOGLE_ADS_CLIENT_SECRET"],
                "refresh_token": os.environ["GOOGLE_ADS_REFRESH_TOKEN"],
                "use_proto_plus": True,
            }
            if login := digits(os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID")):
                settings["login_customer_id"] = login
            try:
                _client = GoogleAdsClient.load_from_dict(settings)
            except Exception as e:  # the refresh token is exchanged here: bad or revoked credentials
                raise AdsError(f"Google Ads sign-in failed ({e.__class__.__name__}: {str(e)[:200]}). "
                               "Check the .env values, or run `grapplelabs-ads auth` again.") from e
        return _client


def _log(name: str, entry: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with open(DATA / name, "a") as f:
        f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), **entry}) + "\n")


def _explain(e: Exception) -> str:
    """GoogleAdsException carries a list of errors; their messages are what's useful."""
    failure = getattr(e, "failure", None)
    if failure is not None:
        msgs = [err.message for err in failure.errors]
        if msgs:
            return "; ".join(msgs)[:500]
    return str(e)[:500]


def check_gaql(gaql: str) -> str:
    gaql = " ".join(gaql.split())
    if not SELECT.match(gaql):
        raise AdsError("only SELECT queries are allowed")
    if ";" in gaql:
        raise AdsError("one query at a time, no ';'")
    return gaql


def query(gaql: str, who: str = "bot") -> list[dict]:
    """Rows as plain dicts ({"campaign": {"name": ...}, "metrics": {"cost_micros": "123"}}).
    Fields at their default value (0, empty) are left out of each row: read them with get()."""
    gaql = check_gaql(gaql)
    _log("queries.log", {"who": who, "gaql": gaql})
    from google.ads.googleads.errors import GoogleAdsException
    from google.protobuf.json_format import MessageToDict

    c = client()
    svc = c.get_service("GoogleAdsService")
    rows: list[dict] = []
    try:
        for batch in svc.search_stream(customer_id=customer_id(), query=gaql):
            for r in batch.results:
                rows.append(MessageToDict(type(r).pb(r), preserving_proto_field_name=True))
                if len(rows) >= MAX_ROWS:
                    return rows
    except GoogleAdsException as e:
        raise AdsError(_explain(e)) from e
    return rows


def mutate(operations: list, validate_only: bool, summary: str) -> list[str]:
    """Send MutateOperations in one request. Only changes.apply() calls this."""
    from google.ads.googleads.errors import GoogleAdsException

    c = client()
    req = c.get_type("MutateGoogleAdsRequest")
    req.customer_id = customer_id()
    for op in operations:
        req.mutate_operations.append(op)
    req.validate_only = validate_only
    _log("changes.log", {"validate_only": validate_only, "change": summary})
    try:
        resp = c.get_service("GoogleAdsService").mutate(request=req)
    except GoogleAdsException as e:
        _log("changes.log", {"validate_only": validate_only, "failed": _explain(e)})
        raise AdsError(_explain(e)) from e
    names = [str(r) for r in resp.mutate_operation_responses] if not validate_only else []
    if not validate_only:
        _log("changes.log", {"applied": summary})
    return names


# ---- reading rows -------------------------------------------------------------------
def get(row: dict, dotted: str, default=None):
    node = row
    for part in dotted.split("."):
        if isinstance(node, dict) and part not in node and part + "_" in node:
            part += "_"             # proto-plus renames fields that clash with Python names: type → type_
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def num(row: dict, dotted: str) -> float:
    v = get(row, dotted, 0)
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def gbp(micros: float) -> float:
    return micros / 1_000_000
