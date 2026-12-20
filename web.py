"""Embedded read-only web server: serves the leaderboard site + JSON stats.

Runs inside the bot process (same asyncio loop) and reads the same SQLite
database in READ-ONLY mode, so it can never modify bot data.
"""
import os
import sqlite3
from itertools import islice

import discord
from aiohttp import web

from config import BRACKETS, DB_PATH, DUO_MIN_GAMES, GAME_MODES, SETUPS_ENABLED, SETUPS_SECRET
from db import get_bracket
from duos import duo_rows, iter_matches
from ranks import rank_for_points

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# Set by start_web_server so the setups callback can post to a channel.
_bot_client = None

# Discord avatar URLs by user id, fetched once per process.
_avatar_cache = {}

# Note: Discord ids exceed JavaScript's safe integer range, so the API sends them as strings.


def _connect():
    """Open a read-only connection to the database file."""
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def _leaderboard(bracket):
    """Players in a bracket, highest points first, with aggregated W/L/D."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT p.discord_id, p.username, r.points
            FROM ratings r
            JOIN players p ON p.discord_id = r.discord_id
            WHERE r.bracket = ?
            ORDER BY r.points DESC
            """,
            (bracket,),
        )
        players = cur.fetchall()

        result = []
        for i, (uid, name, points) in enumerate(players):
            cur.execute(
                "SELECT mode, games, wins, losses FROM format_stats WHERE discord_id=?",
                (uid,),
            )
            games = wins = losses = 0
            for mode, g, w, l in cur.fetchall():
                if mode in GAME_MODES and get_bracket(mode) == bracket:
                    games += g
                    wins += w
                    losses += l
            draws = max(0, games - wins - losses)
            decided = wins + losses
            winrate = round(wins / decided * 100, 1) if decided else 0.0

            result.append({
                "rank": i + 1,
                "id": str(uid),
                "player": name,
                "tier": rank_for_points(points),
                "points": points,
                "w": wins,
                "l": losses,
                "d": draws,
                "winrate": winrate,
            })
        return result
    finally:
        conn.close()


def _most_active(limit=10):
    """Players ordered by total games played across all formats."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT p.discord_id, p.username, COALESCE(SUM(f.wins + f.losses), 0) AS total
            FROM players p
            LEFT JOIN format_stats f ON f.discord_id = p.discord_id
            GROUP BY p.discord_id
            HAVING total > 0
            ORDER BY total DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [
            {"id": str(uid), "player": name, "games": total}
            for uid, name, total in cur.fetchall()
        ]
    finally:
        conn.close()


def _summary():
    """Season totals for the stats page: players, matches per bracket, top maps."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM players")
        players = cur.fetchone()[0]
        cur.execute("SELECT bracket, COUNT(*) FROM matches GROUP BY bracket")
        per_bracket = {b: 0 for b in BRACKETS}
        for bracket, count in cur.fetchall():
            per_bracket[bracket] = count
        cur.execute("SELECT COUNT(*) FROM matches WHERE winner = 'draw'")
        draws = cur.fetchone()[0]
        cur.execute(
            """
            SELECT game_map, COUNT(*) AS n
            FROM matches
            WHERE game_map IS NOT NULL AND game_map != ''
            GROUP BY game_map
            ORDER BY n DESC, game_map
            LIMIT 5
            """
        )
        maps = [{"map": m, "games": n} for m, n in cur.fetchall()]
        return {
            "players": players,
            "matches": sum(per_bracket.values()),
            "draws": draws,
            "per_bracket": per_bracket,
            "top_maps": maps,
        }
    finally:
        conn.close()


def _avg(team, key):
    return round(sum(p[key] for p in team) / len(team)) if team else 0


def _public_entry(entry):
    """A roster entry for the API: id as a string (or null if unknown)."""
    out = dict(entry)
    out["id"] = str(entry["id"]) if entry.get("id") is not None else None
    return out


def _winrate(wins, losses):
    return round(wins / (wins + losses) * 100, 1) if (wins + losses) else 0.0


def _match_json(m):
    team1 = [_public_entry(e) for e in m["team1"]]
    team2 = [_public_entry(e) for e in m["team2"]]
    return {
        "id": m["id"],
        "created_at": m["created_at"],
        "mode": m["mode"],
        "bracket": m["bracket"],
        "map": m["map"],
        "winner": m["winner"],
        "team1": team1,
        "team2": team2,
        "team1_avg_before": _avg(team1, "before"),
        "team1_avg_after": _avg(team1, "after"),
        "team2_avg_before": _avg(team2, "before"),
        "team2_avg_after": _avg(team2, "after"),
    }


