"""Business profile (config/<profile>.json) plus accounts and addresses from the environment."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
REQUIRED = [
    "PUBLIC_URL",
    "ADMIN_PASSWORD",
    "RETELL_API_KEY",
    "GOOGLE_SERVICE_ACCOUNT_FILE",
    "GOOGLE_CALENDAR_IDS",
    "GOOGLE_SHEET_ID",
    "TWILIO_ACCOUNT_SID",
    "TWILIO_AUTH_TOKEN",
    "TWILIO_FROM",
    "TRANSFER_NUMBER",
    "ON_CALL_NUMBER",
    "STAFF_ALERT_SMS",
]


def read_env_file(path: Path) -> dict:
    if not path.exists():
        return {}
    pairs = (
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )
    return {k.strip(): v.strip().strip("'\"") for k, v in pairs if v.strip()}


@dataclass
class Settings:
    env: dict
    profile: dict
    knowledge_seed: str
    data_dir: Path
    tz: ZoneInfo = field(init=False)
    calendars: list = field(init=False)

    def __post_init__(self):
        self.tz = ZoneInfo(self.profile["timezone"])
        self.calendars = [c.strip() for c in self.get("GOOGLE_CALENDAR_IDS").split(",") if c.strip()]

    def get(self, name: str, default: str = "") -> str:
        return self.env.get(name) or default

    def service(self, service_id: str) -> dict | None:
        return next((s for s in self.profile["services"] if s["id"] == service_id), None)

    @property
    def is_trades(self) -> bool:
        return self.profile["kind"] == "trades"

    def missing(self) -> list[str]:
        needed = REQUIRED + (["HUBSPOT_TOKEN"] if self.is_trades else [])
        return [k for k in needed if not self.get(k)]


def load(env: dict | None = None) -> Settings:
    env = {**read_env_file(ROOT / ".env"), **os.environ} if env is None else env
    name = env.get("PROFILE", "clinic")
    profile = json.loads((ROOT / "config" / f"{name}.json").read_text())
    data = Path(env.get("DATA_DIR") or ROOT / "data")
    data.mkdir(parents=True, exist_ok=True)
    return Settings(env, profile, (ROOT / "config" / "knowledge" / f"{name}.md").read_text(), data)
