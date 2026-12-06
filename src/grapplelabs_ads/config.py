from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

# Project folder (data/, config.yaml). Set GRAPPLELABS_ROOT when installed as a package (Docker).
ROOT = Path(os.environ.get("GRAPPLELABS_ROOT") or Path(__file__).resolve().parents[2])
DATA = ROOT / "data"


def _ids(name: str) -> set[int]:
    raw = os.environ.get(name, "").split("#")[0]
    return {int(x) for x in raw.replace(" ", "").split(",") if x.lstrip("-").isdigit()}


@dataclass
class Config:
    raw: dict
    telegram_token: str = ""
    allowed_chat_ids: set[int] = field(default_factory=set)
    approver_ids: set[int] = field(default_factory=set)   # Telegram user ids allowed to approve changes

    @property
    def tz(self) -> str:
        return self.raw.get("timezone", "Europe/London")

    def get(self, dotted: str, default=None):
        node = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


def load(path: str | Path | None = None) -> Config:
    load_dotenv(ROOT / ".env")
    path = Path(path) if path else ROOT / "config.yaml"
    if not path.exists():
        path = ROOT / "config.example.yaml"
    raw = yaml.safe_load(path.read_text()) or {}
    return Config(raw=raw, telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
                  allowed_chat_ids=_ids("TELEGRAM_ALLOWED_CHAT_IDS"),
                  approver_ids=_ids("TELEGRAM_APPROVER_IDS"))
