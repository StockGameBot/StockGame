"""Tests for the per-pick game stats CSV export."""

from __future__ import annotations

import csv
import io

from helpers import game_stats_export as gse


def _seed(be):
    be.add_user(1, "discord", "alice")
    be.add_user(2, "discord", "bob")
    game_id = be.add_game(1, "Stats Game", "2026-11-01", starting_money=2000, total_picks=2)
    be.add_stock("AAPL", "nasdaq", "Apple")
    be.add_stock("MSFT", "nasdaq", "Microsoft")
    aapl = be.get_stock("AAPL")
    msft = be.get_stock("MSFT")
    for uid in (1, 2):
        be.add_participant(uid, game_id, force_active=True)
    p1 = be.get_many_participants(user_id=1, game_id=game_id)[0]
    p2 = be.get_many_participants(user_id=2, game_id=game_id)[0]
    be.add_stock_pick(p1.id, aapl.id)
    be.add_stock_pick(p1.id, msft.id)
    be.add_stock_pick(p2.id, aapl.id)
    pick = be.get_many_stock_picks(participant_id=p1.id, stock_id=aapl.id)[0]
    be.update_stock_pick(
        pick_id=pick.id, shares=4.0, start_value=1000.0, current_value=1100.0, status="owned",
    )
    return game_id


def test_build_game_stats_csv_rows_and_header(be):
    game_id = _seed(be)
    data, count = gse.build_game_stats_csv(be, str(game_id), display_names={2: "Bobby"})
    assert count == 3
    reader = csv.DictReader(io.StringIO(data.decode("utf-8")))
    assert tuple(reader.fieldnames or ()) == gse.CSV_COLUMNS
    rows = list(reader)
    assert len(rows) == 3
    owned = next(r for r in rows if r["pick_status"] == "owned")
    assert owned["ticker"] == "AAPL"
    assert float(owned["purchase_price_per_share"]) == 250.0
    assert owned["game_name"] == "Stats Game"
    bob_rows = [r for r in rows if r["user_id"] == "2"]
    assert bob_rows and bob_rows[0]["display_name"] == "Bobby"
    pending = [r for r in rows if r["pick_status"] == "pending_buy"]
    assert all(r["purchase_price_per_share"] == "" for r in pending)


def test_game_stats_user_ids(be):
    game_id = _seed(be)
    assert sorted(gse.game_stats_user_ids(be.sql.db, str(game_id))) == [1, 2]


def test_live_recurring_game_ids_filters_template(be):
    be.add_user(1, "discord", "alice")
    game_id = be.add_game(1, "Plain", "2026-11-01")
    be.update_game(game_id, status="active")
    assert gse.live_recurring_game_ids(be) == []
