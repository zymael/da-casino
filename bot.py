import asyncio
import os
import random
import time
from datetime import datetime

import discord
from aiohttp import web as aiohttp_web
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

import achievements
import admin_server
import bake_view
import crafting_view
import db
from blackjack_view import active_tables as active_blackjack_tables, start_blackjack_table
import dreams
import duel
import dungeon
import effect_text
from dungeon_view import (
    ClassPickerView,
    DuelChallengeView,
    SubclassPickerView,
    active_delves,
    build_delve_picker_display,
    build_duel_challenge_embed,
    build_duel_target_picker,
    build_mode_choice_display,
    build_subclass_change_view,
    start_duel,
)
import horse_clothes_view
import housing
import housing_render
import housing_view
from holdem_view import (
    MIN_BIG_BLIND as HOLDEM_BIG_BLIND,
    active_tables as active_holdem_tables,
    busy_players as holdem_busy_players,
    start_holdem_table,
)
import horserace
from horserace_view import HorseRaceView, active_races
import hub_ui
import inventory_view
import jackpot
import journal_view
import manhattan
import manhattan_view
from connect4_view import (
    Connect4ChallengeView,
    build_connect4_challenge_embed,
    build_connect4_target_picker,
    start_connect4,
)
from icebreak_view import (
    IceBreakChallengeView,
    build_icebreak_challenge_embed,
    build_icebreak_target_picker,
    start_icebreak,
)
from mancala_view import (
    MancalaChallengeView,
    build_mancala_challenge_embed,
    build_mancala_target_picker,
    start_mancala,
)
import moon
import necro_view
import necromancy
import covenants
import blessings
import meadow
import meadow_render
import npcs
import quests
import ranch_view
import room_commands
import room_view
import rooms
import war
import war_view
from craps_view import active_rounds as active_craps_rounds, start_craps_table
from roulette_view import (
    DAUGHTERS_NEGLECT_FLAG,
    DAUGHTERS_TARGET_ID,
    TAXMAN_LEGS_BROKEN_FLAG,
    TAXMAN_TARGET_ID,
    active_rounds,
    start_roulette_table,
)
import slots_view
from slots_view import SlotsView
import smash_view
from uno_view import active_tables as active_uno_tables, start_uno_table
import video_poker
import video_poker_view
from video_poker_view import VideoPokerView

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
ACTIVITY_SERVER_PORT = int(os.getenv("ACTIVITY_SERVER_PORT", "8787"))

DAILY_AMOUNT = 100
CASINO_CHANNEL_NAME = "da-casino"

PIZZA_COST = 10
PIZZA_COOLDOWN_SECONDS = 10 * 60

MINE_REWARD = 20
MINE_MATURE_SECONDS = 10 * 60
MINE_COOLDOWN_SECONDS = 60 * 60

INN_COST_PER_LEVEL = 10

TIP_AMOUNT = 25
BROKE_GIFS = [
    "https://media.giphy.com/media/3orifdO6eKr9YBdOBq/giphy.gif",
    "https://i.makeagif.com/media/10-04-2020/GEbQDx.gif",
]
PIZZA_CHAMPION_EMOJI = "🍕"
MONEY_CHAMPION_EMOJI = "👑"
LUCK_CHAMPION_EMOJI = "🍀"
DUEL_CHAMPION_EMOJI = "⚔️"

PIZZA_GIFS = [
    "https://media.giphy.com/media/10kxE34bJPaUO4/giphy.gif",
    "https://media.giphy.com/media/kN8P8JcB64fja/giphy.gif",
    "https://media.giphy.com/media/2q9NijsetHvT1mr1Pj/giphy.gif",
    "https://media.giphy.com/media/pbuHOqN3N6swg/giphy.gif",
    "https://media.giphy.com/media/sTUWqCKtxd01W/giphy.gif",
    "https://media.giphy.com/media/bguSbMBFt3JHa/giphy.gif",
    "https://media.giphy.com/media/VbU6X60pTQxUY/giphy.gif",
    "https://media.giphy.com/media/3d1vYpj10Fcgo/giphy.gif",
]

ROY_GIF = "https://media.giphy.com/media/ywGp4PMJdeLyuRq7vJ/giphy.gif"

DELETEBOT_GIF = "https://media.giphy.com/media/P7PmvHY6kzAqY/giphy.gif"

RUB_GIF = "https://images-ext-1.discordapp.net/external/1P77ZqLgK4rKSPC0sX4o7VjLSbabwB22RU3dP_2OEPU/https/static.klipy.com/ii/35ccce3d852f7995dd2da910f2abd795/62/ec/kAMWSWzV.mp4"

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(
    command_prefix="!", intents=intents, help_command=None, case_insensitive=True, strip_after_prefix=True,
)

HELP_CATEGORIES = [
    ("💰 Economy", ["balance", "stats", "rest", "mine", "tip", "transfer", "pizza", "house", "bake", "leaderboard"]),
    ("🎲 Casino Games", ["blackjack", "slots", "roulette", "craps", "holdem", "videopoker", "deuceswild"]),
    ("🤝 Challenges", ["duel", "mancala", "connect4", "icebreak", "uno"]),
    ("🐎 Horse Racing", ["horserace", "horses", "stable", "buyhorse", "buyfoal", "renamehorse", "train", "trainall", "facility", "boost", "horseequip", "givehorse"]),
    ("⚔️ War", ["war", "raid", "sentry", "pvp"]),
    ("🪦 Greener Pastures", ["graveyard", "pray", "initiate", "glue", "cast"]),
    ("🐴 MILF", ["enlist", "bless", "retire", "meadow", "treat"]),
    ("🗡️ Dungeon", ["class", "skills", "combathelp", "delve", "inn", "inventory", "equipment", "craft", "smash", "journal"]),
    ("☢️ Mane-hay-tan Project", ["manhattan", "donate", "launch"]),
    ("🏆 Achievements", ["achievements"]),
    ("⚙️ Utility", ["ping", "setcasino", "setcurrency", "setdelvetest", "rub", "roy", "deletebot"]),
]

_SYNCED_GUILD_IDS: set[int] = set()


@bot.check
async def in_casino_channel(ctx):
    if ctx.command is not None and ctx.command.name == "setcasino":
        return True  # must be runnable from anywhere, including before a channel is configured
    if ctx.guild is None:
        return False
    channel_id = await asyncio.to_thread(db.get_casino_channel_id, ctx.guild.id)
    if channel_id is not None:
        return ctx.channel.id == channel_id
    return getattr(ctx.channel, "name", None) == CASINO_CHANNEL_NAME


def _in_seconds(seconds: float) -> str:
    """Discord timestamp markup for a point `seconds` from now, e.g. 'in 6 minutes (11:32 PM)'."""
    epoch = int(time.time() + seconds)
    return f"<t:{epoch}:R> (<t:{epoch}:t>)"


def _gear_breakdown_lines(equipped: dict[str, str]) -> list[str]:
    """One line per equipment slot (Weapon/Armor/Trinket): rarity dot, item name, and its constant
    stat bonuses (inventory_view.stat_bonus_text -- the same formatter !inventory/!equipment use,
    so a build's gear reads identically everywhere), or *none* if that slot is empty. Any on_use/
    on_hit effects (inventory_view.dynamic_effect_lines -- previously only shown in !inventory/
    !equipment, invisible everywhere else a player might check their own gear) are listed
    underneath, indented, so a "ring of fireball"-style item's actual behavior is visible from a
    character sheet too, not just the dedicated equipment screen. Shared by !stats and !class so
    gear reads the same way in both."""
    lines = []
    for slot in dungeon.EQUIPMENT_SLOTS:
        item_id = equipped.get(slot)
        if item_id is None:
            lines.append(f"{slot.title()}: *none*")
            continue
        item = dungeon.EQUIPMENT[item_id]
        stat_text = inventory_view.stat_bonus_text(item)
        stat_suffix = f" ({stat_text})" if stat_text else ""
        lines.append(f"{slot.title()}: {dungeon.RARITY_EMOJI[item['rarity']]} {item['name']}{stat_suffix}")
        lines.extend(f"> {effect_line}" for effect_line in inventory_view.dynamic_effect_lines(item))
    return lines


def _character_sheet_stats(character: dict, effective: dict, max_chips: int) -> str:
    """The character-sheet stat block shared by !stats and !class -- one stat per line, never
    grouping more than one onto a shared line, since this renders inside a narrow inline embed
    field (see stats_cmd) and cramming e.g. three label+emoji+number groups onto one line with
    em-dash separators wraps mid-line there regardless of how big the numbers are (confirmed with
    genuinely small values, not just an edge case at high level/gear) -- one per line is the only
    layout that's robust to arbitrary label word length and number size at once. Both label and
    emoji are pulled from dungeon.stat_label/stat_emoji so a reflavor via the admin panel's Stat
    Labels page needs no code change."""
    L, E = dungeon.stat_label, dungeon.stat_emoji
    current_hp = min(character["current_hp"], effective["hp"])
    dodge_pct = round(dungeon.dodge_chance(effective["def"]) * 100)
    resist_pct = round(dungeon.dodge_chance(effective["spatk"]) * 100)
    lines = [
        f"{E('hp')} {L('hp')} {current_hp}/{effective['hp']}",
        f"{E('chips')} {L('chips')} {max_chips}",
        f"{E('atk')} {L('atk')} {effective['atk']}",
        f"{E('def')} {L('def')} {effective['def']}",
        f"{E('spatk')} {L('spatk')} {effective['spatk']}",
        f"{E('speed')} {L('speed')} {effective['speed']}",
        f"{E('dodge')} {L('dodge')} {dodge_pct}%",
        f"{E('resist')} {L('resist')} {resist_pct}%",
    ]
    return "\n".join(line.strip() for line in lines)


async def _reject_if_at_poker_table(ctx) -> bool:
    """True (and sends a message) if the author is mid-hand at a poker table, mid-delve, or
    otherwise occupied per holdem_view.busy_players (dungeon_view.py reuses this same set for
    delves/duels) — their tracked stack/session there would desync from their balance if they
    spent money elsewhere."""
    if ctx.author.id in holdem_busy_players:
        await ctx.send(f"{ctx.author.display_name}, finish up whatever you're already doing first.")
        return True
    return False


@bot.event
async def setup_hook():
    """Starts the content-editor's aiohttp server (admin_server.py) on this same event loop --
    discord.py calls this once, after login but before the gateway connects, specifically as the
    place to bring up extra background services. admin_server.py's own `web.run_app()` (used only
    for standalone dev) calls asyncio.run() and owns its own loop, incompatible with running
    alongside bot.run() -- AppRunner/TCPSite are the awaitable equivalent, safe to start from
    here. Wrapped in try/except so a bug in the web server can't take the Discord connection down
    with it (Restart=on-failure on the systemd unit would otherwise restart the whole bot over a
    web-only failure)."""
    try:
        runner = aiohttp_web.AppRunner(admin_server.build_app(bot))
        await runner.setup()
        site = aiohttp_web.TCPSite(runner, "0.0.0.0", ACTIVITY_SERVER_PORT)
        await site.start()
        print(f"Content editor listening on :{ACTIVITY_SERVER_PORT}", flush=True)
    except Exception:
        import traceback
        traceback.print_exc()


# One-off manual grants for the "illiterate" and "won_the_game" achievements (see achievements.py --
# deliberately not wired to any real trigger, per the requests that earned them). Safe to leave in
# place indefinitely: awarding is idempotent, so this is a no-op on every on_ready after the first
# one that finds the member and successfully claims them. Delete this block (and the on_ready call
# below) once it's confirmed to have fired.
_MANUAL_GRANT_USER_ID = 319966284848693250
_MANUAL_GRANT_KINDS = ["illiterate", "won_the_game"]


async def _grant_manual_achievements():
    for guild in bot.guilds:
        # get_member() only checks the local member cache, which bot.py's Intents.default() never
        # populates with the full member list (that needs the privileged Members intent) -- this
        # silently found nobody and skipped every guild the first time. fetch_member() is a direct
        # per-user API lookup instead, so it works without that intent.
        try:
            member = await guild.fetch_member(_MANUAL_GRANT_USER_ID)
        except discord.NotFound:
            continue
        channel_id = await asyncio.to_thread(db.get_casino_channel_id, guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            channel = guild.system_channel
        if channel is None:
            continue
        await achievements.try_award_many(
            channel.send, guild.id, member.id, member.display_name, _MANUAL_GRANT_KINDS,
        )


@bot.event
async def on_ready():
    print(f"{bot.user} has connected to Discord!", flush=True)
    print("------", flush=True)
    await asyncio.to_thread(db.migrate_legacy_users_into_guilds, [g.id for g in bot.guilds])
    for guild in bot.guilds:
        await asyncio.to_thread(db.load_currency_name_cache, guild.id)
        if guild.id not in _SYNCED_GUILD_IDS:
            # Guild-scoped sync (vs a bare global sync) so /play shows up immediately rather than
            # waiting up to an hour for global command propagation. Guarded by _SYNCED_GUILD_IDS
            # so a reconnect-triggered on_ready refire doesn't resync every time.
            bot.tree.copy_global_to(guild=guild)
            await bot.tree.sync(guild=guild)
            _SYNCED_GUILD_IDS.add(guild.id)
    if not sync_champions_loop.is_running():
        sync_champions_loop.start()
    await _grant_manual_achievements()


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("You need the **Manage Server** permission to do that.")
        return
    if isinstance(error, commands.NotOwner):
        await ctx.send("Only the bot owner can do that.")
        return
    if isinstance(error, commands.CheckFailure):
        return  # command used outside the casino channel — ignore silently to avoid spamming other channels
    if isinstance(error, commands.MemberNotFound):
        await ctx.send("I couldn't find that user. Try mentioning them, e.g. `!transfer @Bob 50`.")
    elif isinstance(error, commands.ChannelNotFound):
        await ctx.send("I couldn't find that channel.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("That doesn't look like a valid bet. Use a whole number, e.g. `!slots 50`.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"Missing argument: `{error.param.name}`")
    else:
        raise error


@bot.command(name="setcasino")
@commands.guild_only()
@commands.is_owner()
async def setcasino_cmd(ctx, channel: discord.TextChannel = None):
    """Set which channel casino commands work in: !setcasino [#channel]"""
    channel = channel or ctx.channel
    await asyncio.to_thread(db.set_casino_channel_id, ctx.guild.id, channel.id)
    await ctx.send(f"🎰 Casino commands are now restricted to {channel.mention}.")


@bot.command(name="setcurrency")
@commands.guild_only()
@commands.is_owner()
async def setcurrency_cmd(ctx, *, name: str = None):
    """Rename this server's currency, e.g. !setcurrency gold"""
    if not name or not name.strip():
        await ctx.send("Usage: `!setcurrency <name>` — e.g. `!setcurrency gold`")
        return
    name = name.strip()
    if len(name) > 20:
        await ctx.send("Currency names must be 20 characters or fewer.")
        return

    await asyncio.to_thread(db.set_currency_name, ctx.guild.id, name)
    await ctx.send(f"💱 This server's currency is now called **{name}**.")


@bot.command(name="setdelvetest", brief="Toggle playing inactive delves on this server.")
@commands.guild_only()
@commands.is_owner()
async def setdelvetest_cmd(ctx, state: str = None):
    """Toggle whether this server can play delves marked inactive in the admin panel, for free:
    !setdelvetest on/off -- lets a test server play WIP dungeons without exposing them anywhere
    else (a delve's "active" flag otherwise applies everywhere at once), and without burning real
    energy while doing it."""
    if state not in ("on", "off"):
        await ctx.send("Usage: `!setdelvetest on` or `!setdelvetest off`")
        return
    enabled = state == "on"
    await asyncio.to_thread(db.set_delve_test_mode, ctx.guild.id, enabled)
    if enabled:
        await ctx.send(
            "🧪 Delve test mode is **on** for this server — inactive delves are now playable here, "
            "and delves no longer cost energy."
        )
    else:
        await ctx.send("Delve test mode is **off** for this server — only active delves are playable here.")


@bot.command(name="ping")
@commands.is_owner()
async def ping(ctx):
    """Check the bot's latency."""
    await ctx.send(f"Pong! {round(bot.latency * 1000)}ms")


@bot.command(name="help")
async def help_cmd(ctx, *, command_name: str = None):
    """List every command by category, or !help <command> for details on one."""
    if command_name:
        cmd = bot.get_command(command_name.strip().lstrip("!"))
        if cmd is None:
            await ctx.send(f"No command called `{command_name}`.")
            return
        embed = discord.Embed(
            title=f"!{cmd.name}", description=cmd.help or "No description.", color=discord.Color.blurple()
        )
        if cmd.aliases:
            embed.add_field(name="Aliases", value=", ".join(f"!{a}" for a in cmd.aliases), inline=False)
        await ctx.send(embed=embed)
        return

    embed = discord.Embed(
        title="🎰 Da Casino — Commands",
        description=(
            "Run `!help <command>` for details on any command below.\n"
            "🏘️ Run `/play` for a private menu to the Casino, Ranch, and Dungeon."
        ),
        color=discord.Color.gold(),
    )
    for category, names in HELP_CATEGORIES:
        lines = []
        for name in names:
            cmd = bot.get_command(name)
            if cmd is None or cmd.hidden:
                continue
            try:
                if not await cmd.can_run(ctx):
                    continue
            except commands.CommandError:
                continue
            lines.append(f"**!{cmd.name}** — {cmd.short_doc or 'No description.'}")
        if lines:
            embed.add_field(name=category, value="\n".join(lines), inline=False)
    await ctx.send(embed=embed)


@bot.command(name="balance", aliases=["bal", "credits"])
async def balance(ctx):
    """Check your credit balance."""
    bal = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
    currency = db.get_currency_name(ctx.guild.id)
    await ctx.send(f"💰 {ctx.author.display_name} has **{bal}** {currency}.")


@bot.command(name="stats")
async def stats_cmd(ctx, member: discord.Member = None):
    """Show your personal stats, or someone else's: !stats [@user] -- wins/losses per game and lifetime credits."""
    target = member or ctx.author
    guild_id = ctx.guild.id
    user_id = target.id
    currency = db.get_currency_name(guild_id)

    balance, pizzas_bought = await asyncio.to_thread(db.get_user_economy, guild_id, user_id)
    character = await asyncio.to_thread(db.get_character, guild_id, user_id)
    game_stats = await asyncio.to_thread(db.get_user_game_stats, guild_id, user_id)
    bet_count, total_won, total_lost, best_win, worst_loss = await asyncio.to_thread(
        db.get_user_bet_summary, guild_id, user_id
    )
    personal_earned = await asyncio.to_thread(db.get_user_personal_achievements, guild_id, user_id)
    first_claimed = await asyncio.to_thread(db.get_guild_achievements, guild_id)
    achievement_count = len(personal_earned) + sum(1 for holder, _ in first_claimed.values() if holder == user_id)
    energy = await asyncio.to_thread(db.get_energy, guild_id, user_id)
    luck = await asyncio.to_thread(housing.get_effective_luck, guild_id, user_id)
    duel_rating = await asyncio.to_thread(db.get_duel_rating, guild_id, user_id)
    curse = await asyncio.to_thread(db.get_flag, guild_id, user_id, necromancy.CURSE_FLAG)
    covenant = await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG)

    embed = discord.Embed(title=f"📊 {target.display_name}'s Stats", color=discord.Color.blurple())
    embed.add_field(name="Balance", value=f"{balance} {currency}", inline=True)
    embed.add_field(name="⚡ Energy", value=f"{energy}/{db.ENERGY_CAP}", inline=True)
    embed.add_field(name="🍀 Luck", value=str(luck), inline=True)
    embed.add_field(
        name=f"{necromancy.standing_emoji(curse)} {'Grace' if curse < 0 else 'Curse'}",
        value=f"{abs(curse)}: {necromancy.curse_title(curse)}", inline=True,
    )
    if covenant:
        embed.add_field(name="📜 Covenant", value=covenants.name(covenant), inline=True)
    embed.add_field(name="⚔️ Duel Rating", value=str(duel_rating), inline=True)
    embed.add_field(name="🍕 Pizzas Bought", value=str(pizzas_bought), inline=True)
    embed.add_field(name="🏆 Achievements", value=f"{achievement_count} unlocked", inline=True)

    if character is not None:
        name = dungeon.display_name(character["main_class"], character["subclass"])
        rank = dungeon.CLASSES[character["main_class"]]["rank"]
        suit_symbol = dungeon.subclass_entry(character["subclass"])["symbol"]
        equipped = await asyncio.to_thread(db.get_equipped_items, guild_id, user_id)
        housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, guild_id, user_id)
        effective = dungeon.compute_effective_stats(character, equipped, housing_bonuses.get("stat_bonus", {}))
        max_chips = dungeon.compute_stats(character["main_class"], character["subclass"])["chips"]
        embed.add_field(name="🗡️ Class", value=f"{name} {rank}{suit_symbol}\nLevel {character['level']}", inline=True)
        embed.add_field(name="📊 Stats", value=_character_sheet_stats(character, effective, max_chips), inline=True)
        embed.add_field(name="⚔️ Gear", value="\n".join(_gear_breakdown_lines(equipped)), inline=False)
    else:
        embed.add_field(name="🗡️ Class", value="None yet — try `!class`.", inline=True)

    if game_stats:
        lines = []
        for bucket, (wins, losses) in sorted(game_stats.items()):
            info = achievements.GAMES.get(bucket)
            emoji = info["emoji"] if info else "🎮"
            title = info["title"] if info else bucket.replace("_", " ").title()
            lines.append(f"{emoji} **{title}** — {wins}W / {losses}L")
        embed.add_field(name="Wins & Losses", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="Wins & Losses", value="No games played yet.", inline=False)

    money_lines = [
        f"Bets placed: **{bet_count}**",
        f"Total won: **+{total_won}** {currency}",
        f"Total lost: **-{total_lost}** {currency}",
    ]
    if best_win is not None:
        money_lines.append(f"Best single win: **+{best_win}** {currency}")
    if worst_loss is not None:
        money_lines.append(f"Worst single loss: **{worst_loss}** {currency}")
    embed.add_field(name="Lifetime Winnings", value="\n".join(money_lines), inline=False)

    if user_id == DAUGHTERS_TARGET_ID:
        neglect_count = max(1, await asyncio.to_thread(db.get_flag, guild_id, user_id, DAUGHTERS_NEGLECT_FLAG))
        embed.add_field(name="Times Daughters Neglected", value=str(neglect_count), inline=True)

    if user_id == TAXMAN_TARGET_ID:
        legs_broken = await asyncio.to_thread(db.get_flag, guild_id, user_id, TAXMAN_LEGS_BROKEN_FLAG)
        embed.add_field(name="🦵 Legs Broken", value=str(legs_broken), inline=True)

    # Casino hauntings only (necro_view.maybe_haunt_winners), not the /play room ones -- and only
    # once it's happened, since unlike the Daughters this can be anyone.
    times_haunted = await asyncio.to_thread(db.get_flag, guild_id, user_id, necromancy.HAUNTED_COUNT_FLAG)
    if times_haunted:
        embed.add_field(name="👻 Times Haunted", value=str(times_haunted), inline=True)

    await ctx.send(embed=embed)


@bot.command(name="leaderboard", aliases=["lb", "top"])
async def leaderboard(ctx):
    """Show the top credit holders, top pizza buyers, and biggest single-bet win/loss."""
    credit_rows = await asyncio.to_thread(db.get_leaderboard, ctx.guild.id, 10)
    pizza_rows = await asyncio.to_thread(db.get_pizza_leaderboard, ctx.guild.id, 10)
    luck_rows = await asyncio.to_thread(housing.get_luck_leaderboard, ctx.guild.id, 10)
    duel_rating_rows = await asyncio.to_thread(db.get_duel_rating_leaderboard, ctx.guild.id, 10)
    win_rows = await asyncio.to_thread(db.get_biggest_win, ctx.guild.id, 5)
    loss_rows = await asyncio.to_thread(db.get_biggest_loss, ctx.guild.id, 5)
    currency = db.get_currency_name(ctx.guild.id)
    if not credit_rows and not pizza_rows:
        await ctx.send(f"No one has any {currency} yet!")
        return

    medals = ["🥇", "🥈", "🥉"]

    def rank_line(i, user_id, value, suffix):
        member = ctx.guild.get_member(user_id) if ctx.guild else None
        name = member.display_name if member else f"<@{user_id}>"
        rank = medals[i] if i < len(medals) else f"`#{i + 1}`"
        return f"{rank} {name} — **{value}** {suffix}"

    def bet_rank_line(i, user_id, net, game):
        member = ctx.guild.get_member(user_id) if ctx.guild else None
        name = member.display_name if member else f"<@{user_id}>"
        rank = medals[i] if i < len(medals) else f"`#{i + 1}`"
        sign = "+" if net >= 0 else ""
        return f"{rank} {name} — **{sign}{net}** {currency} ({game})"

    embed = discord.Embed(title="🏆 Casino Leaderboard", color=discord.Color.gold())
    credit_lines = [
        rank_line(i, user_id, bal, currency) for i, (user_id, bal, _pizzas) in enumerate(credit_rows)
    ]
    embed.add_field(
        name=currency.capitalize(), value="\n".join(credit_lines) or f"No one has any {currency} yet!", inline=False
    )

    pizza_lines = [rank_line(i, user_id, pizzas, "🍕") for i, (user_id, pizzas) in enumerate(pizza_rows)]
    embed.add_field(name="Pizza", value="\n".join(pizza_lines) or "No one has bought pizza yet!", inline=False)

    luck_lines = [rank_line(i, user_id, luck, "🍀") for i, (user_id, luck) in enumerate(luck_rows)]
    embed.add_field(name="Luckiest", value="\n".join(luck_lines) or "No luck stats yet!", inline=False)

    duel_rating_lines = [
        rank_line(i, user_id, rating, "⚔️") for i, (user_id, rating) in enumerate(duel_rating_rows)
    ]
    embed.add_field(
        name="Top Duelists", value="\n".join(duel_rating_lines) or "No duels fought yet!", inline=False
    )

    win_lines = [bet_rank_line(i, user_id, net, game) for i, (user_id, net, game) in enumerate(win_rows)]
    embed.add_field(
        name="Biggest Win (single bet)", value="\n".join(win_lines) or "No wins logged yet!", inline=False
    )

    loss_lines = [bet_rank_line(i, user_id, net, game) for i, (user_id, net, game) in enumerate(loss_rows)]
    embed.add_field(
        name="Biggest Loss (single bet)", value="\n".join(loss_lines) or "No losses logged yet!", inline=False
    )

    await ctx.send(embed=embed)


