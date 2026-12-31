"""Gymdesk leads from a CSV export (Gymdesk has no public API).

Send the bot a CSV (any Gymdesk lead or member export). It's kept at data/leads.csv on the Pi,
never in the repo, and only counts (no names) go into reports or to Claude. Columns are found
by name: a created/date column, a source/referrer/UTM column and a status column.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter
from datetime import date, datetime

from .config import DATA

FILE = DATA / "leads.csv"
# Bookings from our Meta ads use their own booking form, which Gymdesk names on each lead
META = re.compile(r"meta booking form|paid_social|\b(meta|facebook|instagram) ads?\b", re.I)
ADS = re.compile(r"google|adwords|gclid|\bcpc\b|\bppc\b|paid search|\bads?\b", re.I)


def _col(header: list[str], *words: str) -> int | None:
    for w in words:
        for k, h in enumerate(header):
            if w in h.lower():
                return k
    return None


def _date(s: str) -> date | None:
    """UK-style dates first (Gymdesk UK exports are day/month)."""
    s = s.strip()
    for cand in dict.fromkeys((s, s.split(" ")[0], s.split("T")[0], s[:12])):
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%b %d, %Y", "%d %b %Y", "%B %d, %Y"):
            try:
                return datetime.strptime(cand.strip(), fmt).date()
            except ValueError:
                continue
    return None


def save(raw: bytes) -> str:
    text = raw.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 2:
        raise ValueError("that CSV has no rows")
    header = rows[0]
    if _col(header, "created", "date", "joined", "added") is None:
        raise ValueError("couldn't find a date column (created / date / joined)")
    DATA.mkdir(parents=True, exist_ok=True)
    FILE.write_text(text)
    src = _col(header, "source", "utm", "referr", "how did", "heard", "campaign")
    return (f"Saved {len(rows) - 1} leads." + ("" if src is not None else
            " There's no source column, so I can't tell which came from Google Ads: add a "
            "“How did you hear about us?” question (or UTM source) to the Gymdesk form."))


def _rows() -> tuple[list[str], list[list[str]]]:
    try:
        rows = list(csv.reader(io.StringIO(FILE.read_text())))
    except FileNotFoundError:
        return [], []
    return (rows[0], rows[1:]) if rows else ([], [])


def _where(header: list[str], row: list[str]) -> str:
    """The lead's source and booking form, as one text to search."""
    cols = {_col(header, "source", "utm", "referr", "how did", "heard", "campaign"), _col(header, "form")}
    return " | ".join(row[c] for c in cols if c is not None and len(row) > c)


def ad_counts(start: date, end: date) -> dict | None:
    """How many leads came from each kind of ad, or None if the CSV doesn't reach these dates."""
    header, rows = _rows()
    dc = _col(header, "created", "date", "joined", "added")
    dated = [(d, r) for r in rows if dc is not None and len(r) > dc and (d := _date(r[dc]))]
    week = [_where(header, r) for d, r in dated if start <= d <= end]
    if not week:
        return None
    meta = [w for w in week if META.search(w)]
    return {"total": len(week), "meta": len(meta),
            "google": sum(1 for w in week if ADS.search(w) and not META.search(w))}


def week_summary(start: date, end: date) -> str:
    header, rows = _rows()
    if not rows:
        return ""
    dc = _col(header, "created", "date", "joined", "added")
    sc = _col(header, "source", "utm", "referr", "how did", "heard", "campaign", "form")
    st = _col(header, "status", "stage")
    week = [r for r in rows if dc is not None and len(r) > dc and (d := _date(r[dc])) and start <= d <= end]
    if not week:
        return f"Gymdesk leads: none dated this week (the CSV may be out of date: send a fresh one)."
    from_ads = [r for r in week if ADS.search(_where(header, r)) and not META.search(_where(header, r))]
    statuses = Counter(r[st].strip().lower() for r in from_ads if st is not None and len(r) > st and r[st].strip())
    out = f"Gymdesk leads this week: {len(week)}"
    if sc is None:
        return out + " (no source column, so Ads leads can't be picked out)"
    out += f", {len(from_ads)} from Google Ads"
    if statuses:
        out += " (" + ", ".join(f"{n} {s}" for s, n in statuses.most_common()) + ")"
    return out
