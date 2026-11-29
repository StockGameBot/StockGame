"""Build and post/edit recurring leaderboard push messages in Discord.

Top 20 players are split across up to four messages (5 players each). The game
title appears only on the first image; the stats embed always sits on the last
message. Extra messages are deleted when the player count shrinks.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta
from io import BytesIO
from typing import Any, Awaitable, Callable, Optional

import discord
import pytz
# from PIL import Image
# import requests

# from helpers.final_standings_podium import get_podium_generator
from helpers.recurring_leaderboard_image import get_recurring_generator
from helpers.affiliations import (
    AFFILIATION_DISPLAY,
    INDEPENDENT_KEY,
    aggregate_affiliation_stats,
    format_dollar_gain,
)
from helpers.affiliation_performance_image import create_affiliation_performance_image

AFFILIATION_IMAGE_FILENAME = "affiliation_performance.png"

logger = logging.getLogger("LeaderboardPush")

PUSH_PERMS = (
    discord.Permissions.view_channel,
    discord.Permissions.send_messages,
    discord.Permissions.embed_links,
    discord.Permissions.attach_files,
)

PUSH_PAGE_SIZE = 5
PUSH_MAX_PLAYERS = 20

# game_id -> (fingerprint, list of PNG bytes per page)
_push_image_cache: dict[str, tuple[str, list[bytes]]] = {}


def bot_can_push_to_channel(channel: discord.abc.GuildChannel, me: discord.Member) -> bool:
    """Return True if the bot can view, send, embed, and attach in ``channel``."""
    perms = channel.permissions_for(me)
    return bool(
        perms.view_channel
        and perms.send_messages
        and perms.embed_links
        and perms.attach_files
    )


def _et_now() -> datetime:
    return datetime.now(pytz.timezone("America/New_York"))


def _format_hours_line(game, *, final: bool = False) -> str:
    now = _et_now().replace(tzinfo=None)
    start = datetime.combine(game.start_date, datetime.min.time())
    elapsed = max(0, int((now - start).total_seconds() // 3600))
    if final or getattr(game, "status", None) == "ended":
        return f"Game complete · **{elapsed}**h played"
    if game.end_date is None:
        return f"{elapsed}h elapsed · ongoing"
    end = datetime.combine(game.end_date, datetime.max.time().replace(microsecond=0))
    remaining = int((end - now).total_seconds() // 3600)
    if remaining < 0:
        return f"{elapsed}h elapsed · ended"
    return f"{elapsed}h elapsed · {remaining}h remaining"


def build_push_embed(
    game,
    *,
    final: bool = False,
    best_pick: Optional[dict] = None,
    worst_pick: Optional[dict] = None,
) -> discord.Embed:
    """Short playful stats embed for a recurring leaderboard push."""
    d_chg = float(game.change_dollars or 0)
    p_chg = float(game.change_percent or 0)
    gain_text = format_dollar_gain(d_chg)
    if final:
        fund_line = (
            f"The fund **was** {('up' if d_chg >= 0 else 'down')} "
            f"**{gain_text}** (**{p_chg:+.2f}%**) this month."
        )
        embed = discord.Embed(
            title=f"🛑 {game.name} (ID: {game.id})",
            description=f"{fund_line}\n{_format_hours_line(game, final=True)}",
            color=discord.Color.dark_grey(),
        )
        footer = f"Final standings · {_et_now().strftime('%Y-%m-%d %H:%M')} ET"
    else:
        fund_line = (
            f"The fund is {('up' if d_chg >= 0 else 'down')} "
            f"**{gain_text}** (**{p_chg:+.2f}%**) this month."
        )
        embed = discord.Embed(
            title=f"{'📈' if d_chg >= 0 else '📉'} {game.name} (ID: {game.id})",
            description=f"{fund_line}\n{_format_hours_line(game)}",
            color=discord.Color.green() if d_chg >= 0 else discord.Color.red(),
        )
        footer = f"Last updated · {_et_now().strftime('%Y-%m-%d %H:%M')} ET"
    if best_pick:
        company = best_pick.get("company_name") or best_pick.get("company") or best_pick["ticker"]
        embed.add_field(
            name="Best owned pick",
            value=f"{best_pick['ticker']} - {company} {best_pick['pct']:+.2f}%",
            inline=False,
        )
    if worst_pick:
        company = worst_pick.get("company_name") or worst_pick.get("company") or worst_pick["ticker"]
        embed.add_field(
            name="Worst owned pick",
            value=f"{worst_pick['ticker']} - {company} {worst_pick['pct']:+.2f}%",
            inline=False,
        )
    embed.set_footer(text=footer)
    return embed


def build_join_announcement_embed(game) -> discord.Embed:
    """Embed for a newly opened recurring game (join button, no leaderboard yet)."""
    if game.pick_date:
        pick_line = f"**Pick deadline:** {game.pick_date}"
    else:
        pick_line = "Buy anytime before the game ends"
    end = game.end_date if game.end_date else "TBD"
    embed = discord.Embed(
        title=f"🎮 New game: {game.name}",
        description=(
            f"**Game ID:** `{game.id}`\n"
            f"**Starts:** {game.start_date}\n"
            f"**Ends:** {end}\n"
            f"{pick_line}\n\n"
            "Press **Join Game** below to enter!"
        ),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text=f"Opens for play on {game.start_date}")
    return embed


def collect_player_picks(fe, game_id, user_id: int) -> Optional[list[dict]]:
    """Chip data for one player's holdings, or None when they are not a participant."""
    try:
        participant = fe.be.get_many_participants(game_id=game_id, user_id=user_id)[0]
    except LookupError:
        return None
    try:
        picks = fe.be.get_many_stock_picks(
            participant_id=participant.id,
            status=["owned", "pending_buy", "pending_sell"],
            include_tickers=True,
        )
    except LookupError:
        return []
    picks_data: list[dict] = []
    for pick in picks:
        ticker = pick.stock_ticker or "?"
        company = getattr(pick, "company_name", None) or ticker
        picks_data.append(
            {
                "ticker": ticker,
                "company": company,
                "company_name": company,
                "change_percent": float(pick.change_percent or 0),
                "status": pick.status,
            }
        )
    return picks_data


