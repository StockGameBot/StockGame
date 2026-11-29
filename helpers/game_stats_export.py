"""Per-pick CSV export of a game's participants and stock purchases."""

from __future__ import annotations

import csv
import io
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from stocks import Backend

CSV_COLUMNS: tuple[str, ...] = (
    "game_id",
    "game_name",
    "start_date",
    "end_date",
    "game_status",
    "user_id",
    "display_name",
    "participation_id",
    "participant_status",
    "datetime_joined",
    "affiliation",
    "portfolio_current_value",
    "portfolio_change_dollars",
    "portfolio_change_percent",
    "pick_id",
    "ticker",
    "exchange",
    "company_name",
    "trade_status",
    "shares",
    "start_value",
    "purchase_price_per_share",
    "purchase_datetime",
    "pick_current_value",
    "pick_change_dollars",
    "pick_change_percent",
    "pick_status",
    "event_label",
    "pick_last_updated",
)

_QUERY = """
SELECT
    g.game_id AS game_id,
    g.name AS game_name,
    g.start_date AS start_date,
    g.end_date AS end_date,
    g.status AS game_status,
    gp.user_id AS user_id,
    u.display_name AS display_name,
    gp.participation_id AS participation_id,
    gp.status AS participant_status,
    gp.datetime_joined AS datetime_joined,
    gp.affiliation AS affiliation,
    gp.current_value AS portfolio_current_value,
    gp.change_dollars AS portfolio_change_dollars,
    gp.change_percent AS portfolio_change_percent,
    sp.pick_id AS pick_id,
    s.ticker AS ticker,
    s.exchange AS exchange,
    s.company_name AS company_name,
    s.trade_status AS trade_status,
    sp.shares AS shares,
    sp.start_value AS start_value,
    sp.datetime_created AS purchase_datetime,
    sp.current_value AS pick_current_value,
    sp.change_dollars AS pick_change_dollars,
    sp.change_percent AS pick_change_percent,
    sp.status AS pick_status,
    sp.event_label AS event_label,
    sp.last_updated AS pick_last_updated
FROM stock_picks sp
JOIN game_participants gp ON gp.participation_id = sp.participation_id
JOIN games g ON g.game_id = gp.game_id
LEFT JOIN stocks s ON s.stock_id = sp.stock_id
LEFT JOIN users u ON u.user_id = gp.user_id
WHERE g.game_id = ?
ORDER BY sp.datetime_created, sp.pick_id
"""


def _purchase_price(shares: Any, start_value: Any) -> Optional[float]:
    try:
        shares_f = float(shares)
        start_f = float(start_value)
    except (TypeError, ValueError):
        return None
    if shares_f <= 0:
        return None
    return round(start_f / shares_f, 6)


def fetch_game_stats_rows(
    db_path: str,
    game_id: str,
    *,
    display_names: Optional[Mapping[int, str]] = None,
) -> list[dict[str, Any]]:
    """Return one dict per pick in ``game_id``, keyed by ``CSV_COLUMNS``."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        raw = conn.execute(_QUERY, (str(game_id),)).fetchall()
    finally:
        conn.close()
    rows: list[dict[str, Any]] = []
    for record in raw:
        row = {key: record[key] for key in record.keys()}
        row["purchase_price_per_share"] = _purchase_price(row["shares"], row["start_value"])
        if display_names:
            override = display_names.get(int(row["user_id"]))
            if override:
                row["display_name"] = override
        rows.append({col: row.get(col) for col in CSV_COLUMNS})
    return rows


def game_stats_user_ids(db_path: str, game_id: str) -> list[int]:
    """Distinct participant user ids with at least one pick in ``game_id``."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        raw = conn.execute(
            """SELECT DISTINCT gp.user_id FROM stock_picks sp
            JOIN game_participants gp ON gp.participation_id = sp.participation_id
            WHERE gp.game_id = ?""",
            (str(game_id),),
        ).fetchall()
    finally:
        conn.close()
    return [int(r[0]) for r in raw]


def rows_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return buf.getvalue().encode("utf-8")


def build_game_stats_csv(
    be: "Backend",
    game_id: str,
    *,
    display_names: Optional[Mapping[int, str]] = None,
) -> tuple[bytes, int]:
    """Return ``(csv_bytes, pick_row_count)`` for ``game_id``."""
    rows = fetch_game_stats_rows(be.sql.db, game_id, display_names=display_names)
    return rows_to_csv_bytes(rows), len(rows)


def live_recurring_game_ids(be: "Backend") -> list[str]:
    """Active public recurring games (default target for admin exports)."""
    try:
        games = be.get_many_games(
            include_public=True,
            include_private=False,
            include_open=False,
            include_active=True,
            include_ended=False,
        )
    except LookupError:
        return []
    return [
        str(game.id)
        for game in games
        if game.template_id is not None and game.status == "active"
    ]
