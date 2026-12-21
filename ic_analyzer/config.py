"""Configuration and verified Idle Clans game constants."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Tuple

API_BASE_URL = "https://query.idleclans.com/api"
BULK_PRICES_ENDPOINT = "/PlayerMarket/items/prices/latest"
ITEM_PRICE_ENDPOINT = "/PlayerMarket/items/prices/latest/{item_id}"
COMPREHENSIVE_PRICE_ENDPOINT = (
    "/PlayerMarket/items/prices/latest/comprehensive/{item_id}"
)
ITEMS_METADATA_ENDPOINT = "/Items/metadata"
MARKET_SETTINGS_ENDPOINT = "/Configuration/market-settings"

# (Display Name, official metadata nameLocKey suffix)
TOOL_FAMILIES: Tuple[Tuple[str, str], ...] = (
    ("Cooking Pan", "cooking_pan"),
    ("Crafting Needle", "crafting_needle"),
    ("Fishing Rod", "fishing_rod"),
    ("Hammer", "hammer"),
    ("Hatchet", "hatchet"),
    ("Jumping Rope", "jumping_rope"),
    ("Lockpicks", "lockpicks"),
    ("Philosopher's Stone", "philosopher_stone"),
    ("Pickaxe", "pickaxe"),
    ("Rake", "rake"),
    ("Saw", "saw"),
    ("Secateurs", "secateurs"),
    ("Brush", "brush"),
)

TOOL_TIERS: Tuple[str, ...] = (
    "Normal",
    "Refined",
    "Great",
    "Elite",
    "Superior",
    "Outstanding",
    "Godlike",
    "Otherworldly",
)

GEMSTONE_TIERS: Tuple[str, ...] = (
    "Refined",
    "Great",
    "Elite",
    "Superior",
    "Outstanding",
    "Godlike",
    "Otherworldly",
)

# Verified against official /api/Configuration/game-data?format=json
# (Tasks.Crafting[CustomId='crafting_weapon'] and ItemCounterpartId links).
# Tuple fields: (input_tier, output_tier, gemstone_tier, gemstone_quantity)
UPGRADE_TRANSITIONS: Tuple[Tuple[str, str, str, int], ...] = (
    ("Normal", "Refined", "Refined", 1),
    ("Refined", "Great", "Great", 1),
    ("Great", "Elite", "Elite", 1),
    ("Elite", "Superior", "Superior", 1),
    ("Superior", "Outstanding", "Outstanding", 1),
    ("Outstanding", "Godlike", "Godlike", 1),
    ("Godlike", "Otherworldly", "Otherworldly", 3),
)


def tool_canonical_name(tier: str, family: str) -> str:
    """Return canonical tool key used in ids.json."""
    return f"{tier} {family}"


def gemstone_canonical_name(tier: str) -> str:
    """Return canonical gemstone key used in ids.json."""
    return f"{tier} Gemstone"


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean environment value: {value!r}")


def _parse_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _parse_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    """Runtime configuration loaded from environment variables."""

    api_base_url: str = API_BASE_URL
    min_profit: float = 100_000.0
    alert_cooldown_hours: float = 6.0
    allow_unverified_alerts: bool = False
    max_retries: int = 3
    request_timeout_seconds: float = 15.0
    enable_comprehensive_verification: bool = True
    max_verify_opportunities: int = 20
    discord_webhook: str = ""
    ids_file: str = "ids.json"
    catalogue_file: str = "item_catalogue.json"
    alert_state_file: str = "alert_state.json"
    results_dir: str = "results"

    @classmethod
    def from_env(cls) -> "Config":
        """Build Config from environment variables with sensible defaults."""
        min_profit = _parse_float("MIN_PROFIT", cls.min_profit)
        cooldown_hours = _parse_float(
            "ALERT_COOLDOWN_HOURS", cls.alert_cooldown_hours
        )
        max_retries = _parse_int("API_MAX_RETRIES", cls.max_retries)
        timeout = _parse_float(
            "API_TIMEOUT_SECONDS", cls.request_timeout_seconds
        )
        max_verify = _parse_int(
            "MAX_VERIFY_OPPORTUNITIES", cls.max_verify_opportunities
        )
        enable_comp = _parse_bool(
            os.getenv("ENABLE_COMPREHENSIVE_VERIFICATION"),
            cls.enable_comprehensive_verification,
        )
        allow_unverified = _parse_bool(
            os.getenv("ALLOW_UNVERIFIED_ALERTS"),
            cls.allow_unverified_alerts,
        )

        if max_retries < 0:
            raise ValueError("API_MAX_RETRIES must be >= 0")
        if timeout <= 0:
            raise ValueError("API_TIMEOUT_SECONDS must be > 0")
        if cooldown_hours < 0:
            raise ValueError("ALERT_COOLDOWN_HOURS must be >= 0")
        if max_verify < 0:
            raise ValueError("MAX_VERIFY_OPPORTUNITIES must be >= 0")

        return cls(
            api_base_url=os.getenv("IDLECLANS_API_BASE_URL", API_BASE_URL).rstrip(
                "/"
            ),
            min_profit=min_profit,
            alert_cooldown_hours=cooldown_hours,
            allow_unverified_alerts=allow_unverified,
            max_retries=max_retries,
            request_timeout_seconds=timeout,
            enable_comprehensive_verification=enable_comp,
            max_verify_opportunities=max_verify,
            discord_webhook=os.getenv("DISCORD_WEBHOOK", "").strip(),
            ids_file=os.getenv("IDS_FILE", cls.ids_file).strip() or cls.ids_file,
            catalogue_file=(
                os.getenv("CATALOGUE_FILE", cls.catalogue_file).strip()
                or cls.catalogue_file
            ),
            alert_state_file=(
                os.getenv("ALERT_STATE_FILE", cls.alert_state_file).strip()
                or cls.alert_state_file
            ),
            results_dir=(
                os.getenv("RESULTS_DIR", cls.results_dir).strip()
                or cls.results_dir
            ),
        )