@bot.command(name="rest")
async def rest_cmd(ctx):
    """Claim your credits and refill your energy (once every 12 hours)."""
    housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, ctx.guild.id, ctx.author.id)
    character = await asyncio.to_thread(db.get_character, ctx.guild.id, ctx.author.id)
    max_hp = None
    if character is not None:
        equipped = await asyncio.to_thread(db.get_equipped_items, ctx.guild.id, ctx.author.id)
        max_hp = dungeon.compute_effective_stats(character, equipped, housing_bonuses.get("stat_bonus", {}))["hp"]
    result = await asyncio.to_thread(
        db.claim_rest, ctx.guild.id, ctx.author.id, DAILY_AMOUNT,
        housing_bonuses.get("rest_energy_bonus", 0), housing_bonuses.get("rest_gold_bonus", 0), max_hp,
    )
    status = result[0]
    if status == "cooldown":
        remaining = result[1]
        await ctx.send(
            f"⏳ {ctx.author.display_name}, you've rested recently. "
            f"You can rest again {_in_seconds(remaining)}."
        )
        return
    _, new_balance, new_energy = result

    currency = db.get_currency_name(ctx.guild.id)
    gold_claimed = DAILY_AMOUNT + housing_bonuses.get("rest_gold_bonus", 0)
    energy_gained = db.ENERGY_REST_GAIN + housing_bonuses.get("rest_energy_bonus", 0)
    _, moon_emoji, moon_label, _, _ = moon.current_phase()
    await ctx.send(
        f"✅ {ctx.author.display_name} rested up! Claimed **{gold_claimed}** {currency} and gained "
        f"**+{energy_gained}** ⚡ energy (now **{new_energy}/{db.ENERGY_CAP}**). Balance: **{new_balance}**\n"
        f"{moon_emoji} Tonight's moon: **{moon_label}**"
    )

    # Dream delivery: whatever dream is currently active (admin panel), DM'd once ever per
    # (guild, dream) -- a no-op if no dream is active or this player already claimed the active
    # one. See dreams.try_deliver_dream for the claim-then-send-then-rollback-on-Forbidden shape.
    delivered = await dreams.try_deliver_dream(ctx.author.send, ctx.guild.id, ctx.author.id)
    if delivered:
        await achievements.try_award_many(
            ctx.send, ctx.guild.id, ctx.author.id, ctx.author.display_name, ["first_dream"]
        )


@bot.command(name="mine")
async def mine(ctx):
    """Dig for credits: !mine starts a dig, then !mine again 10 minutes later collects 20 credits (1h cooldown after collecting)."""
    if await _reject_if_at_poker_table(ctx):
        return

    status, value = await asyncio.to_thread(
        db.claim_mine, ctx.guild.id, ctx.author.id, MINE_REWARD, MINE_MATURE_SECONDS, MINE_COOLDOWN_SECONDS
    )

    if status == "started":
        await ctx.send(
            f"⛏️ {ctx.author.display_name} starts digging... come back {_in_seconds(MINE_MATURE_SECONDS)} "
            f"and run `!mine` again to collect."
        )
        return

    if status == "pending":
        await ctx.send(f"⛏️ Still digging, {ctx.author.display_name} — ready to collect {_in_seconds(value)}.")
        return

    if status == "cooldown":
        await ctx.send(
            f"⛏️ {ctx.author.display_name}, you're worn out from your last dig — "
            f"you can start a new one {_in_seconds(value)}."
        )
        return

    currency = db.get_currency_name(ctx.guild.id)
    await ctx.send(f"⛏️ {ctx.author.display_name} digs up **{MINE_REWARD}** {currency}! Balance: **{value}**")


@bot.command(name="tip")
async def tip_cmd(ctx, member: discord.Member = None):
    """Tip another user 25 freshly generated credits (not taken from your own balance): !tip @user — once per day."""
    if await _reject_if_at_poker_table(ctx):
        return
    if member is None:
        await ctx.send("Usage: `!tip @user` — e.g. `!tip @Bob`")
        return
    if member.id == ctx.author.id:
        await ctx.send("You can't tip yourself.")
        return
    if member.bot:
        await ctx.send("You can't tip a bot.")
        return

    status, value = await asyncio.to_thread(db.tip, ctx.guild.id, ctx.author.id, member.id, TIP_AMOUNT)
    if status == "cooldown":
        await ctx.send(
            f"⏳ {ctx.author.display_name}, you already tipped someone today. "
            f"You can tip again {_in_seconds(value)}."
        )
        return

    currency = db.get_currency_name(ctx.guild.id)
    await ctx.send(
        f"🎁 {ctx.author.display_name} tipped {member.display_name} **{TIP_AMOUNT}** {currency}! "
        f"{member.display_name}'s balance: **{value}**"
    )


RUB_LUCK_RANGE = (1, 5)  # permanent -- stolen luck stays stolen
TURRON_TARGET_ID = 319966284848693250  # rubbing luck away from this specific user drops a Delicious Turron
TURRON_GIF = "https://media1.tenor.com/m/oDMzfUQF1IwAAAAd/ena-joel-g.gif"
RUB_NAG_THRESHOLD = 3  # cooldown hits in the same window before the message turns hostile
_rub_nag_counts: dict[tuple[int, int], int] = {}  # (guild_id, user_id) -> cooldown hits since last successful rub
RUB_ANGRY_PRANK_USER_ID = 468239994063159296  # one-off: their very next !rub gets the angry response, no matter their real cooldown
_rub_angry_prank_pending: set[int] = {RUB_ANGRY_PRANK_USER_ID}


@bot.command(name="rub")
async def rub_cmd(ctx):
    """Rub your belly for good luck (once every 12 hours) -- permanently makes you luckier, and someone else less lucky."""
    target_id = await asyncio.to_thread(housing.pick_rub_target, ctx.guild.id)
    if target_id is None:
        # Everyone's at or below 0 luck (or nobody's played yet): nobody to rub, and no cooldown spent.
        await ctx.send(f"{ctx.author.display_name} rubs their belly 🍀... but nobody around here has any luck left to take.")
        return

    amount = random.randint(*RUB_LUCK_RANGE)
    status, value = await asyncio.to_thread(db.apply_rub, ctx.guild.id, ctx.author.id, target_id, amount)
    if status == "cooldown":
        nag_key = (ctx.guild.id, ctx.author.id)
        nag_count = _rub_nag_counts.get(nag_key, 0) + 1
        _rub_nag_counts[nag_key] = nag_count
        prank_triggered = ctx.author.id in _rub_angry_prank_pending
        if prank_triggered:
            _rub_angry_prank_pending.discard(ctx.author.id)
        if prank_triggered or nag_count >= RUB_NAG_THRESHOLD:
            reset_time = f"<t:{int(time.time() + value)}:t>"
            await ctx.send(f"I FUCKING TOLD YOU YOU CAN'T RUB YET. WAIT UNTIL {reset_time}!")
        else:
            await ctx.send(
                f"⏳ {ctx.author.display_name}, you've already rubbed your belly recently. "
                f"You can rub again {_in_seconds(value)}."
            )
        return

    _rub_nag_counts.pop((ctx.guild.id, ctx.author.id), None)

    member = await _fetch_member(ctx.guild, target_id)
    mention = member.mention if member else f"<@{target_id}>"
    await ctx.send(
        f"{ctx.author.display_name} rubs their belly for good luck 🍀... {mention} feels less lucky.\n{RUB_GIF}"
    )
    await _update_luck_champion(ctx.guild)

    if target_id == TURRON_TARGET_ID:
        unlocked = await achievements.try_award_many(
            ctx.send, ctx.guild.id, ctx.author.id, ctx.author.display_name, ["turron_heist"]
        )
        if unlocked:
            await asyncio.to_thread(db.add_inventory_item, ctx.guild.id, ctx.author.id, "delicious_turron")
            await ctx.send(
                f"🍬 Along with their luck, you also swipe a **{housing.HOUSING_ITEMS['delicious_turron']['name']}**. "
                f"Criminal.\n{TURRON_GIF}"
            )


@bot.command(name="roy")
async def roy_cmd(ctx):
    """Posts a gif of Roy: !roy"""
    embed = discord.Embed(color=discord.Color.gold())
    embed.set_image(url=ROY_GIF)
    await ctx.send(embed=embed)


# Deliberately does nothing -- there is no PvP flag. !war and !raid can hit anyone either way; the
# docstring (shown in !help) and replies play it completely straight, same spirit as Luck itself.
@bot.command(name="pvp")
async def pvp_cmd(ctx, mode: str = None):
    """Toggle whether you can be attacked in !war and !raid: !pvp on / !pvp off"""
    mode = (mode or "").lower()
    if mode == "on":
        await ctx.send(f"⚔️ PvP **enabled** for {ctx.author.display_name}. You are now flagged for war. Watch your back.")
    elif mode == "off":
        await ctx.send(f"🕊️ PvP **disabled** for {ctx.author.display_name}. You can no longer be attacked. Rest easy.")
        await achievements.try_award_many(ctx.send, ctx.guild.id, ctx.author.id, ctx.author.display_name, ["carebear"])
    else:
        await ctx.send("Usage: `!pvp on` or `!pvp off`")


@bot.command(name="deletebot")
async def deletebot_cmd(ctx):
    """Deletes the bot forever: !deletebot"""
    embed = discord.Embed(description="# AH SUCK MY FAT CL*T", color=discord.Color.red())
    embed.set_image(url=DELETEBOT_GIF)
    await ctx.send(embed=embed)


@bot.command(name="transfer", aliases=["give", "pay"])
async def transfer(ctx, member: discord.Member = None, amount: int = None):
    """Transfer credits to another user: !transfer @user <amount>"""
    if await _reject_if_at_poker_table(ctx):
        return
    if member is None or amount is None:
        await ctx.send("Usage: `!transfer @user <amount>` — e.g. `!transfer @Bob 50`")
        return
    if amount <= 0:
        await ctx.send("Transfer amount must be a positive number.")
        return
    currency = db.get_currency_name(ctx.guild.id)
    if member.id == ctx.author.id:
        await ctx.send(f"You can't transfer {currency} to yourself.")
        return
    if member.bot:
        await ctx.send(f"You can't transfer {currency} to a bot.")
        return

    success, from_bal, to_bal = await asyncio.to_thread(
        db.transfer_balance, ctx.guild.id, ctx.author.id, member.id, amount
    )
    if not success:
        embed = discord.Embed(
            title="🪹 Can't send what you don't have",
            description=f"You only have **{from_bal}** {currency}, {ctx.author.display_name}.",
            color=discord.Color.orange(),
        )
        embed.set_image(url=random.choice(BROKE_GIFS))
        await ctx.send(embed=embed)
        return

    await ctx.send(
        f"💸 {ctx.author.display_name} sent **{amount}** {currency} to {member.display_name}! "
        f"({ctx.author.display_name}: **{from_bal}**, {member.display_name}: **{to_bal}**)"
    )


@bot.command(name="blackjack", aliases=["bj"])
async def blackjack_cmd(ctx, bet: int = None):
    """Open a persistent blackjack table: !blackjack <bet> — deals round after round from a shared shoe that's only reshuffled once it runs out."""
    if await _reject_if_at_poker_table(ctx):
        return
    if bet is None or bet <= 0:
        await ctx.send("Usage: `!blackjack <bet>` — e.g. `!blackjack 50`")
        return
    if ctx.channel.id in active_blackjack_tables:
        await ctx.send("A blackjack table is already open here — click **Join / Set Bet** on it to sit down!")
        return

    balance = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
    if bet > balance:
        currency = db.get_currency_name(ctx.guild.id)
        await ctx.send(f"You only have **{balance}** {currency}, {ctx.author.display_name}.")
        return

    await start_blackjack_table(ctx, bet)


@bot.command(name="slots", aliases=["slot"])
async def slots_cmd(ctx):
    """Play the slot machine: !slots — choose paylines and a multiplier, then spin"""
    if await _reject_if_at_poker_table(ctx):
        return

    balance = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
    if balance < 1:
        currency = db.get_currency_name(ctx.guild.id)
        await ctx.send(f"You only have **{balance}** {currency}, {ctx.author.display_name} — not enough to play.")
        return

    jackpot_pot = await asyncio.to_thread(jackpot.get_pot, ctx.guild.id, slots_view.JACKPOT_GAME)
    view = SlotsView(ctx.author, balance, ctx.guild.id, jackpot_pot)
    message = await ctx.send(embed=view.build_bet_embed(), view=view, file=view.build_initial_file())
    view.message = message


async def _start_video_poker(ctx, bet: int, command_name: str, variant: str):
    if await _reject_if_at_poker_table(ctx):
        return
    if bet is None or bet <= 0:
        await ctx.send(f"Usage: `!{command_name} <bet>` — e.g. `!{command_name} 50`")
        return

    balance = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
    if bet > balance:
        currency = db.get_currency_name(ctx.guild.id)
        await ctx.send(f"You only have **{balance}** {currency}, {ctx.author.display_name}.")
        return

    balance = await asyncio.to_thread(db.update_balance, ctx.guild.id, ctx.author.id, -bet)
    jackpot_pot = await asyncio.to_thread(jackpot.contribute, ctx.guild.id, video_poker_view.JACKPOT_GAME, bet)
    view = VideoPokerView(ctx.author, ctx.guild.id, bet, balance, jackpot_pot, variant=variant)
    message = await ctx.send(embed=view.build_deal_embed(), file=view.build_hand_file(), view=view)
    view.message = message


@bot.command(name="videopoker", aliases=["vp"])
async def video_poker_cmd(ctx, bet: int = None):
    """Play 5-card draw video poker (Jacks or Better): !videopoker <bet> — hold your cards, then draw"""
    await _start_video_poker(ctx, bet, "videopoker", video_poker.JACKS_OR_BETTER)


@bot.command(name="deuceswild", aliases=["dw"])
async def deuces_wild_cmd(ctx, bet: int = None):
    """Play 5-card draw video poker with deuces wild: !deuceswild <bet> — 2s are wild, minimum paying hand is Three of a Kind"""
    await _start_video_poker(ctx, bet, "deuceswild", video_poker.DEUCES_WILD)


@bot.command(name="roulette", aliases=["rl"])
async def roulette_cmd(ctx):
    """Open a persistent roulette table: !roulette — each round spins 30s after its last bet, then the table reopens for the next round automatically."""
    if ctx.channel.id in active_rounds:
        await ctx.send("A roulette round is already open here — place your bets on that one!")
        return

    await start_roulette_table(ctx)


@bot.command(name="craps", aliases=["dice"])
async def craps_cmd(ctx):
    """Open a persistent craps table: !craps. Each roll happens 30s after its last bet; line, place and hardway bets ride until the dice decide them."""
    if ctx.channel.id in active_craps_rounds:
        await ctx.send("A craps table is already open here. Get your bets down on that one!")
        return

    await start_craps_table(ctx)


@bot.command(name="horserace", aliases=["horse", "race"], brief="Open a horse race others can bet on.")
async def horserace_cmd(ctx):
    """Open a horse race others can bet on before it runs: !horserace"""
    if ctx.channel.id in active_races:
        await ctx.send("A horse race is already open here — place your bets on that one!")
        return

    roster = await asyncio.to_thread(horserace.get_roster, ctx.guild.id)
    eligible = horserace.eligible_indices(roster)
    race_field = horserace.select_race_field(eligible)
    # Odds are simulated specifically against race_field (not every eligible horse) so they
    # reflect exactly who's actually running today, not the whole stable -- see
    # current_probabilities' own docstring.
    roster, _eligible, probabilities = await asyncio.to_thread(
        horserace.current_probabilities, ctx.guild.id, race_field
    )
    equipped_clothes = await asyncio.to_thread(db.get_guild_horse_clothes, ctx.guild.id)
    view = HorseRaceView(ctx.author, ctx.channel.id, ctx.guild.id, roster, race_field, probabilities, equipped_clothes)
    active_races[ctx.channel.id] = view
    embed, file = view.build_display()
    message = await ctx.send(embed=embed, file=file, view=view)
    view.message = message


HORSES_PAGE_SIZE = 15


@bot.command(name="horses", brief="Every horse in the stable, its price, record and owner.")
async def horses_cmd(ctx):
    """List every horse in the stable, its price/record, and who owns it: !horses"""
    # Odds deliberately aren't shown here -- current_probabilities() is now a fresh per-race
    # simulation against whoever's actually entered (see its own docstring), so there's no single
    # "this horse's odds" number outside the context of one specific drawn field; !horserace is
    # the only place odds are meaningful to show. Still needed here for price_of, which prices an
    # unowned horse off the same simulation, scoped to the whole eligible stable by default.
    roster, _eligible, probabilities = await asyncio.to_thread(horserace.current_probabilities, ctx.guild.id)
    currency = db.get_currency_name(ctx.guild.id)
    # Other players' horses keep their stats close unless you hold a spy's intel on the owner;
    # your own and unowned (for sale) horses always show.
    other_owners = {h["owner_id"] for h in roster.values() if h["owner_id"] not in (None, ctx.author.id)}
    scouted = await _intel_on(ctx.guild.id, ctx.author.id, list(other_owners))
    any_hidden = False
    lines = []
    for i in sorted(roster):
        horse = roster[i]
        kind = "🐣 Foal" if horse["is_foal"] else "🏆 Legend"
        if horse["age"] < horserace.MIN_RACING_AGE:
            status = f"Growing (age {horse['age']}/{horserace.MIN_RACING_AGE}) — owned by <@{horse['owner_id']}>"
        elif horse["owner_id"] is not None:
            status = f"Owned by <@{horse['owner_id']}>"
        else:
            status = f"💰 {horserace.price_of(i, probabilities['win'])} {currency} — `!buyhorse {i + 1}`"
        record = f"{horse['wins']}W-{horse['places']}P-{horse['shows']}S ({horse['races']} starts)" if horse["races"] else "unraced"
        if horse["owner_id"] in other_owners and horse["owner_id"] not in scouted:
            stats = f"{ranch_view.HIDDEN_STATS} — {record}"
            any_hidden = True
        else:
            stats = (
                f"SPD {horse['speed']:.0f} / END {horse['endurance']:.0f} / SPI {horse['spirit']:.0f} — {record}"
            )
        sex_symbol = horserace.SEX_SYMBOLS.get(horse["sex"], "")
        injured = " — 🤕 injured" if horserace.is_injured(horse) else ""
        lines.append(f"**{i + 1}. {horse['name']}** {sex_symbol} {horse['coat']} — {kind} — {status}{injured}\n{stats}")

    # Paged -- one embed description caps at 4096 chars, which a big server stable blows past
    # (Discord rejects the whole message, so the command used to just silently not reply).
    pages = hub_ui.page_count(len(lines), HORSES_PAGE_SIZE)

    def build_page(page: int) -> discord.Embed:
        embed = discord.Embed(
            title="🐴 The Stable",
            description="\n".join(lines[page * HORSES_PAGE_SIZE:(page + 1) * HORSES_PAGE_SIZE]),
            color=discord.Color.dark_gold(),
        )
        page_text = f" (Page {page + 1}/{pages})" if pages > 1 else ""
        embed.set_footer(
            text=f"Owners earn {int(horserace.OWNER_CUT_FRACTION * 100)}% of the pot whenever their horse wins. "
            f"`!buyfoal <name>` for {horserace.FOAL_PRICE} {currency} to start your own — `!train <number>` once "
            f"a day to raise its stats and age until it can race at age {horserace.MIN_RACING_AGE}.{page_text}"
            + (f" {ranch_view.HIDDEN_STATS_NOTE}" if any_hidden else "")
        )
        return embed

    if pages > 1:
        await ctx.send(embed=build_page(0), view=hub_ui.PagedEmbedView(build_page, pages))
    else:
        await ctx.send(embed=build_page(0))


@bot.command(name="stable", brief="Your horses' stats, health, training and gear.")
async def stable_cmd(ctx, member: discord.Member = None):
    """See every horse you own with its stats, health, training, and gear: !stable, or !stable @user
    to look at someone else's."""
    owner = member or ctx.author
    show_stats = owner.id == ctx.author.id or owner.id in await _intel_on(ctx.guild.id, ctx.author.id, [owner.id])
    embed, view = await ranch_view.build_stable_display(ctx.guild.id, owner.id, owner.display_name, show_stats)
    if view is None:
        await ctx.send(embed=embed)
    else:
        await ctx.send(embed=embed, view=view)


@bot.command(name="achievements", aliases=["achievement"])
async def achievements_cmd(ctx):
    """Show the achievements you've earned -- only your highest tier in each tiered track."""
    first_claimed = await asyncio.to_thread(db.get_guild_achievements, ctx.guild.id)
    personal_earned = await asyncio.to_thread(db.get_user_personal_achievements, ctx.guild.id, ctx.author.id)
    currency = db.get_currency_name(ctx.guild.id)

    tracks: dict[str, list[dict]] = {}
    for achievement in achievements.ACHIEVEMENTS:
        track = achievement.get("track", achievement["kind"])
        tracks.setdefault(track, []).append(achievement)

    lines = []
    for members in tracks.values():
        members.sort(key=lambda a: a.get("tier", 0), reverse=True)
        for achievement in members:
            kind = achievement["kind"]
            if achievement["scope"] == "first":
                row = first_claimed.get(kind)
                if row is None or row[0] != ctx.author.id:
                    continue
                date_text = f" — {datetime.fromisoformat(row[1]).strftime('%Y-%m-%d')}"
            else:
                if kind not in personal_earned:
                    continue
                date_text = ""
            reward = achievement["reward"]
            reward_text = f" (+{reward} {currency})" if reward else ""
            lines.append(
                f"{achievement['emoji']} **{achievement['name']}**{reward_text}{date_text}\n{achievement['description']}"
            )
            break  # highest tier already found for this track

    if not lines:
        await ctx.send(f"{ctx.author.display_name} hasn't unlocked any achievements yet — go play!")
        return

    embed = discord.Embed(
        title=f"🏆 {ctx.author.display_name}'s Achievements", description="\n\n".join(lines), color=discord.Color.gold()
    )
    await ctx.send(embed=embed)


@bot.command(name="class", brief="Pick or check your dungeon class and subclass.")
async def class_cmd(ctx):
    """Pick your permanent dungeon class (one-time), pick your subclass once unlocked, or check your
    current one: !class. The subclass picker opens at dungeon.subclass_unlock_level() *and* once
    dungeon.subclass_unlock_quest() is complete -- with no quest configured, it stays closed for
    everyone. A subclassed character's sheet carries a button to change it, priced by
    dungeon.subclass_change_cost."""
    character = await asyncio.to_thread(db.get_character, ctx.guild.id, ctx.author.id)
    if character is None:
        view = ClassPickerView(ctx.guild.id, ctx.author.id)
        await ctx.send(embed=view.build_embed(), view=view)
        return

    unlock_level = dungeon.subclass_unlock_level()
    unlock_quest = dungeon.subclass_unlock_quest()
    quest_done = unlock_quest is not None and await quests.trigger_satisfied(
        ctx.guild.id, ctx.author.id, {"type": "quest_complete", "quest_id": unlock_quest}
    )
    if character["subclass"] == dungeon.NO_SUBCLASS and character["level"] >= unlock_level and quest_done:
        view = SubclassPickerView(ctx.guild.id, ctx.author.id, character)
        await ctx.send(embed=view.build_embed(), view=view)
        return

    name = dungeon.display_name(character["main_class"], character["subclass"])
    rank = dungeon.CLASSES[character["main_class"]]["rank"]
    suit_symbol = dungeon.subclass_entry(character["subclass"])["symbol"]
    equipped = await asyncio.to_thread(db.get_equipped_items, ctx.guild.id, ctx.author.id)
    housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, ctx.guild.id, ctx.author.id)
    effective = dungeon.compute_effective_stats(character, equipped, housing_bonuses.get("stat_bonus", {}))
    max_chips = dungeon.compute_stats(character["main_class"], character["subclass"])["chips"]
    if character["level"] >= dungeon.max_level(character["subclass"]):
        level_value = f"{character['level']} (MAX)"
    else:
        xp_needed = dungeon.xp_to_next_level(character["level"])
        level_value = f"{character['level']} ({character['xp']}/{xp_needed} XP)"

    embed = discord.Embed(title=f"{name} {rank}{suit_symbol}", color=discord.Color.blurple())
    embed.add_field(name="Level", value=level_value, inline=True)
    embed.add_field(name="Stats", value=_character_sheet_stats(character, effective, max_chips), inline=True)
    embed.add_field(name="⚔️ Equipment", value="\n".join(_gear_breakdown_lines(equipped)), inline=False)
    if character["subclass"] == dungeon.NO_SUBCLASS:
        if unlock_quest is None:
            footer = "Class is permanent. Subclasses aren't open yet, so stay tuned."
        elif character["level"] < unlock_level:
            footer = f"Class is permanent. At level {unlock_level}, a subclass is waiting for you."
        else:
            npc_name = npcs.NPCS[quests.QUESTS_BY_ID[unlock_quest]["npc"]]["name"]
            footer = f"You're ready for a subclass. Go see {npc_name}."
        embed.set_footer(text=footer)
        await ctx.send(embed=embed)
        return
    embed.set_footer(text="Class is permanent. Subclass can be changed, at a price that rises each time.")
    changes = await asyncio.to_thread(db.get_flag, ctx.guild.id, ctx.author.id, dungeon.SUBCLASS_CHANGES_FLAG)
    currency = await asyncio.to_thread(db.get_currency_name, ctx.guild.id)
    await ctx.send(embed=embed, view=build_subclass_change_view(ctx.author.id, changes, currency))


def _skill_effect_text(skill: dict) -> str:
    """What a skill does, grouped by who it lands on, then (when it applies) what it hits with and
    how enemies avoid it -- see effect_text.describe_skill/describe_rolls."""
    rolls = effect_text.describe_rolls(skill)
    text = effect_text.describe_skill(skill)
    return f"{text}\n*{rolls}*" if rolls else text


@bot.command(name="skills")
async def skills_cmd(ctx):
    """See the skills you've unlocked so far: !skills"""
    character = await asyncio.to_thread(db.get_character, ctx.guild.id, ctx.author.id)
    if character is None:
        await ctx.send(f"You don't have a character yet, {ctx.author.display_name} — run `!class` to pick one first.")
        return

    name = dungeon.display_name(character["main_class"], character["subclass"])
    skills = dungeon.unlocked_skills(character["main_class"], character["subclass"], character["level"])
    embed = discord.Embed(title=f"{name}'s Skills", color=discord.Color.blurple())
    for skill in skills:
        value = f"{skill['flavor']}\n{_skill_effect_text(skill)}"
        duel_version = duel.duel_skill(skill)
        if duel_version is not skill:  # it plays differently in a !duel (see duel.py)
            value += f"\n**In duels** ({duel_version['chip_cost']} chips): {_skill_effect_text(duel_version)}"
        embed.add_field(
            name=f"{skill['name']} (Lv {skill['unlock_level']}, {skill['chip_cost']} chips)",
            value=value[:1024],
            inline=False,
        )
    await ctx.send(embed=embed)


