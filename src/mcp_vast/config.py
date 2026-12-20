"""Réglages lus une seule fois au démarrage : aucun outil ne peut les changer."""

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
HARD_MAX_DPH = 10.0


def load_env_file(path: Path = ENV_FILE) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.startswith("VAST_"):
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


@dataclass(frozen=True)
class Config:
    api_key: str | None = field(default=None, repr=False)
    allow_spend: bool = False
    max_dph: float = 0.50
    max_total_dph: float = 0.50
    max_instances: int = 1
    max_disk_gb: int = 50
    max_gb_cost: float = 0.05
    error: str | None = None

    def spend_blocker(self) -> str | None:
        if self.error:
            return self.error
        if not self.allow_spend:
            return "Dépenses désactivées : VAST_ALLOW_SPEND ne vaut pas 1."
        return None


def from_env(env: dict | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    key = env.get("VAST_API_KEY", "").strip()
    errors: list[str] = []

    def number(name: str, default: float, top: float, cast=float):
        raw = env.get(name, "").strip()
        if not raw:
            return default
        try:
            value = cast(raw)
        except ValueError:
            value = math.nan
        if not (math.isfinite(value) and 0 < value <= top):
            errors.append(f"{name} invalide (attendu : nombre entre 0 et {top:g}).")
            return default
        return value

    values = dict(
        api_key=key if key and key != "change-me" else None,
        allow_spend=env.get("VAST_ALLOW_SPEND", "").strip() == "1",
        max_dph=number("VAST_MAX_DPH", 0.50, HARD_MAX_DPH),
        max_total_dph=number("VAST_MAX_TOTAL_DPH", 0.50, HARD_MAX_DPH),
        max_instances=number("VAST_MAX_INSTANCES", 1, 10, int),
        max_disk_gb=number("VAST_MAX_DISK_GB", 50, 2000, int),
        max_gb_cost=number("VAST_MAX_GB_TRANSFER_COST", 0.05, 1.0),
    )
    return Config(**values, error=" ".join(errors) or None)
