"""Tests for corporate action helpers, badges, and market schedule."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from helpers import corporate_actions as ca
from helpers.market_schedule import (
    market_update_times,
    should_apply_corporate_actions,
    update_kind_for_time,
)
from helpers.alpaca_client import (
    is_post_open_trade,
    to_db_ticker,
    trade_timestamp_from_snapshot,
)


def test_format_split_badge_imcc_reverse():
    label = ca.format_split_badge(30, 1, "reverse_split")
    assert label == "1:30 Reverse Split"


def test_format_split_badge_forward_two_for_one():
    label = ca.format_split_badge(1, 2, "forward_split")
    assert label == "2:1 Split"


def test_format_cash_merger_badge():
    assert ca.format_cash_merger_badge("FRBA") == "Bought by FRBA"


def test_format_stock_merger_badge():
    assert ca.format_stock_merger_badge("LEG", "SGI") == "LEG & SGI Merger"


def test_market_update_times_includes_pre_and_post():
    times = market_update_times()
    assert times[0].hour == 9 and times[0].minute == 15
    assert times[1].hour == 9 and times[1].minute == 30
    assert times[-1].hour == 16 and times[-1].minute == 15
    assert len(times) >= 27


def test_update_kind_for_open_and_pre():
    ny = ZoneInfo("America/New_York")
    assert update_kind_for_time(datetime(2026, 8, 27, 9, 15, tzinfo=ny)) == "pre_open"
    assert update_kind_for_time(datetime(2026, 8, 27, 9, 30, tzinfo=ny)) == "market"
    assert update_kind_for_time(datetime(2026, 8, 27, 16, 15, tzinfo=ny)) == "post_close"
    assert should_apply_corporate_actions(datetime(2026, 8, 27, 9, 30, tzinfo=ny))


def test_is_post_open_trade():
    trade_date = date(2026, 8, 27)
    ny = ZoneInfo("America/New_York")
    open_ms = int(datetime(2026, 8, 27, 9, 31, tzinfo=ny).timestamp() * 1000)
    pre_ms = int(datetime(2026, 8, 27, 9, 0, tzinfo=ny).timestamp() * 1000)
    iso_open = "2026-08-27T13:31:00.123456789Z"
    iso_pre = "2026-08-27T13:00:00.000000000Z"
    assert is_post_open_trade({"latestTrade": {"t": open_ms, "p": 3.39}}, trade_date)
    assert not is_post_open_trade({"latestTrade": {"t": pre_ms, "p": 0.11}}, trade_date)
    assert is_post_open_trade({"latestTrade": {"t": iso_open, "p": 3.39}}, trade_date)
    assert not is_post_open_trade({"latestTrade": {"t": iso_pre, "p": 0.11}}, trade_date)


def test_trade_timestamp_from_iso_string():
    ts = trade_timestamp_from_snapshot(
        {"latestTrade": {"t": "2026-08-27T19:59:59.726877013Z", "p": 1.0}}
    )
    assert ts is not None
    assert ts.year == 2026 and ts.month == 8 and ts.day == 27
    assert ts.hour == 19 and ts.minute == 59


def test_apply_reverse_split_updates_shares(be, mocker):
    from stocks import GameLogic

    logic = GameLogic(be.sql.db)
    be.add_stock("IMCC", "nasdaq", "IMCC Inc")
    stock = be.get_stock("IMCC")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "Split Game", "2026-01-01", starting_money=1000, total_picks=1)
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(
        pick_id=picks[0].id,
        shares=9000.0,
        start_value=1000.0,
        current_value=1000.0,
        status="owned",
    )
    trade_date = date(2026, 8, 27)
    payload = ca.format_split_badge(30, 1, "reverse_split")
    be.insert_staged_corporate_action(
        alpaca_ca_id="ca-imcc-test",
        action_type="reverse_split",
        stock_id=stock.id,
        pick_id=picks[0].id,
        share_factor=1 / 30,
        payload='{"badge": "' + payload + '", "ex_date": "2026-08-26"}',
        trade_date=trade_date.isoformat(),
        datetime_staged="2026-08-27 09:00:00",
    )
    report = ca.apply_staged_corporate_actions(
        be, logic, trade_date, {}, phase="pre_price"
    )
    assert report.applied == 1
    updated = be.get_stock_pick(picks[0].id)
    assert updated.shares == pytest.approx(300.0)
    assert updated.event_label == "1:30 Reverse Split"


def test_buy_stock_rejects_delisted(fe, mocker):
    be = fe.be
    be.add_stock("DEAD", "nasdaq", "Dead Co")
    stock = be.get_stock("DEAD")
    be.set_stock_trade_status(stock.id, "delisted")
    owner_id = 10
    game_id = be.add_game(owner_id, "G", "2026-01-01", starting_money=1000, total_picks=1)
    be.add_participant(owner_id, game_id, force_active=True)
    mocker.patch.object(fe.gl, "find_stock", return_value="DEAD")
    with pytest.raises(ValueError, match="delisted"):
        fe.buy_stock(user_id=owner_id, game_id=game_id, ticker="DEAD")


def test_buy_stock_rejects_untradeable_on_alpaca(fe, mocker):
    be = fe.be
    be.add_stock("ZEUS", "nasdaq", "ZEUS")
    owner_id = 10
    game_id = be.add_game(owner_id, "G", "2026-01-01", starting_money=1000, total_picks=1)
    be.add_participant(owner_id, game_id, force_active=True)
    mocker.patch.object(fe.gl, "find_stock", return_value="ZEUS")
    mocker.patch.object(fe.gl.alpaca, "verify_equity_buyable", return_value=False)
    with pytest.raises(ValueError, match="not tradeable"):
        fe.buy_stock(user_id=owner_id, game_id=game_id, ticker="ZEUS")


def test_portfolio_event_badge_render():
    from helpers.views import StockPortfolioImageGenerator
    from PIL import Image, ImageDraw

    gen = StockPortfolioImageGenerator()
    img = Image.new("RGB", (800, 120), gen.colors["bg"])
    draw = ImageDraw.Draw(img)
    gen._draw_stock_title(
        draw,
        40,
        {
            "stock_ticker": "IMCC",
            "company_name": "IMCC Inc",
            "event_label": "1:30 Reverse Split",
        },
    )


def test_split_price_retry_waits_for_post_open_trade(mocker):
    from helpers.alpaca_client import AlpacaMarketData

    trade_date = date(2026, 8, 27)
    ny = ZoneInfo("America/New_York")
    pre_ms = int(datetime(2026, 8, 27, 9, 0, tzinfo=ny).timestamp() * 1000)
    open_ms = int(datetime(2026, 8, 27, 9, 31, tzinfo=ny).timestamp() * 1000)
    alpaca = AlpacaMarketData(api_key="k", secret_key="s")
    calls = {"n": 0}

    def fake_fetch(symbols, *, attempts=3):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"IMCC": {"latestTrade": {"t": pre_ms, "p": 0.11}}}
        return {"IMCC": {"latestTrade": {"t": open_ms, "p": 3.39}}}

    mocker.patch.object(alpaca, "_fetch_snapshots_with_retries", side_effect=fake_fetch)
    mocker.patch("helpers.alpaca_client.time.sleep")
    prices = alpaca.get_latest_prices(
        ["IMCC"],
        split_tickers={"IMCC"},
        trade_date=trade_date,
    )
    assert prices["IMCC"] == pytest.approx(3.39)
    assert calls["n"] >= 2


def test_delisted_pick_value_unchanged_on_update(be, mocker):
    from stocks import GameLogic

    logic = GameLogic(be.sql.db)
    be.add_stock("DEAD", "nasdaq", "Dead Co")
    stock = be.get_stock("DEAD")
    be.set_stock_trade_status(stock.id, "delisted")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-01-01", starting_money=1000, total_picks=1)
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(
        pick_id=picks[0].id,
        shares=100.0,
        start_value=500.0,
        current_value=500.0,
        change_dollars=0.0,
        change_percent=0.0,
        status="owned",
        event_label="Delisted",
    )
    logic._latest_prices = {"DEAD": 999.0}
    mocker.patch.object(logic, "_is_market_hours", return_value=True)
    logic.update_stock_picks(game_id=game_id, force=True)
    updated = be.get_stock_pick(picks[0].id)
    assert updated.current_value == pytest.approx(500.0)


def test_apply_name_change_renames_ticker_and_sets_badge(be, mocker):
    from stocks import GameLogic

    logic = GameLogic(be.sql.db)
    be.add_stock("AIHS", "nasdaq", "Old Name")
    stock = be.get_stock("AIHS")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-01-01", starting_money=1000, total_picks=1)
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(pick_id=picks[0].id, status="owned", shares=10.0)
    trade_date = date(2026, 8, 27)
    payload = '{"old_symbol": "AIHS", "new_symbol": "NEWS", "badge": "Renamed from AIHS"}'
    be.insert_staged_corporate_action(
        alpaca_ca_id="ca-rename",
        action_type="name_change",
        stock_id=stock.id,
        pick_id=None,
        share_factor=None,
        payload=payload,
        trade_date=trade_date.isoformat(),
        datetime_staged="2026-08-27 09:00:00",
    )
    be.insert_staged_corporate_action(
        alpaca_ca_id="ca-rename:pick:1",
        action_type="name_change_pick",
        stock_id=stock.id,
        pick_id=picks[0].id,
        share_factor=None,
        payload=payload,
        trade_date=trade_date.isoformat(),
        datetime_staged="2026-08-27 09:00:00",
    )
    ca.apply_staged_corporate_actions(be, logic, trade_date, {}, phase="all")
    renamed = be.get_stock(stock.id)
    assert renamed.ticker == "NEWS"
    updated = be.get_stock_pick(picks[0].id)
    assert updated.event_label == "Renamed from AIHS"


def test_apply_cash_merger_freezes_value(be, mocker):
    from stocks import GameLogic

    logic = GameLogic(be.sql.db)
    be.add_stock("LEG", "nyse", "Leggett")
    stock = be.get_stock("LEG")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-01-01", starting_money=1000, total_picks=1)
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(
        pick_id=picks[0].id,
        shares=10.0,
        start_value=100.0,
        current_value=100.0,
        status="owned",
    )
    trade_date = date(2026, 8, 27)
    payload = (
        '{"rate": 12.5, "acquirer_symbol": "FRBA", '
        '"badge": "Bought by FRBA", "action_type": "cash_merger"}'
    )
    be.insert_staged_corporate_action(
        alpaca_ca_id="ca-cash",
        action_type="cash_merger",
        stock_id=stock.id,
        pick_id=picks[0].id,
        share_factor=None,
        payload=payload,
        trade_date=trade_date.isoformat(),
        datetime_staged="2026-08-27 09:30:00",
    )
    report = ca.apply_staged_corporate_actions(
        be, logic, trade_date, {}, phase="post_price"
    )
    assert report.applied == 1
    updated = be.get_stock_pick(picks[0].id)
    assert updated.current_value == pytest.approx(125.0)
    assert updated.event_label == "Bought by FRBA"
    assert be.get_stock(stock.id).trade_status == "merged"


def test_stage_corporate_actions_includes_owned_pick_in_open_started_game(be, mocker):
    be.add_stock("NXGL", "nasdaq", "Nexgel")
    stock = be.get_stock("NXGL")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-10-01", starting_money=1000, total_picks=1)
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(
        pick_id=picks[0].id,
        shares=100.0,
        start_value=1000.0,
        current_value=1000.0,
        status="owned",
    )
    trade_date = date(2026, 10, 12)

    class FakeAlpaca:
        configured = True

        def fetch_corporate_actions_for_date(self, _date):
            return {
                "reverse_splits": [
                    {
                        "id": "ca-nxgl",
                        "symbol": "NXGL",
                        "old_rate": 10,
                        "new_rate": 1,
                        "ex_date": "2026-10-12",
                    }
                ]
            }

    report = ca.stage_corporate_actions(be, FakeAlpaca(), trade_date, force_if_empty=True)
    assert report.splits == 1
    assert report.picks_staged == 1


def test_stage_corporate_actions_skips_pending_buy(be, mocker):
    be.add_stock("SPLT", "nasdaq", "Split Co")
    stock = be.get_stock("SPLT")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-01-01", starting_money=1000, total_picks=2)
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(pick_id=picks[0].id, status="pending_buy")
    trade_date = date(2026, 8, 27)

    class FakeAlpaca:
        configured = True

        def fetch_corporate_actions_for_date(self, _date):
            return {
                "reverse_splits": [
                    {
                        "id": "ca-splt",
                        "symbol": "SPLT",
                        "old_rate": 10,
                        "new_rate": 1,
                    }
                ]
            }

    report = ca.stage_corporate_actions(be, FakeAlpaca(), trade_date, force_if_empty=True)
    assert report.splits == 1
    assert report.picks_staged == 0
    assert be.count_staged_corporate_actions(trade_date.isoformat()) == 0


def test_buy_stock_outcome_delisted_message(fe, mocker):
    import discord_bot as db

    be = fe.be
    be.add_stock("DEAD", "nasdaq", "Dead Co")
    stock = be.get_stock("DEAD")
    be.set_stock_trade_status(stock.id, "delisted")
    owner_id = 10
    game_id = be.add_game(owner_id, "G", "2026-01-01", starting_money=1000, total_picks=1)
    be.add_participant(owner_id, game_id, force_active=True)
    mocker.patch.object(fe, "buy_stock", side_effect=ValueError(
        "Stock was delisted and can no longer be purchased."
    ))
    mocker.patch.object(db, "fe", fe)
    status, _title, description = db._buy_stock_outcome(owner_id, game_id, "DEAD")
    assert status == "failed"
    assert "delisted" in description.lower()


def test_pick_should_receive_split_skips_post_ex_date_purchase():
    from types import SimpleNamespace

    pick = SimpleNamespace(
        datetime_created="2026-09-02 12:00:00",
        event_label=None,
        shares=300.0,
        start_value=1000.0,
    )
    assert not ca._pick_should_receive_split(
        pick,
        date(2026, 9, 3),
        1 / 30,
        ex_date=date(2026, 8, 27),
    )


def test_pick_should_receive_split_allows_pre_ex_date_purchase():
    from types import SimpleNamespace

    pick = SimpleNamespace(
        datetime_created="2026-08-20 12:00:00",
        event_label=None,
        shares=9000.0,
        start_value=1000.0,
    )
    assert ca._pick_should_receive_split(
        pick,
        date(2026, 8, 27),
        1 / 30,
        ex_date=date(2026, 8, 27),
    )


def test_stage_corporate_actions_skips_post_ex_date_owned_pick(be, mocker):
    be.add_stock("IMCC", "nasdaq", "IM Cannabis")
    stock = be.get_stock("IMCC")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-09-01", starting_money=1000, total_picks=1)
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(
        pick_id=picks[0].id,
        shares=294.0,
        start_value=1000.0,
        current_value=1000.0,
        status="owned",
    )
    be.sql.update(
        table="stock_picks",
        filters={"pick_id": picks[0].id},
        items={"datetime_created": "2026-09-02 10:00:00"},
    )
    trade_date = date(2026, 9, 3)

    class FakeAlpaca:
        configured = True

        def fetch_corporate_actions_for_date(self, _date):
            return {
                "reverse_splits": [
                    {
                        "id": "ca-imcc-sep",
                        "symbol": "IMCC",
                        "old_rate": 30,
                        "new_rate": 1,
                        "ex_date": "2026-08-27",
                        "process_date": "2026-09-03",
                    }
                ]
            }

    report = ca.stage_corporate_actions(be, FakeAlpaca(), trade_date, force_if_empty=True)
    assert report.splits == 1
    assert report.split_symbols == ["IMCC"]
    assert report.picks_staged == 0


def test_merge_event_label_appends_splits():
    first = ca.format_split_badge(4, 1, "reverse_split")
    second = ca.format_split_badge(8, 1, "reverse_split")
    merged = ca.merge_event_label(first, second)
    assert merged == f"{first}{ca.EVENT_LABEL_SPLIT_SEP}{second}"
    assert ca.merge_event_label(merged, second) == merged


def test_pick_with_split_badge_still_eligible_for_later_split():
    from types import SimpleNamespace

    pick = SimpleNamespace(
        datetime_created="2026-10-01 12:00:00",
        event_label="1:4 Reverse Split",
        shares=1000.0,
        start_value=1000.0,
    )
    assert ca._pick_should_receive_split(
        pick,
        date(2026, 10, 23),
        1 / 8,
        ex_date=date(2026, 10, 23),
    )


def test_second_reverse_split_same_month_stages_and_applies(be, mocker):
    from stocks import GameLogic

    logic = GameLogic(be.sql.db)
    be.add_stock("NIVF", "nasdaq", "NewGenIvf")
    stock = be.get_stock("NIVF")
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-10-01", starting_money=1000, total_picks=1)
    be.update_game(game_id, status="active")
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    picks = be.get_many_stock_picks(participant_id=participant.id)
    be.update_stock_pick(
        pick_id=picks[0].id,
        shares=8000.0,
        start_value=1000.0,
        current_value=1000.0,
        status="owned",
    )

    badge1 = ca.format_split_badge(4, 1, "reverse_split")
    trade1 = date(2026, 10, 12)
    be.insert_staged_corporate_action(
        alpaca_ca_id="ca-nivf-oct12",
        action_type="reverse_split",
        stock_id=stock.id,
        pick_id=picks[0].id,
        share_factor=0.25,
        payload='{"badge": "' + badge1 + '", "ex_date": "2026-10-12"}',
        trade_date=trade1.isoformat(),
        datetime_staged="2026-10-12 09:00:00",
    )
    ca.apply_staged_corporate_actions(be, logic, trade1, {}, phase="pre_price")
    after_first = be.get_stock_pick(picks[0].id)
    assert after_first.shares == pytest.approx(2000.0)
    assert after_first.event_label == badge1

    class FakeAlpaca:
        configured = True

        def fetch_corporate_actions_for_date(self, d):
            if d == date(2026, 10, 23):
                return {
                    "reverse_splits": [
                        {
                            "id": "ca-nivf-oct23",
                            "symbol": "NIVF",
                            "old_rate": 8,
                            "new_rate": 1,
                            "ex_date": "2026-10-23",
                        }
                    ]
                }
            return {}

    report = ca.stage_corporate_actions(
        be, FakeAlpaca(), date(2026, 10, 23), force_if_empty=True,
    )
    assert report.picks_staged == 1

    trade2 = date(2026, 10, 23)
    apply_report = ca.apply_staged_corporate_actions(
        be, logic, trade2, {}, phase="pre_price",
    )
    assert apply_report.applied == 1
    after_second = be.get_stock_pick(picks[0].id)
    assert after_second.shares == pytest.approx(250.0)
    badge2 = ca.format_split_badge(8, 1, "reverse_split")
    assert badge2 in after_second.event_label
    assert badge1 in after_second.event_label
    assert be.is_corporate_action_applied(f"ca-nivf-oct12:pick:{picks[0].id}")
    assert be.is_corporate_action_applied(f"ca-nivf-oct23:pick:{picks[0].id}")


def _owned_pick(be, ticker: str, shares: float, start_value: float = 1000.0):
    be.add_stock(ticker, "nasdaq", f"{ticker} Inc")
    stock = be.get_stock(ticker)
    be.add_user(1, "discord", "player")
    game_id = be.add_game(1, "G", "2026-11-01", starting_money=1000, total_picks=1)
    be.update_game(game_id, status="active")
    be.add_participant(1, game_id, force_active=True)
    participant = be.get_many_participants(user_id=1, game_id=game_id)[0]
    be.add_stock_pick(participant.id, stock.id)
    pick = be.get_many_stock_picks(participant_id=participant.id)[0]
    be.update_stock_pick(
        pick_id=pick.id,
        shares=shares,
        start_value=start_value,
        current_value=start_value,
        status="owned",
    )
    return stock, pick


def test_reverse_split_with_new_symbol_moves_pick_to_new_ticker(be, mocker):
    from stocks import GameLogic

    logic = GameLogic(be.sql.db)
    old_stock, pick = _owned_pick(be, "PASG", 275.1)
    be.add_stock("RMTX", "nasdaq", "Remetrix")
    new_stock = be.get_stock("RMTX")

    class FakeAlpaca:
        configured = True

        def fetch_corporate_actions_for_date(self, d):
            return {
                "reverse_splits": [
                    {
                        "id": "ca-pasg",
                        "symbol": "PASG",
                        "new_symbol": "RMTX",
                        "old_rate": 6,
                        "new_rate": 1,
                        "ex_date": "2026-11-25",
                    }
                ]
            }

    trade = date(2026, 11, 25)
    ca.stage_corporate_actions(be, FakeAlpaca(), trade, force_if_empty=True)
    report = ca.apply_staged_corporate_actions(be, logic, trade, {}, phase="pre_price")

    assert report.applied == 1
    updated = be.get_stock_pick(pick.id)
    assert updated.stock_id == new_stock.id
    assert updated.shares == pytest.approx(45.85)
    assert "1:6 Reverse Split" in updated.event_label
    assert "Renamed from PASG" in updated.event_label
    assert be.get_stock(old_stock.id).trade_status == "merged"
    assert "RMTX" in report.split_tickers


def test_split_new_symbol_ignores_same_ticker():
    assert ca.split_new_symbol({"symbol": "ABC", "new_symbol": "ABC"}) is None
    assert ca.split_new_symbol({"symbol": "ABC"}) is None
    assert ca.split_new_symbol({"symbol": "PASG", "new_symbol": "rmtx"}) == "RMTX"


def test_same_day_splits_stage_in_ex_date_order(be, mocker):
    _owned_pick(be, "ZZZ", 1000.0)

    class FakeAlpaca:
        configured = True

        def fetch_corporate_actions_for_date(self, d):
            return {
                "reverse_splits": [
                    {"id": "b", "symbol": "ZZZ", "old_rate": 10, "new_rate": 1, "ex_date": "2026-11-25"},
                    {"id": "a", "symbol": "ZZZ", "old_rate": 2, "new_rate": 1, "ex_date": "2026-11-24"},
                ]
            }

    ca.stage_corporate_actions(be, FakeAlpaca(), date(2026, 11, 25), force_if_empty=True)
    staged = be.get_staged_corporate_actions("2026-11-25")
    assert [row["alpaca_ca_id"] for row in staged] == ["a", "b"]


def _load_pasg_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "repair_pasg_rmtx_merger.py"
    spec = importlib.util.spec_from_file_location("repair_pasg_rmtx_merger", path)
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _pasg_ca_data(mod):
    return {
        "reverse_splits": [
            {
                "id": mod.EXPECTED_CA_ID,
                "symbol": "PASG",
                "new_symbol": "RMTX",
                "old_rate": 6,
                "new_rate": 1,
                "ex_date": "2026-11-25",
            }
        ]
    }


def test_pasg_repair_moves_split_pick_without_resplitting(be):
    mod = _load_pasg_script()
    old_stock, pick = _owned_pick(be, "PASG", 45.85)
    be.update_stock_pick(pick_id=pick.id, event_label="1:6 Reverse Split")
    be.record_applied_corporate_action(
        f"{mod.EXPECTED_CA_ID}:pick:{pick.id}", "reverse_split", old_stock.id, "2026-11-25",
    )
    be.add_stock("RMTX", "nasdaq", "Remetrix")
    rmtx = be.get_stock("RMTX")

    plans, warnings = mod.plan_repairs(be, _pasg_ca_data(mod))
    assert not warnings
    assert len(plans) == 1
    assert plans[0].apply_split is False
    assert plans[0].new_shares == pytest.approx(45.85)
    lines = mod.verification_lines(plans, 23.635)
    assert "PASG->RMTX" in lines[0] and "$1,083.66" in lines[0]

    assert mod.apply_plans(be, plans, new_price=23.635) == 1
    updated = be.get_stock_pick(pick.id)
    assert updated.stock_id == rmtx.id
    assert updated.shares == pytest.approx(45.85)
    assert updated.current_value == pytest.approx(1083.66, abs=0.01)
    assert updated.event_label == "1:6 Reverse Split · Renamed from PASG"
    assert be.get_stock(old_stock.id).trade_status == "merged"
    assert be.is_corporate_action_applied(mod.SCRIPT_MARKER)

    again, _ = mod.plan_repairs(be, _pasg_ca_data(mod))
    assert again == []


def test_pasg_repair_badge_without_key_does_not_resplit(be):
    mod = _load_pasg_script()
    _, pick = _owned_pick(be, "PASG", 45.85)
    be.update_stock_pick(pick_id=pick.id, event_label="1:6 Reverse Split")
    plans, warnings = mod.plan_repairs(be, _pasg_ca_data(mod))
    assert plans[0].apply_split is False
    assert any("NOT re-splitting" in w for w in warnings)


def test_pasg_repair_applies_missing_split(be):
    mod = _load_pasg_script()
    _, pick = _owned_pick(be, "PASG", 275.1)
    be.add_stock("RMTX", "nasdaq", "Remetrix")
    plans, _ = mod.plan_repairs(be, _pasg_ca_data(mod))
    assert plans[0].apply_split is True
    mod.apply_plans(be, plans)
    updated = be.get_stock_pick(pick.id)
    assert updated.shares == pytest.approx(45.85)
    assert be.is_corporate_action_applied(f"{mod.EXPECTED_CA_ID}:pick:{pick.id}")

