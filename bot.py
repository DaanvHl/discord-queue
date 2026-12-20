"""Entry point: create the bot, load feature modules, and run.

Logic lives in focused modules:
  config.py           - constants and tuning
  state.py            - in-memory runtime state
  db.py               - database access + points/streak math
  checks.py           - shared command guards
  features/           - one module per feature, each exposing setup(bot)
"""
import discord
from discord.ext import commands

from config import GUILD_ID, TOKEN
from features import draft, games, help, matches, queue, registration, setups, stats
from ranks import ensure_rank_roles
from web import start_web_server

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

# Register every feature's commands. (setups only registers a command when the
# external setups service is configured; otherwise it's a no-op.)
for feature in (registration, queue, draft, matches, games, stats, help, setups):
    feature.setup(bot)


async def setup_hook():
    """Start the embedded web server and background tasks alongside the bot."""
    try:
        await start_web_server(bot)
    except Exception as exc:  # never let the web server break the bot
        print(f"[web] failed to start web server: {exc}")

    queue.start_background_tasks(bot)


bot.setup_hook = setup_hook


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

    guild = discord.Object(id=GUILD_ID)
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)

    print(f"Synced {len(synced)} commands")

    real_guild = bot.get_guild(GUILD_ID)
    if real_guild:
        await ensure_rank_roles(real_guild)
        print("Rank roles ensured")


bot.run(TOKEN)