@bot.command(name="combathelp", brief="How dungeon combat works, plus your own skills.")
async def combathelp_cmd(ctx):
    """Explains how dungeon combat works -- stats, damage, dodge, turn order, chips -- plus a
    condensed rundown of your own unlocked skills: !combathelp"""
    embed = discord.Embed(
        title="⚔️ Combat Basics",
        color=discord.Color.blurple(),
    )
    magic = dungeon.stat_label("spatk")
    embed.add_field(
        name="Stats",
        value=(
            "❤️ **HP** is your health pool. Hit 0 and you're knocked out.\n"
            "⚔️ **ATK** is how hard your regular attacks hit. 🛡️ **DEF** is how well you shrug off getting "
            f"hit, physical or magic alike.\n"
            f"✨ **{magic}** is how hard skills flagged \"special\" hit, and separately feeds **Resist** "
            "(see below).\n"
            "💨 **SPD** decides how often you get a turn, not just who goes first.\n"
            "🪙 **Chips** pay for your skills. You start each delve with a full tank and it doesn't refill until your next delve, even across multiple fights in the same run, so spend it like a budget for the whole trip, not just the fight in front of you."
        ),
        inline=False,
    )
    embed.add_field(
        name="Damage & Dodge/Resist",
        value=(
            f"A hit's damage starts from your ATK (or {magic}, boosted if the skill has a damage bonus), "
            "then gets cut down by a percentage based on the target's DEF, the higher that stat, the "
            "bigger the cut, always, whether the hit was physical or magic. It can never chip your damage "
            "down to nothing, just take a bigger and bigger bite, plus there's a bit of random luck either "
            "way, and it'll never do zero, so a fight can't stall out.\n"
            f"Damage can be avoided entirely with **{dungeon.stat_label('dodge')}** (from the target's "
            f"{dungeon.stat_label('def')}). Status effects and debuffs, like stuns, DoTs and stat drops, can be "
            f"shaken off with **{dungeon.stat_label('resist')}** (from their {magic}). They're separate rolls, so "
            "a hit can land while its stun gets shaken off, or the other way around. Buffs on your own side "
            "always land. Each chance grows the more you stack the relevant stat, "
            "but it's always kept well under a coin flip, so you can't build your way to being unhittable."
        ),
        inline=False,
    )
    embed.add_field(
        name="Turn Order & Chips",
        value=(
            "Turns aren't decided once at the start of the fight. It's a rotation: the higher your SPD, "
            "the more often your turn comes back around, not just whether you go first.\n"
            "Every skill costs Chips out of the same pool for your whole delve, not just the fight you're in, "
            "so spending big early can leave you stuck throwing plain attacks in a later fight once you run dry."
        ),
        inline=False,
    )
    embed.add_field(
        name="Duels",
        value=(
            "A `!duel` has its own rules so every class gets a fair shot:\n"
            "• No gear or house bonuses, both of you fight at the same level, and stats are evened out "
            "partway. Tanks are still tanky, just less so.\n"
            "• Getting hit by the other player counts like any hit, so Grudge, Counter and the rest all work.\n"
            f"• A taunt leaves them **{dungeon.stat_label('goaded')}** instead: their next turn is Attack only.\n"
            "• A stun or a charm costs a turn, but nobody loses two turns in a row.\n"
            f"• Hits can crit ({round(duel.crit_chance() * 100)}%). Some skills hit differently in a duel, "
            "and `!skills` shows how."
        ),
        inline=False,
    )

    character = await asyncio.to_thread(db.get_character, ctx.guild.id, ctx.author.id)
    if character is None:
        embed.set_footer(text="You don't have a character yet -- run !class to pick one.")
        await ctx.send(embed=embed)
        return

    resource_help = dungeon.CLASSES[character["main_class"]].get("resource_help")
    if resource_help:
        embed.add_field(name="Your Class Resource", value=resource_help[:1024], inline=False)

    skills = dungeon.unlocked_skills(character["main_class"], character["subclass"], character["level"])
    skill_lines = [
        f"**{skill['name']}** (Lv {skill['unlock_level']}, {skill['chip_cost']} chips): "
        f"{_skill_effect_text(skill).replace(chr(10), ' ')}"
        for skill in skills
    ]
    # Split across fields -- one embed field caps at 1024 characters, and a full skill list overflows it.
    chunks: list[list[str]] = [[]]
    for line in skill_lines:
        if chunks[-1] and len("\n".join(chunks[-1] + [line])) > 1024:
            chunks.append([])
        chunks[-1].append(line[:1024])
    for i, chunk in enumerate(chunks):
        embed.add_field(name="Your Skills" if i == 0 else "​", value="\n".join(chunk), inline=False)
    embed.add_field(
        name="Reading skills",
        value="**You** is you, **Ally** is the teammate you have selected (you, when solo), **Party** is "
              "everyone on your side. ⚠️ marks a drawback the skill puts on your own side.",
        inline=False,
    )
    embed.set_footer(text="!skills for full flavor text -- !class for your current stat values.")
    await ctx.send(embed=embed)


@bot.command(name="inn", brief="Pay to fully heal your dungeon character.")
async def inn_cmd(ctx):
    """Pay to fully heal your dungeon character outside of a delve: !inn -- costs 10 x your level
    in currency, scaling with how much max HP a higher level actually has."""
    character = await asyncio.to_thread(db.get_character, ctx.guild.id, ctx.author.id)
    if character is None:
        await ctx.send(f"You don't have a character yet, {ctx.author.display_name} — run `!class` to pick one first.")
        return
    if ctx.author.id in active_delves:
        await ctx.send("You're already mid-delve — finish that one first!")
        return

    equipped = await asyncio.to_thread(db.get_equipped_items, ctx.guild.id, ctx.author.id)
    housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, ctx.guild.id, ctx.author.id)
    max_hp = dungeon.compute_effective_stats(character, equipped, housing_bonuses.get("stat_bonus", {}))["hp"]
    if character["current_hp"] >= max_hp:
        await ctx.send(f"{ctx.author.display_name}, you're already at full health.")
        return

    cost = INN_COST_PER_LEVEL * character["level"]
    currency = db.get_currency_name(ctx.guild.id)
    status, balance = await asyncio.to_thread(db.spend_currency, ctx.guild.id, ctx.author.id, cost)
    if status == "broke":
        await ctx.send(f"You need **{cost}** {currency} to rest at the inn (you have **{balance}**).")
        return

    await asyncio.to_thread(db.set_current_hp, ctx.guild.id, ctx.author.id, max_hp)
    await ctx.send(
        f"🛏️ {ctx.author.display_name} rests up at the inn, fully healed! "
        f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max_hp}/{max_hp}. Paid **{cost}** {currency} (balance **{balance}**)."
    )


@bot.command(name="delve", brief="Delve the dungeon for loot. Costs 1 ⚡ energy.")
async def delve_cmd(ctx, delve_id: str = None):
    """Delve the dungeon for a class-biased, push-your-luck payout -- costs 1 ⚡ energy: !delve, or
    !delve <delve_id> to jump straight into one specific dungeon -- what a room's own Delve button
    pins via const_args (rooms.json) when that room hosts just one dungeon, skipping the picker. A
    delve with "hidden_until_discovered" set doesn't show up in the no-arg picker until its own
    "unlock_trigger" is satisfied, and typing its id directly is rejected the same way until then
    too -- the room's own button is the only intended way in at first. Either way, once the delve
    is resolved you choose to go solo or start a free-to-join party."""
    if await _reject_if_at_poker_table(ctx):
        return
    character = await asyncio.to_thread(db.get_character, ctx.guild.id, ctx.author.id)
    if character is None:
        await ctx.send(f"You don't have a character yet, {ctx.author.display_name} — run `!class` to pick one first.")
        return
    if character["current_hp"] <= 0:
        await ctx.send(f"{ctx.author.display_name}, you're too beat up to delve — run `!rest` to heal first.")
        return
    if ctx.author.id in active_delves:
        await ctx.send("You're already mid-delve — finish that one first!")
        return

    test_mode = await asyncio.to_thread(db.get_delve_test_mode, ctx.guild.id)
    if delve_id is not None:
        delve = dungeon.DELVES.get(delve_id)
        if delve is None or not (delve.get("active", True) or test_mode):
            await ctx.send(f"No such delve `{delve_id}`.")
            return
        # A "hidden_until_discovered" delve (rooms.json's own Delve button is the only intended
        # way in) also needs its own "unlock_trigger" satisfied before *this* explicit-id path
        # works -- otherwise typing the bare id would skip straight past the room-button-only
        # discovery flow dungeon.active_delves' discovered_ids filter only hides it from the list,
        # it doesn't stop a direct `!delve <id>` -- same "No such delve" message either way so a
        # not-yet-unlocked delve reads as nonexistent, not "forbidden".
        unlock_trigger = delve.get("unlock_trigger")
        if unlock_trigger is not None and not test_mode:
            if not await quests.trigger_satisfied(ctx.guild.id, ctx.author.id, unlock_trigger, character=character):
                await ctx.send(f"No such delve `{delve_id}`.")
                return
    else:
        discovered_ids = {
            d_id for d_id, d in dungeon.DELVES.items() if d.get("hidden_until_discovered")
            and await asyncio.to_thread(db.get_flag, ctx.guild.id, ctx.author.id, f"delve_discovered:{d_id}")
        }
        available = dungeon.active_delves(include_inactive=test_mode, discovered_ids=discovered_ids)
        if not available:
            await ctx.send("No delves are available to play right now.")
            return
        if len(available) > 1:
            # No specific delve pinned and more than one active dungeon defined -- let the player
            # pick which dungeon first; its own confirm button leads into the same Solo/Party
            # choice below.
            embed, view = await build_delve_picker_display(
                ctx.guild.id, ctx.author.id, character, test_mode, discovered_ids
            )
            await ctx.send(embed=embed, view=view)
            return
        delve = next(iter(available.values()))

    # Energy is never spent just to see this choice -- only Solo Delve or a party leader's Start
    # Delve (both inside DelveModeChoiceView/PartyLobbyView) actually spends the charge, so
    # backing out never costs one.
    embed, view = await build_mode_choice_display(ctx.guild.id, ctx.author.id, character, delve)
    await ctx.send(embed=embed, view=view)


async def _duel_challenge(ctx, member: discord.Member, wager: int) -> None:
    """The actual challenge-creation logic for a resolved (member, wager) pair -- shared by
    duel_cmd's typed invocation and the duel picker's Select->Modal flow (dungeon_view.
    build_duel_target_picker), so there's exactly one place this logic lives regardless of how the
    target/wager got collected (same shape as _train_horse above)."""
    if member.id == ctx.author.id:
        await ctx.send("You can't duel yourself.")
        return
    if member.bot:
        await ctx.send("You can't duel a bot.")
        return
    if wager < 0:
        await ctx.send("Wager can't be negative.")
        return

    challenger_character = await asyncio.to_thread(db.get_character, ctx.guild.id, ctx.author.id)
    if challenger_character is None:
        await ctx.send(f"You don't have a character yet, {ctx.author.display_name} — run `!class` to pick one first.")
        return
    target_character = await asyncio.to_thread(db.get_character, ctx.guild.id, member.id)
    if target_character is None:
        await ctx.send(f"{member.display_name} doesn't have a character yet — they need to run `!class` first.")
        return
    if ctx.author.id in active_delves or ctx.author.id in holdem_busy_players:
        await ctx.send("Finish up whatever you're already doing first.")
        return
    if member.id in active_delves or member.id in holdem_busy_players:
        await ctx.send(f"{member.display_name} is already tied up in something else right now.")
        return

    currency = db.get_currency_name(ctx.guild.id)
    if wager:
        balance = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
        if balance < wager:
            await ctx.send(f"You only have **{balance}** {currency} — you can't wager **{wager}**.")
            return

    challenge = await start_duel(ctx.guild.id, ctx.author.id, ctx.author.display_name, member.id, member.display_name, wager)
    view = DuelChallengeView(challenge)
    challenge.message = await ctx.send(content=member.mention, embed=build_duel_challenge_embed(challenge), view=view)


@bot.command(name="duel", brief="Challenge someone to a 1v1 duel, with an optional wager.")
async def duel_cmd(ctx, member: discord.Member = None, wager: int = 0):
    """Challenge another player to a 1v1 duel (same combat system as the dungeon, no dungeon HP/XP
    at stake -- both start at full HP): !duel @user [wager], or plain !duel to pick a target from a
    dropdown instead (an Arena room's Duel button always resolves this way, same as !train's own
    horse-picker fallback). They have to Accept before it starts."""
    if await _reject_if_at_poker_table(ctx):
        return
    if member is None:
        view = build_duel_target_picker(_duel_challenge)
        await ctx.send("Pick who you want to duel:", view=view)
        return
    await _duel_challenge(ctx, member, wager)


async def _mancala_challenge(ctx, member: discord.Member, wager: int) -> None:
    """The actual challenge-creation logic for a resolved (member, wager) pair -- shared by
    mancala_cmd's typed invocation and the mancala picker's Select->Modal flow (mancala_view.
    build_mancala_target_picker), same shape as _duel_challenge above. Unlike a duel, no character
    is required -- Mancala has no RPG stats riding on it, just an optional wager."""
    if member.id == ctx.author.id:
        await ctx.send("You can't play Mancala against yourself.")
        return
    if member.bot:
        await ctx.send("You can't play Mancala against a bot.")
        return
    if wager < 0:
        await ctx.send("Wager can't be negative.")
        return
    if ctx.author.id in active_delves or ctx.author.id in holdem_busy_players:
        await ctx.send("Finish up whatever you're already doing first.")
        return
    if member.id in active_delves or member.id in holdem_busy_players:
        await ctx.send(f"{member.display_name} is already tied up in something else right now.")
        return

    currency = db.get_currency_name(ctx.guild.id)
    if wager:
        balance = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
        if balance < wager:
            await ctx.send(f"You only have **{balance}** {currency} — you can't wager **{wager}**.")
            return

    challenge = await start_mancala(ctx.guild.id, ctx.author.id, ctx.author.display_name, member.id, member.display_name, wager)
    view = MancalaChallengeView(challenge)
    challenge.message = await ctx.send(content=member.mention, embed=build_mancala_challenge_embed(challenge), view=view)


@bot.command(name="mancala", brief="Challenge someone to Mancala, with an optional wager.")
async def mancala_cmd(ctx, member: discord.Member = None, wager: int = 0):
    """Challenge another player to a game of Mancala: !mancala @user [wager], or plain !mancala to
    pick a target from a dropdown instead (a room's Mancala button always resolves this way, same
    as !duel's own target-picker fallback). They have to Accept before it starts."""
    if await _reject_if_at_poker_table(ctx):
        return
    if member is None:
        view = build_mancala_target_picker(_mancala_challenge)
        await ctx.send("Pick who you want to play Mancala with:", view=view)
        return
    await _mancala_challenge(ctx, member, wager)


async def _connect4_challenge(ctx, member: discord.Member, wager: int) -> None:
    """The actual challenge-creation logic for a resolved (member, wager) pair -- shared by
    connect4_cmd's typed invocation and the connect4 picker's Select->Modal flow (connect4_view.
    build_connect4_target_picker), same shape as _mancala_challenge above."""
    if member.id == ctx.author.id:
        await ctx.send("You can't play Connect 4 against yourself.")
        return
    if member.bot:
        await ctx.send("You can't play Connect 4 against a bot.")
        return
    if wager < 0:
        await ctx.send("Wager can't be negative.")
        return
    if ctx.author.id in active_delves or ctx.author.id in holdem_busy_players:
        await ctx.send("Finish up whatever you're already doing first.")
        return
    if member.id in active_delves or member.id in holdem_busy_players:
        await ctx.send(f"{member.display_name} is already tied up in something else right now.")
        return

    currency = db.get_currency_name(ctx.guild.id)
    if wager:
        balance = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
        if balance < wager:
            await ctx.send(f"You only have **{balance}** {currency} — you can't wager **{wager}**.")
            return

    challenge = await start_connect4(ctx.guild.id, ctx.author.id, ctx.author.display_name, member.id, member.display_name, wager)
    view = Connect4ChallengeView(challenge)
    challenge.message = await ctx.send(content=member.mention, embed=build_connect4_challenge_embed(challenge), view=view)


@bot.command(name="connect4", brief="Challenge someone to Connect 4, with an optional wager.")
async def connect4_cmd(ctx, member: discord.Member = None, wager: int = 0):
    """Challenge another player to Connect 4: !connect4 @user [wager], or plain !connect4 to pick
    a target from a dropdown instead (same fallback shape as !duel/!mancala). They have to Accept
    before it starts."""
    if await _reject_if_at_poker_table(ctx):
        return
    if member is None:
        view = build_connect4_target_picker(_connect4_challenge)
        await ctx.send("Pick who you want to play Connect 4 with:", view=view)
        return
    await _connect4_challenge(ctx, member, wager)


async def _icebreak_challenge(ctx, member: discord.Member, wager: int) -> None:
    """The actual challenge-creation logic for a resolved (member, wager) pair -- shared by
    icebreak_cmd's typed invocation and the icebreak picker's Select->Modal flow (icebreak_view.
    build_icebreak_target_picker), same shape as _mancala_challenge/_connect4_challenge above."""
    if member.id == ctx.author.id:
        await ctx.send("You can't play Don't Break the Ice against yourself.")
        return
    if member.bot:
        await ctx.send("You can't play Don't Break the Ice against a bot.")
        return
    if wager < 0:
        await ctx.send("Wager can't be negative.")
        return
    if ctx.author.id in active_delves or ctx.author.id in holdem_busy_players:
        await ctx.send("Finish up whatever you're already doing first.")
        return
    if member.id in active_delves or member.id in holdem_busy_players:
        await ctx.send(f"{member.display_name} is already tied up in something else right now.")
        return

    currency = db.get_currency_name(ctx.guild.id)
    if wager:
        balance = await asyncio.to_thread(db.get_balance, ctx.guild.id, ctx.author.id)
        if balance < wager:
            await ctx.send(f"You only have **{balance}** {currency} — you can't wager **{wager}**.")
            return

    challenge = await start_icebreak(ctx.guild.id, ctx.author.id, ctx.author.display_name, member.id, member.display_name, wager)
    view = IceBreakChallengeView(challenge)
    challenge.message = await ctx.send(content=member.mention, embed=build_icebreak_challenge_embed(challenge), view=view)


@bot.command(name="icebreak", brief="Challenge someone to Don't Break the Ice, with an optional wager.")
async def icebreak_cmd(ctx, member: discord.Member = None, wager: int = 0):
    """Challenge another player to Don't Break the Ice: !icebreak @user [wager], or plain
    !icebreak to pick a target from a dropdown instead (same fallback shape as !duel/!mancala/
    !connect4). They have to Accept before it starts."""
    if await _reject_if_at_poker_table(ctx):
        return
    if member is None:
        view = build_icebreak_target_picker(_icebreak_challenge)
        await ctx.send("Pick who you want to play Don't Break the Ice with:", view=view)
        return
    await _icebreak_challenge(ctx, member, wager)


@bot.command(name="inventory")
async def inventory_cmd(ctx):
    """See your quest items and dungeon gear (equipped + stored): !inventory"""
    embeds, view = await inventory_view.build_inventory_display(ctx.guild.id, ctx.author.id)
    await ctx.send(embed=embeds[0], view=view)
    for extra in embeds[1:]:
        await ctx.send(embed=extra)


@bot.command(name="equipment")
async def equipment_cmd(ctx):
    """Equip, unequip, or swap in stored dungeon gear per slot: !equipment"""
    embeds, view = await inventory_view.build_equipment_display(ctx.guild.id, ctx.author.id)
    await ctx.send(embed=embeds[0], view=view)
    for extra in embeds[1:]:
        await ctx.send(embed=extra)


@bot.command(name="craft")
async def craft_cmd(ctx):
    """Craft gear or consumables from materials you've found: !craft"""
    embed, view = await crafting_view.build_craft_display(ctx.guild.id, ctx.author.id)
    await ctx.send(embed=embed, view=view)


@bot.command(name="smash")
async def smash_cmd(ctx):
    """Permanently destroy an item from your inventory: !smash"""
    embed, view = await smash_view.build_smash_display(ctx.guild.id, ctx.author.id)
    await ctx.send(embed=embed, view=view)


@bot.command(name="journal", aliases=["quests"], brief="Your quest journal.")
async def journal_cmd(ctx):
    """Your quest journal: objective-style summaries of every quest you've started, and picks up
    any new quest that's eligible to start without visiting anyone: !journal or !quests. Turning
    a stage in still only ever happens by talking to the NPC -- see that quest's giving NPC."""
    embed, newly_started = await journal_view.build_journal_display(
        ctx.guild.id, ctx.author.id, ctx.author.display_name
    )
    if newly_started:
        names = ", ".join(quests.QUESTS_BY_ID[qid]["name"] for qid in newly_started)
        await ctx.send(f"🆕 New quest(s) started: {names}")
    await ctx.send(embed=embed)


@bot.command(name="buyhorse", brief="Buy an unowned legend horse.")
async def buyhorse_cmd(ctx, number: int = None):
    """Buy an unowned legend: !buyhorse <number> — see !horses for numbers and prices"""
    if await _reject_if_at_poker_table(ctx):
        return
    if number is None or not 1 <= number <= horserace.LEGEND_COUNT:
        await ctx.send(f"Usage: `!buyhorse <1-{horserace.LEGEND_COUNT}>` — see `!horses` for the list.")
        return

    horse_index = number - 1
    roster, _eligible, probabilities = await asyncio.to_thread(horserace.current_probabilities, ctx.guild.id)
    if horse_index not in roster:
        # The roster leaves out glued horses (db.get_guild_horses), and a glued legend has no odds to price it by.
        await ctx.send(f"🪦 {horserace.HORSES[horse_index]['name']} has been laid to rest. It isn't for sale, or for anything.")
        return
    if horse_index not in probabilities["win"]:
        await ctx.send("That horse is already owned — check `!horses` for what's still available.")
        return
    price = horserace.price_of(horse_index, probabilities["win"])
    status, balance = await asyncio.to_thread(
        db.buy_legend_horse, ctx.guild.id, horse_index, ctx.author.id, price, horserace.MAX_HORSES_PER_PLAYER,
    )

    if status == "owned":
        await ctx.send("That horse is already owned — check `!horses` for what's still available.")
        return
    if status == "cap":
        await ctx.send(f"Your stable is full: you already own {horserace.MAX_HORSES_PER_PLAYER} horses.")
        return
    horse_name = horserace.HORSES[horse_index]["name"]
    currency = db.get_currency_name(ctx.guild.id)
    if status == "broke":
        await ctx.send(f"{horse_name} costs **{price}** {currency} — you only have **{balance}**.")
        return

    await ctx.send(
        f"🐴 {ctx.author.display_name} bought **{horse_name}** for **{price}** {currency}! "
        f"Balance: **{balance}**. Rename it with `!renamehorse {number} <name>`."
    )
    await achievements.try_award_many(ctx.send, ctx.guild.id, ctx.author.id, ctx.author.display_name, ["first_horse"])


@bot.command(name="buyfoal", brief="Buy a cheap foal and name it.")
async def buyfoal_cmd(ctx, *, name: str = None):
    """Buy a brand-new foal and name it: !buyfoal <name> — cheap, but weaker than a legend until trained up.
    Plain !buyfoal asks for the name in a pop-up instead."""
    if not name or not name.strip():
        currency = db.get_currency_name(ctx.guild.id)
        view = ranch_view.build_foal_name_prompt(_buy_foal)
        await ctx.send(f"A foal costs **{horserace.FOAL_PRICE}** {currency}. What will you name it?", view=view)
        return
    await _buy_foal(ctx, name)


async def _buy_foal(ctx, name: str):
    """The one real foal-buying path, whether the name was typed or came from the name pop-up."""
    if await _reject_if_at_poker_table(ctx):
        return
    name = name.strip()
    if not name:
        await ctx.send("Your foal needs a name.")
        return
    if len(name) > horserace.MAX_HORSE_NAME_LEN:
        await ctx.send(f"Names must be {horserace.MAX_HORSE_NAME_LEN} characters or fewer.")
        return

    horse_index = await asyncio.to_thread(db.next_horse_index, ctx.guild.id, horserace.LEGEND_COUNT)
    irradiated = await asyncio.to_thread(manhattan.fallout_active, ctx.guild.id)
    sex = horserace.random_sex()
    coat = horserace.SPECIAL_COAT_IRRADIATED if irradiated else horserace.random_coat()
    status, balance = await asyncio.to_thread(
        db.buy_foal, ctx.guild.id, horse_index, ctx.author.id, name, horserace.FOAL_PRICE,
        *horserace.FOAL_BASE_STATS.values(), sex, coat, horserace.MAX_HORSES_PER_PLAYER, irradiated,
    )
    if status == "cap":
        await ctx.send(f"Your stable is full: you already own {horserace.MAX_HORSES_PER_PLAYER} horses.")
        return
    if status == "broke":
        currency = db.get_currency_name(ctx.guild.id)
        await ctx.send(f"A foal costs **{horserace.FOAL_PRICE}** {currency} — you only have **{balance}**.")
        return

    currency = db.get_currency_name(ctx.guild.id)
    await ctx.send(
        f"🐣 {ctx.author.display_name} bought a {coat} {sex} foal named **{name}** for **{horserace.FOAL_PRICE}** "
        f"{currency}! Balance: **{balance}**. Train it with `!train {horse_index + 1}` every 12 hours — it needs to "
        f"reach age {horserace.MIN_RACING_AGE} before it can race."
    )
    if irradiated:
        await ctx.send(
            f"☢️ **{name}** was born in the Fallout and is glowing faintly. Its stats can train all the way to "
            f"**{manhattan.FALLOUT_STAT_CAP}** instead of {horserace.STAT_CAP}."
        )
    await achievements.try_award_many(ctx.send, ctx.guild.id, ctx.author.id, ctx.author.display_name, ["first_horse"])


@bot.command(name="renamehorse")
async def renamehorse_cmd(ctx, number: int = None, *, name: str = None):
    """Rename a horse you own: !renamehorse <number> <new name>"""
    if number is None or number < 1 or not name:
        await ctx.send("Usage: `!renamehorse <number> <new name>` — see `!horses` for numbers.")
        return
    name = name.strip()
    if not name:
        await ctx.send("The name can't be blank.")
        return
    if len(name) > horserace.MAX_HORSE_NAME_LEN:
        await ctx.send(f"Names must be {horserace.MAX_HORSE_NAME_LEN} characters or fewer.")
        return

    horse_index = number - 1
    renamed = await asyncio.to_thread(db.rename_horse, ctx.guild.id, horse_index, ctx.author.id, name)
    if not renamed:
        await ctx.send("You don't own that horse — check `!horses` to see who does.")
        return
    await ctx.send(f"🐴 Horse #{number} is now named **{name}**!")


async def _training_bonuses(guild_id: int, user_id: int) -> tuple[float, bool]:
    """(facility_bonus, in_fallout) for one owner's training -- the same for every horse they
    own, so !trainall fetches it once instead of once per horse."""
    tier = await asyncio.to_thread(db.get_facility_tier, guild_id, user_id)
    housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, guild_id, user_id)
    facility_bonus = horserace.facility_bonus_for_tier(tier) + housing_bonuses.get("ranch_training_bonus", 0) / 100
    in_fallout = await asyncio.to_thread(manhattan.fallout_active, guild_id)
    return facility_bonus, in_fallout


async def _apply_training(
    guild_id: int, user_id: int, horse_index: int, pending_stat: str | None,
    facility_bonus: float, in_fallout: bool,
) -> tuple[str, tuple | float | None]:
    """Rolls and applies one horse's training -- the single place the gain math lives, shared by
    _train_horse and _train_all_horses. Returns db.train_horse's (status, payload)."""
    # The facility bonus and any queued !boost item get folded into the gains *before* calling
    # db.train_horse -- it applies whatever gains it's given and unconditionally clears
    # pending_boost_stat, so the bonus has to already be baked in by this point.
    speed_gain, endurance_gain, spirit_gain = horserace.compute_training_gains(facility_bonus, pending_stat)
    if in_fallout:
        speed_gain, endurance_gain, spirit_gain = (
            gain * manhattan.FALLOUT_TRAINING_MULT for gain in (speed_gain, endurance_gain, spirit_gain)
        )
    stat_cap = await asyncio.to_thread(manhattan.stat_cap_for, guild_id, horse_index, horserace.STAT_CAP)
    return await asyncio.to_thread(
        db.train_horse, guild_id, horse_index, user_id,
        speed_gain, endurance_gain, spirit_gain, stat_cap,
    )


def _training_extras(facility_bonus: float, in_fallout: bool) -> list[str]:
    extras = []
    if facility_bonus:
        extras.append(f"+{int(facility_bonus * 100)}% from your ranch facility")
    if in_fallout:
        extras.append(f"☢️ +{int((manhattan.FALLOUT_TRAINING_MULT - 1) * 100)}% from the Fallout")
    return extras


