"""Player stats and rankings: /stats, /leaderboard."""
from typing import Optional

import discord
from discord import app_commands

from checks import ensure_organizer, ensure_queue_channel
from config import BRACKET_LABELS, BRACKETS, DUO_MIN_GAMES, GAME_MODES, STREAK_THRESHOLD
from db import (
    add_points,
    commit,
    count_leaderboard,
    cursor,
    get_bracket_record,
    get_format_stats,
    get_leaderboard,
    get_streak,
    get_player_name,
    get_points,
    is_registered,
    win_rate,
)
from duos import duo_rows
from ranks import RANK_COLORS, rank_for_points, update_member_ranks

BRACKET_CHOICES = [
    app_commands.Choice(name=BRACKET_LABELS[b], value=b) for b in BRACKETS
]

LEADERBOARD_PAGE_SIZE = 10


def build_profile_embed(user):
    """A profile card: avatar + registered name, record summary, ratings, formats."""
    user_id = user.id
    name = get_player_name(user)

    # Overall record across every format.
    rows = get_format_stats(user_id)
    total_w = sum(r[2] for r in rows)
    total_l = sum(r[3] for r in rows)
    total_games = sum(r[1] for r in rows)

    # Highest-rated section drives the card colour + headline.
    best_bracket = max(BRACKETS, key=lambda b: get_points(user_id, b))
    best_points = get_points(user_id, best_bracket)
    best_rank = rank_for_points(best_points)

    embed = discord.Embed(color=discord.Color(RANK_COLORS.get(best_rank, 0x4FD1C5)))
    embed.set_author(name=name, icon_url=user.display_avatar.url)
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.description = (
        f"**{best_rank}** · {best_points} pts  —  peak section: "
        f"{BRACKET_LABELS[best_bracket].split(' ')[0]}"
    )

    # Overall record.
    embed.add_field(
        name="Record",
        value=(
            f"**{total_w}**W – **{total_l}**L · {win_rate(total_w, total_l)}% winrate\n"
            f"{total_games} games played"
        ),
        inline=False,
    )

    # Rating per section.
    rating_lines = []
    for b in BRACKETS:
        pts = get_points(user_id, b)
        w, l = get_bracket_record(user_id, b)
        line = (
            f"**{BRACKET_LABELS[b]}** — {rank_for_points(pts)} · {pts} pts · "
            f"{w}W/{l}L ({win_rate(w, l)}%)"
        )
        streak = get_streak(user_id, b)
        if streak >= STREAK_THRESHOLD:
            line += f" · 🔥 {streak} streak"
        rating_lines.append(line)
    embed.add_field(name="Ratings", value="\n".join(rating_lines), inline=False)

    # Per-format breakdown (only formats actually played), ordered like GAME_MODES.
    if rows:
        order = list(GAME_MODES)
        rows.sort(key=lambda r: order.index(r[0]) if r[0] in order else len(order))
        lines = []
        for mode, _games, w, l in rows:
            lines.append(f"`{mode}` {w}W/{l}L ({win_rate(w, l)}%)")
        embed.add_field(name="By Format", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="By Format", value="*No games played yet.*", inline=False)

    return embed


