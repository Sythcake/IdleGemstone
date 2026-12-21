"""Discord webhook notifications with persisted cooldown tracking."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from .profit import (
    STATUS_BULK_PROFITABLE_UNVERIFIED,
    STATUS_VERIFIED_PROFITABLE,
    OpportunityResult,
)


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_alert_state(state_path: str) -> Dict[str, Any]:
    """Load persisted alert cooldown state from alert_state.json."""
    path = Path(state_path)
    if not path.is_file():
        return {"alerts": {}}
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        print(f"  [warn] Could not read {path} ({exc}); starting with empty alert state.")
        return {"alerts": {}}
    if not isinstance(data, dict):
        return {"alerts": {}}
    alerts = data.get("alerts")
    if not isinstance(alerts, dict):
        data["alerts"] = {}
    return data


def save_alert_state(state_path: str, state: Dict[str, Any]) -> None:
    """Persist alert cooldown state deterministically to alert_state.json."""
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")


def select_alert_candidates(
    opportunities: List[OpportunityResult],
    alert_state: Dict[str, Any],
    min_profit: float,
    cooldown_hours: float,
    allow_unverified: bool = False,
    now: Optional[datetime] = None,
) -> List[OpportunityResult]:
    """Select eligible opportunities meeting profit, verification, and cooldown rules."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cooldown = timedelta(hours=cooldown_hours)
    alerts_map = alert_state.get("alerts", {})

    allowed_statuses = {STATUS_VERIFIED_PROFITABLE}
    if allow_unverified:
        allowed_statuses.add(STATUS_BULK_PROFITABLE_UNVERIFIED)

    eligible: List[OpportunityResult] = []
    for opp in opportunities:
        if opp.status not in allowed_statuses:
            continue
        if opp.max_executable_quantity <= 0:
            continue
        if opp.net_profit_per_upgrade is None or opp.net_profit_per_upgrade < min_profit:
            continue

        prev = alerts_map.get(opp.opportunity_key)
        if isinstance(prev, dict):
            last_dt = _parse_iso(prev.get("last_alerted_at"))
            if last_dt is not None and (current - last_dt) < cooldown:
                continue

        eligible.append(opp)

    eligible.sort(
        key=lambda o: (
            -(o.net_profit_per_upgrade or 0.0),
            -(o.total_potential_net_profit or 0.0),
            o.opportunity_key,
        )
    )
    return eligible


def _fmt_gold(value: Optional[float]) -> str:
    if value is None:
        return "N/A"
    return f"{value:,.0f}" if abs(value) >= 100 else f"{value:,.2f}"


def _build_embed(opp: OpportunityResult, sell_tax_pct: float) -> Dict[str, Any]:
    verified_badge = (
        "Verified (Order Book)"
        if opp.status == STATUS_VERIFIED_PROFITABLE
        else "Unverified (Bulk Only)"
    )
    color = 0x2ECC71 if opp.status == STATUS_VERIFIED_PROFITABLE else 0xF39C12
    gem_label = (
        f"{opp.gemstone_quantity}× {opp.gemstone_tier} Gemstone"
        if opp.gemstone_quantity > 1
        else f"{opp.gemstone_tier} Gemstone"
    )
    return {
        "title": f"{opp.tool_family}: {opp.input_tier} → {opp.output_tier}",
        "color": color,
        "fields": [
            {"name": "Gemstone Required", "value": gem_label, "inline": True},
            {"name": "Verification", "value": verified_badge, "inline": True},
            {
                "name": "Net Profit / Upgrade",
                "value": f"**{_fmt_gold(opp.net_profit_per_upgrade)} gp**",
                "inline": True,
            },
            {
                "name": "Executable Qty",
                "value": f"**{opp.max_executable_quantity:,}**",
                "inline": True,
            },
            {
                "name": "Total Potential Net",
                "value": f"**{_fmt_gold(opp.total_potential_net_profit)} gp**",
                "inline": True,
            },
            {
                "name": f"Prices (Tax {sell_tax_pct:g}%)",
                "value": (
                    f"In: {_fmt_gold(opp.input_purchase_price)} | "
                    f"Gem: {_fmt_gold(opp.gemstone_total_cost)} | "
                    f"Out: {_fmt_gold(opp.output_selling_price)}"
                ),
                "inline": False,
            },
        ],
    }