def collect_push_players(fe, game) -> tuple[list[dict], list[dict]]:
    """Load the leaderboard plus each player's pick chips.

    Returns the player rows and every owned pick's percent change, so the caller
    can resolve live Discord names before the image is rendered.
    """
    info = fe.game_info(game.id, show_leaderboard=True)
    leaderboard = info.leaderboard or []
    players: list[dict] = []
    owned_pcts: list[dict] = []

    for entry in leaderboard:
        picks_data = collect_player_picks(fe, game.id, entry.user_id)
        if picks_data is None:
            continue
        for pick in picks_data:
            if pick["status"] == "owned":
                owned_pcts.append(
                    {
                        "ticker": pick["ticker"],
                        "pct": pick["change_percent"],
                        "company_name": pick.get("company_name") or pick.get("company"),
                    }
                )
        players.append(
            {
                "user_id": entry.user_id,
                "display_name": f"ID({entry.user_id})",
                "current_value": entry.current_value,
                "change_dollars": entry.change_dollars,
                "change_percent": entry.change_percent,
                "days_in_first": getattr(entry, "days_in_first", 0) or 0,
                "joined": entry.joined,
                "affiliation": getattr(entry, "affiliation", None),
                "picks": picks_data,
            }
        )

    return players, owned_pcts


def ranked_top_players(players: list[dict], count: int = 3) -> list[dict]:
    """First ``count`` players in standings order, each tagged with ``rank``."""
    top: list[dict] = []
    for index, player in enumerate(players[:count], start=1):
        row = dict(player)
        row["rank"] = index
        top.append(row)
    return top


def _top_three_players(players: list[dict]) -> list[dict]:
    return ranked_top_players(players, 3)


# def _download_avatar(url: str) -> Optional[Image.Image]:
#     try:
#         response = requests.get(url, timeout=10)
#         response.raise_for_status()
#         return Image.open(BytesIO(response.content)).convert("RGBA")
#     except Exception:
#         return None
#
#
# async def fetch_player_avatars(
#     bot: discord.Client,
#     guild: discord.Guild | None,
#     user_ids: list[int],
# ) -> dict[int, Image.Image]:
#     """Download avatar sources for podium rendering."""
#     avatars: dict[int, Image.Image] = {}
#
#     async def _one(user_id: int) -> None:
#         member: discord.Member | discord.User | None = None
#         if guild is not None:
#             member = guild.get_member(user_id)
#             if member is None:
#                 try:
#                     member = await guild.fetch_member(user_id)
#                 except discord.HTTPException:
#                     member = None
#         if member is None:
#             try:
#                 member = await bot.fetch_user(user_id)
#             except discord.HTTPException:
#                 return
#         url = str(member.display_avatar.url)
#         image = await asyncio.to_thread(_download_avatar, url)
#         if image is not None:
#             avatars[user_id] = image
#
#     await asyncio.gather(*[_one(uid) for uid in user_ids])
#     return avatars