async def _train_horse(ctx, horse_index: int):
    """The actual training logic for one specific horse -- shared by train_cmd's numbered
    invocation and the horse-picker Select's callback (ranch_view.build_horse_picker), so
    there's exactly one place this logic lives regardless of how the horse index got resolved."""
    horses = await asyncio.to_thread(db.get_guild_horses, ctx.guild.id)
    horse = horses.get(horse_index)
    pending_stat = horse["pending_boost_stat"] if horse else None
    facility_bonus, in_fallout = await _training_bonuses(ctx.guild.id, ctx.author.id)
    status, payload = await _apply_training(
        ctx.guild.id, ctx.author.id, horse_index, pending_stat, facility_bonus, in_fallout,
    )
    if status == "not_owner":
        await ctx.send("You don't own that horse — check `!horses` to see who does.")
        return
    if status == "injured":
        await ctx.send(f"🤕 That horse is still injured. It can train again {_in_seconds(payload)}.")
        return
    if status == "cooldown":
        await ctx.send(f"That horse was trained recently — you can train it again {_in_seconds(payload)}.")
        return

    new_speed, new_endurance, new_spirit, new_age = payload
    name = horse["name"]
    lines = [f"🏋️ **{name}** trained! SPD {new_speed:.0f} / END {new_endurance:.0f} / SPI {new_spirit:.0f} — Age {new_age}"]
    extras = _training_extras(facility_bonus, in_fallout)
    if pending_stat:
        extras.insert(1 if facility_bonus else 0, f"🧪 used your queued {pending_stat} boost")
    if extras:
        lines.append(" — ".join(extras))
    if new_age < horserace.MIN_RACING_AGE:
        lines.append(f"Still growing — needs age {horserace.MIN_RACING_AGE} to enter a race.")
    elif new_age == horserace.MIN_RACING_AGE:
        lines.append("🎉 Old enough to race now!")
    await ctx.send("\n".join(lines))


@bot.command(name="train", brief="Train one of your horses, once every 12 hours.")
async def train_cmd(ctx, number: int = None):
    """Train a horse you own once every 12 hours, raising its stats and age: !train <number>, or
    plain !train to pick from a dropdown of your horses instead of needing to already know its number."""
    if number is None:
        owned = await asyncio.to_thread(db.get_ranch_horses, ctx.guild.id, ctx.author.id)
        if not owned:
            await ctx.send("You don't own any horses yet — try `!buyhorse` or `!buyfoal`.")
            return
        view = ranch_view.build_horse_picker(
            owned, _train_horse, placeholder="Choose a horse to train...",
            all_option=("🏋️ Train all ready horses", _train_all_horses),
        )
        await ctx.send("Pick a horse to train:", view=view)
        return
    if number < 1:
        await ctx.send("Usage: `!train <number>` — see `!horses` for numbers.")
        return
    await _train_horse(ctx, number - 1)


async def _train_all_horses(ctx):
    """Trains every horse the caller owns that's off cooldown and uninjured, in one message --
    shared by !trainall and !train's dropdown "Train all" option."""
    owned = await asyncio.to_thread(db.get_ranch_horses, ctx.guild.id, ctx.author.id)
    if not owned:
        await ctx.send("You don't own any horses yet — try `!buyhorse` or `!buyfoal`.")
        return
    facility_bonus, in_fallout = await _training_bonuses(ctx.guild.id, ctx.author.id)

    trained, injured, resting = [], 0, []
    for horse in owned:
        status, payload = await _apply_training(
            ctx.guild.id, ctx.author.id, horse["horse_index"], horse["pending_boost_stat"],
            facility_bonus, in_fallout,
        )
        if status == "injured":
            injured += 1
        elif status == "cooldown":
            resting.append(payload)
        elif status == "ok":
            new_speed, new_endurance, new_spirit, new_age = payload
            line = (
                f"🏋️ **{horse['name']}** SPD {new_speed:.0f} / END {new_endurance:.0f} / "
                f"SPI {new_spirit:.0f} — Age {new_age}"
            )
            if horse["pending_boost_stat"]:
                line += f" 🧪 {horse['pending_boost_stat']} boost"
            if new_age == horserace.MIN_RACING_AGE:
                line += " 🎉 old enough to race!"
            trained.append(line)

    if not trained:
        parts = ["None of your horses are ready to train."]
        if resting:
            parts.append(f"The next one is ready {_in_seconds(min(resting))}.")
        if injured:
            parts.append(f"🤕 {injured} injured.")
        await ctx.send(" ".join(parts))
        return

    lines = [f"Trained **{len(trained)}** horse{'s' if len(trained) != 1 else ''}:"] + trained
    extras = _training_extras(facility_bonus, in_fallout)
    if extras:
        lines.append(" — ".join(extras))
    skipped = []
    if resting:
        skipped.append(f"{len(resting)} still resting")
    if injured:
        skipped.append(f"🤕 {injured} injured")
    if skipped:
        lines.append("Skipped: " + ", ".join(skipped) + ".")

    # Chunked under Discord's 2000-char message cap -- a big stable could overflow one message.
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 1900:
            await ctx.send(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await ctx.send(chunk)


@bot.command(name="trainall", brief="Train every horse of yours that's ready.")
async def trainall_cmd(ctx):
    """Train every horse you own that's off its 12-hour cooldown and not injured: !trainall"""
    await _train_all_horses(ctx)


@bot.command(name="facility", brief="Check or upgrade your ranch's training facility.")
async def facility_cmd(ctx, action: str = None):
    """Check or upgrade your ranch's permanent training facility: !facility or !facility buy"""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    currency = db.get_currency_name(guild_id)
    tier = await asyncio.to_thread(db.get_facility_tier, guild_id, user_id)

    if action is None or action.lower() != "buy":
        if tier > 0:
            current = horserace.FACILITY_TIERS[tier - 1]
            status_text = f"You have **{current['name']}** (Tier {tier}) — +{int(current['bonus'] * 100)}% training gains."
        else:
            status_text = "You don't have a training facility yet."
        if tier < len(horserace.FACILITY_TIERS):
            next_facility = horserace.FACILITY_TIERS[tier]
            status_text += (
                f"\nNext: **{next_facility['name']}** (Tier {next_facility['tier']}) — "
                f"+{int(next_facility['bonus'] * 100)}% training gains for **{next_facility['cost']}** {currency}. "
                f"Run `!facility buy` to purchase it."
            )
        else:
            status_text += "\nYou're already at the highest tier!"
        await ctx.send(status_text)
        return

    if tier >= len(horserace.FACILITY_TIERS):
        await ctx.send("You're already at the highest facility tier!")
        return

    next_facility = horserace.FACILITY_TIERS[tier]
    status, balance = await asyncio.to_thread(
        db.upgrade_facility, guild_id, user_id, next_facility["tier"], next_facility["cost"],
        len(horserace.FACILITY_TIERS),
    )
    if status == "broke":
        await ctx.send(f"**{next_facility['name']}** costs **{next_facility['cost']}** {currency} — you only have **{balance}**.")
        return
    if status == "wrong_tier":
        await ctx.send("Your facility tier changed since you last checked — run `!facility` again.")
        return

    await ctx.send(
        f"🏗️ {ctx.author.display_name} built **{next_facility['name']}**! All your horses now train "
        f"+{int(next_facility['bonus'] * 100)}% faster. Balance: **{balance}** {currency}."
    )


async def _boost_horse(ctx, horse_index: int, stat: str):
    """The actual boost-buying logic for one specific horse -- shared by boost_cmd's numbered
    invocation and the horse-picker Select's callback, same shape as _train_horse above."""
    currency = db.get_currency_name(ctx.guild.id)
    status, balance = await asyncio.to_thread(
        db.buy_horse_item, ctx.guild.id, ctx.author.id, horse_index, stat, horserace.ITEM_COST
    )
    if status == "not_owner":
        await ctx.send("You don't own that horse — check `!ranch` to see your own.")
        return
    if status == "pending":
        await ctx.send("That horse already has a boost queued — train it first to use it up.")
        return
    if status == "broke":
        await ctx.send(f"A training-boost item costs **{horserace.ITEM_COST}** {currency} — you only have **{balance}**.")
        return

    await ctx.send(
        f"🧪 {ctx.author.display_name} queued a **{stat}** boost on horse #{horse_index + 1} — "
        f"it'll apply on its next `!train`. Balance: **{balance}** {currency}."
    )


@bot.command(name="boost", brief="Buy a training boost for one of your horses.")
async def boost_cmd(ctx, stat: str = None, number: int = None):
    """Buy a training-boost item for a horse you own, queued for its next training: !boost
    <speed|endurance|spirit> <number>, or omit the number to pick from a dropdown of your horses
    instead of needing to already know its number."""
    if stat is None or stat.lower() not in horserace.ITEM_STATS:
        currency = db.get_currency_name(ctx.guild.id)
        await ctx.send(
            f"Usage: `!boost <speed|endurance|spirit> <number>` — costs {horserace.ITEM_COST} {currency}, "
            f"see `!ranch` for your horses' numbers."
        )
        return
    stat = stat.lower()

    if number is None:
        owned = await asyncio.to_thread(db.get_ranch_horses, ctx.guild.id, ctx.author.id)
        if not owned:
            await ctx.send("You don't own any horses yet — try `!buyhorse` or `!buyfoal`.")
            return
        view = ranch_view.build_horse_picker(
            owned, lambda c, i: _boost_horse(c, i, stat), placeholder=f"Choose a horse to boost {stat}..."
        )
        await ctx.send(f"Pick a horse to boost **{stat}**:", view=view)
        return
    if number < 1:
        await ctx.send(f"Usage: `!boost {stat} <number>` — see `!ranch` for your horses' numbers.")
        return
    await _boost_horse(ctx, number - 1, stat)


async def _show_horse_clothes(ctx, horse_index: int):
    """The actual !horseequip logic for one specific horse -- shared by horseequip_cmd's numbered
    invocation and the horse-picker Select's callback (ranch_view.build_horse_picker), same shape
    as _train_horse above."""
    horses = await asyncio.to_thread(db.get_guild_horses, ctx.guild.id)
    horse = horses.get(horse_index)
    if horse is None or horse["owner_id"] != ctx.author.id:
        await ctx.send("You don't own that horse — check `!horses` to see who does.")
        return
    embed, view = await horse_clothes_view.build_horse_equip_display(ctx.guild.id, ctx.author.id, horse_index)
    await ctx.send(embed=embed, view=view)


@bot.command(name="horseequip", brief="Dress up a horse in clothes you own.")
async def horseequip_cmd(ctx, number: int = None):
    """Dress a horse you own up in owned cosmetic clothing -- no effect on races, though some
    pieces count as barding in !war: !horseequip <number>, or plain !horseequip to pick from a
    dropdown of your horses instead."""
    if number is None:
        owned = await asyncio.to_thread(db.get_ranch_horses, ctx.guild.id, ctx.author.id)
        if not owned:
            await ctx.send("You don't own any horses yet — try `!buyhorse` or `!buyfoal`.")
            return
        view = ranch_view.build_horse_picker(owned, _show_horse_clothes, placeholder="Choose a horse to dress up...")
        await ctx.send("Pick a horse to dress up:", view=view)
        return
    if number < 1:
        await ctx.send("Usage: `!horseequip <number>` — see `!horses` for numbers.")
        return
    await _show_horse_clothes(ctx, number - 1)


@bot.command(name="givehorse", aliases=["transferhorse"], brief="Give a horse, outfit and all, to another player.")
async def givehorse_cmd(ctx, member: discord.Member = None, number: int = None):
    """Give a horse you own to another player, along with whatever it's wearing: !givehorse @user
    <number>, or leave either out to pick from a dropdown instead."""
    if member is None:
        view = ranch_view.build_player_picker(ctx.author.id, _givehorse_choose_horse, "Choose who gets the horse...")
        await ctx.send("Who are you giving a horse to?", view=view)
        return
    if number is None:
        await _givehorse_choose_horse(ctx, member)
        return
    if number < 1:
        await ctx.send("Usage: `!givehorse @user <number>`, see `!horses` for numbers.")
        return
    await _give_horse(ctx, member, number - 1)


async def _givehorse_choose_horse(ctx, member: discord.Member):
    owned = await asyncio.to_thread(db.get_ranch_horses, ctx.guild.id, ctx.author.id)
    if not owned:
        await ctx.send("You don't own any horses to give.")
        return

    async def on_pick(pick_ctx, horse_index):
        await _give_horse(pick_ctx, member, horse_index)

    view = ranch_view.build_horse_picker(owned, on_pick, placeholder=f"Choose a horse for {member.display_name}...")
    await ctx.send(f"Which horse goes to {member.display_name}?", view=view)


async def _give_horse(ctx, member: discord.Member, horse_index: int):
    """The one real gift path, however member/horse_index got collected (same shape as _train_horse)."""
    if member.id == ctx.author.id:
        await ctx.send("You already own that horse.")
        return
    if member.bot:
        await ctx.send("You can't give a horse to a bot.")
        return
    horse = (await asyncio.to_thread(db.get_guild_horses, ctx.guild.id)).get(horse_index)
    status = await asyncio.to_thread(
        db.transfer_horse, ctx.guild.id, horse_index, ctx.author.id, member.id, horserace.MAX_HORSES_PER_PLAYER,
    )
    if status == "cap":
        await ctx.send(f"{member.display_name}'s stable is full: they already own {horserace.MAX_HORSES_PER_PLAYER} horses.")
        return
    if status == "not_owner":
        await ctx.send("You don't own that horse. Check `!horses` to see who does.")
        return
    await ctx.send(f"🐴 {ctx.author.display_name} gave **{horse['name']}** to {member.mention}!")


async def _stable_state(guild_id: int, user_id: int) -> tuple[list[dict], list[dict], dict | None]:
    """(owned, available, sentry) for !war/!raid: every horse this player owns, the healthy ones
    free to fight or run a job, and the sentry on duty (healthy, still theirs) or None. A sentry
    is never in `available` -- it holds its post instead."""
    owned = await asyncio.to_thread(db.get_ranch_horses, guild_id, user_id)
    sentry_flag = await asyncio.to_thread(db.get_flag, guild_id, user_id, db.WAR_SENTRY_FLAG)
    healthy = [h for h in owned if not horserace.is_injured(h)]
    sentry = next((h for h in healthy if h["horse_index"] == sentry_flag - 1), None)
    return owned, [h for h in healthy if h is not sentry], sentry


async def _available_horses(guild_id: int, user_id: int) -> list[dict]:
    return (await _stable_state(guild_id, user_id))[1]


async def _intel_on(guild_id: int, viewer_id: int, owner_ids: list[int]) -> set[int]:
    """Which of owner_ids the viewer holds a live spy's intel on -- what unhides their horses' stats."""
    flags = await asyncio.to_thread(db.get_flags, guild_id, viewer_id, [db.spy_intel_flag(o) for o in owner_ids])
    now = int(time.time())
    return {o for o in owner_ids if flags[db.spy_intel_flag(o)] > now}


async def _war_general(guild_id: int, user_id: int) -> dict | None:
    """A player's dungeon character's effective stats (gear + housing included) -- what war.py
    reads for the general bonus or an on-foot unit. None if they have no character."""
    character = await asyncio.to_thread(db.get_character, guild_id, user_id)
    if character is None:
        return None
    equipped = await asyncio.to_thread(db.get_equipped_items, guild_id, user_id)
    housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, guild_id, user_id)
    return dungeon.compute_effective_stats(character, equipped, housing_bonuses.get("stat_bonus", {}))


async def _reject_if_front_closed(ctx) -> bool:
    """!war and !raid are off during a Mane-hay-tan Fallout (see manhattan.py). Checked at each
    command's entry and again right before it resolves, so a picker opened just before a
    detonation can't sneak one through."""
    until = await asyncio.to_thread(manhattan.fallout_until, ctx.guild.id)
    if until <= time.time():
        return False
    await ctx.send(f"☢️ The Front is a glowing crater. Nobody's fighting on it until the Fallout clears <t:{until}:R>.")
    return True


async def _reject_if_no_luck(ctx, member: discord.Member) -> bool:
    """Nobody marches on an empty treasury: a target at or below 0 effective Luck (what their
    profile shows, same floor !rub uses) can't be declared on. Checked when the target is picked
    and again before the war resolves, in case they lost it while the army picker was open."""
    if await asyncio.to_thread(housing.get_effective_luck, ctx.guild.id, member.id) > 0:
        return False
    await ctx.send(f"🍂 {member.display_name} has no Luck left to take. Leave them be.")
    return True


@bot.command(name="war", brief="Declare war on another player for their Luck.")
async def war_cmd(ctx, member: discord.Member = None):
    """Declare war on another player for their Luck (once every 12 hours): !war @user, or plain
    !war to pick a target. You choose up to 5 healthy horses to ride out; up to 5 of theirs, picked
    at random, defend. No horses? Your class character fights on foot."""
    if await _reject_if_front_closed(ctx):
        return
    if member is None:
        view = war_view.build_target_picker(ctx.author.id, _war_choose_army, "Choose who to declare war on...")
        await ctx.send("Whose Luck reserves are we marching on?", view=view)
        return
    await _war_choose_army(ctx, member)


async def _war_choose_army(ctx, member: discord.Member):
    """Validates a resolved target, then asks which horses ride out (or goes straight to battle
    on foot) -- shared by war_cmd's typed invocation and its target picker, same shape as
    _duel_challenge."""
    guild_id, attacker_id = ctx.guild.id, ctx.author.id
    if member.id == attacker_id:
        await ctx.send("You can't declare war on yourself.")
        return
    if member.bot:
        await ctx.send("Bots don't have any Luck to take.")
        return
    if await _reject_if_no_luck(ctx, member):
        return
    now = int(time.time())
    last_attack = await asyncio.to_thread(db.get_flag, guild_id, attacker_id, db.WAR_LAST_ATTACK_FLAG)
    if last_attack and now - last_attack < war.ATTACK_COOLDOWN_SECONDS:
        await ctx.send(
            f"⏳ Your army is still regrouping. You can declare war again "
            f"{_in_seconds(war.ATTACK_COOLDOWN_SECONDS - (now - last_attack))}."
        )
        return
    shield_until = await asyncio.to_thread(db.get_flag, guild_id, member.id, db.WAR_SHIELD_UNTIL_FLAG)
    if shield_until > now:
        await ctx.send(f"🏳️ {member.display_name} is under a ceasefire. It lifts {_in_seconds(shield_until - now)}.")
        return
    if not await _available_horses(guild_id, member.id) and await _war_general(guild_id, member.id) is None:
        await ctx.send(f"{member.display_name} has no army to fight: no healthy horses and no class character.")
        return

    healthy = await _available_horses(guild_id, attacker_id)
    if healthy:
        async def on_pick(pick_ctx, horse_indices):
            await _war_resolve(pick_ctx, member, horse_indices)

        view = war_view.build_army_picker(attacker_id, healthy, on_pick)
        await ctx.send(f"Which horses ride against {member.display_name}?", view=view)
        return
    if await _war_general(guild_id, attacker_id) is None:
        await ctx.send("You have no army: no healthy horses and no class character. Try `!buyfoal` or `!class`.")
        return
    await _war_resolve(ctx, member, [])


async def _prepared_spells(guild_id: int, user_id: int) -> list[necromancy.Prepared]:
    """Every necromancy spell this player has ready for their next war."""
    flags = await asyncio.to_thread(db.get_flags, guild_id, user_id, necromancy.prepared_keys())
    return necromancy.prepared_spells(flags, int(time.time()))


async def _prepared_blessings(guild_id: int, user_id: int) -> list[dict]:
    """Every MILF war blessing this player has ready for their next war."""
    flags = await asyncio.to_thread(db.get_flags, guild_id, user_id, blessings.prepared_keys())
    return blessings.prepared_blessings(flags, int(time.time()))


async def _make_offering(guild_id: int, side_id: int, side_name: str, army: war.Army, p, horses: dict[int, dict]) -> str:
    """The Offering, for real: picks the weakest horse in the army, glues it (the caster keeps its
    Ectoglue, as with any !glue), then pours its strength into the rest. Returns the line to post."""
    victim = war.offering_victim(army)
    if victim is None:
        return f"🔪 **{side_name}**'s Offering finds nothing to take. There has to be a herd to give one up."
    horse = horses.get(victim.horse_index)
    if horse is None:
        return f"🔪 **{side_name}**'s Offering falters. The altar stays empty."
    irradiated = await asyncio.to_thread(manhattan.is_irradiated, guild_id, victim.horse_index)
    item_id, amount = necromancy.ectoglue_yield(horse, not horse["is_foal"], irradiated)
    status = await asyncio.to_thread(
        db.glue_horse, guild_id, side_id, victim.horse_index, item_id, amount,
        int(time.time()) - war.RESCUE_WINDOW_SECONDS,
    )
    if status != "ok":
        return f"🔪 **{side_name}**'s Offering is refused. **{victim.name}** isn't theirs to give."
    share = war.make_offering(army, victim, necromancy.offering_pct(p.spell, p.grade))
    keepsake = ""
    if item_id is not None:
        item = quests.QUEST_ITEMS[item_id]
        keepsake = f" {side_name} keeps the remains: {amount}× {item['emoji']} {item['name']}."
    return (
        f"🔪 **{side_name}** lays **{victim.name}** on the altar. It does not get up. Its strength pours "
        f"into the rest of the herd (+{share:.0f} charge each).{keepsake}"
    )


async def _war_resolve(ctx, member: discord.Member, horse_indices: list[int]):
    """Builds both armies, claims the attack window, fights, settles spoils/injuries/ceasefire in
    one transaction, then replays the battle round by round."""
    if await _reject_if_front_closed(ctx):
        return
    guild_id, attacker_id = ctx.guild.id, ctx.author.id
    healthy = {h["horse_index"]: h for h in await _available_horses(guild_id, attacker_id)}
    if any(i not in healthy for i in horse_indices):
        await ctx.send("Some of those horses aren't yours or aren't fit to fight anymore. Try `!war` again.")
        return
    if len(horse_indices) > war.MAX_ARMY_SIZE:
        await ctx.send(f"You can only send up to {war.MAX_ARMY_SIZE} horses to one war.")
        return
    if await _reject_if_no_luck(ctx, member):
        return
    defender_available = await _available_horses(guild_id, member.id)
    clothes = await asyncio.to_thread(db.get_guild_horse_clothes, guild_id)
    now = int(time.time())
    intel_key = db.spy_intel_flag(member.id)
    lineup_keys = [db.lineup_flag(member.id, slot) for slot in range(war.MAX_ARMY_SIZE)]
    attacker_flags = await asyncio.to_thread(
        db.get_flags, guild_id, attacker_id, [intel_key, db.WAR_PROPAGANDA_FLAG] + lineup_keys,
    )
    defender_flags = await asyncio.to_thread(
        db.get_flags, guild_id, member.id, [db.WAR_FORTRESS_OFF_FLAG, db.WAR_PROPAGANDA_FLAG],
    )
    intel = attacker_flags[intel_key] > now
    # A spy's scouted lineup only holds while its intel does.
    scouted = [attacker_flags[key] - 1 for key in lineup_keys if attacker_flags[key]] if intel else []
    defender_healthy = war.defender_lineup([(h["horse_index"], h) for h in defender_available], scouted)
    attacker_propaganda = attacker_flags[db.WAR_PROPAGANDA_FLAG] > now
    defender_propaganda = defender_flags[db.WAR_PROPAGANDA_FLAG] > now
    fortress_tier = 0 if defender_flags[db.WAR_FORTRESS_OFF_FLAG] > now else (
        await asyncio.to_thread(db.get_facility_tier, guild_id, member.id)
    )
    attacker_army = war.build_army(
        [(i, healthy[i]) for i in horse_indices], clothes, ctx.author.display_name,
        await _war_general(guild_id, attacker_id), intel=intel, propaganda=attacker_propaganda,
    )
    defender_army = war.build_army(
        defender_healthy, clothes, member.display_name,
        await _war_general(guild_id, member.id), fortress_tier, propaganda=defender_propaganda,
    )
    if attacker_army is None:
        await ctx.send("You have no army: no healthy horses and no class character. Try `!buyfoal` or `!class`.")
        return
    if defender_army is None:
        await ctx.send(f"{member.display_name} has no army to fight: no healthy horses and no class character.")
        return

    status, remaining = await asyncio.to_thread(
        db.claim_war_attack, guild_id, attacker_id, member.id, int(time.time()), war.ATTACK_COOLDOWN_SECONDS,
    )
    if status == "cooldown":
        await ctx.send(f"⏳ Your army is still regrouping. You can declare war again {_in_seconds(remaining)}.")
        return
    if status == "shielded":
        await ctx.send(f"🏳️ {member.display_name} is under a ceasefire. It lifts {_in_seconds(remaining)}.")
        return
    # Intel and propaganda are spent by the war they show up in (an arson just runs out on its own).
    if intel:
        for key in [intel_key] + lineup_keys:
            await asyncio.to_thread(db.set_flag, guild_id, attacker_id, key, 0)
    if attacker_propaganda:
        await asyncio.to_thread(db.set_flag, guild_id, attacker_id, db.WAR_PROPAGANDA_FLAG, 0)
    if defender_propaganda:
        await asyncio.to_thread(db.set_flag, guild_id, member.id, db.WAR_PROPAGANDA_FLAG, 0)
    # Necromancy: every spell either side has prepared is spent by this war, same as propaganda.
    # Raised ghosts join their side as a bonus unit (after build_army, so no general bonus, and on
    # top of MAX_ARMY_SIZE); an Offering glues a horse for real; Luck burns happen now, win or lose.
    side_spells = {
        war.ATTACKER: await _prepared_spells(guild_id, attacker_id),
        war.DEFENDER: await _prepared_spells(guild_id, member.id),
    }
    graveyard = {h["horse_index"]: h for h in await asyncio.to_thread(db.get_glued_horses, guild_id)}
    fighting_horses = {**healthy, **dict(defender_healthy)}
    luck_burned = {war.ATTACKER: 0, war.DEFENDER: 0}
    spell_lines = []
    sides = (
        (war.ATTACKER, war.DEFENDER, attacker_id, ctx.author.display_name, attacker_army),
        (war.DEFENDER, war.ATTACKER, member.id, member.display_name, defender_army),
    )
    for side, other, side_id, side_name, army in sides:
        prepared = side_spells[side]
        if not prepared:
            continue
        cast = ", ".join(f"{p.spell['emoji']} {p.spell['name']} ({_grade_name(p.grade)})" for p in prepared)
        spell_lines.append(f"🕯️ **{side_name}** calls on the dead: {cast}")
        for p in prepared:
            await asyncio.to_thread(db.set_flag, guild_id, side_id, necromancy.prepared_flag(p.spell["id"]), 0)
            if p.spell.get(necromancy.OFFERING_FIELD):
                spell_lines.append(await _make_offering(guild_id, side_id, side_name, army, p, fighting_horses))
            own_burn, enemy_burn = necromancy.luck_burns(p.spell, p.grade)
            luck_burned[side] += own_burn
            luck_burned[other] += enemy_burn
            if p.ghost_index is None:
                continue
            await asyncio.to_thread(db.set_flag, guild_id, db.GUILD_FLAG_USER, necromancy.bound_flag(p.ghost_index), 0)
            ghost = graveyard.get(p.ghost_index)
            if ghost is not None:
                army.units.append(war.ghost_unit(ghost, necromancy.ghost_stat_pct(p.spell, p.grade)))
                spell_lines.append(f"👻 The ghost of **{ghost['name']}** climbs out of the Horse Graveyard to ride with {side_name}.")
    names = {war.ATTACKER: ctx.author.display_name, war.DEFENDER: member.display_name}
    burns = []
    for side, side_id in ((war.ATTACKER, attacker_id), (war.DEFENDER, member.id)):
        if luck_burned[side]:
            await asyncio.to_thread(db.burn_luck, guild_id, side_id, luck_burned[side])
            burns.append(f"{names[side]} loses {luck_burned[side]} Luck")
    if burns:
        spell_lines.append(f"🕯️ The dark takes its share: {', '.join(burns)}.")
    # MILF's blessings, spent the same way. Applied together with the spells so one side's
    # total still hits the same caps.
    side_blessings = {
        war.ATTACKER: await _prepared_blessings(guild_id, attacker_id),
        war.DEFENDER: await _prepared_blessings(guild_id, member.id),
    }
    for side, _other, side_id, side_name, _army in sides:
        if not side_blessings[side]:
            continue
        spell_lines.append(
            f"🐴 **{side_name}**'s herd is blessed: "
            + ", ".join(f"{b['emoji']} {b['name']}" for b in side_blessings[side])
        )
        for b in side_blessings[side]:
            await asyncio.to_thread(db.set_flag, guild_id, side_id, blessings.prepared_flag(b["id"]), 0)
    for army, enemy, side in ((attacker_army, defender_army, war.ATTACKER), (defender_army, attacker_army, war.DEFENDER)):
        war.apply_spell_effects(army, enemy, blessings.merge_effects(
            necromancy.combined_effects(side_spells[side]), blessings.combined_effects(side_blessings[side]),
        ))
    if spell_lines:
        await ctx.send("\n".join(spell_lines))

    result = war.simulate_battle(attacker_army, defender_army)
    attacker_won = result.winner == war.ATTACKER
    winner, loser = (ctx.author, member) if attacker_won else (member, ctx.author)
    winner_army, loser_army = (result.attacker, result.defender) if attacker_won else (result.defender, result.attacker)
    spoils = war.roll_spoils()
    # Vet on Call and friends: that side's knocked-out horses walk it off instead of being injured.
    spared = {
        u.horse_index
        for side, army in ((war.ATTACKER, result.attacker), (war.DEFENDER, result.defender))
        if blessings.spares_injuries(side_blessings[side])
        for u in army.units if not u.alive and u.horse_index is not None
    }
    winner_luck, loser_luck = await asyncio.to_thread(
        db.apply_war_result, guild_id, winner.id, loser.id, spoils,
        [i for i in result.knocked_out_horses() if i not in spared],
        war.injured_until(war.WAR_INJURY_HOURS), member.id if attacker_won else None,
        int(time.time()) + war.LOSER_SHIELD_SECONDS,
    )
    injured_names = [
        u.name for army in (result.attacker, result.defender) for u in army.units
        if not u.alive and u.horse_index is not None and u.horse_index not in spared
    ]
    names = {war.ATTACKER: ctx.author.display_name, war.DEFENDER: member.display_name}
    await war_view.present_battle(
        ctx.send, names, result, spoils, winner_luck, loser_luck, injured_names,
        member.display_name if attacker_won else None, content=member.mention,
    )
    if spared:
        patched = [u.name for army in (result.attacker, result.defender) for u in army.units if u.horse_index in spared]
        await ctx.send(f"🩺 MILF's vet patches up {', '.join(f'**{n}**' for n in patched)}. Nobody's hurt.")
    await _update_luck_champion(ctx.guild)

    winner_kinds = ["war_victory"] + (["war_on_foot_victory"] if winner_army.on_foot else [])
    await achievements.try_award_many(ctx.send, guild_id, winner.id, winner.display_name, winner_kinds)
    if not loser_army.on_foot and not loser_army.living:
        await achievements.try_award_many(ctx.send, guild_id, loser.id, loser.display_name, ["war_total_loss"])


