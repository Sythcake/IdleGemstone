"""Static item ID loading and explicit metadata refresh (--refresh-ids)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .api_client import IdleClansClient
from .config import (
    GEMSTONE_TIERS,
    ITEMS_METADATA_ENDPOINT,
    TOOL_FAMILIES,
    TOOL_TIERS,
    gemstone_canonical_name,
    tool_canonical_name,
)


def _normalize_label(text: str) -> str:
    """Normalize display/loc text for exact matching (never substring matching)."""
    cleaned = text.strip().lower()
    cleaned = cleaned.replace("'s", "").replace("’s", "")
    cleaned = re.sub(r"[\s_-]+", "_", cleaned)
    cleaned = re.sub(r"[^a-z0-9_]", "", cleaned)
    return cleaned.strip("_")


def _is_valid_item_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def expected_tool_specs() -> List[Tuple[str, str]]:
    """Return list of (canonical_name, expected_loc_key) for all 104 tools."""
    specs: List[Tuple[str, str]] = []
    for family_display, family_loc in TOOL_FAMILIES:
        for tier in TOOL_TIERS:
            specs.append(
                (tool_canonical_name(tier, family_display), f"{tier.lower()}_{family_loc}")
            )
    return specs


def expected_gemstone_specs() -> List[Tuple[str, str]]:
    """Return list of (canonical_name, expected_loc_key) for all 7 gemstones."""
    return [
        (gemstone_canonical_name(tier), f"{tier.lower()}_gemstone")
        for tier in GEMSTONE_TIERS
    ]


@dataclass
class IdMapping:
    """Loaded item ID mapping from ids.json."""

    tools: Dict[str, int]
    gemstones: Dict[str, int]
    missing_items: List[str] = field(default_factory=list)
    generated_at: Optional[str] = None

    def get_tool_id(self, tier: str, family: str) -> Optional[int]:
        return self.tools.get(tool_canonical_name(tier, family))

    def get_gemstone_id(self, tier: str) -> Optional[int]:
        return self.gemstones.get(gemstone_canonical_name(tier))

    def all_valid_ids(self) -> List[int]:
        """Return deduplicated list of all valid configured IDs."""
        seen = set()
        ordered: List[int] = []
        for iid in list(self.tools.values()) + list(self.gemstones.values()):
            if iid not in seen:
                seen.add(iid)
                ordered.append(iid)
        return ordered


@dataclass
class RefreshReport:
    """Summary of an explicit --refresh-ids execution."""

    tools_matched: int
    gemstones_matched: int
    missing: List[str]
    ambiguous: Dict[str, List[Dict[str, Any]]]
    catalogue_count: int
    ids_path: str
    catalogue_path: str

    @property
    def is_complete(self) -> bool:
        return not self.missing and not self.ambiguous


def load_ids(ids_path: str) -> IdMapping:
    """Load item IDs exclusively from ids.json without querying any API."""
    path = Path(ids_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"ID mapping file not found: {path}. "
            "Run with --refresh-ids explicitly to download metadata and generate ids.json."
        )

    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)

    if not isinstance(data, dict):
        raise ValueError(f"Invalid ids.json structure in {path}: expected JSON object")

    raw_tools = data.get("tools", {})
    raw_gems = data.get("gemstones", {})
    if not isinstance(raw_tools, dict) or not isinstance(raw_gems, dict):
        raise ValueError(
            f"Invalid ids.json structure in {path}: 'tools' and 'gemstones' must be objects"
        )

    tools: Dict[str, int] = {}
    gemstones: Dict[str, int] = {}
    missing: List[str] = []

    for canonical, _ in expected_tool_specs():
        val = raw_tools.get(canonical)
        if _is_valid_item_id(val):
            tools[canonical] = val
        else:
            missing.append(canonical)

    for canonical, _ in expected_gemstone_specs():
        val = raw_gems.get(canonical)
        if _is_valid_item_id(val):
            gemstones[canonical] = val
        else:
            missing.append(canonical)

    return IdMapping(
        tools=tools,
        gemstones=gemstones,
        missing_items=missing,
        generated_at=data.get("generated_at"),
    )


def match_catalogue_items(
    catalogue: List[Dict[str, Any]],
) -> Tuple[Dict[str, int], Dict[str, int], List[str], Dict[str, List[Dict[str, Any]]]]:
    """Match required tool and gemstone names strictly against metadata entries.

    Matches exact nameLocKey first, then exact normalized English display name.
    Never uses substring matching and never invents IDs.
    """
    by_loc_key: Dict[str, List[Dict[str, Any]]] = {}
    by_norm_name: Dict[str, List[Dict[str, Any]]] = {}

    for entry in catalogue:
        if not isinstance(entry, dict):
            continue
        item_id = entry.get("id")
        if not _is_valid_item_id(item_id):
            continue
        loc_key = entry.get("nameLocKey")
        if isinstance(loc_key, str) and loc_key.strip():
            by_loc_key.setdefault(loc_key.strip().lower(), []).append(entry)
        name = entry.get("name")
        if isinstance(name, str) and name.strip():
            by_norm_name.setdefault(_normalize_label(name), []).append(entry)

    def resolve_one(
        canonical_name: str, expected_loc: str
    ) -> Tuple[Optional[int], Optional[List[Dict[str, Any]]]]:
        candidates = by_loc_key.get(expected_loc.lower(), [])
        if not candidates:
            candidates = by_norm_name.get(_normalize_label(canonical_name), [])
        if len(candidates) == 1:
            return candidates[0]["id"], None
        if len(candidates) > 1:
            # Prefer non-discontinued tradeable entry if strictly unique
            active = [
                c
                for c in candidates
                if not c.get("discontinued", False) and c.get("tradeable", True)
            ]
            if len(active) == 1:
                return active[0]["id"], None
            return None, [
                {
                    "id": c.get("id"),
                    "name": c.get("name"),
                    "nameLocKey": c.get("nameLocKey"),
                    "tradeable": c.get("tradeable"),
                    "discontinued": c.get("discontinued"),
                }
                for c in candidates
            ]
        return None, None

    tools: Dict[str, int] = {}
    gemstones: Dict[str, int] = {}
    missing: List[str] = []
    ambiguous: Dict[str, List[Dict[str, Any]]] = {}

    for canonical, expected_loc in expected_tool_specs():
        item_id, conflict = resolve_one(canonical, expected_loc)
        if conflict is not None:
            ambiguous[canonical] = conflict
        elif item_id is None:
            missing.append(canonical)
        else:
            tools[canonical] = item_id

    for canonical, expected_loc in expected_gemstone_specs():
        item_id, conflict = resolve_one(canonical, expected_loc)
        if conflict is not None:
            ambiguous[canonical] = conflict
        elif item_id is None:
            missing.append(canonical)
        else:
            gemstones[canonical] = item_id

    return tools, gemstones, missing, ambiguous


def refresh_ids(
    client: IdleClansClient,
    ids_path: str,
    catalogue_path: str,
) -> RefreshReport:
    """Explicitly download item metadata, save item_catalogue.json, and rebuild ids.json."""
    print(f"Downloading full item metadata from {client.base_url}{ITEMS_METADATA_ENDPOINT}...")
    catalogue, meta = client.fetch_item_metadata()

    cat_file = Path(catalogue_path)
    cat_file.parent.mkdir(parents=True, exist_ok=True)
    with cat_file.open("w", encoding="utf-8") as handle:
        json.dump(catalogue, handle, indent=2, ensure_ascii=False)
    print(f"Saved {len(catalogue)} metadata entries to {cat_file}")

    tools, gemstones, missing, ambiguous = match_catalogue_items(catalogue)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_url": meta.url,
        "http_date": meta.http_date,
        "catalogue_count": len(catalogue),
        "expected_tool_count": len(expected_tool_specs()),
        "expected_gemstone_count": len(expected_gemstone_specs()),
        "tools": tools,
        "gemstones": gemstones,
        "missing": missing,
        "ambiguous": ambiguous,
    }

    ids_file = Path(ids_path)
    ids_file.parent.mkdir(parents=True, exist_ok=True)
    with ids_file.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
    print(
        f"Saved ids.json ({len(tools)}/{len(expected_tool_specs())} tools, "
        f"{len(gemstones)}/{len(expected_gemstone_specs())} gemstones) to {ids_file}"
    )

    return RefreshReport(
        tools_matched=len(tools),
        gemstones_matched=len(gemstones),
        missing=missing,
        ambiguous=ambiguous,
        catalogue_count=len(catalogue),
        ids_path=str(ids_file),
        catalogue_path=str(cat_file),
    )