def render_final_standings(game, top3: list[dict]) -> discord.Embed:
    """Build final embed for the top three finishers."""
    owned_pcts: list[dict] = []
    for player in top3:
        for pick in player.get("picks") or []:
            if pick.get("status") == "owned" or "status" not in pick:
                owned_pcts.append(
                    {"ticker": pick.get("ticker"), "pct": pick.get("change_percent", 0)}
                )
    best = max(owned_pcts, key=lambda x: x["pct"]) if owned_pcts else None
    worst = min(owned_pcts, key=lambda x: x["pct"]) if owned_pcts else None
    embed = build_push_embed(game, final=True, best_pick=best, worst_pick=worst)
    # Podium image disabled for now — embed-only final push.
    # image = get_podium_generator().create_image(game.name, top3, avatars=avatars)
    return embed


async def mark_final_leaderboard_pushed(fe, game) -> None:
    """Mark an ended recurring game so its last pushed standings are left in place."""
    await asyncio.to_thread(
        fe.be.update_game,
        game_id=game.id,
        leaderboard_final_pushed=True,
    )
    logger.info("Final leaderboard frozen for game %s (messages unchanged)", game.id)


def parse_leaderboard_message_ids(raw: Optional[str]) -> list[str]:
    """Split a stored comma-separated message-id list into individual snowflakes."""
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def serialize_leaderboard_message_ids(message_ids: list[str]) -> Optional[str]:
    """Join message ids for storage, or None when the list is empty."""
    cleaned = [str(message_id).strip() for message_id in message_ids if str(message_id).strip()]
    return ",".join(cleaned) if cleaned else None


def is_push_nonbuyer(player: dict) -> bool:
    """True when the row has a pick list but no owned holding yet."""
    if "picks" not in player:
        return False
    return not any((pick.get("status") or "owned") == "owned" for pick in player.get("picks") or [])


def _joined_sort_key(player: dict) -> tuple[str, int]:
    joined = player.get("joined")
    stamp = joined.isoformat() if isinstance(joined, datetime) else str(joined or "")
    return (stamp, int(player.get("user_id") or 0))


def rank_push_rows(players: list[dict]) -> list[dict]:
    """Assign standings ranks, folding 2+ non-buyers into one tied band row.

    The band sits where the first non-buyer appeared, is labelled ``start–end``,
    shows the tiebreaker winner (earliest join, then user id) as its name, and
    lists the other non-buyers in tiebreaker order under ``nonbuyer_names``.
    """
    nonbuyers = [player for player in players if is_push_nonbuyer(player)]
    if len(nonbuyers) < 2:
        ranked = []
        for index, player in enumerate(players, start=1):
            row = dict(player)
            row["rank"] = index
            ranked.append(row)
        return ranked

    ordered = sorted(nonbuyers, key=_joined_sort_key)
    band_inserted = False
    ranked: list[dict] = []
    place = 1
    for player in players:
        if is_push_nonbuyer(player):
            if band_inserted:
                continue
            band_inserted = True
            row = dict(ordered[0])
            row["rank"] = place
            row["rank_label"] = f"{place}–{place + len(ordered) - 1}"
            row["nonbuyer_names"] = [
                str(other.get("display_name") or f"ID({other.get('user_id')})")
                for other in ordered[1:]
            ]
            ranked.append(row)
            place += len(ordered)
            continue
        row = dict(player)
        row["rank"] = place
        ranked.append(row)
        place += 1
    return ranked


def chunk_push_players(
    players: list[dict],
    *,
    page_size: int = PUSH_PAGE_SIZE,
    max_players: int = PUSH_MAX_PLAYERS,
) -> list[list[dict]]:
    """Split the top N players into ordered pages of ``page_size``.

    Always returns at least one page so an empty game still gets the stats embed.
    """
    trimmed = list(players[:max_players])
    if not trimmed:
        return [[]]
    return [trimmed[i : i + page_size] for i in range(0, len(trimmed), page_size)]


def _round_float(value: Any, places: int = 4) -> float:
    try:
        return round(float(value or 0), places)
    except (TypeError, ValueError):
        return 0.0