_LYING_LOW = "🔪 You're lying low after that botched job. You can show your face again {when}."
_PILE_ON_ALERT = "{target} has been hit twice today and is on high alert against every job. Try again {when}."


@bot.command(name="raid", brief="Spy on, steal from, or sabotage another player's stable.")
async def raid_cmd(ctx, member: discord.Member = None):
    """Run a covert job on another player's stable: !raid, or !raid @user. Spy, steal a horse,
    hire a hitman, smuggle flakes, torch a fortress, spread propaganda, or rescue a stolen horse.
    Each job has its own cooldown and odds, and getting caught turns up the heat."""
    await _raid_choose_op(ctx, member)


def _raid_target_problem(ctx, member: discord.Member) -> str | None:
    if member.id == ctx.author.id:
        return "You can't run a job on your own stable."
    if member.bot:
        return "Bots don't keep stables."
    return None


async def _heat(guild_id: int, user_id: int, now: int) -> list[int]:
    """When each point of the player's Heat cools off (war.heat_expiries); len() is the level."""
    last_caught = await asyncio.to_thread(
        db.get_flags, guild_id, user_id, [op.caught_flag for op in war.OPERATIONS.values()],
    )
    return war.heat_expiries(last_caught, now)


async def _raid_choose_op(ctx, member: discord.Member | None):
    """!raid's first step: which job. Only ops off cooldown are offered (Rescue only while someone
    holds a horse stolen from you); the rest are listed with when they're back."""
    if await _reject_if_front_closed(ctx):
        return
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if member is not None and (problem := _raid_target_problem(ctx, member)):
        await ctx.send(problem)
        return
    now = int(time.time())
    flags = await asyncio.to_thread(
        db.get_flags, guild_id, user_id, [db.RAID_LOCKOUT_FLAG] + [op.last_flag for op in war.OPERATIONS.values()],
    )
    # Lying low shuts every job but Rescue: taking back your own horse is never off the table.
    lockout_until = flags[db.RAID_LOCKOUT_FLAG]
    lying_low = lockout_until > now
    stolen = await asyncio.to_thread(db.get_stolen_horses, guild_id, user_id, now - war.RESCUE_WINDOW_SECONDS)
    may_liberate = await _may_liberate(guild_id, user_id)
    ready, waiting = [], []
    for op in war.OPERATIONS.values():
        if op.id == "rescue":
            if any(member is None or h["owner_id"] == member.id for h in stolen):
                ready.append(op)
            continue
        if op.id == "liberate" and not (may_liberate and await _liberatable(ctx.guild, user_id, member)):
            continue
        if lying_low:
            continue
        last = flags[op.last_flag]
        if last and now - last < op.cooldown_seconds:
            waiting.append(f"{op.emoji} {op.name}: back {_in_seconds(op.cooldown_seconds - (now - last))}")
        else:
            ready.append(op)
    if lying_low:
        waiting.insert(0, _LYING_LOW.format(when=_in_seconds(lockout_until - now)) + " Only a rescue is on the table.")
        if not ready:
            await ctx.send(_LYING_LOW.format(when=_in_seconds(lockout_until - now)))
            return
    if not ready:
        await ctx.send("⏳ Every crew you know is laying low right now.\n" + "\n".join(waiting))
        return

    async def on_pick(pick_ctx, op_id):
        await _raid_choose_target(pick_ctx, war.OPERATIONS[op_id], member)

    lines = ["What's the job?"]
    if heat_line := war.heat_text(await _heat(guild_id, user_id, now)):
        lines.append(heat_line + " You've been caught recently.")
    lines += waiting
    await ctx.send("\n".join(lines), view=war_view.build_operation_picker(user_id, ready, on_pick))


async def _raid_choose_target(ctx, op: war.Operation, member: discord.Member | None):
    if op.id == "rescue":
        await _rescue_choose_horse(ctx, member)
        return
    if op.id == "liberate":
        await _liberate_choose_horse(ctx, member)
        return
    if member is not None:
        await _raid_check_target(ctx, op, member)
        return

    async def on_pick(pick_ctx, picked):
        await _raid_check_target(pick_ctx, op, picked)

    view = war_view.build_target_picker(ctx.author.id, on_pick, "Choose your mark...")
    await ctx.send(f"{op.emoji} **{op.name}**: whose stable are we hitting tonight?", view=view)


async def _rescue_choose_horse(ctx, member: discord.Member | None):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    stolen = await asyncio.to_thread(
        db.get_stolen_horses, guild_id, user_id, int(time.time()) - war.RESCUE_WINDOW_SECONDS,
    )
    if member is not None:
        stolen = [h for h in stolen if h["owner_id"] == member.id]
    # _fetch_member, not get_member: the member cache is empty without the Members intent.
    holders = {owner_id: await _fetch_member(ctx.guild, owner_id) for owner_id in {h["owner_id"] for h in stolen}}
    stolen = [h for h in stolen if holders[h["owner_id"]] is not None]
    if not stolen:
        await ctx.send("Nobody around here is holding a horse stolen from you this week.")
        return

    async def on_pick(pick_ctx, horse_index):
        horse = next((h for h in stolen if h["horse_index"] == horse_index), None)
        if horse is None:
            await pick_ctx.send("That horse isn't one of yours to rescue. Try `!raid` again.")
            return
        await _raid_check_target(pick_ctx, war.OPERATIONS["rescue"], holders[horse["owner_id"]], horse_index)

    if len(stolen) == 1:
        await on_pick(ctx, stolen[0]["horse_index"])
        return
    for h in stolen:
        h["pick_note"] = f"Held by {holders[h['owner_id']].display_name}"
    view = war_view.build_raider_picker(user_id, stolen, on_pick, "Choose who to bring home...")
    await ctx.send("🛟 Which horse are we bringing home?", view=view)


async def _may_liberate(guild_id: int, user_id: int) -> bool:
    """A MILF member, or someone mid-redemption who still owes the Goo their one trial Liberate."""
    flags = await asyncio.to_thread(
        db.get_flags, guild_id, user_id, [covenants.COVENANT_FLAG, covenants.REDEMPTION_FLAG, covenants.DEED_FLAG],
    )
    return covenants.can_liberate(
        flags[covenants.COVENANT_FLAG], flags[covenants.REDEMPTION_FLAG], flags[covenants.DEED_FLAG],
    )


async def _liberatable(guild: discord.Guild, user_id: int, member: discord.Member | None = None) -> list[dict]:
    """Horses stolen this week that user_id could Liberate (held by `member`, if given): not
    stolen from them (that's Rescue) and not held by them. Each gets "holder" and "victim" Members;
    anyone who's left the server is skipped."""
    stolen = await asyncio.to_thread(
        db.get_guild_stolen_horses, guild.id, int(time.time()) - war.RESCUE_WINDOW_SECONDS,
    )
    out = []
    for h in stolen:
        if user_id in (h["victim_id"], h["owner_id"]) or (member is not None and h["owner_id"] != member.id):
            continue
        holder, victim = await _fetch_member(guild, h["owner_id"]), await _fetch_member(guild, h["victim_id"])
        if holder is not None and victim is not None:
            out.append({**h, "holder": holder, "victim": victim})
    return out


async def _liberate_choose_horse(ctx, member: discord.Member | None):
    candidates = await _liberatable(ctx.guild, ctx.author.id, member)
    if not candidates:
        await ctx.send("Nobody around here is holding a stolen horse this week. Nothing to free. For now.")
        return
    by_index = {h["horse_index"]: h for h in candidates}

    async def on_pick(pick_ctx, horse_index):
        horse = by_index.get(horse_index)
        if horse is None:
            await pick_ctx.send("That horse isn't on anyone's stolen list. Try `!raid` again.")
            return
        await _raid_check_target(pick_ctx, war.OPERATIONS["liberate"], horse["holder"], horse_index)

    if len(candidates) == 1:
        await on_pick(ctx, candidates[0]["horse_index"])
        return
    for h in candidates:
        h["pick_note"] = f"Stolen from {h['victim'].display_name}, held by {h['holder'].display_name}"[:100]
    view = war_view.build_raider_picker(ctx.author.id, candidates, on_pick, "Choose who to send home...")
    await ctx.send("🐴 Which horse is going home?", view=view)


async def _op_blocker(
    guild_id: int, user_id: int, op: war.Operation, member: discord.Member, rescue_index: int | None,
) -> str | None:
    """Why `op` can't run against `member` right now, or None. Checked before the operative picker
    and again right before anything is spent, since the target's stable can change in between."""
    if op.operative == "character" and await _war_general(guild_id, user_id) is None:
        return "This job needs your class character. Pick one with `!class`."
    owned, available, sentry = await _stable_state(guild_id, member.id)
    name = member.display_name
    if op.id in ("thief", "rescue") and (
        await asyncio.to_thread(db.count_owned_horses, guild_id, user_id) >= horserace.MAX_HORSES_PER_PLAYER
    ):
        return f"Your stable is full: you already own {horserace.MAX_HORSES_PER_PLAYER} horses. No room for stolen goods."
    if op.id == "thief" and not [h for h in owned if h is not sentry]:
        return f"{name} doesn't have a horse you can get at." if owned else f"{name} doesn't own any horses to steal."
    if op.id == "hitman" and not available and sentry is None:
        return f"{name} has no healthy horses to hit."
    if op.id == "smuggler" and war.smuggle_amount(await asyncio.to_thread(db.get_balance, guild_id, member.id)) <= 0:
        return f"{name}'s cashbox is empty. Nothing worth lifting."
    if op.id == "arsonist":
        if await asyncio.to_thread(db.get_facility_tier, guild_id, member.id) == 0:
            return f"{name} doesn't have a fortress to burn. Nothing but an open field."
        if await asyncio.to_thread(db.get_flag, guild_id, member.id, db.WAR_FORTRESS_OFF_FLAG) > int(time.time()):
            return f"{name}'s fortress is still smoldering from the last fire."
    if op.id == "liberate":
        if not await _may_liberate(guild_id, user_id):
            return "Only the Mare Independence Liberation Front frees other people's horses. The Goo's store is that way."
        entry = next((
            h for h in await asyncio.to_thread(
                db.get_guild_stolen_horses, guild_id, int(time.time()) - war.RESCUE_WINDOW_SECONDS,
            ) if h["horse_index"] == rescue_index
        ), None)
        if entry is None or entry["owner_id"] != member.id:
            return f"{name} doesn't have that horse anymore."
        if entry["victim_id"] == user_id:
            return "That one was stolen from you. That's a Rescue, not a Liberate."
        if await asyncio.to_thread(db.count_owned_horses, guild_id, entry["victim_id"]) >= horserace.MAX_HORSES_PER_PLAYER:
            return "Its owner's stable is full right now. There'd be nowhere to send it home to."
    if op.id == "rescue":
        stolen_at = await asyncio.to_thread(db.get_flag, guild_id, user_id, db.stolen_flag(rescue_index))
        if stolen_at < int(time.time()) - war.RESCUE_WINDOW_SECONDS:
            return "That trail's gone cold. You only get one shot at a rescue, and only within the week."
        if not any(h["horse_index"] == rescue_index for h in owned):
            return f"{name} doesn't have that horse anymore."
    return None


async def _raid_check_target(ctx, op: war.Operation, member: discord.Member, rescue_index: int | None = None):
    """Validates a resolved target, then asks which horse takes the job (character jobs go straight
    to resolving)."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if problem := _raid_target_problem(ctx, member):
        await ctx.send(problem)
        return
    if op.immunity:
        immune_until = await asyncio.to_thread(db.get_flag, guild_id, member.id, op.immune_flag)
        if immune_until > int(time.time()):
            await ctx.send(
                f"{member.display_name} just got hit with a {op.name.lower()} job and is on high alert. "
                f"Try again {_in_seconds(immune_until - int(time.time()))}."
            )
            return
    if op.id not in war.PILE_ON_EXEMPT:
        alert_until = await asyncio.to_thread(db.get_flag, guild_id, member.id, db.PILE_ON_PREV_FLAG) + war.PILE_ON_WINDOW_SECONDS
        if alert_until > int(time.time()):
            await ctx.send(_PILE_ON_ALERT.format(target=member.display_name, when=_in_seconds(alert_until - int(time.time()))))
            return
    if problem := await _op_blocker(guild_id, user_id, op, member, rescue_index):
        await ctx.send(problem)
        return
    if op.operative == "character":
        await _raid_resolve(ctx, op, member, None, rescue_index)
        return
    available = await _available_horses(guild_id, user_id)
    if not available:
        await ctx.send("You need a healthy horse off sentry duty to send on this job.")
        return

    async def on_pick(pick_ctx, horse_index):
        await _raid_resolve(pick_ctx, op, member, horse_index, rescue_index)

    view = war_view.build_raider_picker(user_id, available, on_pick)
    await ctx.send(f"{op.emoji} Who takes the job at {member.display_name}'s stable?", view=view)


async def _raid_resolve(
    ctx, op: war.Operation, member: discord.Member, operative_index: int | None, rescue_index: int | None,
):
    """Re-checks everything, works out the odds, claims the op's window, rolls, then hands off to
    that op's outcome in _OP_OUTCOMES."""
    if await _reject_if_front_closed(ctx):
        return
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if problem := await _op_blocker(guild_id, user_id, op, member, rescue_index):
        await ctx.send(problem)
        return
    _owned, guards, sentry = await _stable_state(guild_id, member.id)
    operative = None
    operative_stat = guard = 0.0
    if op.operative == "horse":
        operative = next((h for h in await _available_horses(guild_id, user_id) if h["horse_index"] == operative_index), None)
        if operative is None:
            await ctx.send("That horse isn't yours or isn't fit to ride anymore. Try `!raid` again.")
            return
        clothes = await asyncio.to_thread(db.get_guild_horse_clothes, guild_id)
        operative_stat = war.horse_stat(operative, clothes.get(operative_index, {}), op.op_stat)
        guard = war.guard_stat(
            op, (sentry["horse_index"], sentry) if sentry else None,
            [(h["horse_index"], h) for h in guards], clothes,
        )
    facility_tier = await asyncio.to_thread(db.get_facility_tier, guild_id, member.id) if op.id == "arsonist" else 0
    now = int(time.time())
    job_intel_key = db.job_intel_flag(member.id)
    job_intel = op.id != "spy" and await asyncio.to_thread(db.get_flag, guild_id, user_id, job_intel_key) > now
    ward_flags = await asyncio.to_thread(
        db.get_flags, guild_id, member.id, [blessings.WARD_UNTIL_FLAG, blessings.WARD_PCT_FLAG],
    )
    ward = blessings.ward_penalty(op.id, ward_flags, now)
    covenant_bonus = 0.0
    if op.id == "thief":
        covenant_bonus = covenants.thief_bonus(
            await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG)
        )
    chance = war.op_chance(
        op, operative_stat, guard, len(await _heat(guild_id, user_id, now)), sentry is not None,
        (war.JOB_INTEL_BONUS if job_intel else 0.0) - ward, facility_tier, covenant_bonus,
    )

    status, remaining = await asyncio.to_thread(
        db.claim_op, guild_id, user_id, member.id, op.last_flag, op.cooldown_seconds,
        op.immune_flag if op.immunity else None, now,
        None if op.id in war.PILE_ON_EXEMPT else war.PILE_ON_WINDOW_SECONDS,
        check_lockout=op.id != "rescue",
    )
    if status == "lockout":
        await ctx.send(_LYING_LOW.format(when=_in_seconds(remaining)))
        return
    if status == "cooldown":
        await ctx.send(f"⏳ Your {op.name.lower()} crew is still laying low. Back {_in_seconds(remaining)}.")
        return
    if status == "immune":
        await ctx.send(f"{member.display_name} is on high alert. Try again {_in_seconds(remaining)}.")
        return
    if status == "alert":
        await ctx.send(_PILE_ON_ALERT.format(target=member.display_name, when=_in_seconds(remaining)))
        return
    if op.id == "rescue":
        # One shot per theft, win or lose.
        await asyncio.to_thread(db.set_flag, guild_id, user_id, db.stolen_flag(rescue_index), 0)
    if job_intel:
        # Spent on the attempt, landed or not.
        await asyncio.to_thread(db.set_flag, guild_id, user_id, job_intel_key, 0)

    success = random.random() < chance
    if success and op.immunity:
        await asyncio.to_thread(db.set_flag, guild_id, member.id, op.immune_flag, now + war.OP_IMMUNITY_SECONDS)
    if not success:
        await asyncio.to_thread(db.set_flag, guild_id, user_id, op.caught_flag, now)
    extras = [label for label, on in (
        ("intel", job_intel), ("the Society's help", covenant_bonus), ("MILF's night watch", ward),
    ) if on]
    odds = f"(Odds were {chance:.0%}, {' and '.join(extras)} included.)" if extras else f"(Odds were {chance:.0%}.)"
    landed = await _OP_OUTCOMES[op.id](ctx, member, success, odds, operative, rescue_index)
    if not success:
        await ctx.send(war.heat_text(await _heat(guild_id, user_id, now)))
    if landed:
        if op.id not in war.PILE_ON_EXEMPT:
            await asyncio.to_thread(db.record_hit, guild_id, member.id, now)
        await achievements.try_award_many(ctx.send, guild_id, user_id, ctx.author.display_name, [_OP_ACHIEVEMENTS[op.id]])
    elif not success:
        if sentry is not None:
            await achievements.try_award_many(ctx.send, guild_id, member.id, member.display_name, ["sentry_save"])
        if op.id == "hitman":
            await achievements.try_award_many(ctx.send, guild_id, user_id, ctx.author.display_name, ["raid_hitman_busted"])


async def _spy_outcome(ctx, member, success, odds, spy, _rescue_index):
    guild_id, user_id, name = ctx.guild.id, ctx.author.id, ctx.author.display_name
    now = int(time.time())
    intel_until = now + war.INTEL_SECONDS
    if not success:
        # Turned: the target now holds intel on the spy's owner instead.
        for key in (db.spy_intel_flag(user_id), db.job_intel_flag(user_id)):
            await asyncio.to_thread(db.set_flag, guild_id, member.id, key, intel_until)
        await ctx.send(
            f"{member.mention}\n👀 {member.display_name} spots {name}'s **{spy['name']}** lurking by the stalls and "
            f"turns it. The spy talks: {member.display_name} has intel on {name} for {war.INTEL_SECONDS // 3600}h. {odds}"
        )
        return
    owned, available, sentry = await _stable_state(guild_id, member.id)
    # Scout the war lineup now, so the dossier and the next war agree on who defends.
    lineup = random.sample(available, war.MAX_ARMY_SIZE) if len(available) > war.MAX_ARMY_SIZE else available
    for slot in range(war.MAX_ARMY_SIZE):
        value = lineup[slot]["horse_index"] + 1 if len(available) > war.MAX_ARMY_SIZE else 0
        await asyncio.to_thread(db.set_flag, guild_id, user_id, db.lineup_flag(member.id, slot), value)
    for key in (db.spy_intel_flag(member.id), db.job_intel_flag(member.id)):
        await asyncio.to_thread(db.set_flag, guild_id, user_id, key, intel_until)

    ops = list(war.OPERATIONS.values())
    flags = await asyncio.to_thread(
        db.get_flags, guild_id, member.id,
        [db.WAR_SHIELD_UNTIL_FLAG, db.WAR_LAST_ATTACK_FLAG, db.WAR_FORTRESS_OFF_FLAG, db.WAR_PROPAGANDA_FLAG,
         db.RAID_LOCKOUT_FLAG, db.PILE_ON_PREV_FLAG]
        + [op.last_flag for op in ops] + [op.immune_flag for op in ops],
    )
    war_ready_at = flags[db.WAR_LAST_ATTACK_FLAG] + war.ATTACK_COOLDOWN_SECONDS
    lockout = flags[db.RAID_LOCKOUT_FLAG]
    job_ready = [
        (op, max(flags[op.last_flag] + op.cooldown_seconds if flags[op.last_flag] else 0, lockout))
        for op in ops if op.id not in ("rescue", "liberate")
    ]
    pile_on_until = flags[db.PILE_ON_PREV_FLAG] + war.PILE_ON_WINDOW_SECONDS
    alert_ops = [
        op for op in ops
        if (op.immunity and flags[op.immune_flag] > now) or (op.id not in war.PILE_ON_EXEMPT and pile_on_until > now)
    ]
    held = await asyncio.to_thread(db.get_held_stolen_horses, guild_id, member.id, now - war.RESCUE_WINDOW_SECONDS)
    held_stolen = [
        (h["name"], victim.display_name if (victim := await _fetch_member(ctx.guild, h["victim_id"])) else "someone")
        for h in held
    ]
    embed = war_view.build_spy_report(
        member.display_name, owned, {h["horse_index"] for h in owned if horserace.is_injured(h)},
        sentry["horse_index"] if sentry else None, await asyncio.to_thread(db.get_guild_horse_clothes, guild_id),
        await asyncio.to_thread(db.get_luck, guild_id, member.id),
        await asyncio.to_thread(db.get_balance, guild_id, member.id), db.get_currency_name(guild_id),
        await _heat(guild_id, member.id, now), await asyncio.to_thread(db.get_facility_tier, guild_id, member.id),
        flags[db.WAR_FORTRESS_OFF_FLAG] if flags[db.WAR_FORTRESS_OFF_FLAG] > now else 0,
        flags[db.WAR_SHIELD_UNTIL_FLAG] if flags[db.WAR_SHIELD_UNTIL_FLAG] > now else 0,
        war_ready_at if war_ready_at > now else 0, await asyncio.to_thread(db.get_character, guild_id, member.id),
        [h["name"] for h in lineup], [(op, at if at > now else 0) for op, at in job_ready],
        flags[db.WAR_PROPAGANDA_FLAG] if flags[db.WAR_PROPAGANDA_FLAG] > now else 0, alert_ops, held_stolen,
    )
    try:
        await ctx.author.send(embed=embed)
        await ctx.send(f"🕵️ {name}'s **{spy['name']}** comes home with a fat folder. Check your DMs. {odds}")
    except discord.HTTPException:
        await ctx.send(f"🕵️ {name}'s **{spy['name']}** comes home with a fat folder. Your DMs are closed, so here it is. {odds}", embed=embed)
    return True


async def _thief_outcome(ctx, member, success, odds, raider, _rescue_index):
    guild_id, raider_id = ctx.guild.id, ctx.author.id
    if not success:
        await asyncio.to_thread(db.injure_horse, guild_id, raider["horse_index"], war.injured_until(war.RAID_INJURY_HOURS))
        await ctx.send(
            f"{member.mention}\n🚨 {member.display_name}'s guards catch {ctx.author.display_name}'s **{raider['name']}** "
            f"in the act! It limps home injured for {war.RAID_INJURY_HOURS // 24} days. {odds}"
        )
        return
    owned, _available, sentry = await _stable_state(guild_id, member.id)
    prize = random.choice([h for h in owned if h is not sentry])
    status = await asyncio.to_thread(
        db.transfer_horse, guild_id, prize["horse_index"], member.id, raider_id, horserace.MAX_HORSES_PER_PLAYER,
    )
    if status != "ok":
        await ctx.send(f"🥷 {raider['name']} got in, but the stall was already empty. Rotten luck.")
        return
    await asyncio.to_thread(db.set_flag, guild_id, member.id, db.stolen_flag(prize["horse_index"]), int(time.time()))
    await ctx.send(
        f"{member.mention}\n🥷 Under cover of night, {ctx.author.display_name}'s **{raider['name']}** slips into "
        f"{member.display_name}'s stable and leads **{prize['name']}** away. It's theirs now. {odds}\n"
        f"🛟 {member.display_name} has {war.RESCUE_WINDOW_SECONDS // 86400} days to try a rescue."
    )
    return True


async def _hitman_outcome(ctx, member, success, odds, _operative, _rescue_index):
    guild_id, name = ctx.guild.id, ctx.author.display_name
    if not success:
        await asyncio.to_thread(
            db.set_flag, guild_id, ctx.author.id, db.RAID_LOCKOUT_FLAG, int(time.time()) + war.HITMAN_LOCKOUT_SECONDS,
        )
        await ctx.send(
            f"{member.mention}\n🚨 {member.display_name}'s stable hands catch {name} creeping in with a knife. "
            f"{name} has to lie low: no jobs for {war.HITMAN_LOCKOUT_SECONDS // 3600}h. {odds}"
        )
        return
    _owned, available, sentry = await _stable_state(guild_id, member.id)
    mark = random.choice(available + ([sentry] if sentry else []))
    await asyncio.to_thread(db.injure_horse, guild_id, mark["horse_index"], war.injured_until(war.HITMAN_INJURY_HOURS))
    line = (
        f"{member.mention}\n🔪 {name}'s blade finds {member.display_name}'s **{mark['name']}** in the dark. "
        f"It's laid up for {war.HITMAN_INJURY_HOURS}h. {odds}"
    )
    if mark is sentry:
        await asyncio.to_thread(db.set_flag, guild_id, member.id, db.WAR_SENTRY_FLAG, 0)
        line += f"\n🛡️ That was the sentry. Nobody's watching {member.display_name}'s stable now."
    await ctx.send(line)
    return True