def send_discord_alerts(
    webhook_url: str,
    opportunities: List[OpportunityResult],
    state_path: str,
    min_profit: float,
    cooldown_hours: float,
    sell_tax_percentage: float,
    allow_unverified: bool = False,
    dry_run: bool = False,
    session: Optional[requests.Session] = None,
    timeout_seconds: float = 15.0,
    now: Optional[datetime] = None,
) -> int:
    """Send Discord webhook alerts for newly profitable opportunities.

    Never crashes the analysis if Discord fails. Only writes alert_state.json
    when at least one alert was actually sent.
    Returns number of opportunities alerted (or that would be alerted in dry_run).
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    state = load_alert_state(state_path)
    candidates = select_alert_candidates(
        opportunities=opportunities,
        alert_state=state,
        min_profit=min_profit,
        cooldown_hours=cooldown_hours,
        allow_unverified=allow_unverified,
        now=current,
    )

    if not candidates:
        print("Discord alerts: no new opportunities exceed threshold outside cooldown.")
        return 0

    if dry_run:
        print(
            f"Discord alerts [dry-run]: would notify {len(candidates)} opportunity(ies):"
        )
        for opp in candidates:
            print(
                f"  - {opp.opportunity_key}: net={_fmt_gold(opp.net_profit_per_upgrade)} gp, "
                f"qty={opp.max_executable_quantity}, total={_fmt_gold(opp.total_potential_net_profit)} gp"
            )
        return len(candidates)

    if not webhook_url:
        print(
            f"Discord alerts: {len(candidates)} eligible opportunity(ies) found, "
            "but DISCORD_WEBHOOK is not set — skipping notification."
        )
        return 0

    http = session or requests.Session()
    sent_opps: List[OpportunityResult] = []
    timestamp_iso = current.isoformat()

    # Discord allows up to 10 embeds per webhook message
    for start in range(0, len(candidates), 10):
        batch = candidates[start : start + 10]
        embeds = [_build_embed(opp, sell_tax_percentage) for opp in batch]
        for embed in embeds:
            embed["timestamp"] = timestamp_iso
        payload = {
            "content": (
                f"**Idle Clans Gemstone Upgrade Alert** — "
                f"{len(batch)} profitable opportunity(ies) (min net: {_fmt_gold(min_profit)} gp)"
            ),
            "embeds": embeds,
        }

        delivered = False
        for attempt in range(2):
            try:
                resp = http.post(webhook_url, json=payload, timeout=timeout_seconds)
            except requests.RequestException as exc:
                print(f"  [warn] Discord webhook request failed: {exc}")
                break

            if resp.status_code in (200, 204):
                delivered = True
                break
            if resp.status_code == 429 and attempt == 0:
                retry_after = 2.0
                try:
                    retry_after = float(resp.json().get("retry_after", 2.0))
                except (ValueError, TypeError, AttributeError):
                    pass
                time.sleep(min(max(retry_after, 0.5), 10.0))
                continue
            print(
                f"  [warn] Discord webhook returned HTTP {resp.status_code}: "
                f"{resp.text[:200]}"
            )
            break

        if delivered:
            sent_opps.extend(batch)

    if sent_opps:
        alerts_map = state.setdefault("alerts", {})
        for opp in sent_opps:
            alerts_map[opp.opportunity_key] = {
                "last_alerted_at": timestamp_iso,
                "net_profit_per_upgrade": opp.net_profit_per_upgrade,
                "max_executable_quantity": opp.max_executable_quantity,
                "total_potential_net_profit": opp.total_potential_net_profit,
                "status": opp.status,
            }
        save_alert_state(state_path, state)
        print(
            f"Discord alerts: sent {len(sent_opps)} opportunity(ies) and updated {state_path}."
        )
    else:
        print("Discord alerts: failed to deliver alerts; alert_state.json left unchanged.")

    return len(sent_opps)
