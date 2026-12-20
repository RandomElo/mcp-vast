"""Contrôles de dépense et filtrage des réponses. Fonctions pures."""

import math
import secrets
import time
from dataclasses import dataclass

from .config import Config

QUOTE_TTL = 120

# Liste blanche : tout champ absent d'ici (clés SSH, jetons, variables d'environnement) est écarté.
OFFER_FIELDS = ("ask_contract_id", "gpu_name", "num_gpus", "gpu_ram", "dph_total", "storage_cost",
                "inet_up_cost", "inet_down_cost", "reliability", "geolocation", "disk_space")
INSTANCE_FIELDS = ("id", "label", "actual_status", "intended_status", "gpu_name", "num_gpus",
                   "dph_total", "storage_total_cost", "disk_space", "start_date", "ssh_host",
                   "ssh_port")


def pick(row: dict, fields: tuple[str, ...]) -> dict:
    return {name: row[name] for name in fields if name in row}


def price(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def instance_price(row: dict) -> float | None:
    """Prix horaire prudent d'une instance : le plus élevé des chiffres disponibles."""
    total = price(row.get("dph_total"))
    base, storage = price(row.get("dph_base")), price(row.get("storage_total_cost"))
    if base is not None and storage is not None:
        total = max(total or 0.0, base + storage)
    return total if total else None


def offer_blocker(offer: dict, config: Config) -> str | None:
    dph = price(offer.get("dph_total"))
    if not dph:
        return "Prix horaire absent ou invalide."
    if offer.get("rented") is True or offer.get("rentable") is not True:
        return "L'offre n'est plus disponible."
    if dph > config.max_dph:
        return f"{dph:.4f} $/h dépasse le plafond de {config.max_dph:g} $/h (VAST_MAX_DPH)."
    for name in ("inet_up_cost", "inet_down_cost"):
        cost = price(offer.get(name))
        if cost is None:
            return f"Coût de bande passante absent ({name})."
        if cost > config.max_gb_cost:
            return (f"{name} à {cost:.4f} $/Go dépasse {config.max_gb_cost:g} $/Go "
                    "(VAST_MAX_GB_TRANSFER_COST).")
    return None


def account_blocker(rows: list[dict], new_dph: float, config: Config,
                    existing_id: int | None = None) -> str | None:
    """Plafonds du compte entier. Les instances arrêtées comptent : leur disque est facturé."""
    others = [row for row in rows if existing_id is None or row.get("id") != existing_id]
    if existing_id is None and len(others) >= config.max_instances:
        return f"Déjà {len(others)} instance(s), maximum {config.max_instances} (VAST_MAX_INSTANCES)."
    prices = [instance_price(row) for row in others]
    if any(value is None for value in prices):
        return "Prix d'une instance existante illisible : total du compte impossible à vérifier."
    total = sum(prices) + new_dph
    if total > config.max_total_dph:
        return (f"Total du compte {total:.4f} $/h au-dessus de {config.max_total_dph:g} $/h "
                "(VAST_MAX_TOTAL_DPH).")
    return None


@dataclass(frozen=True)
class Quote:
    action: tuple
    dph: float
    expires: float


class Quotes:
    """Devis à usage unique, liés à une action précise."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._items: dict[str, Quote] = {}

    def issue(self, action: tuple, dph: float) -> str:
        quote_id = secrets.token_hex(6)
        self._items[quote_id] = Quote(action, dph, self._clock() + QUOTE_TTL)
        return quote_id

    def get(self, quote_id: str | None, action: tuple) -> Quote | None:
        quote = self._items.get(quote_id or "")
        if quote and quote.action == action and self._clock() <= quote.expires:
            return quote
        return None

    def drop(self, quote_id: str | None) -> None:
        self._items.pop(quote_id or "", None)