async def _smuggler_outcome(ctx, member, success, odds, smuggler, _rescue_index):
    guild_id, name = ctx.guild.id, ctx.author.display_name
    currency = db.get_currency_name(guild_id)
    if not success:
        await asyncio.to_thread(db.injure_horse, guild_id, smuggler["horse_index"], war.injured_until(war.SMUGGLER_INJURY_HOURS))
        await ctx.send(
            f"{member.mention}\n🚨 {member.display_name} catches {name}'s **{smuggler['name']}** with its nose in the "
            f"cashbox. It takes a kick and limps home, injured for {war.SMUGGLER_INJURY_HOURS}h. {odds}"
        )
        return
    amount = await asyncio.to_thread(
        db.smuggle_flakes, guild_id, member.id, ctx.author.id, war.SMUGGLE_FRACTION, war.SMUGGLE_CAP,
    )
    await ctx.send(
        f"{member.mention}\n💰 {name}'s **{smuggler['name']}** trots out of {member.display_name}'s place with "
        f"saddlebags full: **{amount} {currency}** lifted. {odds}"
    )
    return True


async def _arsonist_outcome(ctx, member, success, odds, _operative, _rescue_index):
    guild_id, name = ctx.guild.id, ctx.author.display_name
    if not success:
        bail = war.bail_amount(await asyncio.to_thread(db.get_balance, guild_id, ctx.author.id))
        if bail:
            await asyncio.to_thread(db.update_balance, guild_id, ctx.author.id, -bail)
            consequence = f"Bail costs **{bail} {db.get_currency_name(guild_id)}**."
        else:
            consequence = "They're broke, so the judge lets them off with a warning."
        await ctx.send(
            f"{member.mention}\n🚨 {name} gets caught with a gas can outside {member.display_name}'s fortress. "
            f"{consequence} {odds}"
        )
        return
    await asyncio.to_thread(
        db.set_flag, guild_id, member.id, db.WAR_FORTRESS_OFF_FLAG, int(time.time()) + war.ARSON_SECONDS,
    )
    await ctx.send(
        f"{member.mention}\n🔥 {name} puts a torch to {member.display_name}'s fortress. It won't hold a line "
        f"for {war.ARSON_SECONDS // 3600}h. {odds}"
    )
    return True


async def _propaganda_outcome(ctx, member, success, odds, _operative, _rescue_index):
    guild_id, name = ctx.guild.id, ctx.author.display_name
    if not success:
        await ctx.send(
            f"{member.mention}\n👀 {member.display_name} catches {name} hanging posters and tears every one down. "
            f"No harm done, but now they know who it was. {odds}"
        )
        return
    await asyncio.to_thread(
        db.set_flag, guild_id, member.id, db.WAR_PROPAGANDA_FLAG, int(time.time()) + war.PROPAGANDA_SECONDS,
    )
    await ctx.send(
        f"{member.mention}\n🪧 {name} papers {member.display_name}'s stable with posters. Morale tanks: in their "
        f"next war within {war.PROPAGANDA_SECONDS // 3600}h, every unit fights with "
        f"-{war.PROPAGANDA_SPIRIT_PENALTY} Spirit. {odds}"
    )
    return True


async def _rescue_outcome(ctx, member, success, odds, rescuer, rescue_index):
    guild_id, name = ctx.guild.id, ctx.author.display_name
    owned = await asyncio.to_thread(db.get_ranch_horses, guild_id, member.id)
    target = next((h for h in owned if h["horse_index"] == rescue_index), None)
    target_name = target["name"] if target else "the horse"
    if not success:
        await asyncio.to_thread(db.injure_horse, guild_id, rescuer["horse_index"], war.injured_until(war.RAID_INJURY_HOURS))
        await ctx.send(
            f"{member.mention}\n🚨 {member.display_name}'s guards were waiting. {name}'s **{rescuer['name']}** is "
            f"caught and limps home injured for {war.RAID_INJURY_HOURS // 24} days. **{target_name}** stays put. {odds}"
        )
        return
    status = await asyncio.to_thread(
        db.transfer_horse, guild_id, rescue_index, member.id, ctx.author.id, horserace.MAX_HORSES_PER_PLAYER,
    )
    if status != "ok":
        await ctx.send(f"🛟 {rescuer['name']} got in, but **{target_name}** wasn't there anymore.")
        return
    await ctx.send(
        f"{member.mention}\n🛟 {name}'s **{rescuer['name']}** breaks **{target_name}** out of "
        f"{member.display_name}'s stable and brings it home. {odds}"
    )
    return True


async def _liberate_outcome(ctx, member, success, odds, liberator, horse_index):
    guild_id, user_id, name = ctx.guild.id, ctx.author.id, ctx.author.display_name
    since = int(time.time()) - war.RESCUE_WINDOW_SECONDS
    entry = next((h for h in await asyncio.to_thread(db.get_guild_stolen_horses, guild_id, since)
                  if h["horse_index"] == horse_index), None)
    target_name = entry["name"] if entry else "the horse"
    if not success:
        await asyncio.to_thread(db.injure_horse, guild_id, liberator["horse_index"], war.injured_until(war.RAID_INJURY_HOURS))
        await ctx.send(
            f"{member.mention}\n🚨 {member.display_name}'s guards catch {name}'s **{liberator['name']}** halfway over "
            f"the fence. It limps home injured for {war.RAID_INJURY_HOURS // 24} days. **{target_name}** stays put. {odds}"
        )
        return
    victim = await _fetch_member(ctx.guild, entry["victim_id"]) if entry else None
    if entry is None or victim is None:
        await ctx.send(f"🐴 {liberator['name']} got in, but **{target_name}** wasn't there anymore.")
        return
    trial = await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG) != covenants.MILF
    status = await asyncio.to_thread(
        db.liberate_horse, guild_id, horse_index, member.id, victim.id, user_id, since,
        horserace.MAX_HORSES_PER_PLAYER, necromancy.CURSE_FLAG, covenants.LIBERATE_GRACE,
        covenants.DEED_FLAG if trial else None,
    )
    if status == "cap":
        await ctx.send(f"🐴 {liberator['name']} got **{target_name}** out, but {victim.display_name}'s stable was full. It wandered back.")
        return
    if status != "ok":
        await ctx.send(f"🐴 {liberator['name']} got in, but **{target_name}** wasn't there anymore.")
        return
    lines = [
        f"{victim.mention} {member.mention}",
        f"🐴 In the middle of the night, {name}'s **{liberator['name']}** slips into {member.display_name}'s stable "
        f"and leads **{target_name}** out by the halter. By morning it's back home with {victim.display_name}, "
        f"eating breakfast like nothing ever happened. {odds}",
        await _curse_line(guild_id, user_id, -covenants.LIBERATE_GRACE),
    ]
    await asyncio.to_thread(db.add_inventory_item, guild_id, user_id, blessings.SUGAR_ITEM, blessings.SUGAR_PER_LIBERATE)
    lines.append(f"{_sugar_text(blessings.SUGAR_PER_LIBERATE)} from MILF, for a job well done.")
    if trial:
        lines.append("🫠 Somewhere in a pet store, something pink does a happy little wiggle. The Goo will hear about this.")
    await ctx.send("\n".join(lines))
    return True


# Each outcome returns True only when the job actually landed (a success that still found an empty
# stall doesn't count) -- that's what earns _OP_ACHIEVEMENTS.
_OP_ACHIEVEMENTS = {
    "spy": "raid_spy_success",
    "thief": "raid_success",
    "hitman": "raid_hitman_success",
    "smuggler": "raid_smuggler_success",
    "arsonist": "raid_arsonist_success",
    "propaganda": "raid_propaganda_success",
    "rescue": "raid_rescue_success",
    "liberate": "milf_liberate",
}

_OP_OUTCOMES = {
    "spy": _spy_outcome,
    "thief": _thief_outcome,
    "hitman": _hitman_outcome,
    "smuggler": _smuggler_outcome,
    "arsonist": _arsonist_outcome,
    "propaganda": _propaganda_outcome,
    "rescue": _rescue_outcome,
    "liberate": _liberate_outcome,
}


@bot.command(name="sentry", brief="Put one of your horses on watch against raids.")
async def sentry_cmd(ctx):
    """Station one of your horses on watch: !sentry. Every !raid job against you gets harder and is
    checked against your sentry's stats, but a sentry sits out wars and raids while on post."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    _owned, available, sentry = await _stable_state(guild_id, user_id)
    if not available and sentry is None:
        await ctx.send("You need a healthy horse to stand watch.")
        return
    status = (
        f"🛡️ **{sentry['name']}** is standing watch over your stable." if sentry
        else "🛡️ Nobody's standing watch over your stable."
    )

    async def on_pick(pick_ctx, horse_index):
        if horse_index == -1:
            await asyncio.to_thread(db.set_flag, guild_id, user_id, db.WAR_SENTRY_FLAG, 0)
            await pick_ctx.send(f"🛌 **{sentry['name']}** comes off watch.")
            return
        horse = next((h for h in await _available_horses(guild_id, user_id) if h["horse_index"] == horse_index), None)
        if horse is None:
            await pick_ctx.send("That horse isn't yours or isn't fit to stand watch. Try `!sentry` again.")
            return
        await asyncio.to_thread(db.set_flag, guild_id, user_id, db.WAR_SENTRY_FLAG, horse_index + 1)
        await pick_ctx.send(
            f"🛡️ **{horse['name']}** takes up the watch. Jobs on your stable just got "
            f"{war.SENTRY_PENALTY:.0%} harder, but {horse['name']} won't ride to war while on post."
        )

    await ctx.send(status, view=war_view.build_sentry_picker(user_id, available, sentry is not None, on_pick))


async def _glue_quote(guild_id: int, user_id: int, horse_index: int) -> tuple[dict, str | None, int] | None:
    """(horse, ectoglue grade item id, quantity) for a horse this player owns right now, or None --
    the grade is None and the quantity 0 for a horse too young or weak to give anything. Used for
    both the confirmation prompt and the real render, so the yield shown is the one granted."""
    owned = await asyncio.to_thread(db.get_ranch_horses, guild_id, user_id)
    horse = next((h for h in owned if h["horse_index"] == horse_index), None)
    if horse is None:
        return None
    irradiated = await asyncio.to_thread(manhattan.is_irradiated, guild_id, horse_index)
    item_id, amount = necromancy.ectoglue_yield(horse, not horse["is_foal"], irradiated)
    return horse, item_id, amount


async def _glue_prompt(ctx, horse_index: int):
    """Shows the "this is forever" confirmation for one horse -- shared by !glue <number> and the
    picker's callback, same "one real code path" shape as _train_horse. A worthless horse gets no
    warning that it's worthless, on purpose -- the caretaker just stays vague, and _glue_horse
    mocks them afterward."""
    quote = await _glue_quote(ctx.guild.id, ctx.author.id, horse_index)
    if quote is None:
        await ctx.send("That isn't one of your horses. Check `!stable`.")
        return
    horse, item_id, amount = quote
    if item_id is None:
        keepsake_line = "\"We'll see what we can do.\""
    else:
        item = quests.QUEST_ITEMS[item_id]
        keepsake_line = f"You'll receive a memorial keepsake: **{amount}× {item['emoji']} {item['name']}**."
    legend_line = (
        f"\n⚠️ **{horse['name']}** is a legend. Lay it to rest and it's gone from the whole server, forever."
        if not horse["is_foal"] else ""
    )
    await ctx.send(
        f"⚱️ The caretaker at Greener Pastures looks **{horse['name']}** over and nods slowly. "
        f"\"A peaceful rest. We'll take very good care of it.\"\n"
        f"{keepsake_line} There's no undoing this.{legend_line}",
        view=necro_view.build_glue_confirm(ctx.author.id, horse_index, _glue_horse),
    )


async def _glue_horse(ctx, horse_index: int):
    """Actually renders the horse (the confirmation button's callback)."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if await _reject_unless_glue_member(ctx):
        return
    quote = await _glue_quote(guild_id, user_id, horse_index)
    if quote is None:
        await ctx.send("That horse isn't yours anymore.")
        return
    horse, item_id, amount = quote
    curse_gain = necromancy.glue_curse(item_id, not horse["is_foal"])
    status = await asyncio.to_thread(
        db.glue_horse, guild_id, user_id, horse_index, item_id, amount,
        int(time.time()) - covenants.GLUE_LEDGER_SECONDS, necromancy.CURSE_FLAG, curse_gain,
    )
    if status == "not_owner":
        await ctx.send("That horse isn't yours anymore.")
        return
    if status == "rescue_pending":
        await ctx.send(
            f"🛟 The caretaker checks a ledger and frowns. Someone's still looking for **{horse['name']}**. "
            f"Greener Pastures won't take a horse until its old owner has tried a rescue, or "
            f"{covenants.GLUE_LEDGER_SECONDS // 86400} days have passed since the theft."
        )
        return
    smokestacks, reaction = necromancy.SEND_OFF[item_id]
    lines = [f"⚱️ **{horse['name']}** has been laid to rest. {smokestacks}"]
    kinds = ["glue_first"]
    if item_id is None:
        lines.append(
            f"...and that's it. Nothing came out. Not one drop. **{horse['name']}** was too young and too "
            f"weak to give anything at all, and {ctx.author.display_name} brought it in anyway. "
            f"The caretaker stares at you for a long moment. \"You know that was a living creature, right?\"\n"
            f"🫥 {ctx.author.display_name} is a bad person."
        )
        kinds.append("glue_nothing")
    else:
        item = quests.QUEST_ITEMS[item_id]
        lines.append(f"{ctx.author.display_name} receives **{amount}× {item['emoji']} {item['name']}**. {reaction}")
    if not horse["is_foal"]:
        lines.append(f"🪦 **A legend is gone.** {horse['name']} will never race again, for anyone.")
        kinds.append("glue_legend")
    lines.append(await _curse_line(guild_id, user_id, curse_gain))
    await ctx.send("\n".join(lines))
    await achievements.try_award_many(ctx.send, guild_id, user_id, ctx.author.display_name, kinds)


async def _curse_line(guild_id: int, user_id: int, change: int) -> str:
    """'Your Curse deepens (+N, now Curse X: Title)' / 'Your Grace grows (...)' after something moved it."""
    curse = await asyncio.to_thread(db.get_flag, guild_id, user_id, necromancy.CURSE_FLAG)
    return necromancy.standing_change_line(curse, change)


async def _reject_unless_glue_member(ctx) -> bool:
    """Gluing and casting need the Back Rooms (the bathrobe) and a signed ledger. Sends why and
    returns True if this player can't."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, necromancy.ROOM_ID):
        await ctx.send(rooms.locked_message(necromancy.ROOM_ID))
        return True
    if await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG) != covenants.GLUE:
        await ctx.send(
            "🕯️ The caretaker puts one hand flat on the counter. \"Members only, I'm afraid. "
            "Sign the ledger first.\" (`!initiate`)"
        )
        return True
    return False


@bot.command(name="initiate", brief="Sign the caretaker's ledger and join the Greener Pastures Memorial Society.")
async def initiate_cmd(ctx):
    """Join the Glue covenant in the Back Rooms. Members can lay horses to rest and cast spells,
    steal horses better, and the caretaker takes stolen horses sooner."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, necromancy.ROOM_ID):
        await ctx.send(rooms.locked_message(necromancy.ROOM_ID))
        return
    current = await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG)
    if current == covenants.GLUE:
        await ctx.send("📜 You've already signed. Your name is still a little wet on the page.")
        return
    society = covenants.NAMES[covenants.GLUE]
    warning = ""
    if current == covenants.MILF:
        warning = (
            f"\n⚠️ You're in the **{covenants.NAMES[covenants.MILF]}**. Signing this means walking out on "
            f"the Goo, and everyone will know. Coming back later will be harder."
        )
    await ctx.send(
        f"📜 The caretaker slides a ledger across the desk. Every line is a name, and next to every name, "
        f"a list of horses. \"Members of the {society} only, past this point. Sign, and the vats are yours. "
        f"So are the stolen ones.\" A tap on the pen. It isn't ink.{warning}",
        view=necro_view.build_confirm(
            user_id, _initiate, "Sign the ledger", "📜", "Not yet",
            "You put the pen down. The caretaker doesn't look surprised. Just patient.",
            "That isn't your name to sign.",
        ),
    )


async def _initiate(ctx):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, necromancy.ROOM_ID):
        await ctx.send(rooms.locked_message(necromancy.ROOM_ID))
        return
    before = await asyncio.to_thread(
        db.join_covenant, guild_id, user_id, covenants.COVENANT_FLAG, covenants.JOINED_FLAG,
        covenants.GLUE, int(time.time()),
    )
    if before == covenants.GLUE:
        await ctx.send("📜 You've already signed. Your name is still a little wet on the page.")
        return
    if before == covenants.MILF:
        await asyncio.to_thread(db.increment_flag, guild_id, user_id, covenants.BETRAYALS_FLAG)
        own = [h["horse_index"] for h in await asyncio.to_thread(db.get_glued_horses, guild_id) if h["glued_by"] == user_id]
        for key in [covenants.REDEMPTION_FLAG, covenants.DEED_FLAG] + [covenants.atoned_flag(i) for i in own]:
            await asyncio.to_thread(db.set_flag, guild_id, user_id, key, 0)
        # An announcement: public even when the signing happened privately (/play).
        await getattr(ctx, "public_send", ctx.send)(
            f"📢 **{ctx.author.display_name} has betrayed the Mare Independence Liberation Front.** Across town, "
            f"in a second-hand pet store, every animal goes quiet at once. The Goo takes a little slime "
            f"picture of a hoofprint down off the wall and doesn't say anything. The Goo never says anything."
        )
    await ctx.send(
        f"📜 {ctx.author.display_name} signs the ledger. The pen is warm. Somewhere down in the vats, "
        f"something whinnies once and goes quiet. Welcome to the **{covenants.name(covenants.GLUE)}**.\n"
        f"You can now lay horses to rest (`!glue`) and cast spells (`!cast`). Your Horse Thief odds go up "
        f"{covenants.GLUE_THIEF_BONUS:.0%}, and the caretaker will take a stolen horse after "
        f"{covenants.GLUE_LEDGER_SECONDS // 86400} days."
    )
    await achievements.try_award_many(ctx.send, guild_id, user_id, ctx.author.display_name, ["covenant_glue"])


async def _milf_checklist(guild: discord.Guild, user_id: int) -> covenants.Checklist:
    guild_id = guild.id
    flags = await asyncio.to_thread(
        db.get_flags, guild_id, user_id,
        [necromancy.CURSE_FLAG, covenants.BETRAYALS_FLAG, covenants.REDEMPTION_FLAG, covenants.DEED_FLAG],
    )
    graveyard = await asyncio.to_thread(db.get_glued_horses, guild_id)
    own = [h["horse_index"] for h in graveyard if h["glued_by"] == user_id]
    atoned_flags = await asyncio.to_thread(db.get_flags, guild_id, user_id, [covenants.atoned_flag(i) for i in own])
    return covenants.Checklist(
        flags[necromancy.CURSE_FLAG], flags[covenants.BETRAYALS_FLAG], own,
        {i for i in own if atoned_flags[covenants.atoned_flag(i)]},
        flags[covenants.REDEMPTION_FLAG], bool(flags[covenants.DEED_FLAG]),
        bool(await _liberatable(guild, user_id)),
    )


@bot.command(name="enlist", brief="Join the Goo's Mare Independence Liberation Front.")
async def enlist_cmd(ctx):
    """Join the Mare Independence Liberation Front at the Goo's store. Needs a little Grace, and if
    you've ever glued a horse, a redemption first. Members free stolen horses with !raid's Liberate."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, covenants.GOO_ROOM_ID):
        await ctx.send(rooms.locked_message(covenants.GOO_ROOM_ID))
        return
    current = await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG)
    if current == covenants.MILF:
        await ctx.send("🐴 You're already in MILF. The Goo gives you a tiny salute with a pseudopod.")
        return
    check = await _milf_checklist(ctx.guild, user_id)
    lines = []
    if check.needs_redemption and not check.redemption_started:
        await asyncio.to_thread(db.set_flag, guild_id, user_id, covenants.REDEMPTION_FLAG, int(time.time()))
        check.redemption_started = True
        if check.own_graves:
            lines.append(
                "🫠 The Goo looks at you for a long, wobbling moment. Then they reach under the counter and pull "
                "out a stack of little pictures drawn in pink slime: one horse for every horse you brought to "
                "Greener Pastures. They lay them out on the counter, one by one, and wait. You get the message. "
                "Go see them. Every one."
            )
        else:
            lines.append(
                "🫠 The Goo looks at you for a long, wobbling moment. Then they pull out the old hoofprint picture, "
                "the one with your name scratched out next to it, and set it on the counter. They don't hand "
                "you a new one yet. You'll have to earn it back."
            )
    if not check.ready:
        await ctx.send("\n".join(lines + await _milf_checklist_lines(ctx.guild, check)))
        return
    was_glue = current == covenants.GLUE
    pledge = (
        "🐴 The Goo slides a pledge across the counter: a hoofprint drawn in pink slime, with a blank space "
        "next to it for yours."
    )
    if was_glue:
        pledge += " They also hold out a pseudopod and look very pointedly at your bathrobe."
    await ctx.send(
        "\n".join(lines + [pledge]),
        view=necro_view.build_confirm(
            user_id, _enlist, "Take the pledge", "🐴", "Not yet",
            "The Goo nods, slowly, and tucks the pledge back under the counter. It'll keep.",
            "That pledge isn't yours to take.",
        ),
    )


async def _milf_checklist_lines(guild: discord.Guild, check: covenants.Checklist) -> list[str]:
    def box(done: bool) -> str:
        return "✅" if done else "⬜"
    lines = ["🫠 The Goo holds up a little sign made of slime. It's a checklist:"]
    lines.append(
        f"{box(check.grace_ok)} Grace {max(0, check.grace)} of {check.grace_needed} "
        f"(pray at the Graveyard, `!pray`)"
    )
    if check.own_graves:
        done = len(check.own_graves) - len(check.unatoned)
        line = f"{box(not check.unatoned)} Visit every grave you dug and pray there: {done} of {len(check.own_graves)}"
        if check.unatoned:
            graveyard = {h["horse_index"]: h["name"] for h in await asyncio.to_thread(db.get_glued_horses, guild.id)}
            names = [graveyard.get(i, "?") for i in check.unatoned]
            line += f" (still waiting: {', '.join(names[:8])}{'...' if len(names) > 8 else ''})"
        lines.append(line)
    if check.needs_redemption:
        lines.append(f"{box(check.deed_done)} Free one stolen horse and send it home (`!raid`, then 🐴 Liberate)")
    return lines


async def _enlist(ctx):
    guild_id, user_id, name = ctx.guild.id, ctx.author.id, ctx.author.display_name
    if not await quests.room_unlocked(guild_id, user_id, covenants.GOO_ROOM_ID):
        await ctx.send(rooms.locked_message(covenants.GOO_ROOM_ID))
        return
    check = await _milf_checklist(ctx.guild, user_id)
    if not check.ready:
        await ctx.send("\n".join(await _milf_checklist_lines(ctx.guild, check)))
        return
    before = await asyncio.to_thread(
        db.join_covenant, guild_id, user_id, covenants.COVENANT_FLAG, covenants.JOINED_FLAG,
        covenants.MILF, int(time.time()),
    )
    if before == covenants.MILF:
        await ctx.send("🐴 You're already in MILF. The Goo gives you a tiny salute with a pseudopod.")
        return
    for key in (covenants.REDEMPTION_FLAG, covenants.DEED_FLAG):
        await asyncio.to_thread(db.set_flag, guild_id, user_id, key, 0)
    lines = [
        f"🐴 {name} presses a thumb into the slime next to the hoofprint. Every pet in the store cheers at once, "
        f"in about nine different noises. Welcome to the **{covenants.name(covenants.MILF)}**.",
        f"You can now free stolen horses from anyone's stable and send them home (`!raid`, then 🐴 Liberate). "
        f"Each one you free is worth {covenants.LIBERATE_GRACE} Grace.",
    ]
    await ctx.send("\n".join(lines))
    if before == covenants.GLUE:
        robes = (await asyncio.to_thread(db.get_inventory, guild_id, user_id)).get(covenants.BATHROBE_ITEM, 0)
        if robes:
            await asyncio.to_thread(db.consume_inventory_item, guild_id, user_id, covenants.BATHROBE_ITEM, robes)
        # An announcement: public even when the rest of the enlisting happened privately (/play).
        await getattr(ctx, "public_send", ctx.send)(
            f"📢 **{name} has walked out of the Back Rooms for good.** The Goo takes the slimy bathrobe on the very "
            f"tip of one pseudopod and drops it in the trash. Somewhere at Greener Pastures, the caretaker crosses "
            f"a name out of the ledger."
        )
    await achievements.try_award_many(ctx.send, guild_id, user_id, name, ["covenant_milf"])


def _sugar_text(qty: int) -> str:
    item = quests.QUEST_ITEMS[blessings.SUGAR_ITEM]
    return f"{item['emoji']} +{qty} {item['name']}{'' if qty == 1 else 's'}"


@bot.command(name="bless", brief="Spend Sugar Cubes on a MILF blessing for your herd.")
async def bless_cmd(ctx, blessing_id: str = None):
    """MILF members only, at the Goo's store: !bless, or !bless <id>. A war blessing holds for your
    next war, attacking or defending. A ward protects your stable from raid jobs right away."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if await _reject_unless_milf_member(ctx):
        return
    if blessing_id is not None:
        await _bless(ctx, blessing_id.lower())
        return
    now = int(time.time())
    flags = await asyncio.to_thread(
        db.get_flags, guild_id, user_id,
        blessings.prepared_keys() + [necromancy.CURSE_FLAG, blessings.WARD_UNTIL_FLAG, blessings.WARD_PCT_FLAG],
    )
    curse = flags[necromancy.CURSE_FLAG]
    sugar = (await asyncio.to_thread(db.get_inventory, guild_id, user_id)).get(blessings.SUGAR_ITEM, 0)
    item = quests.QUEST_ITEMS[blessings.SUGAR_ITEM]
    lines = [
        f"{necromancy.standing_emoji(curse)} You stand at **{necromancy.standing(curse)}**. "
        f"You have {sugar}× {item['emoji']} {item['name']}."
    ]
    ready = blessings.prepared_blessings(flags, now)
    lines.append("🐴 **Blessed for your next war:**" if ready else "🐴 Nothing prepared for your next war.")
    for b in ready:
        lines.append(f"{b['emoji']} **{b['name']}**, fades <t:{flags[blessings.prepared_flag(b['id'])]}:R>")
    if flags[blessings.WARD_UNTIL_FLAG] > now:
        lines.append(
            f"🔦 Your stable is under watch: jobs against you are {flags[blessings.WARD_PCT_FLAG]}% harder "
            f"until <t:{flags[blessings.WARD_UNTIL_FLAG]}:R>."
        )
    options = [
        (b, blessings.describe(b) if -curse >= (b.get("grace_required") or 0)
         else f"🔒 Needs Grace {b['grace_required']} ({necromancy.curse_title(-b['grace_required'])})")
        for b in blessings.BLESSINGS.values()
    ]
    if not options:
        await ctx.send("\n".join(lines))
        return
    await ctx.send(
        "\n".join(lines),
        view=necro_view.build_spell_picker(user_id, options, _bless, currency=item["name"] + "s", placeholder="Choose a blessing..."),
    )


