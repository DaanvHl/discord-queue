"""Duo (teammate pair) stats, derived from the match log.

Every pair of players that was on the same team in a logged match is a duo,
in any format (a 6v6 team contributes 15 duos). Nothing extra is stored: the
stats are rebuilt from the `matches` table, so they always match the history.

Works on any sqlite3 cursor, so the bot (read/write connection) and the web
server (read-only connection) share the same logic.
"""
import json
from itertools import combinations


def _name_index(cur):
    """Map lowercased registered usernames to discord ids (for old log entries)."""
    cur.execute("SELECT discord_id, username FROM players")
    return {name.lower(): uid for uid, name in cur.fetchall()}


def player_names(cur):
    """{discord_id: current registered username}."""
    cur.execute("SELECT discord_id, username FROM players")
    return dict(cur.fetchall())


def resolve_id(entry, name_index):
    """Discord id for a roster entry: stored id (newer matches) or a name lookup."""
    if entry.get("id") is not None:
        try:
            return int(entry["id"])
        except (TypeError, ValueError):
            pass
    return name_index.get(str(entry.get("name", "")).lower())


def iter_matches(cur, newest_first=False):
    """Yield every logged match with parsed rosters and resolved player ids.

    Each roster entry gets an "id" key (int, or None if it can't be resolved).
    """
    name_index = _name_index(cur)
    order = "DESC" if newest_first else "ASC"
    cur.execute(
        "SELECT id, created_at, mode, bracket, game_map, winner, team1, team2 "
        f"FROM matches ORDER BY id {order}"
    )
    for mid, created, mode, bracket, game_map, winner, t1, t2 in cur.fetchall():
        team1, team2 = json.loads(t1), json.loads(t2)
        for entry in team1 + team2:
            entry["id"] = resolve_id(entry, name_index)
        yield {
            "id": mid,
            "created_at": created,
            "mode": mode,
            "bracket": bracket,
            "map": game_map,
            "winner": winner,
            "team1": team1,
            "team2": team2,
        }


def compute_duos(cur):
    """{(id_a, id_b): {"games", "wins", "losses", "draws"}} with id_a < id_b."""
    duos = {}
    for match in iter_matches(cur):
        for side in ("team1", "team2"):
            ids = sorted({e["id"] for e in match[side] if e["id"] is not None})
            if match["winner"] == "draw":
                outcome = "draws"
            else:
                outcome = "wins" if match["winner"] == side else "losses"
            for pair in combinations(ids, 2):
                rec = duos.setdefault(pair, {"games": 0, "wins": 0, "losses": 0, "draws": 0})
                rec["games"] += 1
                rec[outcome] += 1
    return duos


def _winrate(wins, losses):
    decided = wins + losses
    return round(wins / decided * 100, 1) if decided else 0.0


def duo_rows(cur, min_games=1, player_id=None):
    """Duos as dicts, best first (win rate, then games played).

    With player_id, only duos containing that player are returned and the
    partner is always listed second.
    """
    names = player_names(cur)
    rows = []
    for (a, b), rec in compute_duos(cur).items():
        if a not in names or b not in names:
            continue  # unregistered player: skip
        if player_id is not None:
            if player_id not in (a, b):
                continue
            if b == player_id:
                a, b = b, a
        if rec["games"] < min_games:
            continue
        rows.append({
            "a": a,
            "b": b,
            "a_name": names[a],
            "b_name": names[b],
            "games": rec["games"],
            "wins": rec["wins"],
            "losses": rec["losses"],
            "draws": rec["draws"],
            "winrate": _winrate(rec["wins"], rec["losses"]),
        })
    rows.sort(key=lambda r: (-r["winrate"], -r["games"], -r["wins"], r["a_name"].lower()))
    return rows
