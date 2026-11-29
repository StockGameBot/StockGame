"""Ended recurring leaderboard archive (7-day hold, then one condensed post)."""

from __future__ import annotations

import asyncio
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import helpers.leaderboard_push as lp


def _ended_recurring_game(be, *, end_date: str, message_ids: str = "111,222,333,444"):
    be.add_user(10, "discord", "owner")
    template_id = be.add_game_template(
        user_id=10, name="arch-tpl", start_date="2026-10-01",
    )
    game_id = be.add_game(
        user_id=10,
        name="Archive Game",
        start_date="2026-10-01",
        end_date="2026-10-31",
        template_id=template_id,
    )
    be.sql.update(
        table="games",
        filters={"game_id": game_id},
        items={
            "status": "ended",
            "end_date": end_date,
            "leaderboard_final_pushed": 1,
            "leaderboard_message_id": message_ids,
        },
    )
    return game_id, template_id


def test_pending_archive_respects_seven_day_hold(be):
    game_id, _ = _ended_recurring_game(be, end_date="2026-11-30")
    assert be.get_games_pending_leaderboard_archive(date(2026, 12, 6)) == ()
    due = be.get_games_pending_leaderboard_archive(date(2026, 12, 7))
    assert [str(g.id) for g in due] == [str(game_id)]

    be.update_game(game_id, leaderboard_archived=True)
    assert be.get_games_pending_leaderboard_archive(date(2026, 12, 31)) == ()


def test_migration_marks_previously_ended_games_archived(db_path):
    import sqlite3

    from db_schema import _migrate_0_2_8_to_0_2_9, create

    create(db_path, upgrade=False)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO games (game_id, name, owner_user_id, start_money, pick_count,
        start_date, status, datetime_created) VALUES
        ('OLD01', 'Old', 1, 10000, 10, '2026-09-01', 'ended', '2026-09-01 00:00:00'),
        ('NEW01', 'New', 1, 10000, 10, '2026-11-01', 'active', '2026-11-01 00:00:00')"""
    )
    conn.commit()
    conn.close()
    _migrate_0_2_8_to_0_2_9(db_path)
    conn = sqlite3.connect(db_path)
    rows = dict(conn.execute("SELECT game_id, leaderboard_archived FROM games").fetchall())
    conn.close()
    assert rows == {"OLD01": 1, "NEW01": 0}


def test_build_archive_embed_lists_top_three_and_fund():
    game = SimpleNamespace(id="66WUB", name="Official LS Monthly Game Nov 2026", end_date=date(2026, 11, 30))
    players = [
        {"display_name": "Ann", "current_value": 10112.71, "change_percent": 1.13},
        {"display_name": "Bob", "current_value": 9850.0, "change_percent": -1.5},
        {"display_name": "Cat", "current_value": 9720.0, "change_percent": -2.8},
    ]
    stats = {
        "atrioc": {"dollars": -50.0, "percent": -0.5, "members": 3},
        "working_class": {"dollars": 113.0, "percent": 1.13, "members": 2},
        "independent": {"dollars": 900.0, "percent": 9.0, "members": 4},
        "aiden": {"dollars": 0.0, "percent": 50.0, "members": 0},
    }
    embed = lp.build_archive_embed(game, players, stats)
    assert embed.title == "📦 Official LS Monthly Game Nov 2026 (66WUB)"
    desc = embed.description or ""
    assert "**1st** — Ann · $10,112.71 (+1.13%)" in desc
    assert "**3rd** — Cat · $9,720.00 (-2.80%)" in desc
    assert "**Top fund** — The Working Class · +1.13%" in desc
    assert embed.footer.text == "Game ID 66WUB · Ended 2026-11-30"


def test_archive_game_posts_single_message_and_deletes_pages(be):
    game_id, template_id = _ended_recurring_game(be, end_date="2026-10-31")
    game = be.get_game(game_id)
    template = SimpleNamespace(affiliations_enabled=True, leaderboard_channel_id="99")

    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = MagicMock()
    channel.send = AsyncMock(return_value=SimpleNamespace(id=999))
    deleted: list[str] = []

    async def fake_delete(_channel, message_id):
        deleted.append(message_id)

    players = [{"user_id": 1, "display_name": "Ann", "current_value": 10500.0,
                "change_percent": 5.0, "picks": []}]
    fe = SimpleNamespace(be=be)
    pages = [BytesIO(b"p1"), BytesIO(b"p2"), BytesIO(b"p3"), BytesIO(b"p4")]

    with patch.object(lp, "_gather_push_inputs", new=AsyncMock(return_value=(players, [], True, {}))), \
         patch.object(lp, "render_push_pages", return_value=(discord.Embed(), pages, BytesIO(b"fund"), "fp", False)), \
         patch.object(lp, "_delete_message_quiet", side_effect=fake_delete):
        result = asyncio.run(
            lp.archive_game_leaderboard(channel=channel, game=game, template=template, fe=fe)
        )

    assert result == "999"
    files = channel.send.await_args.kwargs["files"]
    assert [f.filename for f in files] == [
        "leaderboard_1.png", "leaderboard_2.png", "leaderboard_3.png", "leaderboard_4.png",
        lp.AFFILIATION_IMAGE_FILENAME,
    ]
    assert deleted == ["111", "222", "333", "444"]
    updated = be.get_game(game_id)
    assert updated.leaderboard_archived is True
    assert updated.leaderboard_archive_message_id == "999"
    assert updated.leaderboard_message_id is None