def fingerprint_image_rows(
    game_id: Any,
    game_name: Any,
    players: list[dict],
) -> str:
    """Stable hash of the data that affects leaderboard PNG pixels."""
    rows: list[dict[str, Any]] = []
    for player in players:
        picks_payload = []
        for pick in player.get("picks") or []:
            picks_payload.append(
                {
                    "ticker": str(pick.get("ticker") or pick.get("stock_ticker") or ""),
                    "company": str(pick.get("company") or pick.get("company_name") or ""),
                    "pct": _round_float(pick.get("change_percent")),
                }
            )
        rows.append(
            {
                "user_id": int(player.get("user_id") or 0),
                "rank": int(player.get("rank") or 0),
                "display_name": str(player.get("display_name") or ""),
                "current_value": _round_float(player.get("current_value")),
                "change_dollars": _round_float(player.get("change_dollars")),
                "change_percent": _round_float(player.get("change_percent")),
                "days_in_first": int(player.get("days_in_first") or 0),
                "affiliation": player.get("affiliation"),
                "picks": picks_payload,
                "rank_label": player.get("rank_label"),
                "nonbuyer_names": list(player.get("nonbuyer_names") or []),
            }
        )
    payload = {
        "game_id": str(game_id),
        "game_name": str(game_name),
        "players": rows,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def fingerprint_push_pages(game, players: list[dict]) -> str:
    """Fingerprint for a full push (top 20 rows, ranked across pages)."""
    ranked = [row for page in chunk_push_players(rank_push_rows(players)) for row in page]
    return fingerprint_image_rows(game.id, game.name, ranked)


def _buffers_from_png_bytes(pngs: list[bytes]) -> list[BytesIO]:
    return [BytesIO(data) for data in pngs]


def render_push_pages(
    game,
    players: list[dict],
    owned_pcts: list[dict],
    *,
    created_at: Optional[datetime] = None,
    affiliations_enabled: bool = False,
    affiliation_stats: Optional[dict[str, dict[str, float]]] = None,
) -> tuple[discord.Embed, list[BytesIO], Optional[BytesIO], str, bool]:
    """Build the stats embed plus one PNG buffer per leaderboard page.

    Returns ``(embed, images, affiliation_image, fingerprint, cache_hit)``.
    """
    best = max(owned_pcts, key=lambda x: x["pct"]) if owned_pcts else None
    worst = min(owned_pcts, key=lambda x: x["pct"]) if owned_pcts else None
    embed = build_push_embed(
        game,
        best_pick=best,
        worst_pick=worst,
    )
    affiliation_image: Optional[BytesIO] = None
    if affiliations_enabled and affiliation_stats is not None:
        affiliation_image = create_affiliation_performance_image(
            overall_dollars=float(game.change_dollars or 0),
            overall_percent=float(game.change_percent or 0),
            affiliation_stats=affiliation_stats,
        )
        embed.set_image(url=f"attachment://{AFFILIATION_IMAGE_FILENAME}")
    stamp = created_at or _et_now()
    game_data = {
        "name": game.name,
        "id": game.id,
        "affiliations_enabled": affiliations_enabled,
    }
    fingerprint = fingerprint_push_pages(game, players)
    cache_key = str(game.id)
    cached = _push_image_cache.get(cache_key)
    if cached and cached[0] == fingerprint:
        return embed, _buffers_from_png_bytes(cached[1]), affiliation_image, fingerprint, True

    generator = get_recurring_generator()
    images: list[BytesIO] = []
    png_bytes: list[bytes] = []

    for ranked_page in chunk_push_players(rank_push_rows(players)):
        buf = generator.create_image(
            game_data,
            ranked_page,
            target_n=max(len(ranked_page), 1),
            show_title=False,
            created_at=stamp,
        )
        data = buf.getvalue()
        png_bytes.append(data)
        images.append(BytesIO(data))

    _push_image_cache[cache_key] = (fingerprint, png_bytes)
    return embed, images, affiliation_image, fingerprint, False


def render_push_payload(game, players: list[dict], owned_pcts: list[dict]) -> tuple[discord.Embed, BytesIO]:
    """Compatibility wrapper: embed plus the first page image."""
    embed, images, _affiliation_image, _fingerprint, _hit = render_push_pages(
        game, players, owned_pcts
    )
    return embed, images[0]


def clear_push_image_cache() -> None:
    """Drop all cached push PNGs (tests / manual reset)."""
    _push_image_cache.clear()


def prune_push_image_cache(keep_game_ids: set[str]) -> None:
    """Remove push cache entries for games not in the current push set."""
    for key in list(_push_image_cache):
        if key not in keep_game_ids:
            _push_image_cache.pop(key, None)


def is_unknown_message_error(exc: BaseException) -> bool:
    """True when Discord says the message is gone / not editable."""
    if isinstance(exc, discord.NotFound):
        return True
    if isinstance(exc, discord.HTTPException):
        # 10008 Unknown Message
        code = getattr(exc, "code", None)
        if code == 10008:
            return True
        text = str(exc).lower()
        if "unknown message" in text:
            return True
    return False


async def _delete_message_quiet(channel: discord.TextChannel, message_id: str) -> None:
    try:
        await channel.get_partial_message(int(message_id)).delete()
    except Exception:
        logger.debug("Could not delete leaderboard message %s", message_id, exc_info=True)


async def _upsert_leaderboard_page(
    *,
    channel: discord.TextChannel,
    message_id: Optional[str],
    embed: Optional[discord.Embed],
    image: BytesIO,
    filename: str,
    game_id: Any,
    extra_files: Optional[list[tuple[BytesIO, str]]] = None,
    view: Optional[discord.ui.View] = None,
) -> Optional[str]:
    """Edit one page in place, or send a new message when missing/unknown."""
    image.seek(0)
    attachments: list[discord.File] = [discord.File(image, filename=filename)]
    if extra_files:
        for extra_buf, extra_name in extra_files:
            extra_buf.seek(0)
            attachments.append(discord.File(extra_buf, filename=extra_name))
    edit_kwargs: dict[str, Any] = {"attachments": attachments}
    if embed is None:
        edit_kwargs["embeds"] = []
    else:
        edit_kwargs["embed"] = embed
    if view is not None:
        edit_kwargs["view"] = view

    if message_id:
        try:
            msg = await channel.fetch_message(int(message_id))
            image.seek(0)
            attachments = [discord.File(image, filename=filename)]
            if extra_files:
                for extra_buf, extra_name in extra_files:
                    extra_buf.seek(0)
                    attachments.append(discord.File(extra_buf, filename=extra_name))
            edit_kwargs["attachments"] = attachments
            await msg.edit(**edit_kwargs)
            return str(msg.id)
        except Exception as exc:
            if not is_unknown_message_error(exc):
                logger.warning(
                    "Leaderboard page edit failed (will retry next cycle) game=%s msg=%s: %s",
                    game_id,
                    message_id,
                    exc,
                )
                return message_id
            await _delete_message_quiet(channel, message_id)

    image.seek(0)
    attachments = [discord.File(image, filename=filename)]
    if extra_files:
        for extra_buf, extra_name in extra_files:
            extra_buf.seek(0)
            attachments.append(discord.File(extra_buf, filename=extra_name))
    try:
        if embed is None:
            if view is not None:
                sent = await channel.send(files=attachments, view=view)
            else:
                sent = await channel.send(files=attachments)
        elif view is not None:
            sent = await channel.send(embed=embed, files=attachments, view=view)
        else:
            sent = await channel.send(embed=embed, files=attachments)
    except Exception as exc:
        logger.warning("Leaderboard page send failed for game %s: %s", game_id, exc)
        return None
    return str(sent.id)


async def push_or_edit_leaderboard_message(
    *,
    channel: discord.TextChannel,
    game,
    fe,
    embed: discord.Embed,
    image: BytesIO,
) -> Optional[str]:
    """Compatibility wrapper for a single-image push."""
    return await push_or_edit_leaderboard_messages(
        channel=channel,
        game=game,
        fe=fe,
        embed=embed,
        images=[image],
    )


async def push_or_edit_leaderboard_messages(
    *,
    channel: discord.TextChannel,
    game,
    fe,
    embed: discord.Embed,
    images: list[BytesIO],
    affiliation_image: Optional[BytesIO] = None,
) -> Optional[str]:
    """
    Sync one Discord message per image page.

    The embed is attached only to the last page. Existing messages are edited in
    place; missing pages are sent; leftover messages from a smaller roster are
    deleted. Stored ids are a comma-separated list in ``leaderboard_message_id``.
    """
    if not images:
        images = [BytesIO()]

    existing = parse_leaderboard_message_ids(getattr(game, "leaderboard_message_id", None))
    new_ids: list[str] = []

    for index, image in enumerate(images):
        is_last = index == len(images) - 1
        filename = (
            "recurring_leaderboard.png"
            if len(images) == 1
            else f"recurring_leaderboard_{index + 1}.png"
        )
        join_view = None
        if is_last:
            from helpers.recurring_join_view import recurring_join_view_for_game

            join_view = recurring_join_view_for_game(game)
        page_id = await _upsert_leaderboard_page(
            channel=channel,
            message_id=existing[index] if index < len(existing) else None,
            embed=embed if is_last else None,
            image=image,
            filename=filename,
            game_id=game.id,
            extra_files=(
                [(affiliation_image, AFFILIATION_IMAGE_FILENAME)]
                if is_last and affiliation_image is not None
                else None
            ),
            view=join_view,
        )
        if page_id is None:
            # Keep whatever we already synced; leave extras for the next cycle.
            if new_ids:
                try:
                    fe.be.update_game(
                        game_id=game.id,
                        leaderboard_message_id=serialize_leaderboard_message_ids(new_ids),
                    )
                except Exception:
                    logger.exception(
                        "Failed to persist partial leaderboard_message_id for game %s",
                        game.id,
                    )
            return serialize_leaderboard_message_ids(new_ids)
        new_ids.append(page_id)

    for stale_id in existing[len(new_ids) :]:
        await _delete_message_quiet(channel, stale_id)

    serialized = serialize_leaderboard_message_ids(new_ids)
    try:
        if serialized is None:
            fe.be.update_game(game_id=game.id, clear_leaderboard_message=True)
        else:
            fe.be.update_game(game_id=game.id, leaderboard_message_id=serialized)
    except Exception:
        logger.exception("Failed to persist leaderboard_message_id for game %s", game.id)
    return serialized


async def push_or_edit_join_announcement(
    *,
    channel: discord.TextChannel,
    game,
    fe,
) -> Optional[str]:
    """Post or edit a join-only announcement (embed + button, no leaderboard image)."""
    from helpers.recurring_join_view import recurring_join_view_for_game

    embed = build_join_announcement_embed(game)
    view = recurring_join_view_for_game(game)
    existing = parse_leaderboard_message_ids(getattr(game, "leaderboard_message_id", None))
    message_id = existing[0] if existing else None

    edit_kwargs: dict[str, Any] = {"embed": embed, "attachments": []}
    if view is not None:
        edit_kwargs["view"] = view

    if message_id:
        try:
            msg = await channel.fetch_message(int(message_id))
            await msg.edit(**edit_kwargs)
            for stale_id in existing[1:]:
                await _delete_message_quiet(channel, stale_id)
            if len(existing) > 1:
                fe.be.update_game(
                    game_id=game.id,
                    leaderboard_message_id=str(msg.id),
                )
            return str(msg.id)
        except Exception as exc:
            if not is_unknown_message_error(exc):
                logger.warning(
                    "Join announcement edit failed game=%s msg=%s: %s",
                    game.id,
                    message_id,
                    exc,
                )
                return message_id
            await _delete_message_quiet(channel, message_id)

    try:
        if view is not None:
            sent = await channel.send(embed=embed, view=view)
        else:
            sent = await channel.send(embed=embed)
    except Exception as exc:
        logger.warning("Join announcement send failed for game %s: %s", game.id, exc)
        return None

    for stale_id in existing[1:]:
        await _delete_message_quiet(channel, stale_id)

    serialized = str(sent.id)
    try:
        fe.be.update_game(game_id=game.id, leaderboard_message_id=serialized)
    except Exception:
        logger.exception("Failed to persist join announcement message id for game %s", game.id)
    return serialized


async def _gather_push_inputs(
    fe,
    game,
    template,
    guild: Optional[discord.Guild],
    name_resolver: Optional[Callable[[int, Optional[discord.Guild]], Awaitable[str]]],
) -> tuple[list[dict], list[dict], bool, Optional[dict[str, dict[str, float]]]]:
    """Players (with live names), owned pick pcts, and fund stats for one game."""
    players, owned_pcts = await asyncio.to_thread(collect_push_players, fe, game)
    if name_resolver is not None:
        for player in players:
            try:
                player["display_name"] = await name_resolver(int(player["user_id"]), guild)
            except Exception:
                logger.debug("Name lookup failed for user %s", player["user_id"])
    affiliations_on = bool(getattr(template, "affiliations_enabled", False))
    affiliation_stats = None
    if affiliations_on:
        try:
            participants = await asyncio.to_thread(
                fe.be.get_many_participants,
                game_id=game.id,
                status="active",
            )
        except LookupError:
            participants = ()
        affiliation_stats = aggregate_affiliation_stats(participants, float(game.start_money))
    return players, owned_pcts, affiliations_on, affiliation_stats


async def _resolve_push_channel(bot: discord.Client, channel_id: int) -> Optional[discord.TextChannel]:
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception as exc:
            logger.warning("Cannot fetch push channel %s: %s", channel_id, exc)
            return None
    if not isinstance(channel, discord.TextChannel):
        logger.warning("Push channel %s is not a text channel", channel_id)
        return None
    return channel


ARCHIVE_HOLD_DAYS = 7
_ORDINALS = ("1st", "2nd", "3rd")


def top_fund_line(affiliation_stats: Optional[dict[str, dict[str, float]]]) -> Optional[str]:
    """``"<Fund> · +1.23%"`` for the best-performing non-Independent fund with members."""
    if not affiliation_stats:
        return None
    candidates = [
        (key, stats)
        for key, stats in affiliation_stats.items()
        if key != INDEPENDENT_KEY and int(stats.get("members", 0) or 0) > 0
    ]
    if not candidates:
        return None
    key, stats = max(candidates, key=lambda item: float(item[1].get("percent", 0) or 0))
    label = AFFILIATION_DISPLAY.get(key, key)
    return f"{label} · {float(stats.get('percent', 0) or 0):+.2f}%"


def build_archive_embed(
    game,
    top_players: list[dict],
    affiliation_stats: Optional[dict[str, dict[str, float]]] = None,
) -> discord.Embed:
    """Compact embed for the condensed ended-game leaderboard post."""
    lines = ["Full rankings attached (places 1–20 + fund leaderboard)."]
    standings: list[str] = []
    for ordinal, player in zip(_ORDINALS, top_players):
        value = float(player.get("current_value") or 0)
        pct = float(player.get("change_percent") or 0)
        standings.append(
            f"**{ordinal}** — {player.get('display_name')} · ${value:,.2f} ({pct:+.2f}%)"
        )
    fund = top_fund_line(affiliation_stats)
    if fund:
        standings.append(f"**Top fund** — {fund}")
    if standings:
        lines.append("")
        lines.extend(standings)
    embed = discord.Embed(
        title=f"📦 {game.name} ({game.id})",
        description="\n".join(lines),
        color=discord.Color.dark_grey(),
    )
    footer = f"Game ID {game.id}"
    if getattr(game, "end_date", None):
        footer += f" · Ended {game.end_date}"
    embed.set_footer(text=footer)
    return embed


async def archive_game_leaderboard(
    *,
    channel: discord.TextChannel,
    game,
    template,
    fe,
    name_resolver: Optional[Callable[[int, Optional[discord.Guild]], Awaitable[str]]] = None,
) -> Optional[str]:
    """Post one message with all final push PNGs, then delete the per-page messages."""
    players, owned_pcts, affiliations_on, affiliation_stats = await _gather_push_inputs(
        fe, game, template, channel.guild, name_resolver,
    )
    _embed, images, affiliation_image, _fp, _hit = await asyncio.to_thread(
        render_push_pages,
        game,
        players,
        owned_pcts,
        affiliations_enabled=affiliations_on,
        affiliation_stats=affiliation_stats,
    )
    files: list[discord.File] = []
    for index, image in enumerate(images, start=1):
        image.seek(0)
        files.append(discord.File(image, filename=f"leaderboard_{index}.png"))
    if affiliation_image is not None:
        affiliation_image.seek(0)
        files.append(discord.File(affiliation_image, filename=AFFILIATION_IMAGE_FILENAME))
    embed = build_archive_embed(
        game,
        ranked_top_players(players),
        affiliation_stats if affiliations_on else None,
    )
    try:
        sent = await channel.send(embed=embed, files=files)
    except Exception as exc:
        logger.warning("Leaderboard archive send failed for game %s: %s", game.id, exc)
        return None

    for message_id in parse_leaderboard_message_ids(getattr(game, "leaderboard_message_id", None)):
        await _delete_message_quiet(channel, message_id)
    await asyncio.to_thread(
        fe.be.update_game,
        game_id=game.id,
        clear_leaderboard_message=True,
        leaderboard_archived=True,
        leaderboard_archive_message_id=str(sent.id),
    )
    logger.info("Archived leaderboard for game %s into message %s", game.id, sent.id)
    return str(sent.id)


async def archive_ended_leaderboards(
    bot: discord.Client,
    fe,
    name_resolver: Optional[Callable[[int, Optional[discord.Guild]], Awaitable[str]]] = None,
    *,
    today=None,
) -> int:
    """Condense ended recurring push pages ``ARCHIVE_HOLD_DAYS`` after ``end_date``."""
    today = today or _et_now().date()
    try:
        games = await asyncio.to_thread(
            fe.be.get_games_pending_leaderboard_archive,
            today,
            hold_days=ARCHIVE_HOLD_DAYS,
        )
    except Exception:
        logger.exception("Could not load games pending leaderboard archive")
        return 0
    archived = 0
    for game in games:
        try:
            template = await asyncio.to_thread(fe.be.get_game_template, game.template_id)
        except LookupError:
            template = None
        if template is None or not template.leaderboard_channel_id:
            await asyncio.to_thread(fe.be.update_game, game_id=game.id, leaderboard_archived=True)
            continue
        channel = await _resolve_push_channel(bot, int(template.leaderboard_channel_id))
        if channel is None:
            continue
        me = channel.guild.me if channel.guild else None
        if me is None or not bot_can_push_to_channel(channel, me):
            logger.warning("Missing permissions to archive leaderboard for game %s", game.id)
            continue
        try:
            if await archive_game_leaderboard(
                channel=channel,
                game=game,
                template=template,
                fe=fe,
                name_resolver=name_resolver,
            ):
                archived += 1
        except Exception:
            logger.exception("Leaderboard archive failed for game %s", game.id)
    return archived


async def push_all_recurring_leaderboards(
    bot: discord.Client,
    fe,
    name_resolver: Optional[Callable[[int, Optional[discord.Guild]], Awaitable[str]]] = None,
) -> None:
    """Push/edit leaderboards for active games whose templates have push enabled.

    ``name_resolver`` maps a user id + guild to the name shown on the image; when
    omitted, rows fall back to ``ID(...)``.
    """
    try:
        games = await asyncio.to_thread(
            fe.be.get_many_games,
            include_open=True,
            include_active=True,
            include_private=True,
        )
    except LookupError:
        return

    seen_push_ids: set[str] = set()
    for game in games:
        if not game.template_id:
            continue
        if game.status not in ("open", "active"):
            continue
        try:
            template = await asyncio.to_thread(fe.be.get_game_template, game.template_id)
        except LookupError:
            continue
        if not template.push_leaderboard or not template.leaderboard_channel_id:
            continue
        channel_id = int(template.leaderboard_channel_id)
        channel = await _resolve_push_channel(bot, channel_id)
        if channel is None:
            continue
        guild = channel.guild
        me = guild.me if guild else None
        if me is None:
            continue
        if not bot_can_push_to_channel(channel, me):
            logger.warning(
                "Missing push permissions in channel %s for game %s; skipping",
                channel_id,
                game.id,
            )
            continue
        try:
            if game.status == "open":
                seen_push_ids.add(str(game.id))
                await push_or_edit_join_announcement(
                    channel=channel,
                    game=game,
                    fe=fe,
                )
                continue
            players, owned_pcts, affiliations_on, affiliation_stats = await _gather_push_inputs(
                fe, game, template, guild, name_resolver,
            )
            embed, images, affiliation_image, _fingerprint, cache_hit = await asyncio.to_thread(
                render_push_pages,
                game,
                players,
                owned_pcts,
                affiliations_enabled=affiliations_on,
                affiliation_stats=affiliation_stats,
            )
            # Refresh game row for message ids
            game = await asyncio.to_thread(fe.be.get_game, game.id)
            existing_ids = parse_leaderboard_message_ids(
                getattr(game, "leaderboard_message_id", None)
            )
            seen_push_ids.add(str(game.id))
            if cache_hit and len(existing_ids) == len(images) and existing_ids:
                logger.debug(
                    "Skipping push edit for game %s; image fingerprint unchanged",
                    game.id,
                )
                continue
            await push_or_edit_leaderboard_messages(
                channel=channel,
                game=game,
                fe=fe,
                embed=embed,
                images=images,
                affiliation_image=affiliation_image,
            )
        except Exception:
            logger.exception("Recurring leaderboard push failed for game %s", game.id)

    try:
        ended_games = await asyncio.to_thread(fe.be.get_games_pending_final_push)
    except Exception:
        ended_games = ()
    for game in ended_games:
        if str(game.id) in seen_push_ids:
            continue
        try:
            await mark_final_leaderboard_pushed(fe, game)
            seen_push_ids.add(str(game.id))
        except Exception:
            logger.exception("Final leaderboard freeze failed for game %s", game.id)

    prune_push_image_cache(seen_push_ids)