def _matches(limit=50):
    """Recent matches, newest first, with parsed rosters and team averages."""
    conn = _connect()
    try:
        matches = iter_matches(conn.cursor(), newest_first=True)
        return [_match_json(m) for m in islice(matches, limit)]
    finally:
        conn.close()


def _duos(min_games=DUO_MIN_GAMES):
    """Duo leaderboard rows (best win rate first)."""
    conn = _connect()
    try:
        rows = duo_rows(conn.cursor(), min_games=min_games)
    finally:
        conn.close()
    for r in rows:
        r["a"], r["b"] = str(r["a"]), str(r["b"])
    return {"min_games": min_games, "duos": rows}


def _player(user_id):
    """Everything about one player for the profile page, or None if not registered."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT username FROM players WHERE discord_id=?", (user_id,))
        row = cur.fetchone()
        if not row:
            return None
        name = row[0]

        # Per-format records, ordered like GAME_MODES.
        cur.execute(
            "SELECT mode, games, wins, losses FROM format_stats WHERE discord_id=?",
            (user_id,),
        )
        order = list(GAME_MODES)
        formats = []
        for mode, g, w, l in cur.fetchall():
            formats.append({
                "mode": mode,
                "bracket": get_bracket(mode) if mode in GAME_MODES else None,
                "games": g, "w": w, "l": l, "d": max(0, g - w - l),
                "winrate": _winrate(w, l),
            })
        formats.sort(key=lambda f: order.index(f["mode"]) if f["mode"] in order else len(order))

        # Current streak per bracket (the table is created by the bot on startup).
        try:
            cur.execute("SELECT bracket, streak FROM streaks WHERE discord_id=?", (user_id,))
            streaks = dict(cur.fetchall())
        except sqlite3.OperationalError:
            streaks = {}

        # Rating, leaderboard position and record per bracket.
        brackets = []
        for b in BRACKETS:
            cur.execute(
                "SELECT points FROM ratings WHERE discord_id=? AND bracket=?", (user_id, b)
            )
            r = cur.fetchone()
            points = r[0] if r else None
            position = players_in_bracket = None
            if points is not None:
                cur.execute(
                    "SELECT COUNT(*), SUM(r.points > ?) FROM ratings r "
                    "JOIN players p ON p.discord_id = r.discord_id WHERE r.bracket=?",
                    (points, b),
                )
                players_in_bracket, above = cur.fetchone()
                position = (above or 0) + 1
            fs = [f for f in formats if f["bracket"] == b]
            w, l, d = (sum(f[k] for f in fs) for k in ("w", "l", "d"))
            brackets.append({
                "bracket": b,
                "points": points,
                "tier": rank_for_points(points) if points is not None else None,
                "position": position,
                "of": players_in_bracket,
                "w": w, "l": l, "d": d,
                "winrate": _winrate(w, l),
                "streak": streaks.get(b, 0),
            })

        # Match history (newest first) from this player's point of view.
        history = []
        for m in iter_matches(cur, newest_first=True):
            side = next(
                (t for t in ("team1", "team2") if any(e["id"] == user_id for e in m[t])),
                None,
            )
            if side is None:
                continue
            me = next(e for e in m[side] if e["id"] == user_id)
            other = "team2" if side == "team1" else "team1"
            if m["winner"] == "draw":
                result = "draw"
            else:
                result = "win" if m["winner"] == side else "loss"
            history.append({
                "id": m["id"],
                "created_at": m["created_at"],
                "mode": m["mode"],
                "bracket": m["bracket"],
                "map": m["map"],
                "side": "red" if side == "team1" else "blue",
                "result": result,
                "before": me["before"],
                "after": me["after"],
                "delta": me["delta"],
                "teammates": [_public_entry(e) for e in m[side] if e["id"] != user_id],
                "opponents": [_public_entry(e) for e in m[other]],
            })

        partners = duo_rows(cur, player_id=user_id)
        for r in partners:
            r["a"], r["b"] = str(r["a"]), str(r["b"])

        games = sum(f["games"] for f in formats)
        wins = sum(f["w"] for f in formats)
        losses = sum(f["l"] for f in formats)
        return {
            "id": str(user_id),
            "name": name,
            "overall": {
                "games": games, "w": wins, "l": losses, "d": max(0, games - wins - losses),
                "winrate": _winrate(wins, losses),
            },
            "brackets": brackets,
            "formats": formats,
            "partners": partners,
            "matches": history,
        }
    finally:
        conn.close()


async def _avatar_url(user_id):
    """Discord avatar URL for a user (cached), or None if the bot can't see them."""
    if user_id in _avatar_cache:
        return _avatar_cache[user_id]
    url = None
    if _bot_client is not None:
        user = _bot_client.get_user(user_id)
        if user is None:
            try:
                user = await _bot_client.fetch_user(user_id)
            except discord.HTTPException:
                user = None
        if user is not None:
            url = user.display_avatar.with_size(256).url
    _avatar_cache[user_id] = url
    return url


