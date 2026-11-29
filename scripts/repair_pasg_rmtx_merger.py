#!/usr/bin/env python3
"""Move PASG picks to RMTX after the 2026-11-25 1:6 reverse split + symbol change.

Alpaca reported this as a ``reverse_split`` (PASG, 6 -> 1) with ``new_symbol: RMTX``,
not a merger. Daily CA apply divided shares by 6 but left picks on PASG, which stopped
trading, so their price froze.

For each held PASG pick this script:
  - Applies the 1:6 share split **only** if ``{ca_id}:pick:{pick_id}`` is not already
    recorded (so the split is never applied twice).
  - Re-points the pick to RMTX, merges a ``Renamed from PASG`` badge, and reprices
    from the latest RMTX price.

Idempotent:
  - Exits without changes if ``manual-repair:pasg-rmtx-2026-11-25`` is already in
    ``applied_corporate_actions`` (use ``--force`` to bypass the script marker).
  - Skips a pick when ``{ca_id}:symbol:pick:{pick_id}`` is already recorded.

Usage:
  python scripts/repair_pasg_rmtx_merger.py              # dry-run (verification table)
  python scripts/repair_pasg_rmtx_merger.py --apply      # write DB
  python scripts/repair_pasg_rmtx_merger.py --apply --refresh  # + update_all
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

from helpers.alpaca_client import AlpacaMarketData, to_db_ticker
from helpers.corporate_actions import (
    format_split_badge,
    merge_event_label,
    move_pick_to_symbol,
    summarize_corporate_actions_for_date,
)
from stocks import Backend, GameLogic

TRADE_DATE = date(2026, 11, 25)
OLD_SYMBOL = "PASG"
NEW_SYMBOL = "RMTX"
SCRIPT_MARKER = "manual-repair:pasg-rmtx-2026-11-25"
EXPECTED_CA_ID = "df00fda9-281d-4bf2-b53c-07c9435448eb"


@dataclass(frozen=True)
class SymbolRepairPlan:
    pick_id: int
    ca_id: str
    split_key: str
    symbol_key: str
    old_shares: float
    new_shares: float
    apply_split: bool
    split_badge: str
    start_value: float
    event_label: Optional[str]


def find_split(ca_data: dict) -> Optional[dict]:
    for item in ca_data.get("reverse_splits") or []:
        if to_db_ticker(str(item.get("symbol") or "")) == OLD_SYMBOL:
            return item
    return None


def _held_picks(be: Backend, stock_id: int) -> list[Any]:
    import helpers.datatype_validation as dtv

    query = """
    WHERE stock_id = ?
    AND status IN ("owned", "pending_sell")
    AND participation_id IN (
        SELECT participation_id FROM game_participants WHERE status = "active"
    )
    """
    try:
        resp = be.sql.get(table="stock_picks", filters=(query, [stock_id]))
        return list(be._many_get(typeadapter=dtv.StockPicks, resp=resp))
    except LookupError:
        return []


def plan_repairs(be: Backend, ca_data: dict) -> tuple[list[SymbolRepairPlan], list[str]]:
    warnings: list[str] = []
    item = find_split(ca_data)
    if item is None:
        return [], [f"No {OLD_SYMBOL} reverse split on Alpaca for {TRADE_DATE.isoformat()}."]
    ca_id = str(item.get("id") or "")
    if ca_id != EXPECTED_CA_ID:
        warnings.append(f"Alpaca ca_id {ca_id!r} != expected {EXPECTED_CA_ID!r}; using Alpaca id.")
    new_symbol = to_db_ticker(str(item.get("new_symbol") or ""))
    if new_symbol != NEW_SYMBOL:
        warnings.append(f"Alpaca new_symbol {new_symbol!r} != expected {NEW_SYMBOL!r}.")
        return [], warnings
    old_rate = float(item.get("old_rate") or 0)
    new_rate = float(item.get("new_rate") or 0)
    if old_rate <= 0 or new_rate <= 0:
        return [], warnings + ["Invalid old_rate/new_rate in Alpaca payload."]
    factor = new_rate / old_rate
    badge = format_split_badge(old_rate, new_rate, "reverse_split")

    try:
        old_stock = be.get_stock(OLD_SYMBOL)
    except LookupError:
        return [], warnings + [f"{OLD_SYMBOL} not in stocks table."]

    plans: list[SymbolRepairPlan] = []
    for pick in _held_picks(be, int(old_stock.id)):
        symbol_key = f"{ca_id}:symbol:pick:{pick.id}"
        if be.is_corporate_action_applied(symbol_key):
            continue
        if pick.shares is None or float(pick.shares) <= 0:
            warnings.append(f"pick {pick.id}: no shares; skipped.")
            continue
        split_key = f"{ca_id}:pick:{pick.id}"
        apply_split = not be.is_corporate_action_applied(split_key)
        label = getattr(pick, "event_label", None)
        if apply_split and label and badge in label:
            warnings.append(
                f"pick {pick.id}: has {badge!r} badge but no applied key; NOT re-splitting.",
            )
            apply_split = False
        old_shares = float(pick.shares)
        plans.append(
            SymbolRepairPlan(
                pick_id=int(pick.id),
                ca_id=ca_id,
                split_key=split_key,
                symbol_key=symbol_key,
                old_shares=old_shares,
                new_shares=old_shares * factor if apply_split else old_shares,
                apply_split=apply_split,
                split_badge=badge,
                start_value=float(pick.start_value or 0),
                event_label=label,
            )
        )
    return plans, warnings


def verification_lines(plans: list[SymbolRepairPlan], new_price: Optional[float]) -> list[str]:
    lines = []
    for plan in plans:
        value = plan.new_shares * new_price if new_price else None
        pct = (
            (value - plan.start_value) / plan.start_value * 100
            if value is not None and plan.start_value
            else None
        )
        implied_cost = plan.start_value / plan.new_shares if plan.new_shares else None
        lines.append(
            f"  pick_id={plan.pick_id} {OLD_SYMBOL}->{NEW_SYMBOL} "
            f"shares {plan.old_shares:.4f} -> {plan.new_shares:.4f} "
            f"(split {'WILL APPLY' if plan.apply_split else 'already applied'}) "
            f"start=${plan.start_value:,.2f} implied_cost/share="
            f"{'n/a' if implied_cost is None else f'${implied_cost:,.4f}'} "
            f"{NEW_SYMBOL}=${new_price if new_price is not None else 'n/a'} "
            f"value={'n/a' if value is None else f'${value:,.2f}'} "
            f"gain={'n/a' if pct is None else f'{pct:+.2f}%'} "
            f"label={plan.event_label!r}"
        )
    return lines


def apply_plans(
    be: Backend,
    plans: list[SymbolRepairPlan],
    *,
    new_price: Optional[float] = None,
    gl: Optional[GameLogic] = None,
) -> int:
    if not plans:
        return 0
    old_stock = be.get_stock(OLD_SYMBOL)
    target = None
    try:
        target = be.get_stock(NEW_SYMBOL)
    except LookupError:
        target = None
    applied = 0
    for plan in plans:
        if be.is_corporate_action_applied(plan.symbol_key):
            continue
        pick = be.get_stock_pick(plan.pick_id)
        label = getattr(pick, "event_label", None)
        if plan.apply_split and not be.is_corporate_action_applied(plan.split_key):
            label = merge_event_label(label, plan.split_badge)
            be.update_stock_pick(pick_id=pick.id, shares=plan.new_shares, event_label=label)
            be.record_applied_corporate_action(
                plan.split_key, "reverse_split", int(old_stock.id), TRADE_DATE.isoformat(),
            )
        moved = move_pick_to_symbol(
            be, gl, pick.id, old_stock, NEW_SYMBOL, label, target_stock=target,
        )
        if moved is None:
            print(f"  pick_id={plan.pick_id}: could not move to {NEW_SYMBOL}; left unchanged.")
            continue
        target = moved
        if new_price:
            shares = float(be.get_stock_pick(pick.id).shares or 0)
            value = shares * new_price
            start = plan.start_value
            be.update_stock_pick(
                pick_id=pick.id,
                current_value=value,
                change_dollars=value - start,
                change_percent=((value - start) / start * 100) if start else 0.0,
            )
        be.record_applied_corporate_action(
            plan.symbol_key, "symbol_change", int(old_stock.id), TRADE_DATE.isoformat(),
        )
        applied += 1
    if applied and not be.is_corporate_action_applied(SCRIPT_MARKER):
        be.record_applied_corporate_action(
            SCRIPT_MARKER, "manual_repair", int(old_stock.id), TRADE_DATE.isoformat(),
        )
    return applied


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Persist changes (default is dry-run)")
    parser.add_argument("--force", action="store_true", help="Ignore the script marker")
    parser.add_argument("--refresh", action="store_true", help="After --apply, run update_all(force=True)")
    args = parser.parse_args()

    db_name = os.getenv("DB_NAME")
    if not db_name:
        print("DB_NAME not set in environment.", file=sys.stderr)
        return 1
    be = Backend(db_name)
    if be.is_corporate_action_applied(SCRIPT_MARKER) and not args.force:
        print(f"Already applied (marker {SCRIPT_MARKER!r}). Use --force to run again.")
        return 0

    alpaca = AlpacaMarketData()
    if not alpaca.configured:
        print("Alpaca credentials missing.", file=sys.stderr)
        return 1
    ca_data = summarize_corporate_actions_for_date(alpaca, TRADE_DATE)
    plans, warnings = plan_repairs(be, ca_data)
    for line in warnings:
        print(f"WARNING: {line}", file=sys.stderr)

    new_price = alpaca.get_latest_prices([NEW_SYMBOL]).get(NEW_SYMBOL)
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"{mode}: {len(plans)} pick(s) to move {OLD_SYMBOL} -> {NEW_SYMBOL}")
    for line in verification_lines(plans, new_price):
        print(line)
    if not plans:
        return 0
    if not args.apply:
        print("No changes written. Re-run with --apply to persist.")
        return 0

    gl = GameLogic(db_name)
    count = apply_plans(be, plans, new_price=new_price, gl=gl)
    print(f"Updated {count} pick(s).")
    if args.refresh:
        gl.update_all(force=True)
        print("Ran update_all(force=True) to refresh prices and portfolio values.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
