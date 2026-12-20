"""Correcting logged games: /game-edit (change the result) and /game-delete.

Every finished game has a game number (its id in the match log), shown as
"Game #0042" in result messages, the results channel and on the website.

Corrections only touch the chosen game: its point change is reversed (and, for
an edit, replaced by the change the new result would have given at the time),
records and win streaks are fixed, and rank roles are re-synced. Later games
are not recalculated.
"""
import discord
from discord import app_commands

from checks import ensure_organizer, ensure_queue_channel
from config import RESULTS_CHANNEL_ID
from db import (
    add_points,
    adjust_record,
    calculate_points_change,
    commit,
    compute_streak,
    delete_match,
    get_match,
    is_registered,
    set_streak,
    streak_bonus,
    update_match,
)
from features.matches import WINNER_CHOICES, _build_log_embed
from ranks import update_member_ranks

RESULT_LABELS = {"team1": "🔴 Red Team won", "team2": "🔵 Blue Team won", "draw": "🤝 Draw"}


def game_no(match_id) -> str:
    return f"#{match_id:04d}"


def _outcome_for(match, side, winner):
    """'win' / 'loss' / 'draw' for a player on `side` given the game's winner."""
    if winner == "draw":
        return "draw"
    return "win" if winner == side else "loss"


def _players(match):
    """[(side, entry)] for every roster entry that maps to a registered player."""
    out = []
    for side in ("team1", "team2"):
        for entry in match[side]:
            if entry.get("id") is not None and is_registered(entry["id"]):
                out.append((side, entry))
    return out


def _skipped_names(match):
    return [
        e["name"]
        for side in ("team1", "team2")
        for e in match[side]
        if e.get("id") is None or not is_registered(e["id"])
    ]


def _new_deltas(match, winner):
    """Point change per roster entry (by side and index) if `winner` had been the result.

    Uses the ratings from before the game, and each winner's streak at that
    time, so it matches what the bot would have paid out originally.
    """
    t1, t2 = match["team1"], match["team2"]
    deltas = {"team1": [0] * len(t1), "team2": [0] * len(t2)}
    if winner == "draw":
        return deltas

    win_side = winner
    lose_side = "team2" if winner == "team1" else "team1"
    winners, losers = match[win_side], match[lose_side]
    winner_avg = sum(e["before"] for e in winners) / len(winners)
    loser_avg = sum(e["before"] for e in losers) / len(losers)
    gain, loss = calculate_points_change(winner_avg, loser_avg)

    for i, e in enumerate(winners):
        streak = 1
        if e.get("id") is not None:
            streak = compute_streak(e["id"], match["bracket"], before_match_id=match["id"]) + 1
        deltas[win_side][i] = round(gain * (1 + streak_bonus(streak)))
    for i in range(len(losers)):
        deltas[lose_side][i] = -loss
    return deltas


def _fmt_delta(d):
    return f"+{d}" if d > 0 else (f"{d}" if d < 0 else "±0")


def preview_edit(match, winner):
    """Text lines showing each player's old → new point change for an edit."""
    deltas = _new_deltas(match, winner)
    lines = []
    for side in ("team1", "team2"):
        dot = "🔴" if side == "team1" else "🔵"
        for i, e in enumerate(match[side]):
            old, new = e["delta"], deltas[side][i]
            lines.append(f"{dot} {e['name']}: {_fmt_delta(old)} → **{_fmt_delta(new)}**")
    return lines


def apply_edit(match, winner):
    """Change a game's result. Returns the updated match dict (committed)."""
    old_winner = match["winner"]
    bracket, mode = match["bracket"], match["mode"]
    deltas = _new_deltas(match, winner)

    for side in ("team1", "team2"):
        for i, e in enumerate(match[side]):
            old_delta, new_delta = e["delta"], deltas[side][i]
            if e.get("id") is not None and is_registered(e["id"]):
                pid = e["id"]
                add_points(pid, bracket, new_delta - old_delta)  # clamped at 0
                adjust_record(pid, mode, _outcome_for(match, side, old_winner), -1, count_game=False)
                adjust_record(pid, mode, _outcome_for(match, side, winner), +1, count_game=False)
            e["delta"] = new_delta
            e["after"] = max(0, e["before"] + new_delta)

    update_match(match["id"], winner, match["team1"], match["team2"])
    match["winner"] = winner
    for _side, e in _players(match):
        set_streak(e["id"], bracket, compute_streak(e["id"], bracket))
    commit()
    return match


def apply_delete(match):
    """Delete a game and reverse its points and records (committed)."""
    bracket, mode = match["bracket"], match["mode"]
    players = _players(match)
    for side, e in players:
        add_points(e["id"], bracket, -e["delta"])  # clamped at 0
        adjust_record(e["id"], mode, _outcome_for(match, side, match["winner"]), -1)
    delete_match(match["id"])
    for _side, e in players:
        set_streak(e["id"], bracket, compute_streak(e["id"], bracket))
    commit()


async def _sync_ranks(guild, match):
    """Re-sync rank roles for every registered player in the game."""
    if guild is None:
        return
    for _side, e in _players(match):
        member = guild.get_member(e["id"])
        if member is None:
            try:
                member = await guild.fetch_member(e["id"])
            except discord.HTTPException:
                continue
        try:
            await update_member_ranks(guild, member)
        except discord.HTTPException:
            pass