async def _handle_index(request):
    return web.FileResponse(os.path.join(WEB_DIR, "index.html"))


async def _handle_leaderboard(request):
    bracket = request.query.get("bracket", "medium")
    if bracket not in BRACKETS:
        bracket = "medium"
    return web.json_response(_leaderboard(bracket))


async def _handle_active(request):
    return web.json_response(_most_active())


async def _handle_matches(request):
    return web.json_response(_matches())


async def _handle_summary(request):
    return web.json_response(_summary())


async def _handle_duos(request):
    return web.json_response(_duos())


async def _handle_player(request):
    try:
        user_id = int(request.match_info["user_id"])
    except ValueError:
        return web.json_response({"error": "not found"}, status=404)
    data = _player(user_id)
    if data is None:
        return web.json_response({"error": "not found"}, status=404)
    data["avatar"] = await _avatar_url(user_id)
    return web.json_response(data)


# --- Setups pick & ban callback (only wired up when the feature is enabled) ---

def _build_setups_embed(data):
    """Render a finished setups draft (host/guest bans + loadouts) as an embed."""
    host, guest = data["host"], data["guest"]

    def fmt_bans(side):
        return ", ".join(f"~~{b['name']}~~" for b in side.get("bans", [])) or "_no bans_"

    def fmt_setups(side):
        lines = [
            f"`{s['n']}.` {s.get('turret') or '—'} · {s.get('hull') or '—'} · {s.get('paint') or '_no paint_'}"
            for s in side.get("setups", [])
        ]
        return "\n".join(lines) or "_no setups_"

    embed = discord.Embed(
        title="🎮 Setup Draft — complete",
        description="Pick & ban finished. Here are both captains' loadouts.",
        color=discord.Color.green(),
    )
    embed.add_field(name=f"🔵 {host['name']}",
                    value=f"<@{host['discordId']}>\n{fmt_bans(host)}", inline=True)
    embed.add_field(name=f"🔴 {guest['name']}",
                    value=f"<@{guest['discordId']}>\n{fmt_bans(guest)}", inline=True)
    embed.add_field(name="​", value="​", inline=False)
    embed.add_field(name=f"{host['name']} setups", value=fmt_setups(host), inline=True)
    embed.add_field(name=f"{guest['name']} setups", value=fmt_setups(guest), inline=True)
    return embed


async def _handle_setups_callback(request):
    if request.headers.get("x-setups-secret") != SETUPS_SECRET:
        return web.json_response({"error": "unauthorized"}, status=401)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "bad json"}, status=400)

    meta = data.get("meta") or {}
    try:
        channel_id = int(meta.get("channelId") or 0)
    except (TypeError, ValueError):
        channel_id = 0

    if _bot_client is not None and channel_id:
        channel = _bot_client.get_channel(channel_id)
        if channel is not None:
            try:
                await channel.send(embed=_build_setups_embed(data))
            except discord.HTTPException:
                pass

    return web.json_response({"ok": True})


def build_app():
    app = web.Application()
    app.router.add_get("/", _handle_index)
    app.router.add_get("/api/leaderboard", _handle_leaderboard)
    app.router.add_get("/api/active", _handle_active)
    app.router.add_get("/api/matches", _handle_matches)
    app.router.add_get("/api/summary", _handle_summary)
    app.router.add_get("/api/duos", _handle_duos)
    app.router.add_get("/api/player/{user_id}", _handle_player)
    app.router.add_static("/assets/", os.path.join(WEB_DIR, "assets"))
    if SETUPS_ENABLED:
        app.router.add_post("/setups-callback", _handle_setups_callback)
    return app


async def start_web_server(bot=None):
    """Start the web server on the platform's PORT (Railway sets this)."""
    global _bot_client
    _bot_client = bot
    app = build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Web server listening on 0.0.0.0:{port}")
    return runner