async def _reject_unless_milf_member(ctx) -> bool:
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, covenants.GOO_ROOM_ID):
        await ctx.send(rooms.locked_message(covenants.GOO_ROOM_ID))
        return True
    if await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG) != covenants.MILF:
        await ctx.send("🫠 The Goo points at the blessings, then at a little slime sign: MILF MEMBERS ONLY. (`!enlist`)")
        return True
    return False


async def _bless(ctx, blessing_id: str):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if await _reject_unless_milf_member(ctx):
        return
    b = blessings.BLESSINGS.get(blessing_id)
    if b is None:
        await ctx.send(f"There's no blessing called `{blessing_id}`. Try plain `!bless` for the list.")
        return
    now = int(time.time())
    ward = blessings.is_ward(b)
    status, extra = await asyncio.to_thread(
        db.prepare_blessing, guild_id, user_id, item_id=blessings.SUGAR_ITEM, cost=b["cost"], now=now,
        cooldown_seconds=b["cooldown_hours"] * 3600, last_key=blessings.cast_last_flag(b["id"]),
        curse_key=necromancy.CURSE_FLAG, grace_required=b.get("grace_required") or 0, grace_gain=b.get("grace") or 0,
        prepared_key=None if ward else blessings.prepared_flag(b["id"]),
        expires_at=now + blessings.PREPARED_SECONDS, all_prepared_keys=blessings.prepared_keys(),
        max_prepared=blessings.MAX_PREPARED,
        ward_until_key=blessings.WARD_UNTIL_FLAG if ward else None, ward_pct_key=blessings.WARD_PCT_FLAG if ward else None,
        ward_until=now + (b.get(blessings.WARD_HOURS_FIELD) or 0) * 3600, ward_pct=b.get(blessings.WARD_FIELD) or 0,
    )
    item = quests.QUEST_ITEMS[blessings.SUGAR_ITEM]
    if status == "too_cursed":
        need = b["grace_required"]
        await ctx.send(
            f"{b['emoji']} **{b['name']}** is beyond you for now: it needs Grace {need} "
            f"({necromancy.curse_title(-need)}), and you're at {necromancy.standing(extra)}."
        )
        return
    if status == "cooldown":
        await ctx.send(f"{b['emoji']} **{b['name']}** needs a rest. You can call on it again {_in_seconds(extra)}.")
        return
    if status == "already":
        await ctx.send(f"{b['emoji']} **{b['name']}** is already blessing your herd. Go start a war.")
        return
    if status == "full":
        await ctx.send(f"🐴 Your herd can only carry {blessings.MAX_PREPARED} blessings at once. Go start a war.")
        return
    if status == "broke":
        await ctx.send(
            f"{b['emoji']} **{b['name']}** costs {b['cost']}× {item['emoji']} {item['name']}, and you have {extra}. "
            f"MILF hands them out for prayers and Liberations."
        )
        return
    if ward:
        effect = (
            f"Raid jobs against your stable are {b[blessings.WARD_FIELD]}% harder for the next "
            f"{b[blessings.WARD_HOURS_FIELD]} hours."
        )
    else:
        effect = (
            f"It'll hold for your next war, attacking or defending, for up to "
            f"{blessings.PREPARED_SECONDS // 3600} hours ({blessings.describe(b)})."
        )
    grace = f"\n{necromancy.standing_change_line(extra, -b['grace'])}" if b.get("grace") else ""
    await ctx.send(
        f"{b['emoji']} {ctx.author.display_name} hands over {b['cost']}× {item['emoji']} {item['name']} for "
        f"**{b['name']}**. {effect}{grace}"
    )


@bot.command(name="retire", brief="Send an old horse to live out its days in the MILF meadow.")
async def retire_cmd(ctx, number: int = None):
    """Retire one of your horses to the meadow behind the Goo's store: !retire <number>, or plain
    !retire to pick. It leaves your stable for good and never races again, but it's alive and
    happy, and anyone can visit."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, meadow.ROOM_ID):
        await ctx.send(rooms.locked_message(meadow.ROOM_ID))
        return
    if number is None:
        owned = await asyncio.to_thread(db.get_ranch_horses, guild_id, user_id)
        if not owned:
            await ctx.send("You don't have any horses to retire.")
            return
        await ctx.send(
            "🌼 Which horse has earned a quiet life in the flowers?",
            view=ranch_view.build_horse_picker(owned, _retire_prompt, placeholder="Choose a horse to retire..."),
        )
        return
    await _retire_prompt(ctx, number - 1)


async def _retire_prompt(ctx, horse_index: int):
    owned = await asyncio.to_thread(db.get_ranch_horses, ctx.guild.id, ctx.author.id)
    horse = next((h for h in owned if h["horse_index"] == horse_index), None)
    if horse is None:
        await ctx.send("That horse isn't yours. See `!stable` for your horses' numbers.")
        return
    legend = "\n🏇 **This is a legend.** It will never race again, for anyone." if not horse["is_foal"] else ""

    async def confirm(confirm_ctx):
        await _retire_horse(confirm_ctx, horse_index)

    await ctx.send(
        f"🌼 **{horse['name']}** will leave your stable for good and go live in the MILF meadow. It'll never "
        f"race again, but it'll have all the flowers it can eat, and you can visit whenever you like.{legend}",
        view=necro_view.build_confirm(
            ctx.author.id, confirm, "Send it to the meadow", "🌼", "Not yet",
            f"**{horse['name']}** stays home for now. It doesn't seem to mind.", "That isn't your horse.",
        ),
    )


async def _retire_horse(ctx, horse_index: int):
    guild_id, user_id, name = ctx.guild.id, ctx.author.id, ctx.author.display_name
    if not await quests.room_unlocked(guild_id, user_id, meadow.ROOM_ID):
        await ctx.send(rooms.locked_message(meadow.ROOM_ID))
        return
    owned = await asyncio.to_thread(db.get_ranch_horses, guild_id, user_id)
    horse = next((h for h in owned if h["horse_index"] == horse_index), None)
    if horse is None:
        await ctx.send("That horse isn't yours anymore.")
        return
    milf = await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG) == covenants.MILF
    status = await asyncio.to_thread(
        db.retire_horse, guild_id, user_id, horse_index, int(time.time()) - war.RESCUE_WINDOW_SECONDS,
        necromancy.CURSE_FLAG, meadow.RETIRE_GRACE, blessings.SUGAR_ITEM if milf else None, meadow.RETIRE_SUGAR,
    )
    if status == "not_owner":
        await ctx.send("That horse isn't yours anymore.")
        return
    if status == "rescue_pending":
        await ctx.send(
            f"🌼 The Goo checks a little slime ledger and frowns. Someone's still looking for **{horse['name']}**. "
            f"The meadow won't take a horse while its old owner might still come for it."
        )
        return
    lines = [
        f"🌼 {name} walks **{horse['name']}** out to the meadow. It takes one look at the flowers, one look "
        f"back at you, and trots off without a second glance. That's how you know it's happy.",
        await _curse_line(guild_id, user_id, -meadow.RETIRE_GRACE),
    ]
    if milf:
        lines.append(f"{_sugar_text(meadow.RETIRE_SUGAR)} from MILF, for doing right by an old friend.")
    lines.append("Visit any time with `!meadow`, and maybe bring a treat (`!treat`).")
    await ctx.send("\n".join(lines))
    await achievements.try_award_many(ctx.send, guild_id, user_id, name, ["meadow_retire"])


async def _retiree_treats(guild_id: int, retirees: list[dict]) -> dict[int, int]:
    flags = await asyncio.to_thread(
        db.get_flags, guild_id, db.GUILD_FLAG_USER, [meadow.treats_flag(r["horse_index"]) for r in retirees],
    )
    return {r["horse_index"]: flags[meadow.treats_flag(r["horse_index"])] for r in retirees}


@bot.command(name="meadow", brief="Visit the retired horses in the MILF meadow.")
async def meadow_cmd(ctx):
    """See every horse living in the MILF meadow, yours first, and how each one is doing."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, meadow.ROOM_ID):
        await ctx.send(rooms.locked_message(meadow.ROOM_ID))
        return
    retirees = await asyncio.to_thread(db.get_retired_horses, guild_id)
    if not retirees:
        await ctx.send("🌼 The meadow is empty. Just flowers, as far as the eye can see, waiting. (`!retire`)")
        return
    treats = await _retiree_treats(guild_id, retirees)
    clothes = await asyncio.to_thread(db.get_guild_horse_clothes, guild_id)
    ordered = sorted(retirees, key=lambda r: (r["retired_by"] != user_id, r["retired_at"] or ""))
    lines = []
    for r in ordered[:15]:
        who = f"formerly of {_member_name(ctx.guild, r['retired_by'])}'s stable" if r["retired_by"] else "nobody remembers whose"
        lines.append(
            f"🐴 **{r['name']}** ({who}, 🍎 {treats[r['horse_index']]}) "
            f"{meadow.mood(r, treats[r['horse_index']], retirees)}"
        )
    if len(ordered) > 15:
        lines.append(f"...and {len(ordered) - 15} more, somewhere out in the flowers.")
    embed = discord.Embed(
        title="🌼 The MILF Meadow",
        description="\n".join(lines)[:4000],
        color=discord.Color.green(),
    )
    embed.set_footer(text=f"{len(retirees)} retired horse{'s' if len(retirees) != 1 else ''} · !treat once a day")
    buf = await asyncio.to_thread(meadow_render.render_meadow, retirees, clothes, user_id)
    if buf is None:
        await ctx.send(embed=embed)
        return
    embed.set_image(url="attachment://meadow.png")
    await ctx.send(embed=embed, file=discord.File(buf, filename="meadow.png"))


@bot.command(name="treat", brief="Bring a retired horse a treat, once a day.")
async def treat_cmd(ctx):
    """Give any horse in the MILF meadow a treat, once a day. The more it's spoiled, the more of a
    character it becomes."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if not await quests.room_unlocked(guild_id, user_id, meadow.ROOM_ID):
        await ctx.send(rooms.locked_message(meadow.ROOM_ID))
        return
    last = await asyncio.to_thread(db.get_flag, guild_id, user_id, meadow.TREAT_LAST_FLAG)
    now = int(time.time())
    if last and now - last < meadow.TREAT_COOLDOWN_SECONDS:
        await ctx.send(f"🍎 You're out of treats for today. More {_in_seconds(meadow.TREAT_COOLDOWN_SECONDS - (now - last))}.")
        return
    retirees = await asyncio.to_thread(db.get_retired_horses, guild_id)
    if not retirees:
        await ctx.send("🌼 There's nobody in the meadow to spoil yet. (`!retire`)")
        return
    if len(retirees) == 1:
        await _give_treat(ctx, retirees[0]["horse_index"])
        return
    treats = await _retiree_treats(guild_id, retirees)
    ordered = sorted(retirees, key=lambda r: (r["retired_by"] != user_id, r["retired_at"] or ""))[:25]
    entries = [
        (r["horse_index"], r["name"], f"🍎 {treats[r['horse_index']]} treats · retired by {_member_name(ctx.guild, r['retired_by'])}")
        for r in ordered
    ]
    await ctx.send(
        "🍎 Who gets a treat today?",
        view=necro_view.build_grave_picker(
            user_id, entries, _give_treat, "Choose who gets a treat...", emoji="🍎",
            reject_message="Bring your own treats.",
        ),
    )


async def _give_treat(ctx, horse_index: int):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    status, extra, change = await asyncio.to_thread(
        db.give_treat, guild_id, user_id, horse_index, now=int(time.time()),
        cooldown_seconds=meadow.TREAT_COOLDOWN_SECONDS, last_key=meadow.TREAT_LAST_FLAG,
        treats_key=meadow.treats_flag(horse_index), curse_key=necromancy.CURSE_FLAG,
        grace=meadow.TREAT_GRACE, grace_cap=meadow.TREAT_GRACE_CAP,
    )
    if status == "cooldown":
        await ctx.send(f"🍎 You're out of treats for today. More {_in_seconds(extra)}.")
        return
    if status == "no_horse":
        await ctx.send("That horse wandered off somewhere. Try `!treat` again.")
        return
    retirees = await asyncio.to_thread(db.get_retired_horses, guild_id)
    horse = next((r for r in retirees if r["horse_index"] == horse_index), None)
    name = horse["name"] if horse else "the horse"
    lines = [f"🍎 {meadow.treat_reaction(name)} ({extra} treat{'s' if extra != 1 else ''} so far)"]
    if horse is not None and extra == meadow.FRIEND_TREATS:
        friend = meadow.best_friend(horse_index, retirees)
        if friend is not None:
            lines.append(f"💛 **{name}** has made a best friend: **{friend['name']}**. They're inseparable now.")
    if change:
        lines.append(await _curse_line(guild_id, user_id, change))
    await ctx.send("\n".join(lines))
    await achievements.try_award_many(ctx.send, guild_id, user_id, ctx.author.display_name, ["meadow_treat"])


@bot.command(name="glue", aliases=["laytorest"], brief="Lay one of your horses to rest for Ectoglue. Permanent.")
async def glue_cmd(ctx, number: int = None):
    """Lay one of your horses to rest at Greener Pastures: !glue <number>, or plain !glue to pick
    from a dropdown. Permanent, even for legends. You get Ectoglue for it."""
    if await _reject_unless_glue_member(ctx):
        return
    if number is None:
        owned = await asyncio.to_thread(db.get_ranch_horses, ctx.guild.id, ctx.author.id)
        if not owned:
            await ctx.send("You don't have any horses to lay to rest.")
            return
        view = ranch_view.build_horse_picker(owned, _glue_prompt, placeholder="Choose a horse to lay to rest...")
        await ctx.send("⚱️ Which horse is ready for its peaceful rest?", view=view)
        return
    if number < 1:
        await ctx.send("Usage: `!glue <number>`. See `!stable` for numbers.")
        return
    await _glue_prompt(ctx, number - 1)


def _grade_name(grade: int) -> str:
    item = quests.QUEST_ITEMS[necromancy.GRADES[grade]]
    return f"{item['emoji']} {item['name']}"


def _member_name(guild: discord.Guild, user_id: int | None) -> str:
    member = guild.get_member(user_id) if user_id else None
    return member.display_name if member else "someone"


GRAVEYARD_LIMIT = 20  # Discord message length -- the newest graves are the ones worth reading


async def _grave_states(guild_id: int, graveyard: list[dict]) -> dict[int, dict]:
    """{horse_index: {"bound", "at_peace" (bools), "peace_until", "prayers"}} for every grave --
    one flags read for !graveyard, !pray and a summon spell's grave picker alike."""
    keys = [
        key for h in graveyard
        for key in (
            necromancy.bound_flag(h["horse_index"]), necromancy.peace_flag(h["horse_index"]),
            necromancy.prayers_flag(h["horse_index"]),
        )
    ]
    flags = await asyncio.to_thread(db.get_flags, guild_id, db.GUILD_FLAG_USER, keys)
    now = int(time.time())
    states = {}
    for h in graveyard:
        i = h["horse_index"]
        peace_until = flags[necromancy.peace_flag(i)]
        states[i] = {
            "bound": flags[necromancy.bound_flag(i)] > now,
            "at_peace": peace_until > now,
            "peace_until": peace_until,
            "prayers": flags[necromancy.prayers_flag(i)],
        }
    return states


@bot.command(name="graveyard", aliases=["graves"], brief="Every horse ever laid to rest, and who brought it.")
async def graveyard_cmd(ctx):
    """Visit the Horse Graveyard: every horse ever laid to rest at Greener Pastures, and who brought it."""
    graveyard = await asyncio.to_thread(db.get_glued_horses, ctx.guild.id)
    if not graveyard:
        await ctx.send("🪦 The Horse Graveyard is freshly mowed and completely empty. For now.")
        return
    states = await _grave_states(ctx.guild.id, graveyard)
    lines = [f"🪦 **The Horse Graveyard** ({len(graveyard)} laid to rest)"]
    for horse in graveyard[:GRAVEYARD_LIMIT]:
        state = states[horse["horse_index"]]
        kind = "🏆" if not horse["is_foal"] else "🐣"
        notes = []
        if state["prayers"]:
            notes.append(f"🕯️ {state['prayers']}")
        if state["bound"]:
            notes.append("👻 *restless*")
        elif state["at_peace"]:
            notes.append("🕊️ *at peace*")
        lines.append(
            f"{kind} **{horse['name']}**: SPD {horse['speed']:.0f} / END {horse['endurance']:.0f} / "
            f"SPI {horse['spirit']:.0f}, brought in by {_member_name(ctx.guild, horse['glued_by'])}"
            + (f" {' '.join(notes)}" if notes else "")
        )
    if len(graveyard) > GRAVEYARD_LIMIT:
        lines.append(f"...and {len(graveyard) - GRAVEYARD_LIMIT} older graves, too overgrown to read.")
    await ctx.send("\n".join(lines))


@bot.command(name="pray", brief="Pray at a grave once a day. Lifts your Curse, then builds Grace.")
async def pray_cmd(ctx):
    """Pray at a grave in the Horse Graveyard, once a day. A grave someone has prayed at rests in
    peace for a day: nobody can raise its ghost."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    last = await asyncio.to_thread(db.get_flag, guild_id, user_id, necromancy.PRAY_LAST_FLAG)
    now = int(time.time())
    if last and now - last < necromancy.PRAY_COOLDOWN_SECONDS:
        await ctx.send(
            f"🕯️ You've already prayed today. You can pray again "
            f"{_in_seconds(necromancy.PRAY_COOLDOWN_SECONDS - (now - last))}."
        )
        return
    graveyard = await asyncio.to_thread(db.get_glued_horses, guild_id)
    if not graveyard:
        await ctx.send("🪦 There's nobody in the Horse Graveyard to pray for. For now.")
        return
    states = await _grave_states(guild_id, graveyard)
    entries = []
    for h in graveyard[:25]:  # newest first, same as !graveyard; a Select caps at 25
        state = states[h["horse_index"]]
        status = "restless" if state["bound"] else ("at peace" if state["at_peace"] else "unguarded")
        entries.append((
            h["horse_index"], h["name"],
            f"🕯️ {state['prayers']} prayers · {status} · brought in by {_member_name(ctx.guild, h['glued_by'])}",
        ))
    await ctx.send(
        "🕯️ Whose grave do you visit?",
        view=necro_view.build_grave_picker(
            user_id, entries, _pray_at, "Choose a grave to pray at...", emoji="🕯️",
            reject_message="Say your own prayers.",
        ),
    )


async def _pray_at(ctx, horse_index: int):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    status, extra, curse_change = await asyncio.to_thread(
        db.pray_at_grave, guild_id, user_id, horse_index,
        now=int(time.time()), cooldown_seconds=necromancy.PRAY_COOLDOWN_SECONDS,
        peace_seconds=necromancy.PEACE_SECONDS, last_key=necromancy.PRAY_LAST_FLAG,
        prayers_key=necromancy.prayers_flag(horse_index), peace_key=necromancy.peace_flag(horse_index),
        curse_key=necromancy.CURSE_FLAG, curse_relief=necromancy.PRAY_CURSE_RELIEF,
        own_grave_relief=necromancy.PRAY_OWN_GRAVE_RELIEF, curse_floor=necromancy.PRAY_CURSE_FLOOR,
    )
    if status == "cooldown":
        await ctx.send(f"🕯️ You've already prayed today. You can pray again {_in_seconds(extra)}.")
        return
    if status == "no_grave":
        await ctx.send("That grave seems to have moved. Try `!pray` again.")
        return
    graveyard = await asyncio.to_thread(db.get_glued_horses, guild_id)
    horse = next((h for h in graveyard if h["horse_index"] == horse_index), None)
    name = horse["name"] if horse else "the departed"
    plural = "prayer" if extra == 1 else "prayers"
    bound = await asyncio.to_thread(db.get_flag, guild_id, db.GUILD_FLAG_USER, necromancy.bound_flag(horse_index))
    if bound > int(time.time()):
        rest = (
            f"The ground over **{name}** is still restless. Someone has already called on it, and a candle "
            f"can't undo that, but nobody else can raise it for the next {necromancy.PEACE_SECONDS // 3600} hours."
        )
    else:
        rest = f"**{name}** rests in peace. Nobody can raise it for the next {necromancy.PEACE_SECONDS // 3600} hours."
    lines = [f"🕯️ {ctx.author.display_name} lights a candle at **{name}**'s grave ({extra} {plural} so far). {rest}"]
    if horse and horse["glued_by"] == user_id:
        lines.append(f"You brought **{name}** here yourself. This one takes longer to say, and it counts for more.")
        if await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.REDEMPTION_FLAG):
            atoned_key = covenants.atoned_flag(horse_index)
            if not await asyncio.to_thread(db.get_flag, guild_id, user_id, atoned_key):
                await asyncio.to_thread(db.set_flag, guild_id, user_id, atoned_key, 1)
                check = await _milf_checklist(ctx.guild, user_id)
                done = len(check.own_graves) - len(check.unatoned)
                lines.append(f"🫠 One more picture off the Goo's counter ({done} of {len(check.own_graves)} graves).")
    if curse_change:
        lines.append(await _curse_line(guild_id, user_id, curse_change))
    if await asyncio.to_thread(db.get_flag, guild_id, user_id, covenants.COVENANT_FLAG) == covenants.MILF:
        await asyncio.to_thread(db.add_inventory_item, guild_id, user_id, blessings.SUGAR_ITEM, blessings.SUGAR_PER_PRAYER)
        lines.append(f"{_sugar_text(blessings.SUGAR_PER_PRAYER)}: MILF leaves one on every candle it finds.")
    else:
        lines.append(
            "🕊️ The candle burns, but your Grace doesn't move. A prayer can only take you so far. "
            "The rest has to be earned out there."
        )
    await ctx.send("\n".join(lines))
    await achievements.try_award_many(ctx.send, guild_id, user_id, ctx.author.display_name, ["necro_pray"])


@bot.command(name="cast", brief="Spend Ectoglue on a dark spell for your next war.")
async def cast_cmd(ctx, spell_id: str = None):
    """Prepare a necromancy spell with Ectoglue: !cast, or !cast <spell id>. It takes effect in your
    next war, attacking or defending. Better Ectoglue, stronger spell."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if await _reject_unless_glue_member(ctx):
        return
    if spell_id is not None:
        await _cast_choose_grade(ctx, spell_id.lower())
        return
    now = int(time.time())
    flags = await asyncio.to_thread(db.get_flags, guild_id, user_id, necromancy.prepared_keys())
    ready = necromancy.prepared_spells(flags, now)
    graveyard = {h["horse_index"]: h for h in await asyncio.to_thread(db.get_glued_horses, guild_id)}
    curse = await asyncio.to_thread(db.get_flag, guild_id, user_id, necromancy.CURSE_FLAG)
    lines = [f"{necromancy.standing_emoji(curse)} You stand at **{necromancy.standing(curse)}**"]
    lines.append("🕯️ **Prepared for your next war:**" if ready else "🕯️ Nothing prepared yet.")
    for p in ready:
        expires = flags[necromancy.prepared_flag(p.spell["id"])]
        ghost = graveyard.get(p.ghost_index) if p.ghost_index is not None else None
        raising = f", raising the ghost of **{ghost['name']}**" if ghost else ""
        lines.append(
            f"{p.spell['emoji']} **{p.spell['name']}** with {_grade_name(p.grade)}{raising}, fizzles <t:{expires}:R>"
        )
    if len(ready) >= necromancy.MAX_PREPARED:
        lines.append(f"You can hold {necromancy.MAX_PREPARED} spells at once. Go start a war.")
        await ctx.send("\n".join(lines))
        return
    if not necromancy.SPELLS:
        await ctx.send("\n".join(lines))
        return
    # Every spell is listed, locked ones too, so the ladder is visible: below a spell's required
    # Curse its summary says what it needs instead (picking it just explains).
    options = [
        (
            spell,
            necromancy.describe_spell(spell, 1) if curse >= (spell.get("curse_required") or 0)
            else f"🔒 Needs Curse {spell['curse_required']} ({necromancy.curse_title(spell['curse_required'])})",
        )
        for spell in necromancy.SPELLS.values()
    ]
    await ctx.send("\n".join(lines), view=necro_view.build_spell_picker(user_id, options, _cast_choose_grade))


async def _cast_choose_grade(ctx, spell_id: str):
    """Asks which grade of glue pays for the spell -- shared by !cast <id> and the spell picker."""
    spell = necromancy.SPELLS.get(spell_id)
    if spell is None:
        await ctx.send(f"There's no spell called `{spell_id}`. Try plain `!cast` for the list.")
        return
    curse = await asyncio.to_thread(db.get_flag, ctx.guild.id, ctx.author.id, necromancy.CURSE_FLAG)
    if curse < (spell.get("curse_required") or 0):
        await ctx.send(_too_pure_message(spell, curse))
        return
    held = await asyncio.to_thread(db.get_inventory, ctx.guild.id, ctx.author.id)
    affordable = [
        (grade, quests.QUEST_ITEMS[item_id], held.get(item_id, 0), necromancy.describe_spell(spell, grade))
        for grade, item_id in enumerate(necromancy.GRADES)
        if held.get(item_id, 0) >= spell["cost"]
    ]
    if not affordable:
        await ctx.send(
            f"{spell['emoji']} **{spell['name']}** takes {spell['cost']} Ectoglue of a single grade, and you "
            f"don't have that much of any. Greener Pastures is always accepting horses."
        )
        return

    async def on_pick(pick_ctx, grade: int):
        if necromancy.is_summon(spell):
            await _cast_choose_ghost(pick_ctx, spell_id, grade)
        else:
            await _cast_spell(pick_ctx, spell_id, grade)

    await ctx.send(
        f"{spell['emoji']} **{spell['name']}**: {spell['description']}",
        view=necro_view.build_grade_picker(ctx.author.id, affordable, on_pick),
    )


async def _cast_choose_ghost(ctx, spell_id: str, grade: int):
    """A summon spell's last step: which glued horse to raise -- anyone's, as long as nobody else
    has its ghost bound right now and nobody has prayed it to peace (!pray)."""
    guild_id = ctx.guild.id
    graveyard = await asyncio.to_thread(db.get_glued_horses, guild_id)
    states = await _grave_states(guild_id, graveyard)
    free = [h for h in graveyard if not states[h["horse_index"]]["bound"] and not states[h["horse_index"]]["at_peace"]]
    if not free:
        await ctx.send(
            "🪦 There's nobody in the graveyard to raise." if not graveyard
            else "👻 Every grave is either already bound to someone or resting in peace after a prayer. Try again later."
        )
        return
    # Strongest first, since the Select caps at 25 options.
    free.sort(key=lambda h: -(h["speed"] + h["endurance"] + h["spirit"]))
    pct = necromancy.ghost_stat_pct(necromancy.SPELLS[spell_id], grade) / 100
    entries = [
        (
            h["horse_index"], h["name"],
            f"comes back at SPD {h['speed'] * pct:.0f} / END {h['endurance'] * pct:.0f} / SPI {h['spirit'] * pct:.0f}"
            f" · glued by {_member_name(ctx.guild, h['glued_by'])}",
        )
        for h in free
    ]

    async def on_pick(pick_ctx, ghost_index: int):
        await _cast_spell(pick_ctx, spell_id, grade, ghost_index)

    await ctx.send(
        "🪦 Whose grave do you disturb?",
        view=necro_view.build_grave_picker(ctx.author.id, entries, on_pick, "Choose a grave to disturb..."),
    )


