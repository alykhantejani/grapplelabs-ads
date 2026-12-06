"""Telegram formatting (HTML parse mode): bold headings, and monospaced <pre> tables so numbers
line up. Tables are kept narrow (about 32 characters) so they don't wrap on a phone."""
from __future__ import annotations

import html
import re

WIDTH = 32


def esc(s) -> str:
    return html.escape(str(s), quote=False)


def b(s) -> str:
    return f"<b>{esc(s)}</b>"


def i(s) -> str:
    return f"<i>{esc(s)}</i>"


def clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def table(rows, align: str = "") -> str:
    """rows: tuples of cells. align: one letter per column, 'l' or 'r' (default: first column
    left, the rest right)."""
    rows = [tuple("" if c is None else str(c) for c in r) for r in rows]
    if not rows:
        return ""
    n = max(len(r) for r in rows)
    rows = [r + ("",) * (n - len(r)) for r in rows]
    align = (align or "l" + "r" * (n - 1)).ljust(n, "r")
    widths = [max(len(r[k]) for r in rows) for k in range(n)]
    lines = []
    for r in rows:
        cells = [r[k].ljust(widths[k]) if align[k] == "l" else r[k].rjust(widths[k]) for k in range(n)]
        lines.append("  ".join(cells).rstrip())
    return "<pre>" + esc("\n".join(lines)) + "</pre>"


def bar(value: int, top: int, width: int = 12) -> str:
    return "█" * max(1 if value else 0, round(width * value / top)) if top else ""


def gbp(pence: int | float, decimals: bool | None = None) -> str:
    """£1,980 / £35.00 / −£12.50 (pounds without pence from £1,000 up)."""
    v = abs(pence) / 100
    if decimals is None:
        decimals = v < 1000
    s = f"£{v:,.2f}" if decimals else f"£{v:,.0f}"
    return ("−" if pence < 0 else "") + s


def delta(now: float, before: float | None, money: bool = True) -> str:
    """'▲ £33' / '▼ 2' / '='; '' without a comparison."""
    if before is None:
        return ""
    d = now - before
    if not d:
        return "="
    arrow = "▲" if d > 0 else "▼"
    return f"{arrow} {gbp(abs(d), decimals=False)}" if money else f"{arrow} {abs(d):g}"


def names(xs, limit: int = 12) -> str:
    xs = list(xs)
    shown = ", ".join(esc(x) for x in xs[:limit])
    return shown + (f" +{len(xs) - limit} more" if len(xs) > limit else "")


def plain(text: str) -> str:
    """The same message without tags, for the command line and tests."""
    return html.unescape(re.sub(r"</?(b|i|pre|code)>", "", text))