def build_leaderboard_embed(bracket, page):
    """One page (LEADERBOARD_PAGE_SIZE players) of a bracket's leaderboard.

    Returns (embed, page, total_pages); page is clamped into range.
    """
    total = count_leaderboard(bracket)
    total_pages = max(1, -(-total // LEADERBOARD_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    offset = page * LEADERBOARD_PAGE_SIZE
    rows = get_leaderboard(bracket, LEADERBOARD_PAGE_SIZE, offset)

    embed = discord.Embed(
        title=f"🏆 Leaderboard — {BRACKET_LABELS[bracket]}",
        color=discord.Color.gold(),
    )
    if rows:
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, (username, user_id, points) in enumerate(rows, start=offset):
            rank = medals[i] if i < len(medals) else f"**{i + 1}.**"
            wins, losses = get_bracket_record(user_id, bracket)
            lines.append(
                f"{rank} {username} — **{points}** · "
                f"{wins}W/{losses}L ({win_rate(wins, losses)}%)"
            )
        embed.description = "\n".join(lines)
    else:
        embed.description = "*No ranked players yet.*"
    embed.set_footer(text=f"Page {page + 1}/{total_pages} · {total} players")
    return embed, page, total_pages


class _PagerView(discord.ui.View):
    """Previous / Next buttons for a paged embed. Only the person who ran it can page.

    render(page) must return (embed, clamped_page, total_pages).
    """

    def __init__(self, render, owner_id, page, total_pages, command):
        super().__init__(timeout=300)
        self.render = render
        self.owner_id = owner_id
        self.page = page
        self.command = command
        self.message = None
        self._sync_buttons(total_pages)

    def _sync_buttons(self, total_pages):
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= total_pages - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                f"❌ Only the person who ran this can change pages — use `{self.command}` yourself.",
                ephemeral=True,
            )
            return False
        return True

    async def _show(self, interaction, page):
        embed, self.page, total_pages = self.render(page)
        self._sync_buttons(total_pages)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._show(interaction, self.page - 1)

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._show(interaction, self.page + 1)

    async def on_timeout(self):
        # Grey out the buttons once they stop working.
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


async def _send_paged(interaction, render, command):
    """Send page 1 of a paged embed, with buttons only when there's more than one page."""
    embed, page, total_pages = render(0)
    if total_pages <= 1:
        await interaction.response.send_message(embed=embed)
        return
    view = _PagerView(render, interaction.user.id, page, total_pages, command)
    await interaction.response.send_message(embed=embed, view=view)
    view.message = await interaction.original_response()


def build_duos_embed(rows, page, player_name=None):
    """One page of duo rows (from duos.duo_rows). Returns (embed, page, total_pages)."""
    total = len(rows)
    total_pages = max(1, -(-total // LEADERBOARD_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    offset = page * LEADERBOARD_PAGE_SIZE

    if player_name:
        title = f"🤝 {player_name}'s duos"
        empty = f"*{player_name} hasn't played on a team with anyone yet.*"
        note = "All formats count · best win rate first"
    else:
        title = "🤝 Duo Leaderboard"
        empty = f"*No duo has played {DUO_MIN_GAMES}+ games together yet.*"
        note = f"Same team, any format · min {DUO_MIN_GAMES} games together"

    embed = discord.Embed(title=title, color=discord.Color.gold())
    if rows:
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, r in enumerate(rows[offset:offset + LEADERBOARD_PAGE_SIZE], start=offset):
            rank = medals[i] if i < len(medals) and not player_name else f"**{i + 1}.**"
            pair = r["b_name"] if player_name else f"{r['a_name']} & {r['b_name']}"
            record = f"{r['wins']}W/{r['losses']}L" + (f"/{r['draws']}D" if r["draws"] else "")
            lines.append(f"{rank} {pair} — **{r['winrate']}%** · {record} · {r['games']} games")
        embed.description = "\n".join(lines)
    else:
        embed.description = empty
    embed.set_footer(text=f"{note} · Page {page + 1}/{total_pages}")
    return embed, page, total_pages


async def _apply_point_change(interaction, player, bracket, amount, sign):
    """Admin adjust: add (sign=+1) or remove (sign=-1) `amount` points in a bracket."""
    if not await ensure_queue_channel(interaction):
        return
    if not await ensure_organizer(interaction):
        return
    if amount <= 0:
        await interaction.response.send_message(
            "❌ Amount must be a positive number.", ephemeral=True
        )
        return
    if not is_registered(player.id):
        await interaction.response.send_message(
            f"❌ {get_player_name(player)} isn't registered.", ephemeral=True
        )
        return

    old = get_points(player.id, bracket)
    new = add_points(player.id, bracket, sign * amount)  # clamped at 0
    commit()
    await update_member_ranks(interaction.guild, player)  # re-sync rank roles

    old_rank, new_rank = rank_for_points(old), rank_for_points(new)
    if sign > 0:
        head = f"🔺 **{get_player_name(player)}** was given **+{amount}**"
    else:
        head = f"🔻 **{get_player_name(player)}** was punished **-{amount}**"
    msg = f"{head} in **{BRACKET_LABELS[bracket]}**.\n{old} → **{new}** points"
    if new_rank != old_rank:
        msg += f"\nRank: **{old_rank} → {new_rank}**"
    await interaction.response.send_message(msg)


def setup(bot):
    @bot.tree.command(name="stats", description="View your profile card, or another player's")
    @app_commands.describe(player="Player to look up (leave empty for yourself)")
    async def stats(interaction: discord.Interaction, player: Optional[discord.Member] = None):
        if not await ensure_queue_channel(interaction):
            return

        target = player or interaction.user
        if not is_registered(target.id):
            msg = (
                "❌ You are not registered."
                if target.id == interaction.user.id
                else f"❌ {target.display_name} isn't registered."
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        await interaction.response.send_message(embed=build_profile_embed(target))

    @bot.tree.command(name="leaderboard", description="View the players in a bracket, ranked by points")
    @app_commands.choices(bracket=BRACKET_CHOICES)
    async def leaderboard(interaction: discord.Interaction, bracket: app_commands.Choice[str]):
        if not await ensure_queue_channel(interaction):
            return

        await _send_paged(
            interaction,
            lambda page: build_leaderboard_embed(bracket.value, page),
            "/leaderboard",
        )

    @bot.tree.command(name="duos", description="Best duos by win rate when on the same team")
    @app_commands.describe(player="Show this player's duos instead of the overall duo ranking")
    async def duos(interaction: discord.Interaction, player: Optional[discord.Member] = None):
        if not await ensure_queue_channel(interaction):
            return

        if player is None:
            rows = duo_rows(cursor, min_games=DUO_MIN_GAMES)
            name = None
        else:
            if not is_registered(player.id):
                await interaction.response.send_message(
                    f"❌ {player.display_name} isn't registered.", ephemeral=True
                )
                return
            rows = duo_rows(cursor, player_id=player.id)
            name = get_player_name(player)

        await _send_paged(interaction, lambda page: build_duos_embed(rows, page, name), "/duos")

    @bot.tree.command(
        name="punish",
        description="(Admin/Organizer) Remove points from a player in a bracket",
    )
    @app_commands.choices(bracket=BRACKET_CHOICES)
    async def punish(
        interaction: discord.Interaction,
        player: discord.Member,
        bracket: app_commands.Choice[str],
        amount: int,
    ):
        await _apply_point_change(interaction, player, bracket.value, amount, -1)

    @bot.tree.command(
        name="give",
        description="(Admin/Organizer) Give points to a player in a bracket",
    )
    @app_commands.choices(bracket=BRACKET_CHOICES)
    async def give(
        interaction: discord.Interaction,
        player: discord.Member,
        bracket: app_commands.Choice[str],
        amount: int,
    ):
        await _apply_point_change(interaction, player, bracket.value, amount, 1)