async def _cast_spell(ctx, spell_id: str, grade: int, ghost_index: int | None = None):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    if await _reject_unless_glue_member(ctx):
        return
    spell = necromancy.SPELLS.get(spell_id)
    if spell is None:
        await ctx.send("That spell has faded from the world. Try `!cast` again.")
        return
    summon = necromancy.is_summon(spell)
    if summon and ghost_index is None:
        await _cast_choose_ghost(ctx, spell_id, grade)
        return
    now = int(time.time())
    status, extra = await asyncio.to_thread(
        db.prepare_spell, guild_id, user_id,
        item_id=necromancy.GRADES[grade], cost=spell["cost"], now=now,
        cooldown_seconds=spell["cooldown_hours"] * 3600, last_key=necromancy.cast_last_flag(spell_id),
        prepared_key=necromancy.prepared_flag(spell_id), grade_key=necromancy.prepared_grade_flag(spell_id),
        grade_value=grade + 1, expires_at=now + necromancy.PREPARED_SECONDS,
        all_prepared_keys=[necromancy.prepared_flag(s) for s in necromancy.SPELLS],
        max_prepared=necromancy.MAX_PREPARED,
        ghost_index=ghost_index if summon else None,
        ghost_key=necromancy.prepared_ghost_flag(spell_id) if summon else None,
        bound_key=necromancy.bound_flag(ghost_index) if summon else None,
        peace_key=necromancy.peace_flag(ghost_index) if summon else None,
        curse_key=necromancy.CURSE_FLAG, curse_required=spell.get("curse_required") or 0,
        curse_gain=spell.get("curse") or 0,
    )
    if status == "too_pure":
        await ctx.send(_too_pure_message(spell, extra))
        return
    if status == "cooldown":
        await ctx.send(f"{spell['emoji']} **{spell['name']}** is still settling. You can cast it again {_in_seconds(extra)}.")
        return
    if status == "already":
        await ctx.send(f"{spell['emoji']} **{spell['name']}** is already prepared. Save it for the war.")
        return
    if status == "full":
        await ctx.send(f"You're already holding {necromancy.MAX_PREPARED} spells. Spend them in a war first.")
        return
    if status == "broke":
        await ctx.send(f"You need {spell['cost']} {_grade_name(grade)} and only have {extra}.")
        return
    if status == "no_ghost":
        await ctx.send("That grave is empty. Try `!cast` again.")
        return
    if status == "at_peace":
        await ctx.send("🕊️ Someone has prayed over that grave. It rests in peace, for now. Pick another grave.")
        return
    if status == "bound":
        await ctx.send("👻 Someone else got to that ghost first. Pick another grave.")
        return
    raised = ""
    if summon:
        graveyard = await asyncio.to_thread(db.get_glued_horses, guild_id)
        ghost = next((h for h in graveyard if h["horse_index"] == ghost_index), None)
        if ghost is not None:
            raised = f"\n🪦 The ground over **{ghost['name']}** shifts. Something underneath has agreed to ride again."
    curse_line = f"\n{await _curse_line(guild_id, user_id, spell['curse'])}" if spell.get("curse") else ""
    await ctx.send(
        f"🕯️ {ctx.author.display_name} works {spell['cost']}× {_grade_name(grade)} into **{spell['emoji']} "
        f"{spell['name']}** ({necromancy.describe_spell(spell, grade)}). It'll hold for your next war, "
        f"attacking or defending, for up to {necromancy.PREPARED_SECONDS // 3600} hours.{raised}{curse_line}"
    )
    if summon:
        await achievements.try_award_many(ctx.send, guild_id, user_id, ctx.author.display_name, ["necro_raise"])


def _too_pure_message(spell: dict, curse: int) -> str:
    required = spell["curse_required"]
    return (
        f"{spell['emoji']} **{spell['name']}** will not answer you. You are not wicked enough yet: it wants "
        f"Curse {required} ({necromancy.curse_title(required)}), and you're at {necromancy.standing(curse)}."
    )


@bot.command(name="donate", brief="Fund the Mane-hay-tan Project's Dubious Research.")
async def donate_cmd(ctx, amount: int = None):
    """Fund the Mane-hay-tan Project's Dubious Research: !donate <amount>. The whole server shares
    one pot; once it reaches the goal the bomb is armed and anyone can !launch it."""
    if amount is None or amount < 1:
        await ctx.send("Usage: `!donate <amount>`. See `!manhattan` for how close the bomb is.")
        return
    if await _reject_if_at_poker_table(ctx):
        return
    guild_id = ctx.guild.id
    currency = db.get_currency_name(guild_id)
    bomb = await asyncio.to_thread(manhattan.current_bomb, guild_id)
    status, charged, old_pot, new_pot, balance = await asyncio.to_thread(
        db.donate_to_project, guild_id, ctx.author.id, amount, bomb["goal"],
    )
    if status == "armed":
        await ctx.send(f"🔴 **{bomb['name']}** is already built. Research is done; somebody just has to `!launch` it.")
        return
    if status == "broke":
        await ctx.send(f"That donation is **{min(amount, bomb['goal'] - old_pot):,}** {currency}. You only have **{balance:,}**.")
        return

    refunded = f" (only **{charged:,}** was needed to finish it)" if charged < amount else ""
    await ctx.send(
        f"🧪 {ctx.author.display_name} donated **{charged:,}** {currency} to Dubious Research{refunded}. "
        f"**{bomb['name']}**: {new_pot:,} / {bomb['goal']:,}. Balance: **{balance:,}**."
    )
    for line in manhattan.crossed_log_lines(bomb, old_pot, new_pot):
        await ctx.send(f"📜 *{line}*")
    if new_pot >= bomb["goal"]:
        await ctx.send(bomb["armed_text"])


@bot.command(name="manhattan", aliases=["research", "manehaytan"])
async def manhattan_cmd(ctx):
    """See the Mane-hay-tan Project: the bomb in progress, the pot, top donors, and any Fallout."""
    status = await asyncio.to_thread(manhattan.status, ctx.guild.id)

    def name_for(user_id: int) -> str:
        member = ctx.guild.get_member(user_id)
        return member.display_name if member else f"<@{user_id}>"

    await ctx.send(embed=manhattan_view.build_status_embed(status, db.get_currency_name(ctx.guild.id), name_for))


@bot.command(name="launch")
async def launch_cmd(ctx):
    """Press the big red button: !launch. Anyone can, once the Mane-hay-tan bomb is armed."""
    guild_id = ctx.guild.id
    bomb = await asyncio.to_thread(manhattan.current_bomb, guild_id)
    status, _cycle, fallout_until = await asyncio.to_thread(
        db.launch_project, guild_id, int(time.time()), bomb["fallout_hours"] * 3600,
    )
    if status == "not_armed":
        await ctx.send("You press the button. Nothing happens. The bomb isn't finished yet; see `!manhattan`.")
        return
    await ctx.send(embed=manhattan_view.build_detonation_embed(bomb, ctx.author.display_name, fallout_until))
    await achievements.try_award_many(ctx.send, guild_id, ctx.author.id, ctx.author.display_name, ["oppenhaymer"])
    video = manhattan.detonation_video_path(bomb)
    if video:
        # Background task so !launch answers immediately however many players there are to DM.
        task = asyncio.create_task(_dm_detonation_video(ctx.guild, video))
        _BACKGROUND_TASKS.add(task)  # asyncio only keeps a weak ref to running tasks
        task.add_done_callback(_BACKGROUND_TASKS.discard)


_BACKGROUND_TASKS: set[asyncio.Task] = set()
DETONATION_DM_GAP_SECONDS = 1.0  # between DMs, to stay well clear of Discord's rate limits


async def _dm_detonation_video(guild: discord.Guild, video_path: str):
    """DMs a launched bomb's detonation_video, with no text, to every player in the guild: every
    economy account (db.list_known_users) that's still a member and isn't a bot. Players with DMs
    closed are skipped."""
    user_ids = await asyncio.to_thread(db.list_known_users, guild.id)
    sent = 0
    for user_id in user_ids:
        try:
            member = await _fetch_member(guild, user_id)
            if member is None or member.bot:
                continue
            await member.send(file=discord.File(video_path))
            sent += 1
        except discord.HTTPException:  # includes Forbidden (DMs closed)
            pass
        await asyncio.sleep(DETONATION_DM_GAP_SECONDS)
    print(f"[manhattan] detonation video DM'd to {sent}/{len(user_ids)} players in guild {guild.id}", flush=True)


@bot.command(name="holdem", aliases=["poker"])
async def holdem_cmd(ctx, buy_in: int = None):
    """Open a persistent Texas Hold'em table: !holdem [buy_in] — deals hands back to back until fewer than 2 players remain."""
    if await _reject_if_at_poker_table(ctx):
        return
    if buy_in is not None and buy_in < HOLDEM_BIG_BLIND:
        currency = db.get_currency_name(ctx.guild.id)
        await ctx.send(f"Buy-in must be at least the big blind ({HOLDEM_BIG_BLIND} {currency}).")
        return
    if ctx.channel.id in active_holdem_tables:
        await ctx.send("A Hold'em table is already open here — click **Buy In** on it to sit down!")
        return

    await start_holdem_table(ctx, buy_in)


@bot.command(name="uno", brief="Open a 2-4 player UNO table, with an optional buy-in.")
async def uno_cmd(ctx, buy_in: int = 0):
    """Open a 2-4 player UNO table: !uno [buy_in] — others join with the Join button, the host
    starts once at least 2 are seated, first to empty their hand takes the pot."""
    if await _reject_if_at_poker_table(ctx):
        return
    if buy_in < 0:
        await ctx.send("Buy-in can't be negative.")
        return
    if ctx.channel.id in active_uno_tables:
        await ctx.send("An UNO table is already open here — click **Join** on it to sit down!")
        return

    await start_uno_table(ctx, buy_in)


async def _fetch_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound:
        return None


# Badge prefix order when a member holds more than one crown at once, e.g. "💰 🍕 Alice".
BADGES = [
    ("money", MONEY_CHAMPION_EMOJI), ("pizza", PIZZA_CHAMPION_EMOJI), ("luck", LUCK_CHAMPION_EMOJI),
    ("duel", DUEL_CHAMPION_EMOJI),
]


def _strip_badge_prefix(nick: str | None) -> str | None:
    """Peels any badge emoji this bot could have prepended off the front of `nick`, so a
    manual rename made while a badge is held (e.g. "💰 Alice" -> "💰 Bob") is picked up as the
    new base name instead of being masked by it."""
    if nick is None:
        return None
    stripped = nick
    peeled = True
    while peeled:
        peeled = False
        for _, emoji in BADGES:
            prefix = f"{emoji} "
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix):]
                peeled = True
    return stripped or None


async def _refresh_nick(member: discord.Member, guild_id: int) -> bool:
    """Rebuilds a member's nickname from every badge they currently hold, or restores
    their original nickname if they hold none. Returns False only if Discord rejected the edit."""
    if member.id == member.guild.owner_id:
        # Discord blocks nickname changes for the guild owner no matter the bot's role
        # hierarchy or permissions — there's no badge prefix to add/remove for them, so
        # treat this as a permanent no-op success rather than a retryable failure.
        return True

    held = await asyncio.to_thread(db.get_user_badges, guild_id, member.id)
    # Always derive the base from the member's *current* nickname (badge prefix stripped off),
    # not a value frozen the first time they were ever crowned -- otherwise a nickname change
    # made while badged gets silently discarded the next time their badges change.
    base = await asyncio.to_thread(db.set_base_nick, guild_id, member.id, _strip_badge_prefix(member.nick))
    prefix = "".join(f"{emoji} " for kind, emoji in BADGES if kind in held)
    target_nick = f"{prefix}{base or member.name}"[:32] if held else base

    if target_nick == member.nick:
        return True
    try:
        await member.edit(nick=target_nick)
        return True
    except discord.Forbidden:
        bot_top_role = member.guild.me.top_role
        print(
            f"[champion] Forbidden renaming {member.id} in guild {guild_id}. "
            f"is_owner={member.id == member.guild.owner_id} "
            f"bot_top_role='{bot_top_role.name}'(pos={bot_top_role.position}) "
            f"target_top_role='{member.top_role.name}'(pos={member.top_role.position})",
            flush=True,
        )
        return False


async def _sync_champion(guild: discord.Guild | None, kind: str, top_user_id: int | None):
    """Moves the `kind` crown badge to `top_user_id` if it isn't already theirs."""
    if guild is None or top_user_id is None:
        return

    current_holder = await asyncio.to_thread(db.get_champion, guild.id, kind)
    if current_holder == top_user_id:
        return

    new_member = await _fetch_member(guild, top_user_id)
    if new_member is None:
        print(f"[champion] could not find member {top_user_id} in guild {guild.id}", flush=True)
        return

    # Tentatively record the new holder so _refresh_nick includes this badge in their prefix,
    # then roll back if Discord actually rejects the rename — otherwise a failed edit would get
    # marked "done" and never be retried.
    await asyncio.to_thread(db.set_champion, guild.id, kind, top_user_id)
    if not await _refresh_nick(new_member, guild.id):
        # Can't badge the true leader (role hierarchy blocks the rename) — don't leave the
        # crown stuck on whoever held it before, since they're no longer actually in the lead.
        # Strip it from everyone until the badge can land on its rightful owner.
        await asyncio.to_thread(db.clear_champion, guild.id, kind)
        if current_holder is not None:
            old_member = await _fetch_member(guild, current_holder)
            if old_member is not None:
                await _refresh_nick(old_member, guild.id)
        return

    if current_holder is not None:
        old_member = await _fetch_member(guild, current_holder)
        if old_member is not None:
            await _refresh_nick(old_member, guild.id)


async def _update_pizza_champion(guild: discord.Guild | None):
    if guild is None:
        return
    rows = await asyncio.to_thread(db.get_pizza_leaderboard, guild.id, 1)
    await _sync_champion(guild, "pizza", rows[0][0] if rows else None)


async def _update_money_champion(guild: discord.Guild | None):
    if guild is None:
        return
    rows = await asyncio.to_thread(db.get_leaderboard, guild.id, 1)
    await _sync_champion(guild, "money", rows[0][0] if rows else None)


async def _update_luck_champion(guild: discord.Guild | None):
    if guild is None:
        return
    rows = await asyncio.to_thread(housing.get_luck_leaderboard, guild.id, 1)
    await _sync_champion(guild, "luck", rows[0][0] if rows else None)


async def _update_duel_champion(guild: discord.Guild | None):
    if guild is None:
        return
    rows = await asyncio.to_thread(db.get_duel_rating_leaderboard, guild.id, 1)
    await _sync_champion(guild, "duel", rows[0][0] if rows else None)


@tasks.loop(seconds=60)
async def sync_champions_loop():
    for guild in bot.guilds:
        await _update_pizza_champion(guild)
        await _update_money_champion(guild)
        await _update_luck_champion(guild)
        await _update_duel_champion(guild)


@bot.command(name="pizza")
async def pizza(ctx):
    """Deliver an authentic pizza to the casino: costs 10 credits, 10 minute cooldown."""
    if await _reject_if_at_poker_table(ctx):
        return
    status, value = await asyncio.to_thread(
        db.buy_pizza, ctx.guild.id, ctx.author.id, PIZZA_COST, PIZZA_COOLDOWN_SECONDS
    )

    if status == "cooldown":
        await ctx.send(
            f"🍕 Still full from last time, {ctx.author.display_name} — "
            f"you can grab another slice {_in_seconds(value)}."
        )
        return

    currency = db.get_currency_name(ctx.guild.id)
    if status == "broke":
        embed = discord.Embed(
            title="🍕 No pizza for you...",
            description=f"You need **{PIZZA_COST}** {currency} for a pizza, {ctx.author.display_name}.",
            color=discord.Color.orange(),
        )
        embed.set_image(url=random.choice(BROKE_GIFS))
        await ctx.send(embed=embed)
        return

    balance = value
    embed = discord.Embed(title="🍕 Pizza delivery for the casino!", color=discord.Color.orange())
    embed.set_image(url=random.choice(PIZZA_GIFS))
    embed.set_footer(text=f"Balance: {balance} {currency}")

    # Owning a pizza_leftovers house item (the Necrognamicrumb, dropped by the Number 5) means every
    # order leaves leftovers to bake into pizzas via !craft. Which item and which leftovers are
    # both data: housing_items.json's effect_type and dungeon_materials.json's pizza_weight.
    extra_chance = await asyncio.to_thread(housing.owned_bonus, ctx.guild.id, ctx.author.id, "pizza_leftovers")
    if extra_chance is not None:
        count = 1 + (random.random() * 100 < extra_chance)
        leftovers = dungeon.roll_pizza_leftovers(count)
        for item_id, qty in leftovers.items():
            await asyncio.to_thread(db.add_inventory_item, ctx.guild.id, ctx.author.id, item_id, qty)
        if leftovers:
            listing = ", ".join(f"{qty}x {dungeon.MATERIALS[i]['name']}" for i, qty in leftovers.items())
            embed.description = f"You keep the leftovers: **{listing}**."
    await ctx.send(embed=embed)
    await _update_pizza_champion(ctx.guild)

    # Ordering pizza is what makes you wonder where it's coming from -- pizza_devotee is the
    # unlock_trigger on the Big Cheeze Pizza Palace delve (dungeon_delves.json), so this is the one
    # place that gate opens. Awarded on any successful order rather than at a count: try_award_many
    # is idempotent per user, so the second pizza onward is a no-op with no bookkeeping needed here.
    await achievements.try_award_many(
        ctx.send, ctx.guild.id, ctx.author.id, ctx.author.display_name, ["pizza_devotee"]
    )


# Gates house_cmd -- see quests.json's "leto_first_home" quest (started by greeting Leto at the
# Trailer Park, finished by bringing her a sleeping bag and paying rent). A hardcoded content id
# reference like this (rather than new data-driven room-command gating plumbing) matches how
# achievement kinds are already referenced directly in bot.py elsewhere (e.g. try_award_many's
# ["first_horse"]/["first_dream"] calls) -- a small, well-motivated exception, not a new pattern.
HOUSE_UNLOCK_QUEST_ID = "leto_first_home"


@bot.command(name="house", aliases=["home"], brief="View your house and arrange your furniture.")
async def house_cmd(ctx):
    """View your house and place items in its 3x3 grid: !house. Unlike !train (a single typed
    horse number), placing an item needs two arguments -- which slot, which item -- so there's no
    typed-argument fast path; this always opens the slot-picker -> item-picker chain
    (housing_view.build_slot_picker/build_item_picker). Gated behind HOUSE_UNLOCK_QUEST_ID."""
    unlocked = await quests.trigger_satisfied(
        ctx.guild.id, ctx.author.id, {"type": "quest_complete", "quest_id": HOUSE_UNLOCK_QUEST_ID},
    )
    if not unlocked:
        await ctx.send("You don't have anywhere to live yet — go talk to Leto at the Trailer Park.")
        return
    await _show_house(ctx)


@bot.command(name="bake", brief="Bake your pizza leftovers into whole pizzas.")
async def bake_cmd(ctx):
    """Open your oven: bake pizzas you've discovered, or experiment with leftovers to find new
    ones: !bake (also the Bake button on your !house screen). Needs a housing item with
    "station": "oven" (the Necrognamicrumb), owned -- placed in the house or not."""
    oven = await asyncio.to_thread(housing.owned_station, ctx.guild.id, ctx.author.id, bake_view.STATION)
    if oven is None:
        await ctx.send("You don't have anything to bake in.")
        return
    embed, view = await bake_view.build_oven_display(ctx.guild.id, ctx.author.id, oven)
    await ctx.send(embed=embed, view=view)


async def _show_house(ctx):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    placements = await asyncio.to_thread(db.get_house_placements, guild_id, user_id)
    bonuses = await asyncio.to_thread(housing.get_house_bonuses, guild_id, user_id)
    buf = await asyncio.to_thread(housing_render.render_house, placements, housing.HOUSING_ITEMS)
    file = discord.File(buf, filename=housing_view.IMAGE_FILENAME)
    embed = housing_view.build_house_embed(ctx.author.display_name, placements, bonuses)
    embed.set_image(url=f"attachment://{housing_view.IMAGE_FILENAME}")
    owns_oven = await asyncio.to_thread(housing.owned_station, guild_id, user_id, bake_view.STATION)
    view = housing_view.build_slot_picker(placements, _pick_house_slot, bake_cmd.callback if owns_oven else None)
    await ctx.send(embed=embed, file=file, view=view)


async def _pick_house_slot(ctx, slot: int):
    """HouseSlotSelect's on_pick callback -- opens the second picker (which item to place there,
    or remove what's there) now that a slot's been chosen."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    owned = await asyncio.to_thread(db.get_inventory, guild_id, user_id)
    placements = await asyncio.to_thread(db.get_house_placements, guild_id, user_id)
    occupant_item_id = placements.get(slot)
    # Housing items are one-per-house (see db.place_house_item) -- an item already placed in a
    # *different* slot doesn't show up here as a choice, so a duplicate can't even be selected.
    placed_elsewhere = set(placements.values()) - {occupant_item_id}
    owned_item_ids = [
        item_id for item_id in owned if item_id in housing.HOUSING_ITEMS and item_id not in placed_elsewhere
    ]
    if not owned_item_ids and not occupant_item_id:
        await ctx.send("You don't own any housing items to place there yet.")
        return

    async def on_place(inner_ctx, item_id):
        await _place_house_item(inner_ctx, slot, item_id)

    async def on_remove(inner_ctx):
        await _remove_house_item(inner_ctx, slot)

    view = housing_view.build_item_picker(owned_item_ids, occupant_item_id, on_place, on_remove)
    await ctx.send(f"Slot {slot + 1}: choose an item to place (or remove what's there):", view=view)


async def _place_house_item(ctx, slot: int, item_id: str):
    """The actual placement logic -- shared by whatever gets here regardless of how slot/item_id
    were collected, same "one real code path" shape as _train_horse."""
    guild_id, user_id = ctx.guild.id, ctx.author.id
    result = await asyncio.to_thread(db.place_house_item, guild_id, user_id, slot, item_id)
    item = housing.HOUSING_ITEMS[item_id]
    if result == "no_item":
        await ctx.send("You don't have a free copy of that item anymore.")
        return
    if result == "duplicate":
        await ctx.send(f"You already have **{item['name']}** placed elsewhere in your house — its effect doesn't stack.")
        return
    await ctx.send(f"{item['emoji']} Placed **{item['name']}** in slot {slot + 1}!")
    await _show_house(ctx)


async def _remove_house_item(ctx, slot: int):
    guild_id, user_id = ctx.guild.id, ctx.author.id
    item_id = await asyncio.to_thread(db.remove_house_item, guild_id, user_id, slot)
    if not item_id:
        await ctx.send("That slot's already empty.")
        return
    item = housing.HOUSING_ITEMS.get(item_id)
    name = item["name"] if item else item_id
    await ctx.send(f"Removed **{name}** from slot {slot + 1} — it's back in your inventory.")
    await _show_house(ctx)


# Every command a /play room can invoke, keyed exactly as rooms.json's commands[].key references
# it. Populated once, here (not rebuilt per /play call the way it used to be -- it's static) --
# see room_commands.py's own docstring for why this dict lives in its own tiny module rather than
# directly in this one or being read from here: rooms.py's loader and admin_schemas.py's "commands"
# field both need to check/offer these same keys, and neither can import bot.py without a cycle.
room_commands.COMMANDS.update({
    "blackjack": blackjack_cmd.callback,
    "slots": slots_cmd.callback,
    "roulette": roulette_cmd.callback,
    "craps": craps_cmd.callback,
    "holdem": holdem_cmd.callback,
    "videopoker": video_poker_cmd.callback,
    "deuceswild": deuces_wild_cmd.callback,
    "horserace": horserace_cmd.callback,
    "balance": balance.callback,
    "rest": rest_cmd.callback,
    "smash": smash_cmd.callback,
    "mine": mine.callback,
    "pizza": pizza.callback,
    "leaderboard": leaderboard.callback,
    "stats": stats_cmd.callback,
    "achievements": achievements_cmd.callback,
    "class": class_cmd.callback,
    "inn": inn_cmd.callback,
    "delve": delve_cmd.callback,
    "duel": duel_cmd.callback,
    "mancala": mancala_cmd.callback,
    "connect4": connect4_cmd.callback,
    "icebreak": icebreak_cmd.callback,
    "uno": uno_cmd.callback,
    "craft": craft_cmd.callback,
    "train": train_cmd.callback,
    "trainall": trainall_cmd.callback,
    "boost": boost_cmd.callback,
    "facility": facility_cmd.callback,
    "horseequip": horseequip_cmd.callback,
    "house": house_cmd.callback,
    "bake": bake_cmd.callback,
    "givehorse": givehorse_cmd.callback,
    "stable": stable_cmd.callback,
    "buyfoal": buyfoal_cmd.callback,
    "war": war_cmd.callback,
    "raid": raid_cmd.callback,
    "sentry": sentry_cmd.callback,
    "donate": donate_cmd.callback,
    "manhattan": manhattan_cmd.callback,
    "launch": launch_cmd.callback,
    "initiate": initiate_cmd.callback,
    "enlist": enlist_cmd.callback,
    "bless": bless_cmd.callback,
    "retire": retire_cmd.callback,
    "meadow": meadow_cmd.callback,
    "treat": treat_cmd.callback,
    "glue": glue_cmd.callback,
    "cast": cast_cmd.callback,
    "graveyard": graveyard_cmd.callback,
    "pray": pray_cmd.callback,
})
# Catches a typo'd rooms.json command key loudly at startup instead of a KeyError the moment some
# player clicks the broken button -- see rooms.py's own docstring for why this can't run any
# earlier (room_commands.COMMANDS is empty until the update() above runs).
rooms.validate_command_keys(room_commands.COMMANDS.keys())
# Same "can't run any earlier" story as validate_command_keys above, for a housing_item reference
# in quests.json/npcs.json/dungeon_recipes.json/dungeon_monsters.json -- housing.py only registers
# itself into quests.REWARD_REGISTRIES once its own module-level import runs, which happens above
# (bot.py imports housing at the top of this file), so it's safe to check now. See each function's
# own docstring (quests.py) for why none of the four can validate this at their own module import time.
quests.validate_reward_item_kinds()
quests.validate_shop_housing_items()
quests.validate_recipe_housing_items()
quests.validate_monster_drop_housing_items()


async def in_casino_channel_slash(interaction: discord.Interaction) -> bool:
    """app_commands equivalent of in_casino_channel above -- @bot.check only wires up for prefix
    commands, so /play needs its own copy of the same channel-lookup logic."""
    if interaction.guild is None:
        return False
    channel_id = await asyncio.to_thread(db.get_casino_channel_id, interaction.guild.id)
    if channel_id is not None:
        return interaction.channel.id == channel_id
    return getattr(interaction.channel, "name", None) == CASINO_CHANNEL_NAME


@bot.tree.command(name="play", description="Open a private menu to the Casino, Ranch, and Dungeon")
@app_commands.check(in_casino_channel_slash)
async def play_slash(interaction: discord.Interaction):
    session = hub_ui.HubSession(interaction)
    embed, view, file = await room_view.build_room_display(
        interaction.guild.id, interaction.user.id, "town_square", session,
    )
    await interaction.response.send_message(embed=embed, file=file, view=view, ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        if not interaction.response.is_done():
            await interaction.response.send_message("Use this in the casino channel.", ephemeral=True)
        return
    raise error


db.init_db()
db.backfill_glue_covenant(
    covenants.COVENANT_FLAG, covenants.JOINED_FLAG, covenants.GLUE, covenants.BACKFILL_MARKER,
    necromancy.cast_last_flag("%"),
)
bot.run(TOKEN)