async def _log_to_results(client, content, embed=None):
    """Post a correction notice to the results channel (if configured)."""
    if not RESULTS_CHANNEL_ID:
        return
    channel = client.get_channel(RESULTS_CHANNEL_ID)
    if channel is None:
        return
    try:
        await channel.send(content=content, embed=embed)
    except discord.HTTPException:
        pass


class _ConfirmView(discord.ui.View):
    """Ephemeral Confirm / Cancel for a game correction (only the organizer sees it)."""

    def __init__(self, match_id, action, winner=None):
        super().__init__(timeout=120)
        self.match_id = match_id
        self.action = action  # "edit" or "delete"
        self.winner = winner

    @discord.ui.button(label="Confirm", emoji="✅", style=discord.ButtonStyle.success)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        number = game_no(self.match_id)
        match = get_match(self.match_id)  # re-read: it may have changed meanwhile
        if match is None:
            await interaction.response.edit_message(
                content=f"❌ Game {number} no longer exists.", embed=None, view=None
            )
            return

        admin = interaction.user.mention
        if self.action == "edit":
            if match["winner"] == self.winner:
                await interaction.response.edit_message(
                    content=f"ℹ️ Game {number} already has that result — nothing changed.",
                    embed=None, view=None,
                )
                return
            old = RESULT_LABELS[match["winner"]]
            lines = preview_edit(match, self.winner)
            match = apply_edit(match, self.winner)
            new = RESULT_LABELS[self.winner]
            await interaction.response.edit_message(
                content=f"✅ Game {number} changed: {old} → **{new}**.", embed=None, view=None
            )
            notice = (
                f"🛠️ **Game {number} result changed** by {admin}\n"
                f"{old} → **{new}**\n\n" + "\n".join(lines)
            )
            log_embed = _build_log_embed(match)
            log_embed.title += " (corrected)"
            log_content = f"🛠️ **Game {number} result changed** by {admin}: {old} → **{new}**"
        else:
            result = RESULT_LABELS[match["winner"]]
            log_embed = _build_log_embed(match)  # snapshot before it's gone
            log_embed.title += " (deleted)"
            apply_delete(match)
            await interaction.response.edit_message(
                content=f"✅ Game {number} deleted.", embed=None, view=None
            )
            notice = (
                f"🗑️ **Game {number} deleted** by {admin} ({match['mode']}, {result}).\n"
                f"Points, records and streaks from this game were reverted."
            )
            log_content = (
                f"🗑️ **Game {number} deleted** by {admin} — {match['mode']}, {result}. "
                f"Points, records and streaks were reverted."
            )

        try:
            await interaction.channel.send(
                notice, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            pass
        await _log_to_results(interaction.client, log_content, log_embed)
        await _sync_ranks(interaction.guild, match)

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.danger)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(
            content="✖️ Cancelled — nothing changed.", embed=None, view=None
        )


async def _load_game(interaction, game):
    """Guards + fetch the game, replying with an error when it can't be used."""
    if not await ensure_queue_channel(interaction):
        return None
    if not await ensure_organizer(interaction):
        return None
    match = get_match(game)
    if match is None:
        await interaction.response.send_message(
            f"❌ There's no game {game_no(game)}. The game number is in the result "
            f"message, the results channel and on the website.",
            ephemeral=True,
        )
        return None
    return match


def setup(bot):
    @bot.tree.command(
        name="game-edit",
        description="(Admin/Organizer) Change the result of a finished game",
    )
    @app_commands.describe(game="Game number (e.g. 42 for Game #0042)", winner="The correct result")
    @app_commands.choices(winner=WINNER_CHOICES)
    async def game_edit(
        interaction: discord.Interaction,
        game: app_commands.Range[int, 1],
        winner: app_commands.Choice[str],
    ):
        match = await _load_game(interaction, game)
        if match is None:
            return
        if match["winner"] == winner.value:
            await interaction.response.send_message(
                f"ℹ️ Game {game_no(game)} is already **{RESULT_LABELS[winner.value]}**.",
                ephemeral=True,
            )
            return

        lines = preview_edit(match, winner.value)
        skipped = _skipped_names(match)
        note = (
            f"\n\n⚠️ Not registered any more, so skipped: {', '.join(skipped)}" if skipped else ""
        )
        await interaction.response.send_message(
            f"⚠️ Change game {game_no(game)} from {RESULT_LABELS[match['winner']]} "
            f"to **{RESULT_LABELS[winner.value]}**?\n\n"
            + "\n".join(lines)
            + "\n\nPoints, records, streaks and rank roles are updated. "
              f"Later games are not recalculated.{note}",
            embed=_build_log_embed(match),
            view=_ConfirmView(game, "edit", winner.value),
            ephemeral=True,
        )

    @bot.tree.command(
        name="game-delete",
        description="(Admin/Organizer) Delete a finished game and revert its points",
    )
    @app_commands.describe(game="Game number (e.g. 42 for Game #0042)")
    async def game_delete(
        interaction: discord.Interaction,
        game: app_commands.Range[int, 1],
    ):
        match = await _load_game(interaction, game)
        if match is None:
            return
        skipped = _skipped_names(match)
        note = (
            f"\n\n⚠️ Not registered any more, so skipped: {', '.join(skipped)}" if skipped else ""
        )
        await interaction.response.send_message(
            f"⚠️ Delete game {game_no(game)}? Every player's point change from this game "
            f"is reversed and it's removed from records, streaks and the match history. "
            f"This can't be undone.{note}",
            embed=_build_log_embed(match),
            view=_ConfirmView(game, "delete"),
            ephemeral=True,
        )
