import asyncio
import random
import re

import discord

import achievements
import all_in
import db
import duel
import dungeon
import dungeon_render
import effect_text
import housing
import hub_ui
import moon
import necromancy
import quests
from holdem_view import busy_players

# Secret moon nudge (see moon.py) applied to combat/loot rolls -- never surfaced to players.
DUNGEON_MOON_SHIFT = 0.08


def _moon_combat_multiplier(effect: str | None, favors: str) -> float:
    """1.0 normally; nudged by DUNGEON_MOON_SHIFT when tonight is dungeon's secret moon night and
    `favors` ("player" or "monster") is on the winning side of it."""
    if effect is None:
        return 1.0
    on_our_side = (effect == "player") == (favors == "player")
    return 1 + DUNGEON_MOON_SHIFT if on_our_side else 1 - DUNGEON_MOON_SHIFT

# user_id -> whatever delve-related thing currently has that player reserved, so a player can
# only be in one at a time (across any channel, matching how busy_players itself is unscoped by
# channel/guild). A party delve's PartyLobby/PartyDelveSession registers ALL its member ids here,
# each pointing at the same shared object -- see _cleanup, which releases every id an entry has
# at once regardless of which of the three types it is.
active_delves: dict[int, "DelveSession | PartyLobby | PartyDelveSession"] = {}

def _class_options() -> list[tuple[str, str, str]]:
    """(id, label, description) for every main class, read live from dungeon.CLASSES on every call
    (not frozen at import time) -- dungeon.CLASSES is hot-reloadable through the admin panel's
    Classes page, and this is only ever built fresh anyway (ClassSelect is constructed new on every
    !class invocation), so there's no reason to risk it going stale."""
    return [(cid, entry["display_name"], entry["picker_blurb"]) for cid, entry in dungeon.CLASSES.items()]


def _subclass_options(main_class: str) -> list[tuple[str, str, str]]:
    """(id, label, description) for every real subclass of `main_class`, labeled with the build's
    own name and role line (dungeon.CLASS_BUILDS) rather than the bare suit, read live on every
    call -- same hot-reload-safety reasoning as _class_options above. Never includes
    dungeon.NO_SUBCLASS -- this backs the actual subclass-picking Select, where "none" isn't a
    choice."""
    return [
        (
            sid,
            f"{entry['symbol']} {dungeon.display_name(main_class, sid)}",
            dungeon.CLASS_BUILDS[f"{main_class}_{sid}"]["picker_blurb"],
        )
        for sid, entry in dungeon.SUBCLASSES.items()
    ]


def _subclass_skill_summary(main_class: str, subclass: str) -> str:
    """Every skill change a subclass brings over its build's whole level range, grouped by unlock
    level -- "Upgrades at 30: Marked Card → **Stacked Deck**" / "New at 35: **Reshuffle**"."""
    cap = dungeon.max_level(subclass)
    upgrades: dict[int, list[str]] = {}
    for base, upgrade in dungeon.skill_upgrades(main_class, subclass, cap):
        upgrades.setdefault(upgrade["unlock_level"], []).append(f"{base['name']} → **{upgrade['name']}**")
    added: dict[int, list[str]] = {}
    for skill in dungeon.unlocked_skills(main_class, subclass, cap):
        if skill["subclass"] != dungeon.NO_SUBCLASS and not skill.get("replaces"):
            added.setdefault(skill["unlock_level"], []).append(f"**{skill['name']}**")
    lines = [f"Upgrades at {lvl}: {', '.join(names)}" for lvl, names in sorted(upgrades.items())]
    lines += [f"New at {lvl}: {', '.join(names)}" for lvl, names in sorted(added.items())]
    return "\n".join(lines)


class MonsterInstance:
    """One live monster within a rolled encounter group -- `slot` is this instance's stable index
    within the group it was rolled into (0..len(group)-1), used as the Target Select's option value
    and as the lookup key for "which monster is this", since a group's monster ids are not required
    to be unique (two goblins of the same kind is legal, see dungeon.py's module docstring)."""

    def __init__(self, monster: dict, slot: int):
        self.monster = monster
        # A/B/C letter shown on this monster's turn-order card, under its sprite, in its embed field
        # and in log lines -- only set (by _finalize_monster_group) when its group has 2+ monsters, so a
        # lone monster's name reads exactly as authored.
        self.tag: str | None = None
        self.hp = monster["hp"]
        self.max_hp = monster["hp"]
        # Real per-instance mutable combat stats, snapshotted from `monster` -- unlike hp/max_hp
        # (always instance-specific), atk/def/spatk used to be read straight off the shared
        # `monster` content dict everywhere, which can't be mutated (the same dict may be reused
        # across encounters). Giving a monster its own copy is what lets a monster's own skill use
        # atk_buff/def_buff/etc (previously impossible -- there was nothing to mutate), and lets a
        # player's def_shred/atk_debuff/etc land on a specific instance, not the shared content.
        self.atk = monster["atk"]
        self.def_ = monster["def"]
        self.spatk = monster["spatk"]
        self.speed = monster["spd"]
        self.atk_debuff = self.def_debuff = self.spatk_debuff = self.speed_debuff = 0
        # Temporary (N-round) effects -- dodge_buff/resist_buff/dot/hot -- each a
        # {"type", "value", "remaining"} dict, ticked by _tick_timed_effects. Unlike the debuffs
        # above (permanent for the fight), these expire and are refreshed-not-stacked (see
        # _apply_timed_effect).
        self.timed_effects: list[dict] = []
        # Turn-order scheduling state (dungeon.preview_next_turns) -- reset to 0 at the same point
        # Chips/used_item_effects already reset (fight start). guard_charge is a one-shot "absorb
        # the next hit" charge (set by _effect_guard, consumed and cleared wherever damage is next
        # applied to this entity) -- NOT a timed_effects duration entry, since Guard has no
        # duration, just "until the next hit lands."
        self.turn_clock = 0.0
        self.guard_charge: float | None = None
        self.charge: dict | None = None  # class resource, see _effect_charge/_effect_overload
        self.meters: dict[str, int] = {}  # class resources (Hype, Grudge...), see _gain_meter
        self.barrier = 0  # absorbs damage before HP, see _consume_guard_charge/_add_barrier
        self.protector = None  # an ally intercepting this one's next hit, see _effect_intercept
        self.corner: float | None = None  # In Your Corner's revive fraction, see _try_corner
        self.corner_spent = False
        self.plate = 0  # the Chaplain's Collection Plate, see _fill_plate
        self.pot = 0.0  # the Mastermind's Pot, see _effect_pot_add
        # Rogue marks living ON this combatant, keyed by the rogue's user_id: Tells (count) and a
        # Contract (owner id + bonus so far). Only ever set on monsters in practice.
        self.tells: dict[int, int] = {}
        self.tell_names: dict[int, str] = {}
        self.contract: dict | None = None
        self.slot = slot
        # Party-only threat table: {user_id: accumulated threat}, this monster's own view of who
        # it's most likely to attack (dungeon.pick_target_by_threat, used by _advance_party_turns).
        # A missing entry means "hasn't drawn any of this monster's aggro yet" (implicit 0), not an
        # error -- see dungeon.THREAT_PER_DAMAGE/taunt/lower_threat for what raises it. Freshly
        # empty every time a MonsterInstance is built (every combat room is a fresh fight), so
        # there's no separate per-room reset needed the way chips/turn_clock get elsewhere. Solo
        # never reads this (a monster always attacks the sole player directly there), so it just
        # sits inert for a solo MonsterInstance.
        self.threat: dict[int, float] = {}
        # Set by a landed taunt (_effect_taunt): this monster's NEXT target pick in a party fight
        # goes to that user no matter what the threat table says, then clears -- a taunt always
        # pulls attention for at least a moment, on top of the lasting threat it adds. Latest
        # taunt wins. Cleared unused if the taunter is knocked out first.
        self.forced_target_id: int | None = None
        # The Collector's Tab: damage this monster has dealt to anyone with a collect_tab skill,
        # and (loot_per_point, loot_cap) from that skill for the kill bonus -- see _tab_loot_mult.
        self.tab = 0
        self.tab_loot: tuple[float, float] | None = None

    @property
    def name(self) -> str:
        """This monster's on-screen name: its authored name, plus its A/B/C tag when it shares the
        fight with others ("Belly Gnome B") -- what every embed field, target picker and log line
        shows, so duplicates stay tell-apart-able everywhere at once."""
        return f"{self.monster['name']} {self.tag}" if self.tag else self.monster["name"]


def _finalize_monster_group(instances: list["MonsterInstance"]) -> None:
    """Called wherever a group spawns, once its stats are final (after party/All In scaling):
    gives each monster its A/B/C tag (by slot, so a tag never changes mid-fight as others die; none
    at all for a lone monster), and snapshots base_stats so the status line can show a monster's
    own buffs as a +N against where it started (see _status_text)."""
    for inst in instances:
        inst.base_stats = _stat_snapshot(inst)
        if len(instances) >= 2:
            inst.tag = chr(ord("A") + inst.slot) if inst.slot < 26 else str(inst.slot + 1)


def _capped_speed_debuff(combatant, added: int) -> int:
    """A combatant's new total speed_debuff, never past half their BASE speed.

    Speed is the one stat where a debuff compounds against its own target: turn frequency is
    linear in speed (dungeon.turn_interval is BASE_TURN_INTERVAL / speed), so every point shaved
    off buys the attacker proportionally more turns, which buys more chances to shave again. Left
    uncapped that's a death spiral rather than a debuff -- reducing a speed-9 fighter to 1 hands
    the attacker 24 turns per player turn. Nothing outscales it either: player speed has no
    level growth (dungeon.CLASSES has no level_speed_gain) and cleanse_cc only clears sap/stun.

    The one rule for both places speed_debuff is ever written -- a monster skill landing on a
    player mid-fight (_effect_speed_debuff) and an equipped item's vs_monster_debuff seeded onto a
    fresh monster (_apply_vs_monster_debuffs) -- so the two can't drift apart. Shared rather than
    duplicated because no gear carries a speed vs_monster_debuff *yet*, and the first one that does
    should inherit the cap for free instead of rediscovering the spiral."""
    return min(combatant.speed_debuff + added, max(1, combatant.speed // 2))


def _apply_vs_monster_debuffs(instance: "MonsterInstance", equipped_item_ids) -> None:
    """Applies whichever equipped item(s) carry a vs_monster_debuff matching this fresh instance's
    own monster id (dungeon.vs_monster_debuffs) directly onto its debuff accumulator fields, once,
    the moment it's created -- the same fields a player's own atk_debuff/def_shred skill effect
    already adds to mid-fight, just seeded before the fight's first turn instead. A no-op for a
    monster id no equipped item cares about."""
    debuffs = dungeon.vs_monster_debuffs(equipped_item_ids, instance.monster["id"])
    instance.atk_debuff += debuffs.get("atk", 0)
    instance.def_debuff += debuffs.get("def", 0)
    instance.spatk_debuff += debuffs.get("spatk", 0)
    # Capped like every other speed_debuff write -- see _capped_speed_debuff for why speed is the
    # one stat that can't take an uncapped stack.
    instance.speed_debuff = _capped_speed_debuff(instance, debuffs.get("speed", 0))


def _all_in_spawn(
    delve: dict | None, room: dict, group_monsters: list[dict], all_in_tier: int, party_extras: list[dict] = (),
    players=(),
) -> list[dict]:
    """The monster dicts one fight actually spawns: `group_monsters` (+ a party's `party_extras`)
    as-is for a normal run, or for All In, plus that tier's extra monsters (all_in.extra_monsters,
    picked from the authored group only, so a party extra never makes a lone boss look like a
    trash pack) and all of them scaled (all_in.scale_monster, with this delve's evening-out
    factor). Shared by solo and party. A monster that mirrors (dungeon.mirror_monster) is then
    scaled to `players`, the fighters it's spawning against."""
    base = list(group_monsters) + list(party_extras)
    if not all_in_tier or delve is None:
        return [dungeon.mirror_monster(m, players) for m in base]
    monsters = base + all_in.extra_monsters(delve, room, list(group_monsters), all_in_tier)
    factor = all_in.delve_factor(delve)
    return [dungeon.mirror_monster(all_in.scale_monster(m, all_in_tier, factor), players) for m in monsters]


def _roll_monster_instances(
    room: dict, equipped_item_ids=(), all_in_tier: int = 0, delve: dict | None = None, players=(),
) -> tuple[list[MonsterInstance], str | None]:
    """Rolls a fresh monster group for this combat room and returns (instances, group_next) --
    group_next is that group's own optional "next" override (dungeon.pick_monster_group), which the
    caller stores on the session so it can win over the room's own "next" once combat ends (see
    DelveSession.group_next_override). `equipped_item_ids` (a solo session's own session.equipped
    .values()) seeds any matching vs_monster_debuff onto the freshly rolled instances -- the party
    equivalent is PartyDelveSession._enter_room, which inlines this same construction loop itself
    to also seed the threat table, so it applies the debuff the same way there instead of calling
    this function.

    Solo-only guaranteed first move: every fresh monster instance's turn_clock starts at its own
    turn_interval (a full tick ahead) instead of 0, while the player's own turn_clock stays 0 (see
    DelveSession.__init__/_goto_room, both reset points) -- since preview_next_turns always picks
    the lowest clock, the player is now guaranteed to act before any monster gets an ambush hit in,
    no matter how fast that monster is. Applied AFTER _apply_vs_monster_debuffs so a vs_monster
    speed_debuff (already active from turn 0) is reflected in that head start too. This is a
    one-time offset, not a standing bonus -- once the player's own clock advances past 0 after
    their first action, speed alone decides who's next exactly like before (a very fast monster
    still gets extra turns over a long fight, it just never gets a free hit before the player's
    first move). Party has no equivalent -- multiple players already blunt a single ambush hit's
    impact the way one squishy solo player can't, and see PARTY_EXTRA_MONSTER_MIN_SIZE for the
    party-specific balance lever instead.

    `all_in_tier` > 0 (with `delve`) spawns All In's scaled monsters plus its extra ones instead of
    the authored group (_all_in_spawn)."""
    group = dungeon.pick_monster_group(room)
    instances = [
        MonsterInstance(m, slot)
        for slot, m in enumerate(_all_in_spawn(delve, room, group["monsters"], all_in_tier, players=players))
    ]
    _finalize_monster_group(instances)
    for instance in instances:
        _apply_vs_monster_debuffs(instance, equipped_item_ids)
        instance.turn_clock = dungeon.turn_interval(max(1, instance.speed - instance.speed_debuff))
    return instances, group.get("next")


_FIGHT_STATS = ("max_hp", "atk", "def_", "spatk", "speed")


def _stat_snapshot(player) -> dict[str, int]:
    return {stat: getattr(player, stat) for stat in _FIGHT_STATS}


# --- Battle-screen status line ------------------------------------------------------------------
# Every combatant's embed field gets a short status block under its HP/Chips: stuns, timed buffs and
# DoT/HoT with turns left, a pending Guard, and net stat changes for this fight. Names and emoji
# come from the admin-editable Stat Labels (dungeon.stat_label/stat_emoji) -- the same reflavor that
# renames the stats themselves renames these. One status per line: inline embed fields are narrow.

_STATUS_STAT_KEYS = (  # (entity attr, stat-label key, debuff attr or None)
    ("atk", "atk", "atk_debuff"),
    ("def_", "def", "def_debuff"),
    ("spatk", "spatk", "spatk_debuff"),
    ("speed", "speed", "speed_debuff"),
    ("max_hp", "hp", None),
)
STATUS_LINE_CAP = 6  # most status lines one combatant shows before collapsing the rest into "+N more"


def _status_text(entity) -> str:
    """The status block for one combatant (solo player, party member, duelist or monster), or ""
    when nothing's active. Turn counts are the entity's own turns left, matching how
    _tick_timed_effects counts them down."""
    L, E = dungeon.stat_label, dungeon.stat_emoji
    lines: list[str] = []
    timed = {e["type"]: e for e in entity.timed_effects}
    for key in ("stun", "sap"):
        if key in timed:
            lines.append(f"{E(key)} {L(key)} ({timed[key]['remaining']})")
    if getattr(entity, "goaded", False) or getattr(entity, "attack_only", False):
        lines.append(f"{E('goaded')} {L('goaded')}: Attack only")
    for buff, stat in (("dodge_buff", "dodge"), ("resist_buff", "resist")):
        if buff in timed:
            lines.append(f"{E(stat)} {L(stat)} +{round(timed[buff]['value'] * 100)}% ({timed[buff]['remaining']})")
    if "dot" in timed:
        lines.append(f"{E('dot')} {L('dot')} {round(timed['dot']['value'])}/turn ({timed['dot']['remaining']})")
    if "hot" in timed:
        lines.append(f"{E('hot')} {L('hot')} {round(timed['hot']['value'] * 100)}%/turn ({timed['hot']['remaining']})")
    if entity.guard_charge is not None:
        lines.append(f"{E('guard')} {L('guard')}: next hit -{round((1 - entity.guard_charge) * 100)}%")
    charge = getattr(entity, "charge", None)
    if charge:
        if charge["kind"] == "charge" and charge["max_stacks"] > 1:
            meter = "▰" * charge["stacks"] + "▱" * (charge["max_stacks"] - charge["stacks"])
            lines.append(f"{E('charge')} {L('charge')} ×{charge['mult']:g} {meter}")
        else:
            lines.append(f"{E('charge')} {L('charge')} ×{charge['mult']:g}")
    for meter, points in getattr(entity, "meters", {}).items():
        if points:
            lines.append(f"{E(meter)} {L(meter)} {points}/{_meter_max(entity, meter)}")
    if getattr(entity, "barrier", 0):
        lines.append(f"{E('barrier')} {L('barrier')} {entity.barrier}")
    if "counter" in timed:
        lines.append(f"{E('counter')} {L('counter')} {round(timed['counter']['value'] * 100)}% ({timed['counter']['remaining']})")
    if "workmans_comp" in timed:
        pay = timed["workmans_comp"]
        lines.append(f"{E('workmans_comp')} {L('workmans_comp')} +{pay['value']:g}/hit, {pay['hits_left']} left")
    protector = getattr(entity, "protector", None)
    if protector is not None:
        lines.append(f"{E('covered')} {L('covered')} {getattr(protector, 'player_name', 'an ally')}")
    if getattr(entity, "tab", 0):
        lines.append(f"{E('tab')} {L('tab')}: {entity.tab} owed")
    if getattr(entity, "corner", None):
        lines.append(f"{E('corner')} {L('corner')}")
    if getattr(entity, "plate", 0):
        lines.append(f"{E('plate')} {L('plate')} {entity.plate}/{entity.max_hp}")
    for uid, count in getattr(entity, "tells", {}).items():
        if count:
            who = getattr(entity, "tell_names", {}).get(uid)
            lines.append(f"{E('tells')} {L('tells')} " + "●" * count + (f" ({who})" if who else ""))
    contract = getattr(entity, "contract", None)
    if contract:
        lines.append(f"{E('contract')} {L('contract')} +{round(contract['bonus'] * 100)}% ({contract['name']})")
    if "charm" in timed:
        lines.append(f"{E('charm')} {L('charm')} ({timed['charm']['remaining']})")
    if getattr(entity, "pot", 0):
        lines.append(f"{E('pot')} {L('pot')} +{entity.pot:g}")
    if "hook" in timed:
        lines.append(f"{E('hook')} {L('hook')} {round(timed['hook']['value'] * 100)}% ({timed['hook']['remaining']})")
    if "hex" in timed:
        lines.append(f"{E('hex')} {L('hex')}: {timed['hex'].get('stored', 0)} stored ({timed['hex']['remaining']})")
    # Net stat changes share ONE compact line (emoji + signed number, e.g. "✨+7 🛡️-5") -- a fight
    # with several buffs/debuffs would otherwise push everything else past STATUS_LINE_CAP.
    base = getattr(entity, "base_stats", None) or {}
    changes = []
    for attr, key, debuff_attr in _STATUS_STAT_KEYS:
        current = getattr(entity, attr)
        delta = (current - base.get(attr, current)) - (getattr(entity, debuff_attr) if debuff_attr else 0)
        if delta:
            changes.append(f"{E(key) or L(key)}{delta:+d}")
    if changes:
        lines.append(" ".join(changes))
    if len(lines) > STATUS_LINE_CAP:
        lines = lines[:STATUS_LINE_CAP - 1] + [f"+{len(lines) - STATUS_LINE_CAP + 1} more"]
    return "\n".join(lines)


def _with_status(value: str, entity) -> str:
    """An embed field value with `entity`'s status block appended, if it has one."""
    status = _status_text(entity)
    return f"{value}\n{status}" if status else value


def _reset_fight_stats(player) -> None:
    """Buffs and debuffs last one fight: called on every room change (solo _goto_room, party
    _enter_room), this puts a player's stats back to their delve-start values (plus any level-ups
    since, see _award_kill) and drops every debuff, timed effect and pending guard. Before this,
    nothing ever reset them, so a "rest of the fight" buff (and a gear on_use buff, once per fight)
    actually stacked for the whole delve."""
    for stat, value in player.base_stats.items():
        setattr(player, stat, value)
    player.hp = min(player.hp, player.max_hp)
    player.atk_debuff = player.def_debuff = player.spatk_debuff = player.speed_debuff = 0
    player.timed_effects = []
    player.guard_charge = None
    player.charge = None
    player.meters = {}
    player.barrier = 0
    player.protector = None
    player.intercepting = None
    player.corner = None
    player.corner_spent = False
    player.plate = 0
    player.pot = 0.0


class DelveSession:
    def __init__(
        self, guild_id: int, user_id: int, character: dict, equipped: dict[str, str], delve: dict,
        housing_stat_bonuses: dict | None = None, all_in_tier: int = 0,
    ):
        self.guild_id = guild_id
        self.user_id = user_id
        # 0 for a normal run, otherwise the All In tier every monster spawn and gear drop scales to.
        self.all_in_tier = all_in_tier
        self.main_class = character["main_class"]
        self.subclass = character["subclass"]
        self.level = character["level"]
        self.equipped = equipped
        effective = dungeon.compute_effective_stats(character, equipped, housing_stat_bonuses)
        self.max_hp = effective["hp"]
        self.atk = effective["atk"]
        self.def_ = effective["def"]
        self.spatk = effective["spatk"]
        self.speed = effective["speed"]
        # Symmetric to MonsterInstance's own debuff/timed_effects fields -- a player never had a
        # debuff before (only a monster's def_debuff existed), needed now that a monster's own
        # skill can weaken the player, same full parity as the buff side already had.
        self.atk_debuff = self.def_debuff = self.spatk_debuff = self.speed_debuff = 0
        self.base_stats = _stat_snapshot(self)  # restored at every room change, see _reset_fight_stats
        self.timed_effects: list[dict] = []
        # Turn-order scheduling state -- see MonsterInstance's own fields for what these mean;
        # reset at the same points Chips/used_item_effects already reset.
        self.turn_clock = 0.0
        self.guard_charge: float | None = None
        self.charge: dict | None = None  # class resource, see _effect_charge/_effect_overload
        self.meters: dict[str, int] = {}  # class resources (Hype, Grudge...), see _gain_meter
        self.barrier = 0  # absorbs damage before HP, see _consume_guard_charge/_add_barrier
        self.protector = None  # an ally intercepting this one's next hit, see _effect_intercept
        self.corner: float | None = None  # In Your Corner's revive fraction, see _try_corner
        self.corner_spent = False
        self.plate = 0  # the Chaplain's Collection Plate, see _fill_plate
        self.pot = 0.0  # the Mastermind's Pot, see _effect_pot_add
        # Rogue marks living ON this combatant, keyed by the rogue's user_id: Tells (count) and a
        # Contract (owner id + bonus so far). Only ever set on monsters in practice.
        self.tells: dict[int, int] = {}
        self.tell_names: dict[int, str] = {}
        self.contract: dict | None = None
        # Equipped item ids whose on_use effect has already been cast this fight -- reset
        # alongside chips at every combat-room entry (see _goto_room), same "once per fight"
        # reset point.
        self.used_item_effects: set[str] = set()
        self.loot_mult = dungeon.subclass_entry(self.subclass)["loot_mult"]
        self.display_name = dungeon.display_name(self.main_class, self.subclass)
        # Level-1 skill is guaranteed to exist for every build (validated at import time in
        # dungeon.py) and is always sorted first, so unlocked_skills is never empty.
        self.unlocked_skills = dungeon.unlocked_skills(self.main_class, self.subclass, self.level)

        # Which delve this session is running -- a graph of rooms addressed by id (not a flat
        # sequence), see dungeon.DELVES/dungeon.rooms_by_id. current_room_id/rooms_visited replace
        # the old room_index/len(rooms) -- a branching graph has no single well-defined "room N of
        # Y" the way a flat list did (different forks can have different lengths, and a room can
        # even be revisited via a dead-end self-loop), so rooms_visited just counts transitions.
        self.delve = delve
        self.rooms_by_id = dungeon.rooms_by_id(delve)
        self.current_room_id = delve["start_room"]
        self.rooms_visited = 1

        # Starts wherever the character's last delve left off (db.set_current_hp), clamped to the
        # current max in case max_hp grew since -- HP no longer auto-refills to full just from
        # starting a fresh delve, only !rest or an in-combat heal raises it.
        self.hp = min(character["current_hp"], self.max_hp)
        self.loot_total = 0

        # monsters/current_target_slot/chips are combat-room-only state -- empty/0 if the start
        # room happens to be a non-combat "choice" room instead (see dungeon.py's room shape).
        # _goto_room (re)populates these on every transition into a combat room. max_chips is
        # derived live from main_class/subclass (dungeon.compute_stats), not persisted -- a
        # fight's Chips pool refills to max at the start of every fight, same reset points the old
        # once-per-fight ability_used flag used.
        start_room = self.rooms_by_id[self.current_room_id]
        self.monsters: list[MonsterInstance] = []
        self.group_next_override: str | None = None
        if start_room["type"] == "combat":
            self.monsters, self.group_next_override = _roll_monster_instances(
                start_room, self.equipped.values(), self.all_in_tier, self.delve, players=[self],
            )
        self.current_target_slot = 0
        self.max_chips = dungeon.compute_stats(self.main_class, self.subclass)["chips"]
        self.chips = self.max_chips

        self.message: discord.Message | None = None
        # Which view is currently the "live" one attached to `message` -- lets a stale view's
        # on_timeout (from a room/fight the player has already moved past) recognize it's been
        # superseded and no-op, since there's no single coroutine blocking on each view in turn
        # here (unlike blackjack's play_round) to guarantee ordering.
        self.current_view: discord.ui.View | None = None

    def all_user_ids(self) -> list[int]:
        return [self.user_id]

    def living_monsters(self) -> list[MonsterInstance]:
        return [m for m in self.monsters if m.hp > 0]

    def current_target(self) -> MonsterInstance | None:
        """Self-healing lookup rather than a maintained pointer -- if current_target_slot doesn't
        resolve to a still-living monster (it died, or was never set for this group), falls back to
        the first living monster and updates current_target_slot to match. This is the entire
        mechanism behind "target auto-swaps once the current one dies" -- no explicit swap code is
        needed anywhere a monster gets killed. Returns None only once the whole group is dead, which
        callers never actually observe -- the room clears the moment living_monsters() empties."""
        living = self.living_monsters()
        if not living:
            return None
        for m in living:
            if m.slot == self.current_target_slot:
                return m
        self.current_target_slot = living[0].slot
        return living[0]


# --- Party delves -------------------------------------------------------------------------------
# A party lets other players join a delve before it starts, at no energy cost to them -- only the
# leader (whoever ran !delve) spends the charge, and only once they actually confirm Start Delve.
# Combat then resolves in full rounds: every living member acts once (in join order) before the
# monster gets its single counter-attack, rather than solo's "monster hits back after every
# action." See PARTY_LOBBY_TIMEOUT/PARTY_ACTION_TIMEOUT below and PartyLobby/PartyDelveSession.

# One (embed emoji, card border RGB) pair per party member, in join order -- the RGB values match
# Discord's own rendering of each dot emoji so the embed and the turn-order card read as the same
# color. A raid bigger than this list wraps around (see PartyMember.marker).
MEMBER_COLORS = [
    ("🔴", (221, 46, 68)),
    ("🔵", (85, 172, 238)),
    ("🟢", (120, 177, 89)),
    ("🟡", (253, 203, 88)),
    ("🟣", (170, 142, 214)),
    ("🟠", (244, 144, 12)),
    ("🟤", (193, 105, 79)),
    ("⚪", (230, 231, 232)),
]

PARTY_SIZE_CAP = 4  # default lobby cap (see _party_size_cap) -- a delve's own max_party_size overrides this, e.g. for a raid
PARTY_LOBBY_TIMEOUT = 300  # 5 minutes to gather a party -- longer than DelvePickerView's 120s since it needs multiple humans, not just one player picking a dropdown
PARTY_ACTION_TIMEOUT = 150  # 2.5 minutes -- solo's 20-minute DELVE_ACTION_TIMEOUT only ever blocks the one player waiting on themselves; a party turn blocks everyone else too, so it has to be much tighter
ROULETTE_WEDGES = 6  # dungeon.py's "roulette" room type -- fixed rather than per-room-configurable, so RouletteView's button layout never has to vary


class PartyMember:
    """One party delve participant -- the same per-user combat fields DelveSession carries for a
    solo player (hp/max_hp/atk/def_/loot_total/...), just pulled onto their own object, since a
    party's monster group state (each MonsterInstance's hp/def_debuff) is shared across members
    rather than living on each one individually (see PartyDelveSession, which owns that shared
    state instead)."""

    def __init__(
        self, guild_id: int, user_id: int, player_name: str, character: dict, equipped: dict[str, str],
        is_leader: bool, housing_stat_bonuses: dict | None = None, effective_level: int | None = None,
    ):
        self.guild_id = guild_id
        self.user_id = user_id
        self.player_name = player_name  # snapshot of interaction.user.display_name at join time
        self.main_class = character["main_class"]
        self.subclass = character["subclass"]
        # `effective_level` is a duel-only override (see DuelChallengeView.accept_button) so both
        # duelists' stats/skills are computed at the SAME level regardless of their real levels --
        # PvE callers never pass it, so self.level == character["level"] exactly as before there.
        self.level = effective_level if effective_level is not None else character["level"]
        self.equipped = equipped
        stats_source = (
            dungeon.compute_stats_at_level(self.main_class, self.subclass, self.level)
            if effective_level is not None else character
        )
        effective = dungeon.compute_effective_stats(stats_source, equipped, housing_stat_bonuses)
        self.max_hp = effective["hp"]
        self.atk = effective["atk"]
        self.def_ = effective["def"]
        self.spatk = effective["spatk"]
        self.speed = effective["speed"]
        self.atk_debuff = self.def_debuff = self.spatk_debuff = self.speed_debuff = 0
        self.base_stats = _stat_snapshot(self)  # restored at every room change, see _reset_fight_stats
        self.timed_effects: list[dict] = []
        self.turn_clock = 0.0
        self.guard_charge: float | None = None
        self.charge: dict | None = None  # class resource, see _effect_charge/_effect_overload
        self.meters: dict[str, int] = {}  # class resources (Hype, Grudge...), see _gain_meter
        self.barrier = 0  # absorbs damage before HP, see _consume_guard_charge/_add_barrier
        self.protector = None  # an ally intercepting this one's next hit, see _effect_intercept
        self.corner: float | None = None  # In Your Corner's revive fraction, see _try_corner
        self.corner_spent = False
        self.plate = 0  # the Chaplain's Collection Plate, see _fill_plate
        self.pot = 0.0  # the Mastermind's Pot, see _effect_pot_add
        # Rogue marks living ON this combatant, keyed by the rogue's user_id: Tells (count) and a
        # Contract (owner id + bonus so far). Only ever set on monsters in practice.
        self.tells: dict[int, int] = {}
        self.tell_names: dict[int, str] = {}
        self.contract: dict | None = None
        self.used_item_effects: set[str] = set()
        # Same "start wherever the last delve left off" rule as DelveSession -- see its own hp
        # comment for why.
        self.hp = min(character["current_hp"], self.max_hp)
        self.was_low_hp = False  # duel-only comeback-achievement tracking, see _resolve_duel_turn
        # Duel-only Goaded state (a taunt in PvP, see _goad/_begin_duel_turn): `goaded` = their next
        # turn is Attack only, `attack_only` = this turn is, `goad_immune` = can't be Goaded right now.
        self.goaded = self.attack_only = self.goad_immune = False
        self.lost_last_turn = False  # duel-only: a stun/charm can't take two turns in a row, see _duel_turn_skip_line
        self.loot_mult = dungeon.subclass_entry(self.subclass)["loot_mult"]
        self.build_name = dungeon.display_name(self.main_class, self.subclass)
        self.unlocked_skills = dungeon.unlocked_skills(self.main_class, self.subclass, self.level)
        self.is_leader = is_leader
        self.max_chips = dungeon.compute_stats(self.main_class, self.subclass)["chips"]
        self.chips = self.max_chips
        self.knocked_out = False
        self.loot_total = 0
        # Battle-screen identity (see _player_card): the member's Discord avatar bytes, fetched once
        # when the party/duel starts (_fetch_avatars -- None if that failed, the card just falls
        # back to its plain face), and their index into MEMBER_COLORS, assigned in join order.
        self.avatar: bytes | None = None
        self.color_index: int | None = None

    @property
    def label(self) -> str:
        return f"{self.player_name} ({self.build_name})"

    @property
    def marker(self) -> str:
        """The colored dot in front of this member's name in the embed -- same color as their
        turn-order card's border. Empty if no color was assigned."""
        return MEMBER_COLORS[self.color_index % len(MEMBER_COLORS)][0] if self.color_index is not None else ""

    @property
    def color_rgb(self) -> tuple[int, int, int] | None:
        return MEMBER_COLORS[self.color_index % len(MEMBER_COLORS)][1] if self.color_index is not None else None


AVATAR_FETCH_TIMEOUT = 5  # seconds per avatar -- a slow CDN must never hold up a party's first turn


async def _fetch_avatar(guild: discord.Guild | None, user_id: int) -> bytes | None:
    """One member's Discord avatar as small PNG/GIF bytes for their turn-order card, or None on any
    failure (no guild, member left, CDN error, timeout) -- the card then just shows its plain face."""
    if guild is None:
        return None
    try:
        member = guild.get_member(user_id) or await guild.fetch_member(user_id)
        asset = member.display_avatar.replace(size=64, static_format="png")
        return await asyncio.wait_for(asset.read(), AVATAR_FETCH_TIMEOUT)
    except Exception:
        return None


async def _setup_member_identity(guild: discord.Guild | None, members: list["PartyMember"]) -> None:
    """Gives each party/duel member their battle-screen identity once, at start: a color from
    MEMBER_COLORS in join order, and their avatar (all fetched concurrently). Never raises."""
    avatars = await asyncio.gather(*(_fetch_avatar(guild, m.user_id) for m in members))
    for i, (member, avatar) in enumerate(zip(members, avatars)):
        member.color_index = i
        member.avatar = avatar


class PartyLobby:
    """Pre-combat party-forming state, shown after the leader picks "Start Party" from
    DelveModeChoiceView. Deliberately a separate class from PartyDelveSession (rather than a
    started flag on one combined class) so combat-only fields (monster, turn_clock, ...) never
    exist in a half-initialized state during the join phase."""

    def __init__(
        self, guild_id: int, leader_id: int, leader_name: str, leader_character: dict, delve: dict,
        all_in_tier: int = 0,
    ):
        self.guild_id = guild_id
        self.leader_id = leader_id
        self.all_in_tier = all_in_tier
        self.leader_character = leader_character
        self.delve = delve
        self.member_ids: list[int] = [leader_id]  # join order, leader always first
        self.member_names: dict[int, str] = {leader_id: leader_name}
        self.message: discord.Message | None = None
        self.current_view: discord.ui.View | None = None

    def all_user_ids(self) -> list[int]:
        return list(self.member_ids)


class PartyDelveSession:
    """Combat state for a party delve, built the moment the leader clicks Start Delve. members[0]
    is always the leader; turn order otherwise follows join order."""

    def __init__(self, guild_id: int, delve: dict, members: list[PartyMember], all_in_tier: int = 0):
        self.guild_id = guild_id
        self.delve = delve
        self.all_in_tier = all_in_tier  # see DelveSession.all_in_tier
        self.rooms_by_id = dungeon.rooms_by_id(delve)
        self.members = members
        self.members_by_id = {m.user_id: m for m in members}
        self.monsters: list[MonsterInstance] = []
        self.group_next_override: str | None = None
        # user_id -> the slot that member is currently targeting -- per-member rather than one
        # session-wide field, since each party member picks their own target independently. See
        # target_for's self-healing fallback, same idea as solo DelveSession.current_target.
        self.member_target_slots: dict[int, int] = {}
        # user_id -> the user_id of the living ally that member's own ally-shaped, non-aoe effects
        # (heal, buffs, cleanse, ...) currently resolve against -- defaults to the member themselves
        # (self-cast, the only option before this existed). See ally_target_for's self-healing
        # fallback, same "per-member independent choice" shape as member_target_slots above.
        self.member_ally_target_ids: dict[int, int] = {}
        self.rooms_visited = 1
        self._enter_room(delve["start_room"])

        self.message: discord.Message | None = None
        self.ping_message: discord.Message | None = None  # the standalone "your turn" mention for
        # whichever member is currently up -- tracked separately from self.message so
        # _send_party_update can delete the previous turn's tag before dropping a new one.
        self.current_view: discord.ui.View | None = None

    def living_members(self) -> list[PartyMember]:
        return [m for m in self.members if not m.knocked_out]

    def all_user_ids(self) -> list[int]:
        return [m.user_id for m in self.members]

    def living_monsters(self) -> list[MonsterInstance]:
        return [m for m in self.monsters if m.hp > 0]

    def target_for(self, member: PartyMember) -> MonsterInstance | None:
        """Party sibling of solo DelveSession.current_target -- self-healing per-member lookup, not
        a maintained pointer. Falls back to (and records) the first living monster if this member's
        stored slot no longer resolves to one, which is the entire "auto-swap once the current
        target dies" mechanism."""
        living = self.living_monsters()
        if not living:
            return None
        slot = self.member_target_slots.get(member.user_id)
        for m in living:
            if m.slot == slot:
                return m
        self.member_target_slots[member.user_id] = living[0].slot
        return living[0]

    def ally_target_for(self, member: PartyMember) -> PartyMember:
        """Ally sibling of target_for -- self-healing per-member lookup for which living ally
        `member`'s own ally-shaped, non-aoe effects currently resolve against. Falls back to (and
        records) `member` themselves -- the pre-existing self-cast-only behavior -- if nothing was
        ever chosen, or the previously-chosen ally is no longer living (knocked out, or this is a
        fresh fight -- see _enter_room's reset)."""
        living = self.living_members()
        target_id = self.member_ally_target_ids.get(member.user_id, member.user_id)
        for m in living:
            if m.user_id == target_id:
                return m
        self.member_ally_target_ids[member.user_id] = member.user_id
        return member

    def _enter_room(self, room_id: str):
        """Moves into room_id -- rolls a fresh monster group (recording its own optional "next"
        override in group_next_override, same story as solo's DelveSession) and resets each
        member's turn_clock if it's a combat room (called on session init and on Push Deeper), or
        clears combat state if not. Each monster's HP is scaled by however many members are alive
        RIGHT NOW
        (party_hp_multiplier), not the party's original size, so a roster thinned by earlier
        knockouts faces a fight scaled to its current strength; the multiplier applies per monster,
        not again on top of a group's already-higher aggregate danger from every monster getting
        its own turn in the CTB schedule (see _advance_party_turns). The rolled group's own
        optional "party_extra_monster" (dungeon.py's module docstring, "combat" room shape) adds
        one more monster instance -- at the SAME hp multiplier as everyone else in the group, not
        exempt from it -- only once living_count clears dungeon.PARTY_EXTRA_MONSTER_MIN_SIZE;
        solo's own _roll_monster_instances has no equivalent, by design (see that constant's own
        comment). Doesn't touch rooms_visited -- callers bump that themselves, since __init__'s
        first call shouldn't double-count the starting room."""
        self.current_room_id = room_id
        room = self.rooms_by_id[room_id]
        self.member_target_slots = {}
        for m in self.members:
            _reset_fight_stats(m)
        self.member_ally_target_ids = {}
        if room["type"] == "combat":
            living_count = len(self.living_members())
            mult = dungeon.party_hp_multiplier(living_count)
            power = all_in.party_monster_mult(living_count) if self.all_in_tier else 1.0
            # Precomputed once per member, not per monster -- a member's constant-trigger taunt/
            # lower_threat gear doesn't depend on which monster it's seeding, just summed across
            # whatever they have equipped right now (dungeon.constant_threat_bonus). This is what
            # makes "constant" taunt/lower_threat mean "start every fight this far up/down the
            # threat table" instead of a one-time in-fight application.
            member_threat_bonuses = {
                m.user_id: sum(
                    dungeon.constant_threat_bonus(dungeon.EQUIPMENT[iid]) for iid in m.equipped.values()
                )
                for m in self.members
            }
            # Union of every living member's own equipped items -- a vs_monster_debuff lands
            # against a matching monster regardless of which member is wearing it, same "the whole
            # party benefits" idea member_threat_bonuses already applies per-member for taunt/
            # lower_threat (see _apply_vs_monster_debuffs' own docstring for the solo equivalent).
            party_equipped_ids = [iid for m in self.members for iid in m.equipped.values()]
            group = dungeon.pick_monster_group(room)
            self.group_next_override = group.get("next")
            party_extras = []
            extra_monster_id = group.get("party_extra_monster")
            if extra_monster_id and living_count >= dungeon.PARTY_EXTRA_MONSTER_MIN_SIZE:
                party_extras.append(dungeon.MONSTERS[extra_monster_id])
            spawn_monsters = _all_in_spawn(
                self.delve, room, group["monsters"], self.all_in_tier, party_extras, self.living_members(),
            )
            self.monsters = []
            for slot, monster in enumerate(spawn_monsters):
                instance = MonsterInstance(monster, slot)
                instance.max_hp = round(monster["hp"] * mult * power)
                instance.hp = instance.max_hp
                instance.atk = round(instance.atk * power)
                instance.spatk = round(instance.spatk * power)
                for user_id, bonus in member_threat_bonuses.items():
                    if bonus:
                        instance.threat[user_id] = bonus
                _apply_vs_monster_debuffs(instance, party_equipped_ids)
                self.monsters.append(instance)
            _finalize_monster_group(self.monsters)
            for m in self.members:
                m.used_item_effects = set()
                m.turn_clock = 0.0  # fresh fight -- chips are delve-scoped, not reset here (see __init__)
        else:
            self.monsters = []
            self.group_next_override = None


def _room_background_path(delve: dict, room: dict) -> str | None:
    """A room's own background_path if it set one, else the delve's top-level default -- lets
    different rooms in the same delve look different without requiring every room to set one."""
    return room.get("background_path") or delve.get("background_path")


# Card-strip flavor for dungeon_render.render_room's turn_order param -- see dungeon.preview_next_turns
# for the schedule these visualize. TURN_ORDER_PREVIEW_COUNT of 8 comfortably fits the fixed card
# width dungeon_render.py sizes itself for (up to 10).
TURN_ORDER_PREVIEW_COUNT = 8


def _player_card(name: str, main_class: str, subclass: str, member: "PartyMember | None" = None) -> dict:
    """A player/party-member's card descriptor -- the rank letter (A/K/Q/J) and suit symbol (♠♥♦♣)
    that already name every build, plus the player's name under the card. A party/duel `member`
    also contributes their Discord avatar (fetched once at party start, see _fetch_avatars) and
    their assigned color, the same color as the dot in front of their name in the embed -- that
    pairing is what tells same-build party members apart at a glance."""
    card = {
        "kind": "player",
        "rank": dungeon.CLASSES[main_class]["rank"],
        "suit": dungeon.subclass_entry(subclass)["symbol"],
        "name": name or "?",
    }
    if member is not None:
        card["avatar"] = member.avatar
        card["color"] = member.color_rgb
    return card


def _monster_card(instance: "MonsterInstance") -> dict:
    """A monster's card descriptor -- its own sprite (or authored card_icon_path) as the card art,
    its A/B/C tag when it shares the fight, and its shape/color as the no-art fallback."""
    monster = instance.monster
    return {
        "kind": "monster",
        "shape": monster["shape"],
        "color": monster["color"],
        "name": monster.get("name") or "?",
        "sprite_path": monster.get("sprite_path"),
        "sprite_overlay": monster.get("sprite_overlay", False),
        "card_icon_path": monster.get("card_icon_path"),
        "tag": instance.tag,
    }


def _scene_tags(living: list["MonsterInstance"]) -> list[str | None]:
    """render_room's `tags` param -- each living monster's A/B/C plate, parallel to the monster
    list it's handed."""
    return [m.tag for m in living]


def _combat_intro_text(room: dict, monsters: list[dict]) -> str:
    """The description shown the moment a combat room is entered -- the room's own optional
    "prompt" (introducing the room itself, dungeon.py's module docstring) first, then every rolled
    monster's own flavor text, deduplicated by monster id (first-appearance order) so a group with
    multiples of the same monster (e.g. two Belly Gnomes) only introduces that monster once, not
    once per instance. Only ever used at room-entry (_build_room_display/_build_party_room_display);
    a later combat-turn embed reuses _combat_embed/_party_combat_embed with the fight's actual log
    lines instead, so a room's intro is shown exactly once per visit, not repeated on every attack.
    Room prompt has to come first and monster flavor second, in this same description block --
    Discord always renders an embed's fields below its description, so a room prompt stashed in a
    field (as it once was, see _apply_room_header) can never appear before description text no
    matter what order it's added in."""
    seen = set()
    unique = []
    for m in monsters:
        if m["id"] not in seen:
            seen.add(m["id"])
            unique.append(m)
    parts = [f"*{room['prompt']}*"] if room.get("prompt") else []
    parts.extend(f"*{m['flavor']}*" for m in unique)
    return "\n\n".join(parts)


def _solo_turn_order_cards(session: DelveSession) -> list[dict]:
    living = session.living_monsters()
    combatants = [{"id": None, "speed": max(0, session.speed - session.speed_debuff), "clock": session.turn_clock}]
    combatants += [
        {"id": m.slot, "speed": max(0, m.speed - m.speed_debuff), "clock": m.turn_clock} for m in living
    ]
    monsters_by_slot = {m.slot: m for m in living}
    order = dungeon.preview_next_turns(combatants, TURN_ORDER_PREVIEW_COUNT)
    return [
        _player_card(session.display_name, session.main_class, session.subclass)
        if cid is None else _monster_card(monsters_by_slot[cid])
        for cid in order
    ]


def _apply_room_header(embed: discord.Embed, room: dict, all_in_tier: int = 0) -> None:
    """Stamps a combat embed with which room this fight is in -- just the room id, in the footer,
    on every _combat_embed/_party_combat_embed rebuild. Does NOT also repeat the room's own
    "prompt" here: that's shown once, up top, by _combat_intro_text at room-entry (ahead of monster
    flavor, in the same description block -- an embed field can't be positioned above the
    description, so stashing the prompt in a field here would either duplicate it on entry or
    require suppressing it there, and either way it'd render below monster flavor instead of
    before it). The prompt scrolling out of the log after the first action (same as monster flavor
    already does) is the accepted tradeoff for that ordering. An All In run also names its tier
    here, so it's on screen for the whole fight."""
    tier_suffix = f" · ♠️ All In {all_in_tier}" if all_in_tier else ""
    embed.set_footer(text=f"📍 {room['id']}{tier_suffix}")


def _room_image_file(render_result: tuple, basename: str = "room") -> tuple[discord.File, str]:
    """Wraps a dungeon_render.render_room result (buf, ext) into a discord.File + its
    attachment:// URL. `ext` is "gif" when the room's own background was an animated GIF
    (render_room composites every frame and re-encodes the whole thing as a GIF) or "png"
    otherwise -- the filename has to actually match what's in `buf`, or Discord renders it as a
    broken attachment."""
    buf, ext = render_result
    filename = f"{basename}.{ext}"
    return discord.File(buf, filename=filename), f"attachment://{filename}"


def _attack_animation(living: list["MonsterInstance"], attack_slot: int | None) -> dict | None:
    """Resolves a MonsterInstance's own combat `slot` (stable across a monster group even as
    earlier slots die and drop out of `living`) to the positional index dungeon_render.render_room
    actually needs -- render_room only ever sees the plain monster dicts it's handed, in whatever
    order `living` iterates them, with no idea slots exist. Returns None (no animation) if
    `attack_slot` wasn't given, or if that monster is no longer among the living by render time --
    the latter shouldn't happen in practice (see _advance_solo_turns' own docstring) but a vanished
    attacker just silently skipping its animation is a far better failure mode than a crash."""
    if attack_slot is None:
        return None
    idx = next((i for i, m in enumerate(living) if m.slot == attack_slot), None)
    return {"index": idx, "kind": "tackle"} if idx is not None else None


async def _combat_embed(
    session: DelveSession, log_text: str, fight_intro: bool = False, attack_slot: int | None = None,
) -> tuple[discord.Embed, discord.File]:
    living = session.living_monsters()
    title = f"🗡️ {living[0].monster['name']}" if len(living) == 1 else "🗡️ Combat"
    if session.all_in_tier:
        title = f"♠️ All In {session.all_in_tier} · {title}"
    embed = discord.Embed(title=title, description=log_text, color=discord.Color.dark_red())
    room = session.rooms_by_id[session.current_room_id]
    _apply_room_header(embed, room, session.all_in_tier)
    embed.add_field(
        name=f"{session.display_name} (You)",
        value=_with_status(
            f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(session.hp, 0)}/{session.max_hp}\n🪙 Chips {session.chips}/{session.max_chips}",
            session,
        ),
        inline=True,
    )
    target_slot = session.current_target().slot if living else None
    for m in living:
        marker = " ⬅️ target" if len(living) > 1 and m.slot == target_slot else ""
        embed.add_field(name=m.name, value=_with_status(f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(m.hp, 0)}/{m.max_hp}{marker}", m), inline=True)
    attack = _attack_animation(living, attack_slot)
    render_result = await asyncio.to_thread(
        dungeon_render.render_room, session.rooms_visited, [m.monster for m in living],
        _room_background_path(session.delve, room), turn_order=_solo_turn_order_cards(session),
        fight_intro=fight_intro, attack=attack, tags=_scene_tags(living),
    )
    file, image_url = _room_image_file(render_result)
    embed.set_image(url=image_url)
    return embed, file


# --- Choice rooms -------------------------------------------------------------------------------
# A non-combat room: flavor text plus a menu of player-chosen actions (dungeon.py's room shape),
# each optionally gated (requires), costed, and/or skill-checked, with its own next-room outcome
# -- this is where a delve actually branches, not on combat rooms (which have at most one `next`).
# See dungeon.py's module docstring for the full action shape.

_CHECK_STAT_ATTRS = {"hp": "max_hp", "atk": "atk", "def": "def_", "spatk": "spatk", "speed": "speed"}


def _stat_value_for_check(actor, stat: str) -> int:
    """The actor's own value for whichever stat a skill check rolls against -- "hp" reads max_hp,
    not current wounded HP, so a check's odds don't depend on unrelated earlier combat damage."""
    return getattr(actor, _CHECK_STAT_ATTRS[stat])


def _party_average_stat(session: "PartyDelveSession", stat: str) -> int:
    """The party's own average `stat` across EVERY member, knocked-out included (session.members,
    not living_members()) -- a raid delve's own check convention (see
    _handle_party_choice_action/_resolve_party_choice_action's party_wide path): a raid-sized check
    rolls against the whole group's build, not just whoever's still standing or whoever got picked
    to attempt it. Rounds to the nearest int since dungeon.roll_check wants a plain stat value, the
    same rounding dungeon_view already does elsewhere for an averaged/derived stat."""
    values = [_stat_value_for_check(m, stat) for m in session.members]
    return round(sum(values) / len(values))


def _core_stat_line(stats: dict) -> str:
    """HP/ATK/DEF/Magic/Speed/Chips as one player-facing line, label AND emoji pulled from
    dungeon.stat_label/stat_emoji so a reflavor via the admin panel's Stat Labels page needs no
    code change -- the one place this exact six-stat summary is formatted, reused by every
    character-sheet/preview embed instead of each hardcoding its own "SpAtk"/"SpDef" strings. Only
    safe at full embed width (inline=False/description, every real call site) -- see
    bot._character_sheet_stats for why a narrow inline field needs one stat per line instead."""
    L, E = dungeon.stat_label, dungeon.stat_emoji
    return (
        f"{E('hp')} {L('hp')} {stats['hp']} / {E('atk')} {L('atk')} {stats['atk']} / "
        f"{E('def')} {L('def')} {stats['def']} / {E('spatk')} {L('spatk')} {stats['spatk']} / "
        f"{E('speed')} {L('speed')} {stats['speed']} / {E('chips')} {L('chips')} {stats['chips']}"
    )


def _dodge_resist_line(def_stat: int, spatk_stat: int, speed: int) -> str:
    """Dodge%/Resist% as one player-facing line -- Dodge (vs. damage) off DEF, Resist (vs. status
    effects) off Magic/spatk, see _defended_dodge_chance, both through the same dungeon.dodge_chance
    curve."""
    L, E = dungeon.stat_label, dungeon.stat_emoji
    dodge_pct = round(dungeon.dodge_chance(def_stat, speed) * 100)
    resist_pct = round(dungeon.dodge_chance(spatk_stat, speed) * 100)
    return f"{E('dodge')} {L('dodge')} {dodge_pct}% / {E('resist')} {L('resist')} {resist_pct}%"


def _cost_item_registry(item_kind: str) -> dict:
    # "equipment" only ever appears on an outcome, never a cost (see dungeon.ACTION_COST_ITEM_KINDS
    # vs ACTION_OUTCOME_ITEM_KINDS) -- it's here so a reward's name still resolves for the log line.
    return {
        "material": dungeon.MATERIALS, "consumable": dungeon.CONSUMABLES,
        "quest_item": quests.QUEST_ITEMS, "equipment": dungeon.EQUIPMENT,
    }[item_kind]


async def _apply_outcome_rewards(
    guild_id: int, user_id: int, actor, outcome: dict, log_lines: list[str], *, label: str | None = None,
    all_in_tier: int = 0,
) -> None:
    """Applies an outcome's optional currency_delta and item give/take -- hp_delta is handled by
    each caller itself, alongside the knockout/HP-cap logic that differs between solo and party.
    item_qty's sign decides give (positive, db.add_inventory_item) vs. take (negative,
    db.consume_inventory_item -- silently a no-op if they're not holding enough, since this is a
    side-effect of a choice already made, not a gate that can reject the action). `label` is None
    for a solo delve ("You find..."), or a party member's own label for third-person party log
    lines ("Rogue Sam finds...")."""
    subject, s = ("You", "") if label is None else (label, "s")

    currency_delta = outcome.get("currency_delta", 0)
    if currency_delta:
        before = actor.loot_total
        actor.loot_total = max(0, actor.loot_total + currency_delta)
        applied = actor.loot_total - before  # a "take" can be clamped short if loot_total's this low
        if applied:
            currency_name = db.get_currency_name(guild_id)
            verb = ("find" if applied > 0 else "lose") + s
            log_lines.append(f"{subject} {verb} **{abs(applied)}** {currency_name}.")

    item_id = outcome.get("item_id")
    if item_id:
        item_qty = outcome["item_qty"]
        item_name = _cost_item_registry(outcome["item_kind"]).get(item_id, {}).get("name", item_id)
        if outcome["item_kind"] == "equipment":
            # Equipment has its own table rather than the generic inventory, so it can't go through
            # add_inventory_item -- same store-don't-equip call _award_kill uses for a dropped item,
            # leaving the actual swap to !equipment. Loader guarantees a positive qty here.
            if all_in_tier:
                # Every All In copy rolls its own bonuses, so each one is its own item id.
                for _ in range(item_qty):
                    rolled_id = all_in.roll_item_id(item_id, all_in_tier)
                    await asyncio.to_thread(db.store_equipment_item, guild_id, user_id, rolled_id)
                    log_lines.append(
                        f"⚔️ {subject} {'get' + s} **{dungeon.EQUIPMENT[rolled_id]['name']}** "
                        f"(item level {all_in.all_in_level()}), stored in `!equipment`."
                    )
            else:
                await asyncio.to_thread(db.store_equipment_item, guild_id, user_id, item_id, item_qty)
                qty_prefix = f"{item_qty}x " if item_qty > 1 else ""
                log_lines.append(f"⚔️ {subject} {'get' + s} **{qty_prefix}{item_name}**, stored in `!equipment`.")
        elif item_qty > 0:
            await asyncio.to_thread(db.add_inventory_item, guild_id, user_id, item_id, item_qty)
            log_lines.append(f"{subject} {'find' + s} **{item_qty}x {item_name}**.")
        else:
            took = await asyncio.to_thread(db.consume_inventory_item, guild_id, user_id, item_id, abs(item_qty))
            if took:
                log_lines.append(f"{subject} {'lose' + s} **{abs(item_qty)}x {item_name}**.")


async def _award_choice_achievement(
    interaction: discord.Interaction, guild_id: int, user_id: int, display_name: str, outcome: dict,
) -> None:
    """Awards a choice action outcome's optional achievement_kind, if any -- called after the
    interaction's own response has already been sent (edit_message), so this rides in as a
    followup, same ordering _end_duel already uses for its own post-result achievement awards."""
    kind = outcome.get("achievement_kind")
    if kind:
        await achievements.try_award_many(interaction.followup.send, guild_id, user_id, display_name, [kind])


async def _award_room_achievement(send, guild_id: int, room: dict, winners: list[tuple[int, str]]) -> None:
    """A combat room's optional achievement_kind, for every (user_id, display name) who won its
    fight -- a whole party, knocked-out members included, same as a party clear's payout. Call it
    after the room-cleared screen is sent: the award embed is a followup to it."""
    kind = room.get("achievement_kind")
    if not kind:
        return
    for user_id, name in winners:
        await achievements.try_award_many(send, guild_id, user_id, name, [kind])


async def _award_party_choice_achievement(interaction: discord.Interaction, session: PartyDelveSession, outcome: dict) -> None:
    """Party sibling of _award_choice_achievement -- an outcome's achievement_kind (once earned) is
    shared with every party member, not just whoever attempted the check, since the party succeeded
    together."""
    kind = outcome.get("achievement_kind")
    if not kind:
        return
    for member in session.members:
        await achievements.try_award_many(interaction.followup.send, session.guild_id, member.user_id, member.label, [kind])


def _cost_summary(cost: dict | None, currency_name: str) -> str | None:
    if not cost:
        return None
    parts = []
    if cost.get("currency"):
        parts.append(f"{cost['currency']} {currency_name}")
    if cost.get("item_id"):
        item = _cost_item_registry(cost["item_kind"]).get(cost["item_id"], {})
        qty = cost.get("item_qty", 1)
        parts.append(f"{qty}x {item.get('name', cost['item_id'])}")
    return "💰 " + ", ".join(parts)


def _action_summary_lines(action: dict, currency_name: str) -> list[str]:
    """Cost/check info shown on an action's button field, so a player knows what they're
    committing to before clicking it."""
    lines = []
    cost_line = _cost_summary(action.get("cost"), currency_name)
    if cost_line:
        lines.append(cost_line)
    check = action.get("check")
    if check:
        if "chance" in check:
            lines.append(f"🎲 {check['chance']:.0%} chance")
        else:
            lines.append(f"🎲 {dungeon.stat_label(check['stat'])} check (DC {check['dc']})")
    return lines


async def _holdings_line(guild_id: int, user_id: int, room: dict, who: str) -> str | None:
    """"🎒 You have: 7x Arcade Token · 12x Prize Ticket" -- how much of whatever this room's
    actions cost the payer is holding (plus their balance, if anything costs currency), so a shop
    or arcade room shows what you can spend without a trip to !inventory. None for a room with no
    costs at all."""
    cost_items: dict[str, str] = {}  # item_id -> item_kind, in first-seen order
    wants_currency = False
    for action in room["actions"]:
        cost = action.get("cost") or {}
        if cost.get("item_id"):
            cost_items.setdefault(cost["item_id"], cost["item_kind"])
        wants_currency = wants_currency or bool(cost.get("currency"))
    if not cost_items and not wants_currency:
        return None
    parts = []
    if cost_items:
        held = await asyncio.to_thread(db.get_inventory, guild_id, user_id)
        for item_id, kind in cost_items.items():
            name = _cost_item_registry(kind).get(item_id, {}).get("name", item_id)
            parts.append(f"{held.get(item_id, 0)}x {name}")
    if wants_currency:
        balance = await asyncio.to_thread(db.get_balance, guild_id, user_id)
        parts.append(f"{balance} {db.get_currency_name(guild_id)}")
    return f"🎒 **{who}:** " + " · ".join(parts)


# --- Bulk buying ----------------------------------------------------------------------------------
# A "purchase" action (a cost, no check, an item reward, no HP/currency side effect, and it leaves
# you in the same room -- the arcade's prize counter) can be bought several at once: the button
# opens a quantity modal instead, and the action resolves through the normal choice-action path
# with its cost and reward multiplied (_scaled_action), so the spend stays one atomic craft_item.

MAX_BULK_QTY = 99


def _is_bulk_purchase(room: dict, action: dict) -> bool:
    outcome = action.get("on_success") or {}
    return (
        bool(action.get("cost")) and "check" not in action
        and bool(outcome.get("item_id")) and outcome.get("item_qty", 0) > 0
        and not outcome.get("hp_delta") and not outcome.get("currency_delta")
        and outcome.get("next") == room["id"]
    )


async def _max_affordable(guild_id: int, user_id: int, cost: dict) -> int:
    limits = [MAX_BULK_QTY]
    if cost.get("item_id"):
        held = await asyncio.to_thread(db.get_inventory, guild_id, user_id)
        limits.append(held.get(cost["item_id"], 0) // cost.get("item_qty", 1))
    if cost.get("currency"):
        limits.append(await asyncio.to_thread(db.get_balance, guild_id, user_id) // cost["currency"])
    return min(limits)


def _scaled_action(action: dict, qty: int) -> dict:
    cost = dict(action["cost"])
    if cost.get("item_id"):
        cost["item_qty"] = cost.get("item_qty", 1) * qty
    if cost.get("currency"):
        cost["currency"] *= qty
    on_success = {**action["on_success"], "item_qty": action["on_success"]["item_qty"] * qty}
    return {**action, "cost": cost, "on_success": on_success}


# A "repeatable play" (a cost, a check, and BOTH outcomes leave you in the same room -- an arcade
# cabinet) gets the same quantity modal: the action rolls `plays` times in a row, each play paying
# its own cost (_spend_action_cost) and rolling its own check, and the log shows one tally instead
# of `plays` separate screens. Plays after the first stop early if another bad roll could knock
# someone out, so a bulk run never ends a delve the player didn't explicitly risk.


def _is_repeatable_play(room: dict, action: dict) -> bool:
    return (
        bool(action.get("cost")) and "check" in action
        and all((action.get(key) or {}).get("next") == room["id"] for key in ("on_success", "on_fail"))
    )


async def _spend_action_cost(guild_id: int, user_id: int, cost: dict) -> str:
    """Pays one use of an action's cost atomically. Returns db.craft_item's status ("ok" on success)."""
    materials = {cost["item_id"]: cost.get("item_qty", 1)} if cost.get("item_id") else {}
    status, _balance = await asyncio.to_thread(db.craft_item, guild_id, user_id, materials, cost.get("currency", 0))
    return status


def _roll_action_check(check: dict, stat_value: int | None) -> tuple[bool, str]:
    """Rolls a choice action's check -> (success, the roll as display text). `stat_value` is
    ignored for a chance check."""
    if "chance" in check:
        success, rolled = dungeon.roll_chance_check(check["chance"])
        return success, f"rolled **{rolled:.0%}** vs **{check['chance']:.0%}**"
    success, rolled = dungeon.roll_check(stat_value, check["dc"])
    return success, f"rolled **{rolled}** vs DC **{check['dc']}**"


async def _repeat_plays(
    guild_id: int, payer_id: int, action: dict, plays: int, roll_once, hp_targets: list, names: list[str],
    log_lines: list[str],
) -> list[tuple[dict, int]]:
    """Plays a repeatable action `plays` times (the caller has already paid for the first play).
    `roll_once()` -> bool rolls one check; hp_delta lands on every one of `hp_targets` (objects with
    .hp/.max_hp, labelled by the matching `names` entry) after each play. Appends the tally and HP
    lines to log_lines and returns [(outcome, times it happened)] for the caller to pay out --
    rewards are applied once per outcome, scaled by its count (_times_outcome)."""
    on_success, on_fail = action["on_success"], action["on_fail"]
    worst_hit = min(on_success.get("hp_delta", 0), on_fail.get("hp_delta", 0))
    wins = losses = 0
    hp_before = [t.hp for t in hp_targets]
    stop_note = None
    for n in range(plays):
        if n:
            if worst_hit < 0 and any(t.hp + worst_hit <= 0 for t in hp_targets):
                who = "you" if names == ["You"] else "someone"
                stop_note = f"You stop there: one more bad round could knock {who} out."
                break
            if await _spend_action_cost(guild_id, payer_id, action["cost"]) != "ok":
                stop_note = "You stop there: you can't afford another round."
                break
        success = roll_once()
        outcome = on_success if success else on_fail
        wins += success
        losses += not success
        hp_delta = outcome.get("hp_delta", 0)
        if hp_delta:
            for t in hp_targets:
                t.hp = min(t.max_hp, t.hp + hp_delta)

    played = wins + losses
    log_lines.append(f"🎲 **{action['label']}** x{played}: **{wins}** win{'s' * (wins != 1)}, **{losses}** loss{'es' * (losses != 1)}.")
    if stop_note:
        log_lines.append(stop_note)
    for outcome, count in ((on_success, wins), (on_fail, losses)):
        if count and outcome.get("message"):
            log_lines.append(f"({count}x) {outcome['message']}")
    for t, name, before in zip(hp_targets, names, hp_before):
        change = t.hp - before
        if change:
            verb = "recover" if change > 0 else "take"
            if name != "You":
                verb += "s"
            log_lines.append(f"{name} {verb} **{abs(change)}** HP.")
    return [(o, c) for o, c in ((on_success, wins), (on_fail, losses)) if c]


def _times_outcome(outcome: dict, count: int) -> dict:
    """An outcome's item/currency reward multiplied by `count` (hp_delta is applied per play by
    _repeat_plays itself, so it's not scaled here)."""
    scaled = dict(outcome)
    if scaled.get("item_qty"):
        scaled["item_qty"] *= count
    if scaled.get("currency_delta"):
        scaled["currency_delta"] *= count
    return scaled


class BulkBuyModal(discord.ui.Modal):
    """`on_confirm` is an async (interaction, qty) callback -- the solo/party button passes its own
    choice-action handler, so this class only collects the quantity. `plays` switches the wording
    from buying a prize to playing a game."""

    def __init__(self, action: dict, max_qty: int, on_confirm, plays: bool = False):
        if plays:
            title, label = f"Play {action['label']}", f"How many plays? (you can afford {max_qty})"
        else:
            prize = action["on_success"]
            name = _cost_item_registry(prize["item_kind"]).get(prize["item_id"], {}).get("name", prize["item_id"])
            title, label = f"Buy {name}", f"How many? (you can afford {max_qty})"
        super().__init__(title=title[:45])
        self.action = action
        self.max_qty = max_qty
        self.on_confirm = on_confirm
        self.quantity = discord.ui.TextInput(label=label[:45], default="1", max_length=3)
        self.add_item(self.quantity)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            qty = int(self.quantity.value)
        except ValueError:
            await interaction.response.send_message("Enter a whole number.", ephemeral=True)
            return
        if not 1 <= qty <= self.max_qty:
            await interaction.response.send_message(f"Pick a number from 1 to {self.max_qty}.", ephemeral=True)
            return
        await self.on_confirm(interaction, qty)


async def _maybe_open_bulk_buy(interaction: discord.Interaction, view, payer_id: int, action: dict, handler) -> bool:
    """If `action` is a bulk purchase or a repeatable play the payer can afford more than one of,
    opens BulkBuyModal and returns True; `handler` is the (interaction, action, plays) -> bool
    choice-action resolver, and `view` is stopped once it resolves. False means "not bulkable,
    resolve it the normal way"."""
    is_play = _is_repeatable_play(view.room, action)
    if not is_play and not _is_bulk_purchase(view.room, action):
        return False
    max_qty = await _max_affordable(view.session.guild_id, payer_id, action["cost"])
    if max_qty <= 1:
        return False

    async def on_confirm(modal_interaction: discord.Interaction, qty: int):
        if view.session.current_view is not view or view.is_finished():  # resolved, or timed out into a retreat
            await modal_interaction.response.send_message("That menu has moved on already.", ephemeral=True)
            return
        resolved = await (handler(modal_interaction, action, qty) if is_play else handler(modal_interaction, _scaled_action(action, qty), 1))
        if resolved:
            view.stop()

    await interaction.response.send_modal(BulkBuyModal(action, max_qty, on_confirm, plays=is_play))
    return True


async def _choice_embed(session: DelveSession, room: dict, description: str) -> tuple[discord.Embed, discord.File]:
    currency = db.get_currency_name(session.guild_id)
    if holdings := await _holdings_line(session.guild_id, session.user_id, room, "You have"):
        description = f"{description}\n\n{holdings}"
    embed = discord.Embed(title="🚪 A Choice", description=description, color=discord.Color.blurple())
    embed.add_field(name=f"{session.display_name} (You)", value=f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(session.hp, 0)}/{session.max_hp}", inline=False)
    for action in room["actions"]:
        lines = _action_summary_lines(action, currency)
        embed.add_field(name=action["label"], value="\n".join(lines) if lines else "—", inline=True)
    render_result = await asyncio.to_thread(
        dungeon_render.render_room, session.rooms_visited, [], _room_background_path(session.delve, room)
    )
    file, image_url = _room_image_file(render_result)
    embed.set_image(url=image_url)
    return embed, file


async def _build_choice_room_view(session: DelveSession, room: dict) -> "ChoiceRoomView":
    """Pre-checks each action's `requires` (if any) so gated actions render disabled rather than
    hidden -- mirrors how an already-used skill button is shown-disabled in CombatView rather than
    removed, same "you can see what you can't do yet" idea."""
    character = {"main_class": session.main_class, "subclass": session.subclass}
    availability = []
    for action in room["actions"]:
        requires = action.get("requires")
        ok = True
        if requires is not None:
            ok = await quests.trigger_satisfied(session.guild_id, session.user_id, requires, character=character)
        availability.append(ok)
    return ChoiceRoomView(session, room, availability, await _solo_heal_items(session))


async def _build_room_display(interaction: discord.Interaction, session: DelveSession, intro_text: str = "") -> None:
    """Renders (and sends, via _edit_response) whatever room a session is CURRENTLY sitting on --
    used both for a fresh delve's very first room and, via _goto_room, every later transition, so
    there's one place that branches on room type rather than duplicating it at each call site. A
    combat room doesn't just show a static view -- entering one can resolve several automatic
    monster turns before the player ever gets to act (a fast enough monster group ambushes a slow
    player), so intro_text and the room's own flavor (_combat_intro_text) are seeded as the
    STARTING log lines and handed to _advance_solo_turns, which does the actual rendering/sending
    for combat. The bare _defer_if_needed up top covers the non-combat branch too -- _choice_embed
    renders via the same dungeon_render.render_room as combat, so an animated background alone
    (no monsters or fight_intro needed) can be slow enough to blow the 3s window."""
    await _defer_if_needed(interaction)
    room = session.rooms_by_id[session.current_room_id]
    if room["type"] == "combat":
        log_lines = [intro_text] if intro_text else []
        log_lines.append(_combat_intro_text(room, [m.monster for m in session.living_monsters()]))
        await _advance_solo_turns(interaction, session, log_lines, is_room_entry=True)
    else:
        embed, file = await _choice_embed(session, room, room["prompt"])
        if intro_text:
            embed.description = f"{intro_text}\n\n{embed.description}"
        view = await _build_choice_room_view(session, room)
        await _edit_response(interaction, embed=embed, attachments=[file], view=view)


async def _goto_room(interaction: discord.Interaction, session: DelveSession, room_id: str, intro_text: str = ""):
    """Transitions a solo session into room_id -- sets up a fresh fight if it's a combat room,
    clears combat state and renders the choice menu if not. Shared by Push Deeper (after a combat
    victory) and a choice action's own outcome (after resolving that action) -- either can now
    land on either room type, a direct consequence of rooms forming a graph instead of a flat
    sequence."""
    session.current_room_id = room_id
    session.rooms_visited += 1
    room = session.rooms_by_id[room_id]
    _reset_fight_stats(session)
    if room["type"] == "combat":
        session.monsters, session.group_next_override = _roll_monster_instances(
            room, session.equipped.values(), session.all_in_tier, session.delve, players=[session],
        )
        session.current_target_slot = 0
        session.used_item_effects = set()
        session.turn_clock = 0.0  # fresh fight -- chips are delve-scoped, not reset here (see __init__)
    else:
        session.monsters = []
        session.group_next_override = None
    await _build_room_display(interaction, session, intro_text)


async def _handle_choice_action(
    interaction: discord.Interaction, session: DelveSession, room: dict, action: dict, plays: int = 1,
) -> bool:
    """Resolves one choice-room action: requires gate -> cost spend (atomic) -> skill check (if
    any) -> apply the chosen outcome (hp_delta, then a room transition, victory, or death). Same
    bool contract as _handle_action (False = rejected, view stays live and un-stopped; True =
    resolved, caller stop()s the view). `plays` > 1 (a repeatable play only, see
    _is_repeatable_play) rolls it that many times via _repeat_plays."""
    requires = action.get("requires")
    if requires is not None:
        character = {"main_class": session.main_class, "subclass": session.subclass}
        satisfied = await quests.trigger_satisfied(session.guild_id, session.user_id, requires, character=character)
        if not satisfied:
            await interaction.response.send_message("You don't meet the requirements for that.", ephemeral=True)
            return False

    cost = action.get("cost")
    if cost is not None:
        status = await _spend_action_cost(session.guild_id, session.user_id, cost)
        if status != "ok":
            reason = "You can't afford that." if status == "broke" else "You don't have what that requires."
            await interaction.response.send_message(reason, ephemeral=True)
            return False

    log_lines = []
    check = action.get("check")
    if plays > 1:
        def roll_once() -> bool:
            stat_value = None if "chance" in check else _stat_value_for_check(session, check["stat"])
            return _roll_action_check(check, stat_value)[0]

        outcomes = await _repeat_plays(
            session.guild_id, session.user_id, action, plays, roll_once, [session], ["You"], log_lines,
        )
        for played_outcome, count in outcomes:
            await _apply_outcome_rewards(
                session.guild_id, session.user_id, session, _times_outcome(played_outcome, count), log_lines,
                all_in_tier=session.all_in_tier,
            )
        outcome = outcomes[-1][0]  # both outcomes lead back to this room, so either one routes the same
    else:
        if check is not None:
            stat_value = None if "chance" in check else _stat_value_for_check(session, check["stat"])
            success, roll_text = _roll_action_check(check, stat_value)
            check_name = "Chance" if "chance" in check else dungeon.stat_label(check["stat"])
            log_lines.append(f"🎲 {check_name} check: {roll_text} — {'success!' if success else 'failure!'}")
            outcome = action["on_success"] if success else action["on_fail"]
        else:
            outcome = action["on_success"]

        if outcome.get("message"):
            log_lines.append(outcome["message"])

        hp_delta = outcome.get("hp_delta", 0)
        if hp_delta:
            session.hp = min(session.max_hp, session.hp + hp_delta)
            verb = "recover" if hp_delta > 0 else "take"
            log_lines.append(f"You {verb} **{abs(hp_delta)}** HP.")

        await _apply_outcome_rewards(
            session.guild_id, session.user_id, session, outcome, log_lines, all_in_tier=session.all_in_tier,
        )
        outcomes = [(outcome, 1)]

    if session.hp <= 0:
        currency = db.get_currency_name(session.guild_id)
        await _forfeit(session)
        embed = discord.Embed(
            title="💀 You Have Fallen",
            description="\n".join(log_lines) + f"\n\nYou're carried out of the dungeon empty-handed, losing this "
            f"delve's **{session.loot_total}** {currency} haul.",
            color=discord.Color.dark_red(),
        )
        await interaction.response.edit_message(embed=embed, attachments=[], view=None)
        for played_outcome, _count in outcomes:
            await _award_choice_achievement(interaction, session.guild_id, session.user_id, session.display_name, played_outcome)
        return True

    next_room = outcome.get("next")
    if next_room is None:
        currency = db.get_currency_name(session.guild_id)
        balance = await asyncio.to_thread(db.update_balance, session.guild_id, session.user_id, session.loot_total)
        await asyncio.to_thread(db.set_current_hp, session.guild_id, session.user_id, session.hp)
        _cleanup(session)
        log_lines.extend(await _record_delve_clear(
            session.guild_id, session.delve, session.all_in_tier,
            [(session.user_id, session.display_name, session.level)],
            room_id=session.current_room_id, is_ending=True,
        ))
        embed = discord.Embed(
            title="🏆 Victory!",
            description="\n".join(log_lines) + f"\n\nYou've cleared the dungeon! Balance: **{balance}** {currency}.",
            color=discord.Color.gold(),
        )
        await interaction.response.edit_message(embed=embed, attachments=[], view=None)
        for played_outcome, _count in outcomes:
            await _award_choice_achievement(interaction, session.guild_id, session.user_id, session.display_name, played_outcome)
        return True

    await _present_choice_outcome(interaction, session, next_room, log_lines)
    for played_outcome, _count in outcomes:
        await _award_choice_achievement(interaction, session.guild_id, session.user_id, session.display_name, played_outcome)
    return True


CONTINUE_STYLE = discord.ButtonStyle.success  # Continue / Push Deeper / a lone choice action: always green, always first
RETREAT_STYLE = discord.ButtonStyle.danger  # Retreat with Loot: always red, always last


def _choice_action_style(room: dict) -> discord.ButtonStyle:
    """A choice room with exactly one action (e.g. Pizza's "Walk out") is just a Continue under
    another name, so it gets Continue's style; real multi-way choices stay neutral blue."""
    return CONTINUE_STYLE if len(room["actions"]) == 1 else discord.ButtonStyle.primary


class RetreatConfirmView(discord.ui.View):
    """Swapped onto the delve message in place of `parent` when Retreat is clicked, so ending a
    run is never a single misclick. Back restores `parent` untouched; `parent` stays the session's
    current_view the whole time, so its own timeout (auto-retreat) still applies."""

    def __init__(self, parent: discord.ui.View, apply_retreat, user_id: int):
        super().__init__(timeout=parent.timeout)
        self.parent = parent
        self.apply_retreat = apply_retreat
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the player making this call can decide.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Yes, Retreat", style=RETREAT_STYLE)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = self.parent.session
        self.stop()
        if session.current_view is not self.parent:
            return  # already resolved (e.g. the parent timed out) -- avoid double-paying out
        session.current_view = None  # claimed synchronously, before any await
        embed = await self.apply_retreat(session)
        await interaction.response.edit_message(content=None, embed=embed, attachments=[], view=None)
        self.parent.stop()

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        if self.parent.session.current_view is not self.parent:
            return
        await interaction.response.edit_message(content=None, view=self.parent)


async def _ask_retreat_confirm(interaction: discord.Interaction, parent: discord.ui.View, apply_retreat, user_id: int):
    if parent.session.current_view is not parent:
        return  # stale view -- nothing to retreat from
    await interaction.response.edit_message(
        content="**Retreat and end the delve with your loot?**",
        view=RetreatConfirmView(parent, apply_retreat, user_id),
    )


def _party_leader_id(session: "PartyDelveSession") -> int:
    return next(m for m in session.members if m.is_leader).user_id


class ChoiceActionButton(discord.ui.Button):
    def __init__(self, action: dict, row: int, disabled: bool, style: discord.ButtonStyle = discord.ButtonStyle.primary):
        super().__init__(label=action["label"][:80], style=style, row=row, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        view = self.view

        async def handler(i, action, plays=1):
            return await _handle_choice_action(i, view.session, view.room, action, plays)

        if await _maybe_open_bulk_buy(interaction, view, view.session.user_id, self.action, handler):
            return
        if await handler(interaction, self.action):
            view.stop()


class RetreatFromChoiceButton(discord.ui.Button):
    def __init__(self, row: int):
        super().__init__(label="Retreat with Loot", style=RETREAT_STYLE, row=row)

    async def callback(self, interaction: discord.Interaction):
        await _ask_retreat_confirm(interaction, self.view, _apply_retreat, self.view.session.user_id)


class ChoiceRoomView(discord.ui.View):
    """Every room-entry screen (this one and RoomResultView) offers Retreat -- a delve that routes
    straight into a choice room needs its own way to bank loot and leave, same as a combat victory
    already does, rather than forcing a commitment to one of this room's actions."""

    def __init__(
        self, session: DelveSession, room: dict, availability: list[bool], heal_items: list[tuple[dict, int]] | None = None,
    ):
        super().__init__(timeout=DELVE_ACTION_TIMEOUT)
        self.session = session
        self.room = room
        for i, (action, ok) in enumerate(zip(room["actions"], availability)):
            self.add_item(ChoiceActionButton(action, row=min(3, i // 5), disabled=not ok, style=_choice_action_style(room)))
        self.add_item(RetreatFromChoiceButton(row=4))
        # A Select needs a whole row to itself -- the first row the actions left free, if any
        # (a room with 16+ actions fills rows 0-3 and simply doesn't offer healing here).
        heal_row = (len(room["actions"]) - 1) // 5 + 1 if room["actions"] else 0
        if heal_items and heal_row <= 3:
            self.add_item(DelveHealItemSelect(heal_items, row=heal_row))
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.user_id:
            await interaction.response.send_message("This isn't your delve.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        if session.message is None:
            await _forfeit(session)
            return
        embed = await _apply_retreat(session)  # default to the safe choice if they don't respond
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


class ChoiceOutcomeView(discord.ui.View):
    """Interstitial shown after a choice action resolves, before actually moving into whatever
    room its outcome points at -- without this, an outcome landing on a combat room reads as
    "you just got dropped straight into a fight" with no beat to register what happened first.
    Deliberately generic regardless of the destination room's type (a more tailored message per
    case can come later); mirrors RoomResultView's own shape (an embed of what just happened plus
    Continue/Retreat, same timeout-defaults-to-retreat safety net) since this is the same kind of
    room-boundary pause, just triggered by a choice outcome instead of a combat win."""

    def __init__(self, session: DelveSession, next_room_id: str, heal_items: list[tuple[dict, int]] | None = None):
        super().__init__(timeout=DELVE_ACTION_TIMEOUT)
        self.session = session
        self.next_room_id = next_room_id
        if heal_items:
            self.add_item(DelveHealItemSelect(heal_items, row=1))
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.user_id:
            await interaction.response.send_message("This isn't your delve.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Continue", style=CONTINUE_STYLE)
    async def continue_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.session.current_view is not self:
            return  # already acted on (e.g. a double-click) -- don't re-enter the room twice
        self.session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        await _goto_room(interaction, self.session, self.next_room_id)
        self.stop()

    @discord.ui.button(label="Retreat with Loot", style=RETREAT_STYLE)
    async def retreat_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _ask_retreat_confirm(interaction, self, _apply_retreat, self.session.user_id)

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        if session.message is None:
            await _forfeit(session)
            return
        embed = await _apply_retreat(session)  # default to the safe choice if they don't respond
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


async def _present_choice_outcome(
    interaction: discord.Interaction, session: DelveSession, next_room_id: str, log_lines: list[str],
):
    embed = discord.Embed(title="🚪 Onward", description="\n".join(log_lines), color=discord.Color.blurple())
    embed.add_field(name=f"{session.display_name} (You)", value=f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(session.hp, 0)}/{session.max_hp}", inline=True)
    view = ChoiceOutcomeView(session, next_room_id, await _solo_heal_items(session))
    await interaction.response.edit_message(embed=embed, attachments=[], view=view)


# --- Between-fights healing ---------------------------------------------------------------------
# Every non-combat delve screen (choice room, choice outcome, room cleared -- solo and party) lets
# a player drink a heal_fraction consumable without it costing a turn. Heals session/member HP
# (the delve's live source of truth, persisted by set_current_hp on retreat/victory/death), not
# db.use_healing_item's current_hp column, which the session would just overwrite at the end. Same
# flat amount as the inventory's own out-of-combat use (dungeon.out_of_combat_heal_fraction), and
# only the heal applies -- any other effect on the item is combat-only, same as from the inventory.
# Solo gets an inline Select on the screen itself; party gets one shared button that opens an
# ephemeral picker of the clicking member's own inventory, since every member holds different items.

PARTY_HEAL_CUSTOM_ID = "party_delve_heal"  # lets the leader-only party views' interaction_check wave it through
_HP_FRACTION_RE = re.compile(r"\d+/\d+")


async def _held_healing_items(guild_id: int, user_id: int) -> list[tuple[dict, int]]:
    held = await asyncio.to_thread(db.get_inventory, guild_id, user_id)
    items = [
        (dungeon.CONSUMABLES[item_id], qty) for item_id, qty in held.items()
        if qty > 0 and item_id in dungeon.CONSUMABLES
        and dungeon.out_of_combat_heal_fraction(dungeon.CONSUMABLES[item_id]) is not None
    ]
    return items[:MAX_SELECT_OPTIONS]


async def _solo_heal_items(session: DelveSession) -> list[tuple[dict, int]]:
    """What a solo non-combat screen's DelveHealItemSelect offers -- nothing at full HP, so the
    Select only shows up when it would actually do something."""
    if session.hp >= session.max_hp:
        return []
    return await _held_healing_items(session.guild_id, session.user_id)


_FIGHT_LONG_EFFECTS = {
    "atk_buff", "def_buff", "spatk_buff", "speed_buff", "hp_buff",
    "atk_debuff", "spatk_debuff", "speed_debuff", "def_shred",
}


def _battle_item_description(item: dict, solo: bool) -> str:
    """What a battle item does, for a use-item Select's 100-char description: 'heal 30% HP',
    'Hustle +5 · Enemy: Tempo −2', 'One of: ... / ...' for effect_groups items. Same wording as
    !skills (effect_text). `solo` (solo delve / duel) says "You" where a party says "Ally", since
    there the ally pick is always yourself. Falls back to flavor for an item with no effects."""
    def describe(effects: list[dict]) -> str:
        text = effect_text.describe_effects(effects, scales_with_caster=False).replace("**", "")
        text = re.sub(r"heal (\d+)% HP", rf"heals \1% of max {dungeon.stat_label('hp')}", text)
        if solo:
            text = text.replace("Ally:", "You:")
        if " — " not in text:  # one recipient: the label adds nothing for self/ally-only items
            for label in ("You: ", "Ally: "):
                if text.startswith(label):
                    text = text[len(label):]
        text = text.replace(" — ", " · ")
        # Stat buffs/debuffs have no duration of their own -- they hold until the fight ends
        # (_effect_atk_buff etc.), which the bare "Hustle +3" wouldn't tell anyone.
        if any(e["type"] in _FIGHT_LONG_EFFECTS for e in effects):
            text += " (rest of fight)"
        return text

    if item.get("effects"):
        text = describe(item["effects"])
    elif item.get("effect_groups"):
        text = "One of: " + " / ".join(describe(g["effects"]) for g in item["effect_groups"])
    else:
        text = item.get("flavor", "")
    text = text[:1].upper() + text[1:]
    return text if len(text) <= 100 else text[:99] + "…"


def _battle_item_label(item: dict) -> str:
    """'Battle Tonic (x3)' -- held_qty is stamped on by the combat views' item-list builders."""
    qty = item.get("held_qty")
    return f"{item['name']} (x{qty})" if qty else item["name"]


def _battle_item_options(items: list[dict], solo: bool) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(label=_battle_item_label(item)[:100], value=item["id"], description=_battle_item_description(item, solo) or None)
        for item in items[:MAX_SELECT_OPTIONS]
    ]


def _heal_item_options(items: list[tuple[dict, int]]) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(
            label=f"{item['name']} (x{qty})"[:100], value=item["id"],
            description=f"Restores {dungeon.out_of_combat_heal_fraction(item):.0%} of max {dungeon.stat_label('hp')}"[:100],
        )
        for item, qty in items
    ]


async def _heal_between_fights(guild_id: int, user_id: int, combatant, item: dict) -> tuple[bool, str]:
    """Consumes one of `item` and heals `combatant` (a DelveSession or PartyMember) by its flat
    out-of-combat fraction. Returns (healed, message for the player). The heal lands before the
    consume await and is backed out if the item turns out to be gone, so a double-submit can't pass
    the full-HP check twice and burn a second potion on an already-topped-up player."""
    if combatant.hp >= combatant.max_hp:
        return False, "You're already at full HP."
    healed = min(combatant.max_hp, combatant.hp + round(combatant.max_hp * dungeon.out_of_combat_heal_fraction(item))) - combatant.hp
    combatant.hp += healed
    consumed = await asyncio.to_thread(db.consume_inventory_item, guild_id, user_id, item["id"], 1)
    if not consumed:
        combatant.hp -= healed
        return False, "You don't have one of those anymore."
    return True, f"❤️ Used **{item['name']}** and recovered **{healed}** HP ({combatant.hp}/{combatant.max_hp})."


def _patch_hp_fields(embed: discord.Embed, message: discord.Message, hp_by_field: dict[str, tuple[int, int]]) -> discord.Embed:
    """Rewrites the "hp/max" in every embed field named in hp_by_field to that entity's current
    HP, leaving the rest of the screen (log text, action summaries) exactly as it was -- cheaper
    than re-rendering the room image, and works on screens whose log lines aren't stored anywhere.
    Re-points a fetched embed's image back at its attachment, since Discord hands the embed back
    with the CDN URL and resending that would show the image a second time as a loose file."""
    for i, field in enumerate(embed.fields):
        if field.name in hp_by_field:
            hp, max_hp = hp_by_field[field.name]
            value = _HP_FRACTION_RE.sub(f"{max(hp, 0)}/{max_hp}", field.value, count=1)
            embed.set_field_at(i, name=field.name, value=value, inline=field.inline)
    if embed.image.url and message.attachments:
        embed.set_image(url=f"attachment://{message.attachments[0].filename}")
    return embed


class DelveHealItemSelect(discord.ui.Select):
    """Solo between-fights healing, placed on ChoiceRoomView/ChoiceOutcomeView/RoomResultView.
    Edits the screen in place via its own interaction rather than session.message, since a solo
    delve's message can be ephemeral (launched from a hub) and those can't be fetched or edited
    through the channel."""

    def __init__(self, items: list[tuple[dict, int]], row: int):
        super().__init__(placeholder="❤️ Drink a healing item...", options=_heal_item_options(items), row=row)

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        session = view.session
        if session.current_view is not view:
            return  # stale screen -- the player already moved on
        item = dungeon.CONSUMABLES[self.values[0]]
        ok, text = await _heal_between_fights(session.guild_id, session.user_id, session, item)
        if not ok:
            await interaction.response.send_message(text, ephemeral=True)
            return
        row = self.row
        view.remove_item(self)
        items = await _solo_heal_items(session)
        if items:
            view.add_item(DelveHealItemSelect(items, row=row))
        hp = (session.hp, session.max_hp)
        embed = _patch_hp_fields(
            interaction.message.embeds[0], interaction.message,
            {f"{session.display_name} (You)": hp, dungeon.stat_label("hp"): hp},
        )
        await interaction.response.edit_message(embed=embed, view=view)
        await interaction.followup.send(text, ephemeral=True)


def _party_heal_allowed(interaction: discord.Interaction) -> bool:
    """True for a click on a party screen's PartyHealItemButton -- the one component on the
    leader-only party views any member may use (on themselves only; the button checks membership)."""
    return (interaction.data or {}).get("custom_id") == PARTY_HEAL_CUSTOM_ID


def _add_party_heal_button(view: discord.ui.View, session: "PartyDelveSession", row: int | None = None) -> None:
    if any(not m.knocked_out and m.hp < m.max_hp for m in session.members):
        view.add_item(PartyHealItemButton(row=row))


class PartyHealItemButton(discord.ui.Button):
    def __init__(self, row: int | None = None):
        super().__init__(label="❤️ Use Healing Item", style=discord.ButtonStyle.secondary, row=row, custom_id=PARTY_HEAL_CUSTOM_ID)

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        session = view.session
        member = session.members_by_id.get(interaction.user.id)
        if member is None:
            await interaction.response.send_message("You're not in this party.", ephemeral=True)
            return
        if member.knocked_out:
            await interaction.response.send_message("You're knocked out, and a potion won't get you back up.", ephemeral=True)
            return
        if member.hp >= member.max_hp:
            await interaction.response.send_message("You're already at full HP.", ephemeral=True)
            return
        items = await _held_healing_items(session.guild_id, member.user_id)
        if not items:
            await interaction.response.send_message("You don't have any healing items.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Pick a healing item to drink:", view=PartyHealPickerView(session, view, member, items), ephemeral=True,
        )


class PartyHealPickerView(discord.ui.View):
    """The ephemeral half of PartyHealItemButton -- one member's own healing items. Remembers which
    party screen opened it so a pick made after the party has moved on (into combat, or out of the
    delve) is refused instead of healing mid-fight for free."""

    def __init__(self, session: "PartyDelveSession", source_view: discord.ui.View, member: "PartyMember", items: list[tuple[dict, int]]):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        self.source_view = source_view
        self.member = member
        self.add_item(PartyHealItemSelect(items))


class PartyHealItemSelect(discord.ui.Select):
    def __init__(self, items: list[tuple[dict, int]]):
        super().__init__(placeholder="❤️ Drink a healing item...", options=_heal_item_options(items))

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        session, member = view.session, view.member
        view.stop()
        if session.current_view is not view.source_view:
            await interaction.response.edit_message(content="The party has already moved on.", view=None)
            return
        if member.knocked_out:
            await interaction.response.edit_message(content="You're knocked out, and a potion won't get you back up.", view=None)
            return
        item = dungeon.CONSUMABLES[self.values[0]]
        ok, text = await _heal_between_fights(session.guild_id, member.user_id, member, item)
        await interaction.response.edit_message(content=text, view=None)
        if ok:
            await _refresh_party_hp_display(session)


async def _refresh_party_hp_display(session: "PartyDelveSession") -> None:
    """Re-fetches the party's shared screen (session.message's cached embeds can be stale -- a
    choice outcome edits it in place through the leader's interaction) and rewrites every member's
    HP from live state, so two members healing at once both end up shown correctly."""
    if session.message is None:
        return
    try:
        message = await session.message.channel.fetch_message(session.message.id)
        if not message.embeds:
            return
        embed = _patch_hp_fields(message.embeds[0], message, {m.label: (m.hp, m.max_hp) for m in session.members})
        await message.edit(embed=embed)
    except discord.HTTPException:
        pass


def _cleanup(entity) -> None:
    """Shared end-of-session release for every active_delves entry type (solo DelveSession,
    PartyLobby, or PartyDelveSession) -- pops every one of its member user_ids from both
    active_delves and busy_players at once, via each type's own all_user_ids()."""
    for uid in entity.all_user_ids():
        active_delves.pop(uid, None)
        busy_players.discard(uid)


async def _apply_retreat(session: DelveSession) -> discord.Embed:
    currency = db.get_currency_name(session.guild_id)
    balance = await asyncio.to_thread(db.update_balance, session.guild_id, session.user_id, session.loot_total)
    await asyncio.to_thread(db.set_current_hp, session.guild_id, session.user_id, session.hp)
    _cleanup(session)
    return discord.Embed(
        title="🏃 Retreated Safely",
        description=f"You make it back with **{session.loot_total}** {currency}. Balance: **{balance}** {currency}.",
        color=discord.Color.green(),
    )


async def _forfeit(session: DelveSession):
    """Ends the delve with no payout -- shared cleanup for death, abandonment (timeout), and
    anything else short of a deliberate retreat. Still persists current_hp (usually 0, on death)
    so the next delve picks up from there rather than silently starting back at full."""
    await asyncio.to_thread(db.set_current_hp, session.guild_id, session.user_id, session.hp)
    _cleanup(session)


DELVE_ACTION_TIMEOUT = 1200  # 20 minutes -- plenty of time to notice it's your turn and act


class AttackButton(discord.ui.Button):
    def __init__(self):
        # No explicit row -- lets discord.py auto-pack Attack/skill buttons around whatever
        # fixed-row items (item/cast/target) are already in the view, so a build with enough
        # unlocked skills to overflow row 0 spills into free space instead of crashing (see
        # CombatView.__init__'s add order, which adds fixed-row items first for this to work).
        super().__init__(label="Attack", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        # stop() cancels this view's own pending timeout once its turn is actually resolved --
        # without it, this view's on_timeout could still fire ~20 minutes later even after
        # combat has long since moved on to a new view (or ended), incorrectly overwriting an
        # already-concluded delve with a false "abandoned" message despite the real payout
        # having already landed.
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_action(interaction, session, skill=None):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


def _skill_button_label(skill: dict, actor, target=None) -> str:
    """A skill button's label: its name, plus live charge info -- the multiplier a charged caster's
    next damaging special will release, or the backfire risk of casting a charge/overload skill
    right now (see _charge_risk). Discord caps button labels at 80 characters."""
    label = skill["name"]
    charge = getattr(actor, "charge", None)
    effects = [e for group in dungeon._effect_lists(skill) for e in group]
    builder = next((e for e in effects if e["type"] in ("charge", "overload")), None)
    if builder is not None:
        risk = _charge_risk(builder, charge)
        if builder["type"] == "charge" and charge and charge["kind"] == "charge" and charge["stacks"] >= builder.get("max_stacks", 1):
            label += " (full)"
        elif risk:
            label += f" ({round(risk * 100)}% ⚠)"
    elif charge and skill.get("special") and any(e["type"] in DAMAGE_EFFECT_TYPES for e in effects):
        label += f" ⚡×{charge['mult']:g}"
    for e in effects:
        meter = _METER_SPEND_TYPES.get(e["type"])
        points = getattr(actor, "meters", {}).get(meter, 0) if meter else 0
        if points:
            label += f" {dungeon.stat_emoji(meter)}×{round(1 + e['per_point'] * points, 2):g}"
        if e["type"] == "tells_spend" and target is not None:
            tells = getattr(target, "tells", {}).get(_actor_key(actor), 0)
            if tells:
                label += f" 🎯×{round(1 + e['per_point'] * tells, 2):g}"
        if e["type"] == "pot_cash" and getattr(actor, "pot", 0):
            label += f" 💰+{actor.pot:g}"
    return label[:80]


class SkillButton(discord.ui.Button):
    """One button per skill the character has unlocked so far -- a build with only its level-1
    skill gets one, a higher-level build gets more. Each costs its own chip_cost out of
    session.chips (refilled to max_chips at the start of every fight), so unlocking more skills
    means more choices of what to spend a limited-but-refilling Chips pool on, not one shared
    once-per-fight charge -- disabled (not hidden) once its cost exceeds what's left this fight,
    same "show what you can't afford yet" idea an already-used skill used to convey."""

    def __init__(self, skill: dict, disabled: bool, actor=None, target=None):
        super().__init__(label=_skill_button_label(skill, actor, target), style=discord.ButtonStyle.success, disabled=disabled)
        self.skill = skill

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_action(interaction, session, skill=self.skill):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


MAX_SELECT_OPTIONS = 25  # Discord's hard limit on a single Select's options


class UseItemButton(discord.ui.Button):
    """Shown instead of a Select when there's exactly one usable consumable -- one fewer click
    than opening a dropdown to pick from a list of one."""

    def __init__(self, item: dict):
        super().__init__(label=f"🧪 {_battle_item_label(item)}"[:80], style=discord.ButtonStyle.secondary, row=1)
        self.item = item

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_use_item(interaction, session, self.item):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


class UseItemSelect(discord.ui.Select):
    def __init__(self, items: list[dict]):
        options = _battle_item_options(items, solo=True)
        super().__init__(placeholder="🧪 Use an item...", options=options, row=1)

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        item = dungeon.CONSUMABLES[self.values[0]]
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_use_item(interaction, session, item):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


def castable_equipment(equipped: dict[str, str]) -> list[dict]:
    """Equipped items (weapon/armor/trinket, at most 3) carrying at least one on_use effect --
    shared by solo and party CastItemButton building. Unlike UseItemButton/Select's consumables,
    this never needs a DB re-fetch: equipment isn't consumed, and `equipped` already reflects a
    mid-fight auto-equip swap live (see _award_kill)."""
    items = (dungeon.EQUIPMENT[item_id] for item_id in equipped.values())
    return [item for item in items if any(e["trigger"] == "on_use" for e in item["effects"])]


class CastItemButton(discord.ui.Button):
    """One button per equipped item with an on_use effect (at most 3 -- weapon/armor/trinket) --
    disabled (not hidden), same "show what you can't do yet" convention SkillButton already uses,
    once its own id is in session.used_item_effects for this fight."""

    def __init__(self, item: dict, disabled: bool):
        super().__init__(label=f"✨ {item['name']}", style=discord.ButtonStyle.secondary, disabled=disabled, row=3)
        self.item = item

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_cast_item(interaction, session, self.item):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


class TargetSelect(discord.ui.Select):
    """Only added to CombatView when more than one monster in the current group is still alive --
    picking an option here just changes which monster Attack/Skill/Item resolve against (see
    DelveSession.current_target). Switching target costs no turn, so this rebuilds the same combat
    view in place rather than routing through _resolve_combat_turn."""

    def __init__(self, session: DelveSession):
        target = session.current_target()
        options = [
            discord.SelectOption(
                label=f"{m.name} ({m.hp}/{m.max_hp} HP)", value=str(m.slot),
                default=m.slot == target.slot,
            )
            for m in session.living_monsters()
        ]
        super().__init__(placeholder="🎯 Choose a target...", options=options, row=2)

    async def callback(self, interaction: discord.Interaction):
        session: DelveSession = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't rebuild the view twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        session.current_target_slot = int(self.values[0])
        await _defer_if_needed(interaction)
        log_text = interaction.message.embeds[0].description or ""
        embed, file = await _combat_embed(session, log_text)
        view = await _build_combat_view(session)  # this reclaims current_view via CombatView.__init__
        await _edit_response(interaction, embed=embed, attachments=[file], view=view)
        self.view.stop()


class CombatView(discord.ui.View):
    def __init__(self, session: DelveSession, usable_items: list[dict] | None = None):
        super().__init__(timeout=DELVE_ACTION_TIMEOUT)
        self.session = session
        # Fixed-row items go in first so their rows are already reserved by the time
        # Attack/skill buttons (no explicit row) get auto-packed -- see AttackButton's comment.
        usable_items = usable_items or []
        if len(usable_items) == 1:
            self.add_item(UseItemButton(usable_items[0]))
        elif len(usable_items) > 1:
            self.add_item(UseItemSelect(usable_items))
        for item in castable_equipment(session.equipped):
            self.add_item(CastItemButton(item, disabled=item["id"] in session.used_item_effects))
        if len(session.living_monsters()) > 1:
            self.add_item(TargetSelect(session))
        self.add_item(AttackButton())
        for skill in session.unlocked_skills:
            self.add_item(SkillButton(
                skill, disabled=skill["chip_cost"] > session.chips, actor=session,
                target=session.current_target() if session.living_monsters() else None,
            ))
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.user_id:
            await interaction.response.send_message("This isn't your delve.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return  # superseded -- the player already moved on through some other path
        await _forfeit(session)
        if session.message is None:
            return
        currency = db.get_currency_name(session.guild_id)
        embed = discord.Embed(
            title="⌛ Delve Abandoned",
            description=f"You hesitate too long and stumble out empty-handed, losing this delve's "
            f"**{session.loot_total}** {currency} haul.",
            color=discord.Color.dark_grey(),
        )
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


class RoomResultView(discord.ui.View):
    def __init__(self, session: DelveSession, heal_items: list[tuple[dict, int]] | None = None):
        super().__init__(timeout=DELVE_ACTION_TIMEOUT)
        self.session = session
        if heal_items:
            self.add_item(DelveHealItemSelect(heal_items, row=1))
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.user_id:
            await interaction.response.send_message("This isn't your delve.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Push Deeper", style=CONTINUE_STYLE)
    async def push_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = self.session
        if session.current_view is not self:
            return  # already acted on -- a stray/duplicate click shouldn't re-derive room state
        room = session.rooms_by_id[session.current_room_id]
        next_room = session.group_next_override or room.get("next")
        if next_room is None:
            return  # room state doesn't match this stale view -- nothing sane to push into
        # Claimed here, synchronously (no await since the check above) rather than relying on the
        # next view's own __init__ to overwrite current_view -- that doesn't happen until AFTER
        # _goto_room's render/response round-trip, which is exactly the slow part a double-click
        # can land inside of. Nulling it out now closes that window: a concurrent second click's
        # own `is not self` check (above) sees this immediately instead of racing to also pass.
        session.current_view = None
        await _goto_room(interaction, session, next_room, "You press deeper into the dungeon...")
        self.stop()

    @discord.ui.button(label="Retreat with Loot", style=RETREAT_STYLE)
    async def retreat_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _ask_retreat_confirm(interaction, self, _apply_retreat, self.session.user_id)

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        if session.message is None:
            await _forfeit(session)
            return
        embed = await _apply_retreat(session)  # default to the safe choice if they don't respond
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


# See the one-off drop at the bottom of _award_kill below -- kept as module constants purely so
# that block reads as "gated by these two things" rather than burying magic values inline.
_LEGENDARY_PIECE_OF_SHIT_USER_ID = 319966284848693250
_LEGENDARY_PIECE_OF_SHIT_FLAG = "legendary_piece_of_shit_dropped"


def _counts_as_clear(delve: dict, room_id: str, is_ending: bool) -> bool:
    """What "clearing" a delve means for All In unlocks. A delve with a `boss_room` (dungeon_delves
    .json, set in the admin panel) only counts once that room's fight is won -- so an alternate
    ending that skips the real boss (Pizza's Ritual Interrupted, the Bathhouse's Leather Daddy)
    doesn't unlock anything, and beating the boss counts even if a choice room still follows it.
    A delve without one counts any ending."""
    boss_room = delve.get("boss_room")
    return room_id == boss_room if boss_room else is_ending


async def _record_delve_clear(
    guild_id: int, delve: dict, all_in_tier: int, clearers: list[tuple[int, str, int]],
    *, room_id: str, is_ending: bool,
) -> list[str]:
    """If finishing `room_id` counts as clearing this delve (_counts_as_clear), advances each
    clearer's All In progress flag (all_in.progress_after_clear -- a normal clear unlocks All In 1,
    clearing tier N unlocks N+1 for everyone who cleared it) and returns the unlock announcement
    lines; otherwise returns []. `clearers` is [(user_id, display_name, level)]. Called at every
    room-cleared screen and every delve ending, solo and party -- `is_ending` says which."""
    if not _counts_as_clear(delve, room_id, is_ending):
        return []
    key = all_in.progress_flag_key(delve["id"])
    lines = []
    for user_id, name, level in clearers:
        old = await asyncio.to_thread(db.get_flag, guild_id, user_id, key)
        new = all_in.progress_after_clear(old, all_in_tier)
        if new != old:
            await asyncio.to_thread(db.set_flag, guild_id, user_id, key, new)
        line = all_in.unlock_line(name, old, new, level)
        if line:
            lines.append(line)
    return lines


async def _record_party_delve_clear(session: "PartyDelveSession", *, is_ending: bool) -> list[str]:
    """Party sibling of _record_delve_clear -- every member counts, knocked out or not, the same
    way every member is paid out at a party clear."""
    return await _record_delve_clear(
        session.guild_id, session.delve, session.all_in_tier,
        [(m.user_id, m.label, m.level) for m in session.members],
        room_id=session.current_room_id, is_ending=is_ending,
    )


async def _solo_award(session: "DelveSession", instance: "MonsterInstance", log_lines: list[str], player_moon_mult: float) -> None:
    """The solo kill reward for one dead monster -- the one call every solo kill site makes."""
    await _award_kill(
        session.guild_id, instance.monster, session, session.current_room_id, log_lines,
        loot_mult=session.loot_mult * player_moon_mult * _tab_loot_mult(instance), chance_mult=1.0,
        all_in_tier=session.all_in_tier,
    )


async def _party_award(session: "PartyDelveSession", instance: "MonsterInstance", log_lines: list[str], player_moon_mult: float) -> None:
    """The party kill reward for one dead monster: every member's own full share (see
    _party_share_mults), each under their own name in the log."""
    for m in session.members:
        member_log: list[str] = []
        share_mult, chance_mult = _party_share_mults(session, m)
        loot_mult = m.loot_mult * share_mult * player_moon_mult * _tab_loot_mult(instance)
        await _award_kill(
            session.guild_id, instance.monster, m, session.current_room_id, member_log,
            loot_mult=loot_mult, chance_mult=chance_mult, all_in_tier=session.all_in_tier,
        )
        log_lines.append(f"**{m.label}**")
        log_lines.extend(f"> {line}" for line in member_log)


async def _settle_monster_turn_deaths(session, before: list, log_lines: list[str], player_moon_mult: float) -> None:
    """Rewards monsters that died during a MONSTER's turn -- a Counter punching the attacker back,
    a charmed monster hitting its ally -- the same way a player's kill would. `before` is the living
    monster list from just before that monster acted."""
    award = _party_award if isinstance(session, PartyDelveSession) else _solo_award
    for instance in before:
        if instance.hp <= 0:
            log_lines.append(f"**{instance.name} is defeated!**")
            await award(session, instance, log_lines, player_moon_mult)


async def _award_kill(
    guild_id: int, monster: dict, actor, room_id: str, log_lines: list[str],
    *, loot_mult: float, chance_mult: float, all_in_tier: int = 0,
):
    """Shared kill-reward logic for a solo delve (actor=the DelveSession itself) or a party delve
    (actor=one PartyMember): credits, XP (applying any level-up's stat growth to `actor`
    *immediately*, not just the stored character row, so leveling up mid-delve actually helps you
    survive deeper right then), drops (auto-equipping an upgrade, storing otherwise), quest
    kill-progress, and a quest-item roll. `loot_mult` scales the credit roll (as it always has --
    subclass loot bonus folded in by the caller); `chance_mult` separately scales drop chances --
    both from _party_share_mults for a party member (1.0 for solo). Mutates `actor` in place and
    appends result lines to log_lines -- does NOT log "<monster> is defeated!" itself, since a
    party kill only says that once while every living member still gets their own reward lines;
    callers log that line themselves before calling this (once per kill, not once per actor)."""
    currency = db.get_currency_name(guild_id)
    housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, guild_id, actor.user_id)
    loot = dungeon.roll_loot(monster, loot_mult)
    loot = round(loot * (1 + housing_bonuses.get("dungeon_loot_bonus", 0) / 100))
    actor.loot_total += loot
    loot_message = monster.get("loot_message") or "You find **{loot}** {currency}."
    log_lines.append(loot_message.format(loot=loot, currency=currency))

    xp_gain = dungeon.xp_for_monster(monster)
    xp_gain = round(xp_gain * (1 + housing_bonuses.get("dungeon_xp_bonus", 0) / 100))
    growth = dungeon.CLASSES[actor.main_class]
    level_result = await asyncio.to_thread(
        db.add_xp, guild_id, actor.user_id, xp_gain,
        growth["level_hp_gain"], growth["level_atk_gain"], growth["level_def_gain"],
        growth["level_spatk_gain"], 0,  # speed is flat -- never grows with level
        dungeon.LEVELING["global"]["xp_per_level"], dungeon.max_level(actor.subclass),
    )
    if level_result["xp_awarded"] > 0:
        log_lines.append(f"+{level_result['xp_awarded']} XP")
    if level_result["levels_gained"] > 0:
        actor.level = level_result["new_level"]
        hp_delta = growth["level_hp_gain"] * level_result["levels_gained"]
        atk_delta = growth["level_atk_gain"] * level_result["levels_gained"]
        def_delta = growth["level_def_gain"] * level_result["levels_gained"]
        spatk_delta = growth["level_spatk_gain"] * level_result["levels_gained"]
        actor.max_hp += hp_delta
        actor.hp += hp_delta
        actor.atk += atk_delta
        actor.def_ += def_delta
        actor.spatk += spatk_delta
        if hasattr(actor, "base_stats"):  # keep the level-up when buffs reset next room
            for stat, delta in (("max_hp", hp_delta), ("atk", atk_delta), ("def_", def_delta), ("spatk", spatk_delta)):
                actor.base_stats[stat] += delta
        actor.unlocked_skills = dungeon.unlocked_skills(actor.main_class, actor.subclass, actor.level)
        plural = "s" if level_result["levels_gained"] > 1 else ""
        log_lines.append(f"🎉 Level up! Now level {actor.level} (+{level_result['levels_gained']} level{plural}).")

    eligible_drops = [
        drop for drop in monster.get("drops", [])
        # All In drops gear and quest items only: materials/consumables/housing drops are noise at
        # the level cap and gear is the whole point of the mode, but quest items (story drops like
        # the Sauce-Stained Pages) shouldn't lock a storyline out of the mode players live in.
        if (not all_in_tier or drop["kind"] in ("equipment", "quest_item"))
        and (
            drop.get("requires") is None
            or await quests.trigger_satisfied(guild_id, actor.user_id, drop["requires"])
        )
        and not (
            drop.get("once")
            and await asyncio.to_thread(
                db.get_flag, guild_id, actor.user_id, dungeon.drop_once_flag_key(drop["item_id"])
            )
        )
    ]
    once_ids = {drop["item_id"] for drop in eligible_drops if drop.get("once")}
    gated_monster = {**monster, "drops": eligible_drops}
    for dropped in dungeon.roll_drops(gated_monster, chance_mult):
        kind = dropped["_drop_kind"]
        # Claim the "once" flag atomically before granting, so two kills settling at the same
        # moment can't both hand it out.
        if dropped["id"] in once_ids and not await asyncio.to_thread(
            db.set_flag_if_zero, guild_id, actor.user_id, dungeon.drop_once_flag_key(dropped["id"]), 1,
        ):
            continue
        if kind == "equipment" and all_in_tier:
            rolled_id = all_in.roll_item_id(dropped["id"], all_in_tier)
            await asyncio.to_thread(db.store_equipment_item, guild_id, actor.user_id, rolled_id)
            log_lines.append(
                f"⚔️ Found **{dungeon.EQUIPMENT[rolled_id]['name']}** (item level {all_in.all_in_level()}) "
                f"— stored in `!equipment`."
            )
        elif kind == "equipment":
            await asyncio.to_thread(db.store_equipment_item, guild_id, actor.user_id, dropped["id"])
            log_lines.append(f"⚔️ Found **{dropped['name']}** — stored in `!equipment`.")
        elif kind == "material":
            await asyncio.to_thread(db.add_inventory_item, guild_id, actor.user_id, dropped["id"])
            log_lines.append(f"⛏️ You scavenge some **{dropped['name']}**.")
        elif kind == "consumable":
            await asyncio.to_thread(db.add_inventory_item, guild_id, actor.user_id, dropped["id"])
            log_lines.append(f"🧪 Found **{dropped['name']}** — check `!inventory`.")
        elif kind == "quest_item":  # resolved here, same as housing_item below -- see dungeon.roll_drops
            item = quests.QUEST_ITEMS[dropped["id"]]
            await asyncio.to_thread(db.add_inventory_item, guild_id, actor.user_id, dropped["id"])
            log_lines.append(f"{item['emoji']} Found a **{item['name']}**... check `!inventory`.")
        else:  # "housing_item" -- dungeon.roll_drops couldn't resolve its name itself, see its own docstring
            item = housing.HOUSING_ITEMS[dropped["id"]]
            await asyncio.to_thread(db.add_inventory_item, guild_id, actor.user_id, dropped["id"])
            log_lines.append(f"🛋️ Found **{item['name']}** — check `!inventory`.")

    await quests.record_progress(guild_id, actor.user_id, "kill_monster", monster_id=monster["id"])

    quest_item = await quests.roll_item_drop(guild_id, actor.user_id, room_id, monster["id"])
    if quest_item is not None:
        log_lines.append(f"{quest_item['emoji']} Found a **{quest_item['name']}**...")

    # One-off joke drop for exactly one player's very next kill, ever -- deliberately not a real
    # drop table entry on any monster (see achievements.py's "illiterate" for the sibling one-off
    # grant). Gated by a one-time flag so it fires on the first kill of his next delve and never
    # again, regardless of how many kills follow across however many delves after that.
    if actor.user_id == _LEGENDARY_PIECE_OF_SHIT_USER_ID:
        won = await asyncio.to_thread(
            db.set_flag_if_zero, guild_id, actor.user_id, _LEGENDARY_PIECE_OF_SHIT_FLAG, 1,
        )
        if won:
            await asyncio.to_thread(db.store_equipment_item, guild_id, actor.user_id, "legendary_piece_of_shit")
            item = dungeon.EQUIPMENT["legendary_piece_of_shit"]
            log_lines.append(
                f"{dungeon.RARITY_EMOJI['legendary']} Found **{item['name']}** — stored in `!equipment`."
            )


# --- Effect dispatch --------------------------------------------------------------------------
# Interprets the `effects` list on a skill (dungeon.SKILLS) or, later, a consumable
# (dungeon.CONSUMABLES) -- one handler per primitive type in dungeon.EFFECT_PARAM_SCHEMAS, each
# mutating `actor`/`monster_state`/`mods` in place. Lives here rather than in dungeon.py because
# these handlers mutate Discord-layer session objects -- the same reason the ability logic this
# replaces already lived here rather than in dungeon.py.
#
# `actor` (hp/max_hp/atk/def_) and `monster_state` (the current target -- a MonsterInstance when a
# player is acting, or the acting monster's own current target -- a DelveSession/PartyMember --
# when a monster is acting, see _resolve_monster_attack) are split into two params rather than one
# "session" because a party delve's monster state is shared across every member, while hp/atk/
# def_ belong to whichever one PartyMember is acting. Every caller passes whichever entity this
# action's opponent-targeted effects (def_shred, the *_debuff family) should land on -- self-
# targeted effects (heal/guard/buffs/the timed dodge/resist/hot ones) only ever touch `actor`
# and never read `monster_state` at all, so they behave identically regardless of who the opponent
# is.

# Effect types that make this action roll monster damage (as opposed to a pure utility action
# like Heal/Guard, which resolve entirely inside _apply_effects and skip the damage roll below).
DAMAGE_EFFECT_TYPES = {"damage_multiplier", "extra_attack"}


def _default_mods() -> dict:
    return {"multiplier": 1.0, "lifesteal_fraction": None, "extra_attack_multipliers": []}


def _actor_label(entity) -> str:
    """Subject-position label for a self-referring log line -- 'You' ONLY for a solo DelveSession
    (the one case where the reader is unambiguously the only possible subject), the monster's
    bolded name for a MonsterInstance, or a PartyMember's own bolded label otherwise. PartyMember
    used to also get 'You' unconditionally -- correct back when every ally-shaped effect (heal,
    buffs, dot/hot ticks, cleanse, sap's break line, ...) could only ever land on the caster
    themselves, but wrong the moment a party skill can be aimed at a DIFFERENT living ally (see
    PartyDelveSession.ally_target_for): "You recover 8 HP" reads as "the acting player healed
    themselves" even when they redirected the heal at a teammate. Naming a PartyMember explicitly
    here (matching how a damage line already names the acting member via subject_label, never
    "You") fixes that ambiguity for every effect that reaches this at once, in both party AND
    duels (DuelSession's combatants are PartyMembers too, and were equally ambiguous already).
    Solo is unaffected -- there's only ever one possible subject there. Grammatically this only
    ever precedes a base-form verb ('You attack') or a third-person one ('**Goblin** attacks' /
    '**Bob** attacks') -- see _verb for picking the right form."""
    if isinstance(entity, MonsterInstance):
        return f"**{entity.name}**"
    if isinstance(entity, DelveSession):
        return "You"
    return f"**{entity.label}**"


def _possessive_label(entity) -> str:
    """Possessive-position label -- 'Your' / "**Goblin**'s" / "**Bob**'s" -- for log lines like
    "Your ATK rises" where the grammatical subject is the stat, not the entity itself, so no verb
    conjugation is needed regardless of which label this resolves to. See _actor_label for why a
    PartyMember gets their own bolded label rather than 'Your'."""
    if isinstance(entity, MonsterInstance):
        return f"**{entity.name}**'s"
    if isinstance(entity, DelveSession):
        return "Your"
    return f"**{entity.label}**'s"


def _verb(entity, base: str) -> str:
    """Base form ('recover') for 'You' (a solo DelveSession), third-person -s form ('recovers') for
    everything else -- a MonsterInstance or a named PartyMember alike, now that both are named in
    the third person by _actor_label. The one piece of English _actor_label alone can't paper
    over."""
    return base if isinstance(entity, DelveSession) else base + "s"


def _possessive_pronoun(entity) -> str:
    """'its' for a monster, 'your' for the one-and-only solo player, 'their' for a named
    PartyMember -- the pronoun equivalent of _actor_label's three-way split, needed wherever a log
    line refers back to the entity mid-sentence instead of at the start (e.g. "raises their
    guard") rather than restarting with _possessive_label."""
    if isinstance(entity, MonsterInstance):
        return "its"
    if isinstance(entity, DelveSession):
        return "your"
    return "their"


def _combatant_name(entity) -> str:
    """Subject-position name for an entity in the monster_state/opponent role -- a MonsterInstance's
    bolded name (PvE, the usual case), a PartyMember's own bolded label (a duel opponent, or a
    living ally now that "target" can aim any effect at one), or (lowercase, mid-sentence) "you" for
    a solo DelveSession -- possible now that an effect's own "target": "self"/"ally" can land
    damage/enemy-shaped effects on the solo player themselves, something a solo DelveSession was
    never on the receiving end of before "target" existed. An actor's own SUBJECT-position
    self-referential lines still go through _actor_label/_possessive_label ("You"/"Your", capitalized,
    sentence-initial) unchanged -- this is only for naming whoever an effect landed ON, from the
    caster's own point of view, which reads naturally lowercase mid-sentence even when that
    happens to be the caster themselves ("you attack yourself for 5 damage")."""
    if isinstance(entity, MonsterInstance):
        return f"**{entity.name}**"
    if isinstance(entity, DelveSession):
        return "you"
    return f"**{entity.label}**"


def _combatant_possessive(entity) -> str:
    if isinstance(entity, DelveSession):
        return "your"
    return f"{_combatant_name(entity)}'s"


def _apply_timed_effect(actor, effect_type: str, value, duration: int, log_lines: list[str], message: str) -> None:
    """Shared by every timed-effect handler (dodge_buff/resist_buff/dot/hot, and sap/stun): refreshes
    an existing entry of this type on `actor.timed_effects` in place rather than stacking a second
    one, or appends a fresh entry if there wasn't one. Despite the parameter name, `actor` here is
    just "whichever entity this lands on" -- the ally-shaped four pass the caster, sap/stun (enemy-
    targeted) pass `monster_state` instead."""
    existing = next((e for e in actor.timed_effects if e["type"] == effect_type), None)
    if existing is not None:
        existing["value"] = value
        existing["remaining"] = duration
    else:
        actor.timed_effects.append({"type": effect_type, "value": value, "remaining": duration})
    log_lines.append(message)


def _effect_damage_multiplier(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    mods["multiplier"] *= effect["value"]


def _effect_execute_multiplier(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    # ENEMY_TARGETED (not MODS_ONLY), so monster_state here is the real resolved target, not the
    # None a MODS_ONLY handler gets before targets are even chosen -- see dungeon.EFFECT_PARAM_
    # SCHEMAS' own comment on this type for why. No log line, same silent style as
    # _effect_damage_multiplier -- the eventual damage number already reflects the bonus.
    missing_frac = max(0.0, min(1.0, 1 - monster_state.hp / monster_state.max_hp))
    mods["multiplier"] *= effect["base"] + effect["scale"] * missing_frac


def _effect_heal_fraction(target, caster, effect: dict, log_lines: list[str], mods: dict):
    """Heals `target` for a fraction of THEIR OWN max HP -- effect["value"] is the base, multiplied
    by `caster`'s own SpAtk (debuff-adjusted, same as every other stat this game reads mid-fight)
    via dungeon.heal_multiplier, capped at dungeon.HEAL_FRACTION_CAP (see HEAL_SPATK_WEIGHT's own
    comment for the curve this produces). On-hit gear procs (_roll_on_hit_procs) scale too. `caster` is the same entity as `target` for a
    self-cast heal (_apply_self_effects passes actor in both slots) -- reads identically either
    way, since this only ever cares about whoever's casting, not whether that's also the target.

    mods.get("heal_scales_with_caster", True) gates the SpAtk scaling itself -- False for a
    consumable/equipment on-use cast (_resolve_player_action's `scales_with_caster` param, stashed
    into mods the same way _effect_lifesteal_fraction stashes its own value there), so an item's
    authored value heals exactly what it says on the tin, matching db.use_healing_item's
    out-of-combat flat-fraction behavior instead of quietly inheriting a healer skill's own
    progression curve. True (the default) preserves the original scaling for every skill/monster
    cast, which is what this curve was actually tuned around."""
    fraction = _scaled_heal_value(effect["value"], caster, mods)
    amount = round(target.max_hp * fraction)
    healed = min(target.max_hp, target.hp + amount) - target.hp
    target.hp += healed
    log_lines.append(f"{_actor_label(target)} {_verb(target, 'recover')} **{healed}** HP.")
    _handle_overheal(target, caster, amount - healed, effect, log_lines)


def _scaled_heal_value(value: float, caster, mods: dict) -> float:
    """A heal_fraction/hot value after the caster's SpAtk multiplier, or unchanged for an item's
    on-use cast (mods["heal_scales_with_caster"] False) or a casterless heal."""
    if caster is None or not mods.get("heal_scales_with_caster", True):
        return value
    multiplier = dungeon.heal_multiplier(caster.spatk - caster.spatk_debuff)
    return min(dungeon.HEAL_FRACTION_CAP, value * multiplier)


def _handle_overheal(target, caster, overheal: int, effect: dict, log_lines: list[str]) -> None:
    """Healing past full HP: Comps turns `effect`'s overheal_barrier share of it into a Barrier on
    the healed ally, and a Chaplain caster banks it on their Collection Plate."""
    if overheal <= 0:
        return
    if effect.get("overheal_barrier"):
        _add_barrier(target, round(overheal * effect["overheal_barrier"]), log_lines)
    if caster is not None:
        _fill_plate(caster, overheal)


def _effect_guard(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    # A one-shot "absorb the next hit" charge (actor.guard_charge), NOT a mods-dict entry -- under
    # dynamic turn order, an arbitrary number of *other* combatants' turns can fall between "I
    # guard" and "something actually hits me," so there's no single next call frame (the old
    # same-call mods dict) to stash this in. Consumed by _consume_guard_charge, called wherever
    # damage is next applied to this entity, whoever that ends up being.
    actor.guard_charge = effect["reduction"]
    log_lines.append(
        f"{_actor_label(actor)} {_verb(actor, 'raise')} {_possessive_pronoun(actor)} guard, ready to blunt the next blow."
    )


def _consume_guard_charge(defender, dmg: int, log_lines: list[str]) -> int:
    """If `defender` has an active guard_charge, reduces `dmg` by it and clears the charge (spent
    on this hit, whichever hit that turns out to be -- could be the very next action, or several
    turns later if nothing else has hit them since). Returns dmg unchanged if there's nothing to
    consume. Called at every point damage is applied to any entity, player or monster alike (full
    parity -- a monster's own Guard-shaped skill works the same way a player's does)."""
    if getattr(defender, "barrier", 0) and dmg > 0:
        absorbed = min(defender.barrier, dmg)
        defender.barrier -= absorbed
        log_lines.append(f"🫧 {_possessive_label(defender)} barrier soaks up **{absorbed}**.")
        dmg -= absorbed
        if dmg <= 0:
            return 0
    if defender.guard_charge is None:
        return dmg
    reduced = max(1, round(dmg * defender.guard_charge))
    defender.guard_charge = None
    log_lines.append(f"{_possessive_label(defender)} guard softens the blow — {reduced} damage instead of {dmg}.")
    return reduced


def _effect_lifesteal_fraction(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    mods["lifesteal_fraction"] = effect["value"]  # applied against total damage dealt, once known


def _effect_def_shred(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    monster_state.def_debuff += effect["value"]
    log_lines.append(f"{_combatant_possessive(monster_state)} defenses crumble by **{effect['value']}**.")


def _effect_extra_attack(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    mods["extra_attack_multipliers"].append(effect.get("multiplier", 1.0))


def _effect_atk_buff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    actor.atk += effect["value"]
    log_lines.append(f"{_possessive_label(actor)} ATK rises by **{effect['value']}** for the rest of the fight.")


def _effect_def_buff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    actor.def_ += effect["value"]
    log_lines.append(f"{_possessive_label(actor)} DEF rises by **{effect['value']}** for the rest of the fight.")


def _effect_spatk_buff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    actor.spatk += effect["value"]
    log_lines.append(
        f"{_possessive_label(actor)} {dungeon.stat_label('spatk')} rises by **{effect['value']}** for the rest of the fight."
    )


def _effect_hp_buff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    actor.max_hp += effect["value"]
    actor.hp += effect["value"]
    log_lines.append(f"{_possessive_label(actor)} max HP rises by **{effect['value']}** for the rest of the fight.")


def _effect_chip_gain(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    gained = max(0, min(effect["value"], actor.max_chips - actor.chips))
    actor.chips += gained
    log_lines.append(f"{_possessive_label(actor)} Chips rise by **{gained}**.")


def _effect_speed_buff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    actor.speed += effect["value"]
    log_lines.append(f"{_possessive_label(actor)} Speed rises by **{effect['value']}** for the rest of the fight.")


def _effect_atk_debuff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    monster_state.atk_debuff += effect["value"]
    log_lines.append(f"{_combatant_possessive(monster_state)} ATK falls by **{effect['value']}** for the rest of the fight.")


def _effect_spatk_debuff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    monster_state.spatk_debuff += effect["value"]
    log_lines.append(
        f"{_combatant_possessive(monster_state)} {dungeon.stat_label('spatk')} falls by **{effect['value']}** for the rest of the fight."
    )


def _effect_speed_debuff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    # speed_debuff is read live at every turn-order scheduling point (dungeon.preview_next_turns/
    # turn_interval, called wherever a combatants list is built) -- never cached, so this lands on
    # the very next scheduling decision, not just "future fights."
    #
    # Capped at half the target's base speed -- see _capped_speed_debuff for why speed can't take
    # an uncapped stack the way the other debuff stats can.
    before = monster_state.speed_debuff
    monster_state.speed_debuff = _capped_speed_debuff(monster_state, effect["value"])
    applied = monster_state.speed_debuff - before
    if applied <= 0:
        log_lines.append(
            f"{_combatant_possessive(monster_state)} Speed is already as low as it can go."
        )
        return
    log_lines.append(
        f"{_combatant_possessive(monster_state)} Speed falls by **{applied}** for the rest of the fight."
    )


def _effect_taunt(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    # A duel opponent (a PartyMember, not a MonsterInstance) has no .threat table -- there's no one
    # else for them to hit. In a duel a taunt Goads instead: their next turn is Attack only (see
    # _begin_duel_turn), never two of their turns in a row.
    if not hasattr(monster_state, "threat"):
        _goad(actor, monster_state, log_lines)
        return
    monster_state.threat[actor.user_id] = monster_state.threat.get(actor.user_id, 0) + effect["value"]
    monster_state.forced_target_id = actor.user_id
    log_lines.append(
        f"{_possessive_label(actor)} Threat against {_combatant_name(monster_state)} rises by **{effect['value']}** for the rest of the fight, "
        f"and its next attack is coming for them."
    )


def _goad(actor, target, log_lines: list[str]) -> None:
    """A duel taunt: `target`'s next turn is Attack only. Doesn't stack, and a duelist who was
    just Goaded can't be Goaded again on their very next turn (goad_immune, see _begin_duel_turn)."""
    name = _combatant_name(target)
    if target.goaded or target.goad_immune:
        log_lines.append(f"{dungeon.stat_emoji('goaded')} {name} won't take the bait again so soon.")
        return
    target.goaded = True
    log_lines.append(
        f"{dungeon.stat_emoji('goaded')} {_actor_label(actor)} {_verb(actor, 'get')} under {name}'s skin: "
        f"**{dungeon.stat_label('goaded')}**, their next turn is Attack only."
    )


def _effect_lower_threat(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    if not hasattr(monster_state, "threat"):
        log_lines.append("Threat means nothing between two players.")
        return
    monster_state.threat[actor.user_id] = monster_state.threat.get(actor.user_id, 0) - effect["value"]
    log_lines.append(
        f"{_possessive_label(actor)} Threat against {_combatant_name(monster_state)} falls by **{effect['value']}** for the rest of the fight."
    )


def _effect_dodge_buff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    _apply_timed_effect(
        actor, "dodge_buff", effect["value"], effect["duration"], log_lines,
        f"{_possessive_label(actor)} chance to dodge rises for **{effect['duration']}** more round(s).",
    )


def _effect_resist_buff(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    _apply_timed_effect(
        actor, "resist_buff", effect["value"], effect["duration"], log_lines,
        f"{_possessive_label(actor)} chance to resist rises for **{effect['duration']}** more round(s).",
    )


def _effect_dot(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    # Enemy-targeted like sap/stun below -- lands on `monster_state`, not the caster.
    _apply_timed_effect(
        monster_state, "dot", effect["value"], effect["duration"], log_lines,
        f"{_possessive_label(monster_state)} wounds will fester for **{effect['duration']}** round(s), "
        f"**{round(effect['value'])}** damage each.",
    )


def _effect_hot(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    # Scaled once at cast time by the caster's SpAtk, same multiplier as heal_fraction.
    value = _scaled_heal_value(effect["value"], monster_state, mods)
    _apply_timed_effect(
        actor, "hot", value, effect["duration"], log_lines,
        f"{_possessive_label(actor)} wounds will mend for **{effect['duration']}** more round(s).",
    )
    # Remember who cast it and its Comps share, so each tick's overheal can be routed (_tick_timed_effects).
    entry = next(e for e in actor.timed_effects if e["type"] == "hot")
    entry["caster"] = monster_state  # first-arg-shaped handlers get the caster in the second slot
    entry["overheal_barrier"] = effect.get("overheal_barrier")


def _steadying(target, log_lines: list[str]) -> bool:
    """Duel only: a duelist who just lost a turn to a stun/sap/charm can't lose the next one too
    (see _duel_turn_skip_line), so a new one aimed at them fails, visibly. Always False in PvE."""
    if not getattr(target, "lost_last_turn", False):
        return False
    log_lines.append(f"{_combatant_name(target)} is still shaking off the last one and won't go down that easy.")
    return True


def _effect_sap(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    if _steadying(monster_state, log_lines):
        return
    # Enemy-targeted (unlike the ally-shaped dodge_buff/resist_buff/hot above), so this lands on
    # `monster_state` -- see _apply_timed_effect's own note that it only cares about a
    # `.timed_effects` list, not which role its first arg plays. _actor_label now safely names any
    # of the three entity shapes (DelveSession/PartyMember/MonsterInstance) monster_state could be
    # here, so no separate helper is needed for this -- just the irregular "to be" conjugation
    # _verb's regular "+s" suffixing can't produce.
    subject = _actor_label(monster_state)
    verb, pronoun = ("are", "you") if isinstance(monster_state, DelveSession) else ("is", "they")
    _apply_timed_effect(
        monster_state, "sap", None, effect["duration"], log_lines,
        f"{subject} {verb} sapped for up to **{effect['duration']}** turn(s), or until {pronoun} take a hit.",
    )


def _effect_stun(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    if _steadying(monster_state, log_lines):
        return
    subject = _actor_label(monster_state)
    verb = "are" if isinstance(monster_state, DelveSession) else "is"
    _apply_timed_effect(
        monster_state, "stun", None, effect["duration"], log_lines,
        f"{subject} {verb} stunned for **{effect['duration']}** turn(s).",
    )


# --- Class resources ---------------------------------------------------------------------------
# Mage: Charge. A charge is a stored damage multiplier on the combatant (`.charge`, a dict, reset
# every fight with the other buffs -- _reset_fight_stats) that their next damaging special skill
# spends on every one of its hits (_resolve_player_action). `kind` says which skill shape built it.


def _charge_risk(effect: dict, charge: dict | None) -> float:
    """Chance the NEXT cast of `effect` (a charge or overload effect) backfires, given the caster's
    current charge -- the one place this rule lives, shared by the handlers and the skill buttons'
    risk labels."""
    if effect["type"] == "charge":
        stacks = charge["stacks"] if charge and charge["kind"] == "charge" else 0
        if stacks >= effect.get("max_stacks", 1):
            return 0.0  # already full -- a recast just refreshes, nothing to risk
        safe = effect.get("safe_stacks", effect.get("max_stacks", 1))
        return effect.get("short_chance", 0.0) if stacks + 1 > safe else 0.0
    rolls = charge.get("rolls", 0) if charge and charge["kind"] == "overload" else 0
    return min(1.0, effect.get("bust_chance", 0.0) * rolls)


def _effect_charge(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    who = _possessive_label(actor)
    current = actor.charge if actor.charge and actor.charge["kind"] == "charge" else None
    max_stacks = effect.get("max_stacks", 1)
    stacks = current["stacks"] if current else 0
    if stacks >= max_stacks:
        log_lines.append(f"⚡ {who} charge is already full (×{current['mult']:g}).")
        return
    if random.random() < _charge_risk(effect, current):
        actor.charge = None
        dmg = min(actor.hp - 1, round(actor.max_hp * effect.get("short_damage", 0.0)))
        if dmg > 0:
            actor.hp -= dmg
        hurt = f" and {_verb(actor, 'take')} **{dmg}** damage" if dmg > 0 else ""
        log_lines.append(f"💥 {_actor_label(actor)} {_verb(actor, 'short')} out{hurt}! The charge is lost.")
        return
    stacks += 1
    mult = round(effect["value"] + effect.get("step", 0) * (stacks - 1), 2)
    actor.charge = {"kind": "charge", "mult": mult, "stacks": stacks, "max_stacks": max_stacks}
    log_lines.append(f"⚡ {who} next spell is charged to **×{mult:g}**.")


def _effect_overload(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    current = actor.charge if actor.charge and actor.charge["kind"] == "overload" else None
    if current and random.random() < _charge_risk(effect, current):
        actor.charge = None
        duration = effect.get("bust_stun", 2)
        _apply_timed_effect(
            actor, "stun", None, duration, log_lines,
            f"💥 Overload busts! {_actor_label(actor)} {_verb(actor, 'lose')} the charge and "
            f"{'are' if isinstance(actor, DelveSession) else 'is'} stunned for **{duration}** turn(s).",
        )
        return
    mult = round(random.uniform(effect["min"], effect["max"]), 1)
    rolls = (current["rolls"] if current else 0) + 1
    actor.charge = {"kind": "overload", "mult": mult, "rolls": rolls}
    log_lines.append(f"🎲 Overload rolls **×{mult:g}** on {_possessive_pronoun(actor)} next spell.")


# Mage/Spades: Hex. A timed effect on the enemy that stores every point of damage it takes (fed by
# _on_damage_taken, so it counts the whole party) and detonates when it expires (_tick_timed_effects).


def _effect_hex(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    # The whole party feeds a hex, so its payout is scaled down by sqrt(party size) -- the same
    # curve party monster HP uses (dungeon.party_hp_multiplier). Solo is unchanged; a party of 4
    # gets half. Without this a full party's hex paid out ~4x a normal turn (party sim, All In 2).
    party_scale = 1 / dungeon.party_hp_multiplier(len(mods.get("ally_pool") or [actor]))
    existing = next((e for e in monster_state.timed_effects if e["type"] == "hex"), None)
    if existing is not None:  # a recast refreshes the timer and keeps what's stored so far
        existing.update(
            value=effect["value"], remaining=effect["duration"], cap=effect.get("cap"), scale=party_scale, owner=actor,
        )
    else:
        monster_state.timed_effects.append({
            "type": "hex", "value": effect["value"], "remaining": effect["duration"],
            "cap": effect.get("cap"), "stored": 0, "scale": party_scale, "owner": actor,
        })
    log_lines.append(
        f"🕯️ {_combatant_name(monster_state)} is hexed: every hit on them is stored for "
        f"{_possessive_pronoun(actor)} next **{effect['duration']}** turn(s), then it all comes due."
    )


def _detonate_hex(entity, hex_effect: dict, log_lines: list[str]) -> None:
    dmg = round(hex_effect.get("stored", 0) * hex_effect["value"] * hex_effect.get("scale", 1.0))
    if hex_effect.get("cap"):
        dmg = min(dmg, round(entity.max_hp * hex_effect["cap"]))
    if dmg <= 0:
        log_lines.append(f"🕯️ The hex on {_combatant_name(entity)} fizzles out with nothing stored.")
        return
    entity.hp -= dmg
    log_lines.append(f"🕯️💥 The hex on {_combatant_name(entity)} comes due for **{dmg}** damage!")
    _break_sap(entity, log_lines)


def _on_damage_taken(entity, dmg: int, log_lines: list[str]) -> None:
    """Everything that reacts to `entity` taking damage, from any source -- call right after the
    hp subtraction wherever damage lands (player hits, on-hit procs, DoT ticks, monster attacks).
    Breaks Sap, and feeds a running Hex (never the hex's own detonation -- see _detonate_hex)."""
    _break_sap(entity, log_lines)
    if dmg > 0:
        for eff in entity.timed_effects:
            if eff["type"] == "hex":
                eff["stored"] = eff.get("stored", 0) + dmg


# Meters: a points resource (`entity.meters[name]`) that exists only for a combatant with a skill
# that spends it unlocked (_meter_max), filled by a meter-specific rule and spent by that skill on
# one damage roll, x(1 + per_point x points). Hype (mage/Hearts): +1 whenever anyone in the party
# lands a hit or dodges. Grudge (fighter): +1 each time a monster hits you.
_METER_SPEND_TYPES = {"hype_spend": "hype", "grudge_spend": "grudge"}
_METER_SPEND_LINES = {
    "hype": "📣 The crowd goes wild! **{points}** Hype pumps this up **×{mult:g}**!",
    "grudge": "😤 Payback time! **{points}** Grudge turns into **×{mult:g}** damage!",
}


def _meter_spend_effect(entity, meter: str) -> dict | None:
    for skill in getattr(entity, "unlocked_skills", None) or []:
        for group in dungeon._effect_lists(skill):
            for effect in group:
                if _METER_SPEND_TYPES.get(effect["type"]) == meter:
                    return effect
    return None


def _meter_max(entity, meter: str) -> int:
    """How many points of `meter` `entity` can hold -- 0 if none of their unlocked skills spends it
    (so the meter only exists for builds that use it)."""
    effect = _meter_spend_effect(entity, meter)
    return effect.get("max_points", 10) if effect else 0


def _gain_meter(entities: list, meter: str, amount: int = 1) -> None:
    for entity in entities:
        cap = _meter_max(entity, meter)
        if cap and not getattr(entity, "knocked_out", False):
            entity.meters[meter] = min(cap, entity.meters.get(meter, 0) + amount)


def _effect_meter_spend(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    meter = _METER_SPEND_TYPES[effect["type"]]
    mods.setdefault("spent_meters", set()).add(meter)
    points = actor.meters.get(meter, 0)
    if not points:
        return
    mult = round(1 + effect["per_point"] * points, 2)
    mods["multiplier"] *= mult
    actor.meters[meter] = 0
    log_lines.append(_METER_SPEND_LINES[meter].format(points=points, mult=mult))


# Barrier: an absorb shield (`entity.barrier`, HP points) spent before HP by any hit that goes
# through _consume_guard_charge. Capped at BARRIER_CAP_FRACTION of max HP. Reset every fight.
BARRIER_CAP_FRACTION = 0.5


def _add_barrier(entity, amount: int, log_lines: list[str]) -> None:
    cap = round(entity.max_hp * BARRIER_CAP_FRACTION)
    gained = max(0, min(cap, entity.barrier + amount) - entity.barrier)
    if gained:
        entity.barrier += gained
        log_lines.append(f"🫧 {_actor_label(entity)} {_verb(entity, 'gain')} a **{gained}**-point barrier.")


# Fighter resources that react to a monster's hit landing (_after_monster_hit).


def _effect_counter(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    _apply_timed_effect(
        actor, "counter", effect["value"], effect["duration"], log_lines,
        f"🥊 {_actor_label(actor)} {_verb(actor, 'put')} {_possessive_pronoun(actor)} fists up: every hit taken "
        f"gets **{round(effect['value'] * 100)}%** sent back for **{effect['duration']}** turn(s).",
    )


def _effect_workmans_comp(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    hits = effect.get("max_hits", 3)
    _apply_timed_effect(
        actor, "workmans_comp", effect["value"], effect["duration"], log_lines,
        f"🦺 {_actor_label(actor)} {_verb(actor, 'step')} into the line of fire: the next **{hits}** hit(s) taken "
        f"pay **{effect['value']:g}** Chips each.",
    )
    # Recasting refreshes the hit allowance too, not just the duration _apply_timed_effect resets.
    next(e for e in actor.timed_effects if e["type"] == "workmans_comp")["hits_left"] = hits


def _effect_blood_in_water(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    cap = max(1, monster_state.speed // 2)  # the same floor _capped_speed_debuff stops at
    bites = (monster_state.speed_debuff > 0) + (monster_state.hp < monster_state.max_hp / 2) + (monster_state.speed_debuff >= cap)
    if bites:
        mods["extra_attack_multipliers"].extend([effect["multiplier"]] * bites)
        log_lines.append(f"🦈 Blood in the water: **{bites}** extra bite(s)!")


def _effect_intercept(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    # `actor` is the ally this landed on, `caster` the one stepping in. Covering yourself is a no-op.
    if actor is caster:
        log_lines.append("🫂 Pick an ally to cover first.")
        return
    actor.protector = caster
    caster.intercept_value = effect["value"]
    log_lines.append(f"🫂 {_actor_label(caster)} {_verb(caster, 'cover')} {_combatant_name(actor)}: their next hit is coming through {_combatant_name(caster)} first.")


def _effect_collect_tab(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    owed = getattr(monster_state, "tab", 0)
    if not owed:
        return
    bonus = round(owed * effect["value"])
    mods.setdefault("flat_bonus", {})[id(monster_state)] = bonus
    monster_state.tab = 0
    log_lines.append(f"🧾 Collection time! {_combatant_name(monster_state)}'s **{owed}** tab adds **{bonus}** damage.")


def _tab_loot_mult(instance) -> float:
    """A dying monster's loot multiplier from its uncashed Tab (1.0 if none)."""
    if not getattr(instance, "tab", 0) or not instance.tab_loot:
        return 1.0
    per_point, cap = instance.tab_loot
    return 1 + min(cap, instance.tab * per_point)


def _after_monster_hit(monster, target, dmg: int, party: list, log_lines: list[str]) -> None:
    """Everything a landed (not dodged) monster hit on a player triggers, after the damage is
    applied: Grudge, the Collector's Tab, a Counter punching back, Workman's Comp refunding Chips, and
    an intercepting Minder's damage turning into a party Barrier. In a duel `monster` is the other
    duelist (see _resolve_player_action's `pvp`)."""
    if dmg <= 0:
        return
    _gain_meter([target], "grudge")
    tab_effect = next(
        (e for skill in getattr(target, "unlocked_skills", None) or [] for g in dungeon._effect_lists(skill)
         for e in g if e["type"] == "collect_tab"),
        None,
    )
    if tab_effect is not None and isinstance(monster, MonsterInstance):
        monster.tab += dmg
        monster.tab_loot = (tab_effect.get("loot_per_point", 0.01), tab_effect.get("loot_cap", 0.5))
    counter = next((e for e in target.timed_effects if e["type"] == "counter"), None)
    if counter is not None and monster.hp > 0:
        back = max(1, round(dmg * counter["value"]))
        monster.hp -= back
        log_lines.append(f"🥊 {_actor_label(target)} {_verb(target, 'hit')} back for **{back}**!")
        _on_damage_taken(monster, back, log_lines)
    pay = next((e for e in target.timed_effects if e["type"] == "workmans_comp"), None)
    if pay is not None and pay["hits_left"] > 0:
        pay["hits_left"] -= 1
        gained = max(0, min(round(pay["value"]), target.max_chips - target.chips))
        target.chips += gained
        if gained:
            log_lines.append(f"🦺 Workman's comp: {_possessive_label(target)} Chips rise by **{gained}**.")
    share = getattr(target, "intercepting", None)
    if share:
        target.intercepting = None
        for member in party:
            if not getattr(member, "knocked_out", False):
                _add_barrier(member, round(dmg * share), log_lines)


# --- Healer resources ----------------------------------------------------------------------------


def _effect_corner(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    if actor.corner_spent:
        log_lines.append(f"🥅 {_actor_label(actor)} already got back up once this fight.")
        return
    actor.corner = effect["value"]
    log_lines.append(f"🥅 {_actor_label(caster)} {_verb(caster, 'get')} in {_combatant_name(actor)}'s corner: one knockdown won't keep them down.")


def _try_corner(entity, log_lines: list[str]) -> None:
    """Call right before any in-combat "did this player just drop?" check: a cornered player at 0 HP
    gets back up instead (once per fight)."""
    if entity.hp <= 0 and getattr(entity, "corner", None):
        entity.hp = max(1, round(entity.max_hp * entity.corner))
        entity.corner = None
        entity.corner_spent = True
        log_lines.append(f"🥅 {_actor_label(entity)} {_verb(entity, 'beat')} the count and {_verb(entity, 'get')} back up with **{entity.hp}** HP!")


def _effect_pass_the_buck(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    moved = 0
    for ally in mods.get("ally_pool") or [actor]:
        keep = []
        for eff in ally.timed_effects:
            if eff["type"] in ("stun", "sap", "dot"):
                _apply_timed_effect(monster_state, eff["type"], eff["value"], eff["remaining"], [], "")
                moved += 1
            else:
                keep.append(eff)
        ally.timed_effects = keep
        for stat in ("atk_debuff", "def_debuff", "spatk_debuff"):
            amount = getattr(ally, stat)
            if amount:
                setattr(monster_state, stat, getattr(monster_state, stat) + amount)
                setattr(ally, stat, 0)
                moved += 1
        if ally.speed_debuff:
            monster_state.speed_debuff = _capped_speed_debuff(monster_state, ally.speed_debuff)
            ally.speed_debuff = 0
            moved += 1
    if moved:
        log_lines.append(f"🤝 Bad luck has to go somewhere: **{moved}** curse(s) get passed to {_combatant_name(monster_state)}.")
    else:
        log_lines.append("🤝 Nobody's carrying any bad luck to pass on.")


def _plate_skill(entity) -> dict | None:
    for skill in getattr(entity, "unlocked_skills", None) or []:
        for group in dungeon._effect_lists(skill):
            for effect in group:
                if effect["type"] == "plate_spend":
                    return effect
    return None


def _fill_plate(caster, amount: int) -> None:
    if amount > 0 and _plate_skill(caster) is not None:
        caster.plate = min(caster.max_hp, caster.plate + amount)


def _effect_plate_spend(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    plate, actor.plate = actor.plate, 0
    if not plate:
        log_lines.append("🍽️ The collection plate comes back empty.")
        return
    amount = max(1, round(plate * effect["value"]))
    log_lines.append(f"🍽️ The plate is passed: **{plate}** in donations go to work!")
    for ally in mods.get("ally_pool") or [actor]:
        healed = min(ally.max_hp, ally.hp + amount) - ally.hp
        ally.hp += healed
        if healed:
            log_lines.append(f"{_actor_label(ally)} {_verb(ally, 'recover')} **{healed}** HP.")
    for enemy in mods.get("enemy_pool") or []:
        if enemy.hp <= 0:
            continue
        enemy.hp -= amount
        log_lines.append(f"✨ {_combatant_name(enemy)} is smitten for **{amount}** damage.")
        _on_damage_taken(enemy, amount, log_lines)
        mods.setdefault("extra_hits", []).append(enemy)


def _effect_hook(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    existing = next((e for e in monster_state.timed_effects if e["type"] == "hook"), None)
    if existing is not None:
        existing.update(
            value=max(existing["value"], effect["value"]), remaining=effect["duration"],
            growth=effect.get("growth", 0), owner=actor,
        )
    else:
        monster_state.timed_effects.append({
            "type": "hook", "value": effect["value"], "remaining": effect["duration"],
            "growth": effect.get("growth", 0), "owner": actor,
        })
    log_lines.append(f"🪝 {_combatant_name(monster_state)} is hooked: every hit on them feeds the crew.")


def _drain_hook(attacker, entity, dmg: int, log_lines: list[str]) -> None:
    """A hit on a Hooked enemy heals the attacker; overflow past full HP becomes Barrier."""
    hook = next((e for e in entity.timed_effects if e["type"] == "hook"), None)
    if hook is None or dmg <= 0 or not hasattr(attacker, "barrier"):
        return
    drain = round(dmg * hook["value"])
    healed = min(attacker.max_hp, attacker.hp + drain) - attacker.hp
    attacker.hp += healed
    if healed:
        log_lines.append(f"🪝 {_actor_label(attacker)} {_verb(attacker, 'drain')} **{healed}** HP off the hook.")
    if drain - healed > 0:
        _add_barrier(attacker, drain - healed, log_lines)


# --- Rogue resources -----------------------------------------------------------------------------


def _actor_key(actor) -> int:
    return getattr(actor, "user_id", 0)


def _tells_config(actor) -> tuple[int, int]:
    """(max Tells per target, extra Tells for hitting a stunned target) across `actor`'s unlocked
    finishers -- (0, 0) if they have none, so non-rogues never mark anything."""
    cap = bonus = 0
    for skill in getattr(actor, "unlocked_skills", None) or []:
        for group in dungeon._effect_lists(skill):
            for effect in group:
                if effect["type"] == "tells_spend":
                    cap = max(cap, effect.get("max_points", 5))
                    bonus = max(bonus, effect.get("stunned_bonus", 0))
    return cap, bonus


def _gain_tells(actor, entity, mods: dict) -> None:
    if not hasattr(entity, "tells") or id(entity) in mods.get("tells_spent", ()):
        return
    cap, stunned_bonus = _tells_config(actor)
    if not cap:
        return
    key = _actor_key(actor)
    stunned = any(e["type"] == "stun" for e in entity.timed_effects)
    entity.tells[key] = min(cap, entity.tells.get(key, 0) + 1 + (stunned_bonus if stunned else 0))
    if isinstance(actor, PartyMember):
        entity.tell_names[key] = actor.player_name


def _effect_tells_spend(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    key = _actor_key(actor)
    tells = getattr(monster_state, "tells", {}).get(key, 0)
    mods.setdefault("tells_spent", set()).add(id(monster_state))
    if not tells:
        return
    monster_state.tells[key] = 0
    mult = round(1 + effect["per_point"] * tells, 2)
    mods["multiplier"] *= mult
    log_lines.append(f"🎯 Read like a book: **{tells}** Tell(s) make this hit **×{mult:g}**!")
    if effect.get("stun_at") and tells >= effect["stun_at"]:
        _effect_stun(actor, monster_state, {"duration": 2}, log_lines, mods)


def _effect_contract(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    monster_state.contract = {
        "owner": _actor_key(actor), "name": getattr(actor, "player_name", "you"),
        "step": effect["value"], "max": effect.get("max_bonus", 0.5), "bonus": 0.0,
    }
    log_lines.append(f"📜 There's a contract out on {_combatant_name(monster_state)}.")


def _contract_mult(actor, entity) -> float:
    contract = getattr(entity, "contract", None)
    return 1 + contract["bonus"] if contract and contract["owner"] == _actor_key(actor) else 1.0


def _advance_contract(actor, entity, log_lines: list[str]) -> None:
    """After `actor` lands a hit on `entity`: raise their contract bonus, or, on the kill, pay out
    an immediate extra turn (the caller then adds the usual one turn interval, netting zero)."""
    contract = getattr(entity, "contract", None)
    if not contract or contract["owner"] != _actor_key(actor):
        return
    if entity.hp <= 0:
        entity.contract = None
        actor.turn_clock -= dungeon.turn_interval(max(1, actor.speed - actor.speed_debuff))
        log_lines.append(f"📜 Contract fulfilled. {_actor_label(actor)} {_verb(actor, 'get')} another turn!")
    else:
        contract["bonus"] = min(contract["max"], round(contract["bonus"] + contract["step"], 2))


def _effect_charm(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    if _steadying(monster_state, log_lines):
        return
    _apply_timed_effect(
        monster_state, "charm", None, effect["duration"], log_lines,
        f"💘 {_combatant_name(monster_state)} is smitten for **{effect['duration']}** turn(s).",
    )


def _charmed_turn(monster, living_monsters: list, log_lines: list[str]) -> None:
    """A Smitten monster's whole turn: it attacks a random one of its own living allies with a
    plain hit instead of the party, or swoons if it's alone."""
    others = [m for m in living_monsters if m is not monster and m.hp > 0]
    if not others:
        log_lines.append(f"💘 **{monster.name}** is too smitten to fight and just stands there.")
        return
    victim = random.choice(others)
    dmg = dungeon.roll_damage(max(0, monster.atk - monster.atk_debuff), max(0, victim.def_ - victim.def_debuff))
    dmg = _consume_guard_charge(victim, dmg, log_lines)
    victim.hp -= dmg
    log_lines.append(f"💘 **{monster.name}** is smitten and turns on **{victim.name}** for **{dmg}**!")
    _on_damage_taken(victim, dmg, log_lines)


def _effect_pot_add(actor, caster, effect: dict, log_lines: list[str], mods: dict):
    cap = effect.get("max", 3)
    actor.pot = min(cap, round(actor.pot + effect["value"], 2))
    log_lines.append(f"💰 Into the pot. It's riding at **+{actor.pot:g}** now.")


def _effect_pot_cash(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    pot, actor.pot = actor.pot, 0.0
    if pot:
        mods["multiplier"] *= 1 + pot
        log_lines.append(f"💰 The pot pays out: **×{1 + pot:g}**!")


def _release_charge(actor, special: bool, mods: dict, log_lines: list[str]) -> None:
    """Spends `actor`'s stored charge on this damaging action, if it's a special (Magic) one --
    multiplies the main hit and every extra hit alike. A plain Attack leaves the charge stored."""
    charge = getattr(actor, "charge", None)
    if not charge or not special:
        return
    mult = charge["mult"]
    mods["multiplier"] *= mult
    mods["extra_attack_multipliers"] = [m * mult for m in mods["extra_attack_multipliers"]]
    actor.charge = None
    bolts = "⚡" * min(3, max(1, round(mult) - 1))
    log_lines.append(f"{bolts} {_possessive_label(actor)} charge releases: **×{mult:g}**!")


def _effect_cleanse_dot(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    before = len(actor.timed_effects)
    actor.timed_effects = [e for e in actor.timed_effects if e["type"] != "dot"]
    if len(actor.timed_effects) < before:
        log_lines.append(f"{_possessive_label(actor)} wounds stop festering.")
    else:
        log_lines.append(f"{_actor_label(actor)} {_verb(actor, 'find')} no lingering harm to cleanse.")


def _effect_cleanse_cc(actor, monster_state, effect: dict, log_lines: list[str], mods: dict):
    before = len(actor.timed_effects)
    actor.timed_effects = [e for e in actor.timed_effects if e["type"] not in ("sap", "stun")]
    if len(actor.timed_effects) < before:
        log_lines.append(f"{_possessive_label(actor)} head clears -- free to act again.")
    else:
        log_lines.append(f"{_actor_label(actor)} {_verb(actor, 'find')} no crowd control to cleanse.")


EFFECT_HANDLERS = {
    "damage_multiplier": _effect_damage_multiplier,
    "execute_multiplier": _effect_execute_multiplier,
    "heal_fraction": _effect_heal_fraction,
    "guard": _effect_guard,
    "lifesteal_fraction": _effect_lifesteal_fraction,
    "def_shred": _effect_def_shred,
    "extra_attack": _effect_extra_attack,
    "atk_buff": _effect_atk_buff,
    "def_buff": _effect_def_buff,
    "spatk_buff": _effect_spatk_buff,
    "hp_buff": _effect_hp_buff,
    "chip_gain": _effect_chip_gain,
    "speed_buff": _effect_speed_buff,
    "atk_debuff": _effect_atk_debuff,
    "spatk_debuff": _effect_spatk_debuff,
    "speed_debuff": _effect_speed_debuff,
    "taunt": _effect_taunt,
    "lower_threat": _effect_lower_threat,
    "dodge_buff": _effect_dodge_buff,
    "charge": _effect_charge,
    "overload": _effect_overload,
    "hex": _effect_hex,
    "hype_spend": _effect_meter_spend,
    "grudge_spend": _effect_meter_spend,
    "counter": _effect_counter,
    "workmans_comp": _effect_workmans_comp,
    "blood_in_water": _effect_blood_in_water,
    "intercept": _effect_intercept,
    "collect_tab": _effect_collect_tab,
    "corner": _effect_corner,
    "pass_the_buck": _effect_pass_the_buck,
    "plate_spend": _effect_plate_spend,
    "hook": _effect_hook,
    "tells_spend": _effect_tells_spend,
    "contract": _effect_contract,
    "charm": _effect_charm,
    "pot_add": _effect_pot_add,
    "pot_cash": _effect_pot_cash,
    "resist_buff": _effect_resist_buff,
    "dot": _effect_dot,
    "hot": _effect_hot,
    "sap": _effect_sap,
    "stun": _effect_stun,
    "cleanse_dot": _effect_cleanse_dot,
    "cleanse_cc": _effect_cleanse_cc,
}


def _apply_self_effects(
    actor, effects: list[dict], log_lines: list[str], mods: dict, monster_allies: list | None = None,
) -> None:
    """Runs every effect in `effects` that does NOT resolve to "enemy" (self/ally) against `actor`,
    exactly once regardless of how many enemies this action's own damage-shaped effect(s) end up
    reaching -- a self-buff shouldn't multiply just because an "aoe" damage effect is hitting the
    whole party. Mutates `mods` in place for any MODS_ONLY effect among them (a monster's
    damage_multiplier/extra_attack/lifesteal_fraction only ever configure `actor`'s own upcoming
    roll THIS turn -- there's no "every ally's roll" for those to configure, so they stay self-cast
    regardless of "aoe", same as a player's). Enemy-targeted effects are NOT run here -- see
    _resolve_monster_attack's own per-target loop for those.

    `monster_allies` (optional) is every OTHER living monster sharing this fight with `actor` --
    absent/empty for a solo monster or the last one standing, in which case "ally" collapses to
    self exactly as it always has. A non-MODS_ONLY effect resolved to "ally" with "aoe" set reaches
    `actor` plus every entry here (a real buff/heal/cleanse, not just a self-cast) -- this is what
    makes a "buffer" monster archetype possible, rather than "ally" quietly meaning "self" no
    matter what a skill author sets "aoe" to."""
    allies = monster_allies or []
    for effect in effects:
        target = effect.get("target") or dungeon.default_effect_target(effect["type"])
        if target == "enemy":
            continue
        if target == "ally" and effect.get("aoe") and allies and effect["type"] not in dungeon.MODS_ONLY_EFFECT_TYPES:
            # `actor` in the second slot for every entity here, not just itself -- every other
            # self/ally-shaped handler ignores it, but _effect_heal_fraction needs to know who's
            # actually casting to scale off THEIR SpAtk, not the ally receiving the heal.
            for entity in (actor, *allies):
                EFFECT_HANDLERS[effect["type"]](entity, actor, effect, log_lines, mods)
            continue
        # `actor` in both slots -- either genuinely "self", or "ally" with no one else to reach.
        EFFECT_HANDLERS[effect["type"]](actor, actor, effect, log_lines, mods)


CRIT_MULTIPLIER = 1.75  # what any crit means, wherever crit_chance below is nonzero


def _resolve_player_action(
    actor, ally_pool: list, enemy_pool: list, current_target,
    effects: list[dict], special: bool, verb: str, subject_label: str, possessive_label: str, drain_verb: str,
    moon_mult: float, equipped_items: list[dict], threat_gain: bool, log_lines: list[str],
    ally_target=None, is_plain_attack: bool = False, crit_chance: float = 0.0,
    scales_with_caster: bool = True, pvp: bool = False,
) -> list:
    """Resolves one player-cast action (skill/consumable/equipment on-use) -- the shared core of
    _resolve_combat_turn (solo), _resolve_party_turn (party), and _resolve_duel_turn (PvP). Those
    three differ only in `ally_pool` (solo/duel: always just [actor], nothing else to expand an
    ally-aoe effect to), `threat_gain` (party only -- a duel opponent has no .threat table, see
    _effect_taunt/_effect_lower_threat's own guard), the handful of solo/party/duel-phrased strings
    passed in, and their own kill-check/reward-loop shape once this returns. `enemy_pool`/
    `current_target` hold `MonsterInstance`s for solo/party (PvE) or a single-entry list containing
    the other duelist (a `PartyMember`) for a duel -- every access to them in here goes through
    _combatant_name (never a raw `.monster["name"]` read) specifically so this function doesn't
    need to know or care which kind it's holding. `ally_target` defaults to `actor` (self-cast, the
    only option before party ally-targeting existed) -- party passes whichever living ally the
    acting member has currently selected (PartyDelveSession.ally_target_for); solo/duel have no one
    else to pick, so they never need to pass anything different from the default. `is_plain_attack`
    is only ever True for a skill-less Attack -- see the `is_damage_action` line below for why this
    can't just be inferred from `effects` being empty anymore. `special` only picks ATK vs. Magic
    for the damage roll's own OUTPUT, unrelated to whether that damage (or anything else this action
    does) lands at all -- see the dodge/resist bullet below for that.

    Every effect independently resolves WHO it lands on from its own "target" (self/ally/enemy,
    dungeon.EFFECT_TARGETS -- defaulting per type via dungeon.default_effect_target so untouched
    content behaves exactly as before) and "aoe" bool -- fully decoupled from the effect's TYPE,
    which now only decides the *calling convention* (dungeon.MODS_ONLY_EFFECT_TYPES/
    ENEMY_TARGETED_EFFECT_TYPES/first-argument-shaped-by-omission, see those comments in
    dungeon.py) and, for a damage-shaped type, that it participates in the roll below at all:
      - mods-only effects (damage_multiplier/extra_attack/lifesteal_fraction) run once, configuring
        `mods` for the damage roll below. The roll's own target set comes from whichever
        damage-shaped mods effect is present (damage_multiplier if there is one, else the first
        extra_attack) resolving ITS OWN "target"/"aoe" -- self, a chosen ally (or every living
        ally), or the enemy (or every living enemy), same three-way choice everything else gets.
        `is_plain_attack` (no skill at all) has no effect to read, so it always resolves to
        `[current_target]`, matching its pre-"target" behavior exactly.
      - every other effect resolves to `[actor]` (self), `[ally_target]` or `ally_pool` (per its
        own "aoe"), or `[current_target]` or `enemy_pool` (per its own "aoe") -- whichever "target"
        says. Which positional argument EFFECT_HANDLERS[type] actually receives the resolved
        entity in is still fixed by TYPE (second argument for ENEMY_TARGETED_EFFECT_TYPES, first
        for everything else) -- "target" only ever changes WHICH entity fills that slot, never
        which slot gets filled.
      - avoidance depends on what's landing, never on the skill: damage is avoided by Dodge (the
        target's DEF) and everything else aimed at an enemy -- status effects, debuffs, taunts --
        by Resist (the target's Magic). Each is rolled at most ONCE per enemy entity this action
        touches, and only if the action actually carries that kind of effect for them; a damage +
        stun skill can land the hit and get the stun resisted, or the reverse. execute_multiplier
        counts as damage (it only scales the hit). An effect resolved to "self"/"ally" is never
        avoidable, regardless of its type -- a self-inflicted stun was never really "the attack"
        its caster could evade any more than a self-heal was.

    Returns every entity (of any kind -- self/ally included, not just a `MonsterInstance`, now that
    damage can land anywhere) that actually took damage this action (dodged/undamaged entities
    excluded) -- the caller runs its own kill-check/reward loop against exactly that list, and must
    itself guard for a non-monster entity in it (see _resolve_combat_turn's own comment on why).

    `scales_with_caster` defaults to True (a skill/plain-attack cast, unchanged) -- False for a
    consumable/equipment on-use cast (see _effect_heal_fraction's own docstring for why), stashed
    into `mods` right below so the one handler that reads it doesn't need its own extra parameter.

    `crit_chance` defaults to 0.0 (solo/party PvE never pass it, so behavior there is unchanged) --
    only the duel call site sets it, rolled independently per damaged entity, multiplying that hit's
    damage by CRIT_MULTIPLIER on success.

    `pvp` (duel only) makes a hit on the enemy duelist trigger the same player-was-hit reactions a
    monster hit does (_after_monster_hit, Hype on a dodge), since in a duel the "enemy" is a player."""
    if ally_target is None:
        ally_target = actor

    def resolve_targets(effect: dict) -> tuple[list, bool]:
        """(entities, is_enemy) for one effect -- is_enemy is what drives dodge-gating below,
        regardless of the effect's own type."""
        target = effect.get("target") or dungeon.default_effect_target(effect["type"])
        if target == "self":
            return [actor], False
        if target == "ally":
            return (ally_pool if effect.get("aoe") else [ally_target]), False
        return (enemy_pool if effect.get("aoe") else [current_target]), True

    mods_effects = [e for e in effects if e["type"] in dungeon.MODS_ONLY_EFFECT_TYPES]
    handler_effects = [e for e in effects if e["type"] not in dungeon.MODS_ONLY_EFFECT_TYPES]
    # `is_plain_attack` (true only for a skill-less Attack, which always passes effects=[] on
    # purpose) is what still makes an unconditional damage roll happen with an empty effects list --
    # deliberately NOT "not effects" alone, now that dungeon.resolve_cast_effects can hand a REAL
    # skill/item an empty list too (every effect whiffed its own independent "chance" roll). A skill
    # whose damage_multiplier itself missed its roll must deal no damage this turn, not silently
    # fall back to a guaranteed plain hit.
    is_damage_action = is_plain_attack or any(e["type"] in DAMAGE_EFFECT_TYPES for e in effects)

    mods = _default_mods()
    mods["heal_scales_with_caster"] = scales_with_caster
    mods["ally_pool"], mods["enemy_pool"] = ally_pool, enemy_pool  # for party-wide handlers (pass_the_buck, plate_spend)
    for e in mods_effects:
        EFFECT_HANDLERS[e["type"]](actor, None, e, log_lines, mods)

    handler_resolved = [(e, *resolve_targets(e)) for e in handler_effects]

    damage_targets: list = []
    damage_is_enemy = True
    if is_damage_action:
        damage_effect = next((e for e in mods_effects if e["type"] in DAMAGE_EFFECT_TYPES), None)
        if damage_effect is not None:
            damage_targets, damage_is_enemy = resolve_targets(damage_effect)
        else:
            damage_targets = [current_target]  # plain Attack, or a skill with no damage effect of its own

    # Dodge gates damage, Resist gates everything else aimed at an enemy -- each rolled once per
    # enemy entity, and only when this action carries that kind of effect for it. Self/ally-resolved
    # effects never touch either.
    dodged = {
        entity: random.random() < _defended_dodge_chance(entity, False)
        for entity in (damage_targets if damage_is_enemy else [])
    }
    status_targets = {
        entity for e, entities, is_enemy in handler_resolved
        if is_enemy and e["type"] not in dungeon.TARGET_DAMAGE_SCALER_TYPES for entity in entities
    }
    resisted = {entity: random.random() < _defended_dodge_chance(entity, True) for entity in status_targets}
    for entity, did_resist in resisted.items():
        if did_resist:
            log_lines.append(_resist_line(entity))

    for e, entities, is_enemy in handler_resolved:
        for entity in entities:
            if is_enemy and e["type"] not in dungeon.TARGET_DAMAGE_SCALER_TYPES and resisted[entity]:
                continue
            # A damage scaler's target dodging this hit means there's no hit for it to scale.
            if e["type"] in dungeon.TARGET_DAMAGE_SCALER_TYPES and dodged.get(entity):
                continue
            if e["type"] in dungeon.ENEMY_TARGETED_EFFECT_TYPES:
                EFFECT_HANDLERS[e["type"]](actor, entity, e, log_lines, mods)
            else:
                # `actor` (the original caster) in the second slot here, not None -- every other
                # self/ally-shaped handler still ignores it (their own signatures never read it),
                # but _effect_heal_fraction needs to know who's casting to scale off their SpAtk.
                EFFECT_HANDLERS[e["type"]](entity, actor, e, log_lines, mods)

    hit_entities: list = []
    total_dmg = 0
    if is_plain_attack:
        # A plain Attack rolls against its class's own attack_stat (Hustle or Moxie), in every
        # mode -- solo, party and duel all land here.
        special = dungeon.attack_is_special(actor.main_class)
    if is_damage_action:
        _release_charge(actor, special and not is_plain_attack, mods, log_lines)
        attacker_atk = (actor.spatk - actor.spatk_debuff) if special else (actor.atk - actor.atk_debuff)
        for entity in damage_targets:
            if damage_is_enemy and dodged[entity]:
                log_lines.append(f"{_combatant_name(entity)} dodges {possessive_label} {verb}!")
                if pvp:
                    _gain_meter([entity], "hype")  # same as dodging a monster
                continue
            eff_def = max(0, entity.def_ - entity.def_debuff)  # damage mitigation is always DEF now
            is_crit = crit_chance > 0 and random.random() < crit_chance
            crit_mult = CRIT_MULTIPLIER if is_crit else 1.0
            target_mult = _contract_mult(actor, entity)  # per target: only the contracted one gets it
            dmg = dungeon.roll_damage(attacker_atk, eff_def, mods["multiplier"] * moon_mult * crit_mult * target_mult)
            for extra_multiplier in mods["extra_attack_multipliers"]:
                dmg += dungeon.roll_damage(attacker_atk, eff_def, extra_multiplier * moon_mult * crit_mult * target_mult)
            dmg += mods.get("flat_bonus", {}).get(id(entity), 0)  # a cashed Tab, see _effect_collect_tab
            # Guard reduction is consumed here (against the TARGET's own charge, if any -- any
            # entity can guard itself, full parity) before lifesteal/on-hit procs read `dmg`.
            dmg = _consume_guard_charge(entity, dmg, log_lines)
            entity.hp -= dmg
            total_dmg += dmg
            hit_entities.append(entity)
            crit_note = " 💥 Critical hit!" if is_crit else ""
            log_lines.append(f"{subject_label} {verb} {_combatant_name(entity)} for **{dmg}** damage.{crit_note}")
            _on_damage_taken(entity, dmg, log_lines)
            if pvp and damage_is_enemy:
                # A duelist hit by the other duelist reacts exactly as if a monster hit them
                # (Grudge, Counter, Workman's Comp...).
                _after_monster_hit(actor, entity, dmg, [entity], log_lines)
            _drain_hook(actor, entity, dmg, log_lines)
            _gain_tells(actor, entity, mods)
            _advance_contract(actor, entity, log_lines)
            # Threat only exists on a MonsterInstance -- damage that landed on self/an ally instead
            # (now possible with an unrestricted "target") has no threat table to update.
            if threat_gain and isinstance(entity, MonsterInstance):
                entity.threat[actor.user_id] = entity.threat.get(actor.user_id, 0) + dmg * dungeon.THREAT_PER_DAMAGE
            _roll_on_hit_procs(
                actor, entity, equipped_items, dmg, log_lines,
                special=special, moon_mult=moon_mult, threat_gain=threat_gain,
            )

    if mods["lifesteal_fraction"] and total_dmg:
        healed = min(actor.max_hp, actor.hp + round(total_dmg * mods["lifesteal_fraction"])) - actor.hp
        actor.hp += healed
        if healed:
            log_lines.append(f"{subject_label} {drain_verb} **{healed}** HP from the strike.")

    # Enemies a handler damaged outside the roll (the Chaplain's smite) still need kill checks.
    hit_entities += [e for e in mods.get("extra_hits", []) if e not in hit_entities]

    if hit_entities and damage_is_enemy:
        _gain_meter([a for a in ally_pool if not (a is actor and "hype" in mods.get("spent_meters", ()))], "hype")

    return hit_entities


def _defended_dodge_chance(defender, use_resist: bool) -> float:
    """`defender`'s chance to avoid one incoming thing: Dodge (use_resist False) against damage,
    rolled off their DEF, or Resist (use_resist True) against a status effect/debuff, rolled off
    their Magic/spatk -- which one is decided by what's landing, never by the skill (see
    _resolve_player_action's own docstring). dungeon.dodge_chance's base roll (that stat and the
    defender's current Speed, both debuff-adjusted) plus any active dodge_buff/resist_buff bonus
    from their own timed_effects, still capped at dungeon.DODGE_CAP (see dungeon.py's comment on
    DODGE_CAP)."""
    if use_resist:
        defense = max(0, defender.spatk - defender.spatk_debuff)
    else:
        defense = max(0, defender.def_ - defender.def_debuff)
    buff_type = "resist_buff" if use_resist else "dodge_buff"
    bonus = next((e["value"] for e in defender.timed_effects if e["type"] == buff_type), 0)
    speed = max(0, defender.speed - defender.speed_debuff)
    is_monster = isinstance(defender, MonsterInstance)
    return min(dungeon.DODGE_CAP, dungeon.dodge_chance(defense, speed, monster=is_monster) + bonus)


def _resist_line(entity) -> str:
    """The log line for `entity` resisting everything status-shaped an action aimed at them."""
    return f"{_actor_label(entity)} {_verb(entity, 'call')} the bluff, and none of it sticks."


def _tick_timed_effects(entities: list, log_lines: list[str], owned_on: list = ()) -> None:
    """One round's worth of DoT/HoT ticks + duration countdown, for every entity still in the
    fight (players and monsters alike -- both now carry timed_effects). A freshly-applied effect
    doesn't tick the round it's applied (that round's "hit" was the skill's own visible effect, if
    any) -- this is only ever called once per round, after that round's actions/counter-attacks
    are already resolved, so the first tick naturally lands the following round. Doesn't handle
    death/knockout itself from a DoT tick -- callers already check hp<=0 right after this runs.

    Caster-clock effects (Hex, Hook: an entry with an "owner") sit on an enemy but count down on
    the OWNER's turns, not the target's -- their payoff is the party's hits during the window, so a
    fast boss mustn't burn through it. `owned_on` is who the ticking entity's own such effects may
    sit on (the living enemies); a hex that expires there can kill one, so callers settle deaths. If
    the owner is down (KO'd/dead), the effect falls back to the target's own turns."""
    for entity in entities:
        for eff in entity.timed_effects:
            if _on_caster_clock(eff):
                continue  # counted down on its owner's turn instead (below)
            _step_timed_effect(entity, eff, log_lines)
        _expire_timed_effects(entity, log_lines)
        for target in owned_on:
            owned = [e for e in target.timed_effects if e.get("owner") is entity and _on_caster_clock(e)]
            for eff in owned:
                _step_timed_effect(target, eff, log_lines)
            if owned:
                _expire_timed_effects(target, log_lines)


def _on_caster_clock(eff: dict) -> bool:
    """Whether a timed effect counts down on its owner's turns (Hex/Hook while their caster is
    still up) rather than on the turns of the entity it sits on -- see _tick_timed_effects."""
    owner = eff.get("owner")
    return owner is not None and owner.hp > 0 and not getattr(owner, "knocked_out", False)


def _step_timed_effect(entity, eff: dict, log_lines: list[str]) -> None:
    """One tick of one timed effect sitting on `entity`: its per-tick payload, then -1 remaining."""
    if eff["type"] == "dot":
        # round(), not the raw stored value -- "dot" is documented (admin_schemas.py) as flat
        # damage, but nothing ever enforced that at content-authoring time, and at least one
        # skill (mage/spades' evolved fireball, now id curse_the_table) got authored with a
        # hot-style fraction (0.3) by
        # mistake. A literal float subtraction here doesn't just show a decimal once -- it
        # permanently turns entity.hp into a float for the rest of the fight (and beyond,
        # once db.set_current_hp persists it), so every hp/damage display after that ticks
        # shows decimals too. round() is the floor against that either way, content typo or not.
        dmg = round(eff["value"])
        entity.hp -= dmg
        log_lines.append(f"{_actor_label(entity)} {_verb(entity, 'take')} **{dmg}** damage from festering wounds.")
        _on_damage_taken(entity, dmg, log_lines)
    elif eff["type"] == "hot":
        amount = round(entity.max_hp * eff["value"])
        healed = min(entity.max_hp, entity.hp + amount) - entity.hp
        entity.hp += healed
        if healed:
            log_lines.append(f"{_actor_label(entity)} {_verb(entity, 'recover')} **{healed}** HP over time.")
        _handle_overheal(entity, eff.get("caster"), amount - healed, eff, log_lines)
    elif eff["type"] == "hook":
        eff["value"] = min(1.0, eff["value"] + eff.get("growth", 0))
    eff["remaining"] -= 1


def _expire_timed_effects(entity, log_lines: list[str]) -> None:
    """Drop `entity`'s run-out timed effects; an expiring Hex detonates."""
    expired_hexes = [e for e in entity.timed_effects if e["type"] == "hex" and e["remaining"] <= 0]
    entity.timed_effects = [e for e in entity.timed_effects if e["remaining"] > 0]
    for hex_effect in expired_hexes:
        _detonate_hex(entity, hex_effect, log_lines)


def _break_sap(entity, log_lines: list[str]) -> None:
    """Sap breaks the instant `entity` takes damage from any source -- called at every point damage
    lands on any entity's hp (mirrors _consume_guard_charge's call-site pattern), including this
    same hit if it was a Sap-and-damage combo skill (dungeon.py's own comment on the "sap"/"stun"
    schema entries explains why that combo is a trap for a content author, not a bug here). A no-op
    if no sap is active."""
    before = len(entity.timed_effects)
    entity.timed_effects = [e for e in entity.timed_effects if e["type"] != "sap"]
    if len(entity.timed_effects) < before:
        log_lines.append(f"{_possessive_label(entity)} sap breaks from the hit!")


def _active_cc_type(entity) -> str | None:
    """Whether `entity`'s own turn, about to come up, should be skipped for an active stun/sap --
    "stun" or "sap" (for the skip line's wording) or None. Must be read BEFORE _tick_timed_effects
    runs for this entity's turn, not after: the tick's own decrement-then-filter step would already
    have dropped a just-expired entry by the time an after-tick check ran, silently skipping one
    turn fewer than the effect's own duration promised."""
    return next((e["type"] for e in entity.timed_effects if e["type"] in ("stun", "sap")), None)


def _crowd_control_skip_line(entity, cc_type: str) -> str:
    word = "stunned" if cc_type == "stun" else "sapped"
    return f"{_actor_label(entity)} {_verb(entity, 'skip')} {_possessive_pronoun(entity)} turn, {word}!"


def _roll_on_hit_procs(
    actor, monster_state, equipped_items: list[dict], dmg: int, log_lines: list[str],
    *, special: bool, moon_mult: float, threat_gain: bool,
) -> None:
    """After a damage-dealing hit lands (never on a dodge or a non-damage action -- callers only
    reach this once `dmg` is known), independently rolls each of `actor`'s equipped items' own
    on_hit effect (if any) against its own `chance`. Two types are special-cased instead of going
    through EFFECT_HANDLERS, because their handlers don't apply anything themselves -- they only
    set a `mods` flag a *calling* combat function reads back at one fixed point in its own body,
    a window that's already closed by the time an on-hit proc fires (see dungeon.py's own comment
    on ON_HIT_EQUIPMENT_EFFECT_TYPES):
      - `lifesteal_fraction` applies directly against this hit's own already-known `dmg`, the same
        formula the primary hit's own lifesteal already uses.
      - `extra_attack` rolls and deals a genuine second hit against `monster_state` right here
        (same atk/def/moon formula the primary hit's own extra_attack-from-mods uses, just against
        a fresh dungeon.roll_damage call of its own), including guard consumption, sap-breaking,
        and threat gain -- everything the primary hit itself does except a fresh dodge roll (an
        on-hit proc only ever fires once a hit has already landed, so its own bonus swing is
        treated as guaranteed too, same as the mods-driven version never gets an independent dodge
        check either). Deliberately NOT recursive -- this bonus hit doesn't itself roll on_hit
        procs again, so a proc can't cascade into more procs.
    Every other on_hit-eligible type is fully self-contained (only ever touches `actor`/
    `monster_state`), so it dispatches through the normal EFFECT_HANDLERS unchanged. Called once
    per damaged entity by its caller's own per-target loop, so an AOE action's on_hit procs already
    resolve independently per target with no special-casing needed here."""
    for item in equipped_items:
        for effect in item["effects"]:
            if effect.get("trigger") != "on_hit" or random.random() >= effect["chance"]:
                continue
            if effect["type"] == "lifesteal_fraction":
                healed = min(actor.max_hp, actor.hp + round(dmg * effect["value"])) - actor.hp
                actor.hp += healed
                if healed:
                    log_lines.append(f"{item['name']} drains **{healed}** HP from the strike.")
            elif effect["type"] == "extra_attack":
                attacker_atk = (actor.spatk - actor.spatk_debuff) if special else (actor.atk - actor.atk_debuff)
                eff_def = max(0, monster_state.def_ - monster_state.def_debuff)  # mitigation is always DEF now
                extra_dmg = dungeon.roll_damage(attacker_atk, eff_def, effect.get("multiplier", 1.0) * moon_mult)
                extra_dmg = _consume_guard_charge(monster_state, extra_dmg, log_lines)
                monster_state.hp -= extra_dmg
                log_lines.append(f"{item['name']} strikes again at {_combatant_name(monster_state)} for **{extra_dmg}** damage!")
                _on_damage_taken(monster_state, extra_dmg, log_lines)
                if threat_gain and isinstance(monster_state, MonsterInstance):
                    monster_state.threat[actor.user_id] = (
                        monster_state.threat.get(actor.user_id, 0) + extra_dmg * dungeon.THREAT_PER_DAMAGE
                    )
            else:
                EFFECT_HANDLERS[effect["type"]](actor, monster_state, effect, log_lines, _default_mods())


def _resolve_monster_attack(
    attacker: "MonsterInstance", target_pool: list, default_target, moon_effect: str | None, log_lines: list[str],
    *, monster_group: list | None = None,
) -> tuple[list[tuple[object, int, bool]], dict | None, str | None, bool]:
    """One monster's turn -- either its plain attack or one of its own skills
    (dungeon.pick_monster_action, weighted by the monster's own attack_chance vs. each skill's own
    chance) -- against `default_target` (anything with `.def_`/`.spatk`/`.hp`/`.timed_effects` -- a
    DelveSession or PartyMember) normally, or every entry in `target_pool` instead when the picked
    skill's own damage-shaped effect is flagged "aoe" (dungeon_view's own party call site is the
    only caller that ever passes more than one candidate in `target_pool`; solo always passes a
    single-entry pool since there's only ever one player to hit). The skill has to be picked here
    (not by the caller) specifically so this "how many targets" decision can be made from ITS
    result -- peeking it beforehand would mean rolling dungeon.pick_monster_action's own randomness
    twice. `monster_group` (every currently-living monster in this fight, `attacker` included --
    both call sites already have this on hand as `session.living_monsters()`) feeds
    dungeon.pick_monster_action its own `ally_count` gate (purely which skills are even eligible to
    be picked, unrelated to targeting) and doubles as the actual ally pool for the paragraph below.

    Any self/ally-targeted effect (heal/guard/buffs/the timed dodge/resist/dot/hot ones, and the
    mods-only damage_multiplier/extra_attack/lifesteal_fraction trio, which always configure the
    attacker's own upcoming roll and stay self-only regardless) applies via _apply_self_effects --
    to `attacker` alone by default, or to `attacker` plus every OTHER living monster in
    `monster_group` for a genuine buff/heal/cleanse flagged "target": "ally", "aoe": true (see that
    function's own docstring) -- a "buffer" monster's whole reason to exist. This runs exactly once
    regardless of how many entities the enemy-targeted effects go on to reach. Enemy-targeted
    effects (def_shred, the *_debuff family, and the damage roll itself) repeat once per target --
    each target gets its own independent rolls, Resist against the status effects and Dodge against
    the damage (see _defended_dodge_chance), negating only that target's own share of the action,
    not the others'. `dodged` in results means the damage was dodged; the status effects may still
    have landed. Damage MITIGATION (once a hit lands) is always DEF.

    Returns (results, skill-or-None, lifesteal_line, is_damage_action) where results is one
    (target, damage, dodged) tuple per entry actually targeted, in order -- callers apply damage/
    knockout themselves (solo and party handle the aftermath differently) and use skill/dodged to
    log their own "unleashes X" / "dodges" / "strikes" line(s). `is_damage_action` (False for a
    pure buff/debuff/CC skill with no damage_multiplier/extra_attack at all, e.g. feral_goo's
    Adhere) is what tells a caller whether to append a "for N damage" clause to that announcement
    at all -- a non-damage skill's `damage` in `results` is always 0, same number a damage skill
    that whiffed down to nothing would also produce, so the caller can't tell those two apart from
    `results` alone; this flag is the difference between "hit for 0" (misleading) and "no damage
    clause at all" (correct) in the log line. lifesteal_line is a ready-to-append string (or None)
    rather than being appended to log_lines here directly, on purpose -- it's only known once every
    target's damage is in, which is BEFORE the caller has appended its own "unleashes X for Y"
    announcement, so appending it here would read backwards (the drain narrated before the hit that
    caused it). Callers append it themselves, last, after their own announcement/flavor lines."""
    monster_group = monster_group or [attacker]
    skill = dungeon.pick_monster_action(attacker.monster, len(monster_group) - 1)
    special = bool(skill.get("special")) if skill else False
    effects = dungeon.resolve_cast_effects(skill) if skill else []

    enemy_effects = []
    self_effects = []
    for effect in effects:
        target = effect.get("target") or dungeon.default_effect_target(effect["type"])
        (enemy_effects if target == "enemy" else self_effects).append(effect)

    damage_effect = next((e for e in enemy_effects if e["type"] in DAMAGE_EFFECT_TYPES), None)
    targets = target_pool if (damage_effect and damage_effect.get("aoe")) else [default_target]

    mods = _default_mods()
    for effect in enemy_effects:
        if effect["type"] in dungeon.MODS_ONLY_EFFECT_TYPES:
            EFFECT_HANDLERS[effect["type"]](attacker, None, effect, log_lines, mods)
    monster_allies = [m for m in monster_group if m is not attacker]
    _apply_self_effects(attacker, self_effects, log_lines, mods, monster_allies)

    is_damage_action = skill is None or damage_effect is not None
    monster_moon_mult = _moon_combat_multiplier(moon_effect, "monster")
    attacker_atk = (attacker.spatk - attacker.spatk_debuff) if special else (attacker.atk - attacker.atk_debuff)
    non_damage_enemy_effects = [e for e in enemy_effects if e["type"] not in dungeon.MODS_ONLY_EFFECT_TYPES]

    results: list[tuple[object, int, bool]] = []
    total_dmg = 0
    for target in targets:
        # Same split as _resolve_player_action: Resist gates the status effects, Dodge the damage.
        if non_damage_enemy_effects and random.random() < _defended_dodge_chance(target, True):
            log_lines.append(_resist_line(target))
        else:
            for effect in non_damage_enemy_effects:
                EFFECT_HANDLERS[effect["type"]](attacker, target, effect, log_lines, mods)
        if is_damage_action and random.random() < _defended_dodge_chance(target, False):
            results.append((target, 0, True))
            continue
        target_def = max(0, target.def_ - target.def_debuff)  # damage mitigation is always DEF now
        dmg = 0
        if is_damage_action:
            dmg = dungeon.roll_damage(attacker_atk, target_def, mods["multiplier"] * monster_moon_mult)
            for extra_multiplier in mods["extra_attack_multipliers"]:
                dmg += dungeon.roll_damage(attacker_atk, target_def, extra_multiplier * monster_moon_mult)
            total_dmg += dmg
        results.append((target, dmg, False))

    lifesteal_line = None
    if mods["lifesteal_fraction"] and total_dmg:
        healed = min(attacker.max_hp, attacker.hp + round(total_dmg * mods["lifesteal_fraction"])) - attacker.hp
        attacker.hp += healed
        if healed:
            lifesteal_line = f"**{attacker.name}** drains **{healed}** HP from the strike."
    return results, skill, lifesteal_line, is_damage_action


async def _build_combat_view(session: DelveSession) -> "CombatView":
    """Fetches current consumable holdings fresh (unlike unlocked_skills, these change turn to
    turn as items get crafted/used) and builds a CombatView reflecting them."""
    held = await asyncio.to_thread(db.get_inventory, session.guild_id, session.user_id)
    usable_items = [
        {**dungeon.CONSUMABLES[item_id], "held_qty": qty} for item_id, qty in held.items()
        if item_id in dungeon.CONSUMABLES and qty > 0 and dungeon.usable_in_combat(dungeon.CONSUMABLES[item_id])
    ]
    return CombatView(session, usable_items)


async def _defer_if_needed(interaction: discord.Interaction | None) -> None:
    """Claims the interaction's first response with a bare defer (no-op if some earlier step in
    this same callback already responded, or if interaction is None -- party/duel turns can also
    advance from a timeout with nothing to respond to) -- buys the full ~15-minute followup window
    instead of the 3-second initial-response one, so a room render slow enough to blow that budget
    (an animated background, or a fight-intro/attack-animation GIF composites and encodes several
    extra frames -- see dungeon_render.render_room) doesn't turn into a 404 "Unknown interaction"
    when the eventual edit finally goes out. Called at the top of every solo/party/duel function
    that ends by rendering and sending exactly one response, since any of them can be the first
    response in its callback."""
    if interaction is not None and not interaction.response.is_done():
        await interaction.response.defer()


async def _edit_response(interaction: discord.Interaction, **kwargs) -> None:
    """The send half of _defer_if_needed's pairing -- edit_message if this interaction hasn't
    been responded to yet, edit_original_response (the followup-window equivalent) if
    _defer_if_needed already claimed the response earlier in this same callback. Every solo-combat
    render/response call site should go through this instead of calling
    interaction.response.edit_message directly, since whether an earlier defer happened isn't
    always visible at the call site."""
    if interaction.response.is_done():
        await interaction.edit_original_response(**kwargs)
    else:
        await interaction.response.edit_message(**kwargs)


async def _solo_death_embed(interaction: discord.Interaction, session: DelveSession, log_lines: list[str]) -> None:
    """Ends the delve (via _forfeit), sends the "You Have Fallen" embed as the interaction's own
    response, and (as a followup, per achievements.py's "response must go out first" ordering)
    awards killed_by_zgoolok if Z'Goolok is the one who did it -- shared by every place a solo
    player's hp can drop to 0 (their own action's aftermath, a monster's turn, or a DoT ticking as
    their own turn comes up), so there's one death screen, not one per cause."""
    await _defer_if_needed(interaction)
    currency = db.get_currency_name(session.guild_id)
    killed_by_zgoolok = any(m.monster["id"] == "z_goolok" for m in session.monsters)
    await _forfeit(session)
    embed = discord.Embed(
        title="💀 You Have Fallen",
        description="\n".join(log_lines) + f"\n\nYou're carried out of the dungeon empty-handed, losing this "
        f"delve's **{session.loot_total}** {currency} haul.",
        color=discord.Color.dark_red(),
    )
    await _edit_response(interaction, embed=embed, attachments=[], view=None)
    if killed_by_zgoolok:
        await achievements.try_award_many(
            interaction.followup.send, session.guild_id, session.user_id, session.display_name, ["killed_by_zgoolok"]
        )


async def _advance_solo_turns(
    interaction: discord.Interaction, session: DelveSession, log_lines: list[str], is_room_entry: bool = False,
) -> None:
    """Resolves consecutive automatic monster turns (per dungeon.preview_next_turns) until either
    the player's own turn comes up or the fight/room ends -- called both when entering/resuming a
    combat room (_build_room_display, log_lines seeded with room/monster flavor -- a fast enough
    monster group can land a hit before the player's very first action, a real CTB ambush) and
    after the player's own action resolves (_resolve_combat_turn's tail, right after their own
    turn_clock advances). Always ends by sending exactly one response via _edit_response (a bare
    _defer_if_needed up top buys the full followup window in case the render is slow) -- the
    player's own turn view, a death screen, or a room-cleared screen. A monster's own DoT-caused
    death is handled inline here (award the kill,
    `continue` the loop) rather than the old batch-collect-casualties pattern -- there's no longer
    a "round" to batch within, just this one monster's turn.

    `is_room_entry` (only True via _build_room_display, on every fresh combat-room arrival) plays
    the fight_intro banner on whichever render actually ends up being sent -- the player's own
    first turn here, same as any other. If a CTB ambush kills the player or clears the room before
    they ever get a turn, this loop exits through _solo_death_embed/_present_room_result instead,
    neither of which renders via _combat_embed, so the intro is simply skipped that one time rather
    than forced onto an unrelated screen.

    `last_attacker_slot` tracks whichever monster most recently actually took a swing (set right
    before _resolve_monster_attack, so a monster whose turn is skipped by CC or who dies before
    acting never sets it) -- the render this loop ends on plays THAT monster's tackle animation, a
    deliberate simplification for a fast CTB group landing several hits in a row before the
    player's turn comes back around: only the last of them gets animated, not a queue of all of
    them. Suppressed entirely on is_room_entry (fight_intro takes visual priority on that one
    render -- see render_room's own docstring for why the two aren't combined)."""
    await _defer_if_needed(interaction)
    moon_effect = moon.effect_for("dungeon")
    player_moon_mult = _moon_combat_multiplier(moon_effect, "player")
    last_attacker_slot: int | None = None
    while True:
        if not session.living_monsters():
            await _present_room_result(interaction, session, log_lines)
            return

        combatants = [{"id": None, "speed": max(0, session.speed - session.speed_debuff), "clock": session.turn_clock}]
        combatants += [
            {"id": m.slot, "speed": max(0, m.speed - m.speed_debuff), "clock": m.turn_clock}
            for m in session.living_monsters()
        ]
        next_id = dungeon.preview_next_turns(combatants, 1)[0]

        if next_id is None:
            # The player's own turn -- tick their own timed effects right as it comes up (a DoT
            # can end the fight here, before they ever get to act) then render and hand control
            # back. cc_type is read BEFORE the tick (see _active_cc_type's own docstring).
            cc_type = _active_cc_type(session)
            monsters_before = session.living_monsters()
            _tick_timed_effects([session], log_lines, owned_on=monsters_before)
            await _settle_monster_turn_deaths(session, monsters_before, log_lines, player_moon_mult)
            _try_corner(session, log_lines)
            if session.hp <= 0:
                await _solo_death_embed(interaction, session, log_lines)
                return
            if not session.living_monsters():
                continue  # their hex just finished the fight -- the top of the loop wraps it up
            if cc_type is not None:
                log_lines.append(_crowd_control_skip_line(session, cc_type))
                session.turn_clock += dungeon.turn_interval(max(1, session.speed - session.speed_debuff))
                continue
            embed, file = await _combat_embed(
                session, "\n".join(log_lines), fight_intro=is_room_entry,
                attack_slot=None if is_room_entry else last_attacker_slot,
            )
            view = await _build_combat_view(session)
            await _edit_response(interaction, embed=embed, attachments=[file], view=view)
            return

        monster = next(m for m in session.living_monsters() if m.slot == next_id)
        monster_cc_type = _active_cc_type(monster)
        monster_charmed = any(e["type"] == "charm" for e in monster.timed_effects)  # read before the tick, like cc
        _tick_timed_effects([monster], log_lines)
        monster.turn_clock += dungeon.turn_interval(max(1, monster.speed - monster.speed_debuff))
        if monster.hp <= 0:
            log_lines.append(f"**{monster.name}** succumbs to its wounds!")
            await _solo_award(session, monster, log_lines, player_moon_mult)
            continue  # never got to act this turn -- loop re-checks living_monsters() at the top
        if monster_cc_type is not None:
            log_lines.append(_crowd_control_skip_line(monster, monster_cc_type))
            continue
        if monster_charmed:
            monsters_before = session.living_monsters()
            _charmed_turn(monster, monsters_before, log_lines)
            await _settle_monster_turn_deaths(session, monsters_before, log_lines, player_moon_mult)
            continue

        last_attacker_slot = monster.slot
        monsters_before = session.living_monsters()
        results, monster_skill, lifesteal_line, is_damage_action = _resolve_monster_attack(
            monster, [session], session, moon_effect, log_lines,
            monster_group=session.living_monsters(),
        )
        _, monster_dmg, dodged = results[0]
        verb = f"unleashes **{monster_skill['name']}**" if monster_skill else "strikes back"
        if dodged:
            log_lines.append(f"You dodge **{monster.name}**'s attack!")
            _gain_meter([session], "hype")
        else:
            monster_dmg = _consume_guard_charge(session, monster_dmg, log_lines)
            dmg_clause = f" for **{monster_dmg}**" if is_damage_action else ""
            log_lines.append(f"**{monster.name}** {verb}{dmg_clause}.")
            if monster_skill and monster_skill.get("flavor"):
                log_lines.append(f"> {monster_skill['flavor']}")
            session.hp -= monster_dmg
            _on_damage_taken(session, monster_dmg, log_lines)
            _after_monster_hit(monster, session, monster_dmg, [session], log_lines)
            # Appended last, deliberately after the announcement/flavor above -- see
            # _resolve_monster_attack's own docstring for why this can't just be appended there.
            if lifesteal_line:
                log_lines.append(lifesteal_line)

        await _settle_monster_turn_deaths(session, monsters_before, log_lines, player_moon_mult)
        _try_corner(session, log_lines)
        if session.hp <= 0:
            await _solo_death_embed(interaction, session, log_lines)
            return


async def _resolve_combat_turn(
    interaction: discord.Interaction, session: DelveSession, effects: list[dict], verb: str, log_lines: list[str],
    special: bool = False, is_plain_attack: bool = False, scales_with_caster: bool = True,
) -> bool:
    """Resolves the player's own chosen action (plain Attack, a skill, or a consumed item) --
    applies `effects` via _resolve_player_action (each effect independently single-target or AOE
    per its own "aoe" flag -- solo's `ally_pool` is always just [session], nothing else to expand
    an ally-aoe effect to, but an enemy-aoe effect/attack still meaningfully hits every monster in
    a multi-monster solo room), then checks for a kill/room-clear per monster that took damage --
    then hands off to _advance_solo_turns for whatever happens next (automatic monster turns, in
    speed order, until the player's own turn comes back around). `verb` only matters if a damage
    roll happens (e.g. "attack", "unleash **Fireball**", "use **Healing Draught**") -- callers that
    only heal/buff never reach the line that reads it. `special` (ignored for a plain Attack, which uses
    the class's attack_stat instead -- see _resolve_player_action) picks ATK vs. Magic for the damage roll's own output -- set by callers from the triggering
    skill/item's own "special" flag. `is_plain_attack` (only ever True for a skill-less Attack) is forwarded straight to
    _resolve_player_action -- see its own note on why. Always returns True (this always consumes
    the turn -- any "can't do this right now" rejection happens before this is called)."""
    moon_effect = moon.effect_for("dungeon")
    player_moon_mult = _moon_combat_multiplier(moon_effect, "player")
    equipped_items = [dungeon.EQUIPMENT[iid] for iid in session.equipped.values()]
    hit = _resolve_player_action(
        session, [session], session.living_monsters(), session.current_target(), effects, special, verb,
        "You", "your", "drain", player_moon_mult, equipped_items, False, log_lines,
        is_plain_attack=is_plain_attack, scales_with_caster=scales_with_caster,
    )

    session.turn_clock += dungeon.turn_interval(max(1, session.speed - session.speed_debuff))

    # An unrestricted "target" means the player's own action can now damage themselves (a
    # self/ally-targeted damage_multiplier) -- checked BEFORE the monster-kill loop below (which
    # assumes every entry in `hit` is a MonsterInstance) and skips the rest of this turn entirely
    # if it happened, same "you're down" handling _advance_solo_turns already gives a
    # monster-inflicted death, just reached from this side instead.
    if session.hp <= 0:
        await _solo_death_embed(interaction, session, log_lines)
        return True

    hit_monsters = [target for target in hit if isinstance(target, MonsterInstance)]
    for target in hit_monsters:
        if target.hp <= 0:
            log_lines.append(f"**{target.name} is defeated!**")
            await _solo_award(session, target, log_lines, player_moon_mult)
    if hit_monsters and not session.living_monsters():
        await _present_room_result(interaction, session, log_lines)
        return True

    await _advance_solo_turns(interaction, session, log_lines)
    return True


async def _handle_action(interaction: discord.Interaction, session: DelveSession, skill: dict | None) -> bool:
    """`skill` is the unlocked skill dict the player chose (an Ability button), or None for a
    plain Attack. Returns whether this actually consumed the player's turn (False only for the
    not-enough-chips rejection, which leaves the calling CombatView live and waiting) -- callers
    use this to decide whether to stop() the view that dispatched them."""
    if skill is not None and skill["chip_cost"] > session.chips:
        await interaction.response.send_message("Not enough Chips to use that skill.", ephemeral=True)
        return False

    effects = dungeon.resolve_cast_effects(skill) if skill is not None else []
    special = bool(skill.get("special")) if skill is not None else False
    if skill is not None:
        session.chips -= skill["chip_cost"]
    verb = f"unleash **{skill['name']}**" if skill is not None else "attack"
    return await _resolve_combat_turn(
        interaction, session, effects, verb, [], special, is_plain_attack=skill is None,
    )


async def _handle_use_item(interaction: discord.Interaction, session: DelveSession, item: dict) -> bool:
    """Consumes one of `item` and resolves its effects as a full turn -- not gated by Chips
    (items are separately scarce, via what the crafting economy actually produces) but it still
    costs a turn and still draws the monster's counter-attack, so stockpiling items can't
    trivialize a fight for free."""
    consumed = await asyncio.to_thread(db.consume_inventory_item, session.guild_id, session.user_id, item["id"], 1)
    if not consumed:
        await interaction.response.send_message("You don't have that anymore.", ephemeral=True)
        return False
    verb = f"use **{item['name']}**"
    effects = dungeon.resolve_cast_effects(item)
    return await _resolve_combat_turn(
        interaction, session, effects, verb, [], item.get("special", False),
        scales_with_caster=False,
    )


async def _handle_cast_item(interaction: discord.Interaction, session: DelveSession, item: dict) -> bool:
    """Triggers `item`'s on_use effects as a full turn -- mechanically identical to
    _handle_use_item's consumable cast (same _resolve_combat_turn tail), just not consumed and
    gated by a once-per-fight-per-item flag (session.used_item_effects) instead of an inventory
    quantity."""
    if item["id"] in session.used_item_effects:
        await interaction.response.send_message("You've already used that this fight.", ephemeral=True)
        return False
    session.used_item_effects.add(item["id"])
    effects = [e for e in item["effects"] if e["trigger"] == "on_use"]
    verb = f"unleash **{item['name']}**"
    return await _resolve_combat_turn(
        interaction, session, effects, verb, [], item.get("special", False),
        scales_with_caster=False,
    )


async def _present_room_result(interaction: discord.Interaction, session: DelveSession, log_lines: list[str]):
    await _defer_if_needed(interaction)
    currency = db.get_currency_name(session.guild_id)
    room = session.rooms_by_id[session.current_room_id]
    next_room = session.group_next_override or room.get("next")

    embed = discord.Embed(title="🏆 Room Cleared!", description="\n".join(log_lines), color=discord.Color.gold())
    embed.add_field(name="Loot this delve", value=f"{session.loot_total} {currency}", inline=True)
    embed.add_field(name=dungeon.stat_label("hp"), value=f"{session.hp}/{session.max_hp}", inline=True)

    unlocks = await _record_delve_clear(
        session.guild_id, session.delve, session.all_in_tier,
        [(session.user_id, session.display_name, session.level)],
        room_id=session.current_room_id, is_ending=next_room is None,
    )
    if unlocks:
        embed.description += "\n" + "\n".join(unlocks)

    if next_room is None:
        balance = await asyncio.to_thread(db.update_balance, session.guild_id, session.user_id, session.loot_total)
        await asyncio.to_thread(db.set_current_hp, session.guild_id, session.user_id, session.hp)
        _cleanup(session)
        embed.description += f"\n\nYou've cleared the dungeon! Balance: **{balance}** {currency}."
        await _edit_response(interaction, embed=embed, attachments=[], view=None)
    else:
        embed.description += "\n\nRetreat with your loot, or push deeper for a tougher fight and better rewards?"
        view = RoomResultView(session, await _solo_heal_items(session))
        await _edit_response(interaction, embed=embed, attachments=[], view=view)
    await _award_room_achievement(
        interaction.followup.send, session.guild_id, room, [(session.user_id, session.display_name)],
    )


# --- Party combat ---------------------------------------------------------------------------
# Same CTB scheduling as solo (dungeon.preview_next_turns), just run across every living member
# AND every living monster at once instead of one player -- see _advance_party_turns, the party
# sibling of _advance_solo_turns.


def _party_turn_order_cards(session: PartyDelveSession) -> list[dict]:
    living_members = session.living_members()
    living_monsters = session.living_monsters()
    combatants = [
        {"id": m.user_id, "speed": max(0, m.speed - m.speed_debuff), "clock": m.turn_clock} for m in living_members
    ] + [
        {"id": m.slot, "speed": max(0, m.speed - m.speed_debuff), "clock": m.turn_clock} for m in living_monsters
    ]
    member_ids = {m.user_id for m in living_members}
    members_by_id = {m.user_id: m for m in living_members}
    monsters_by_slot = {m.slot: m for m in living_monsters}
    order = dungeon.preview_next_turns(combatants, TURN_ORDER_PREVIEW_COUNT)
    cards = []
    for cid in order:
        if cid in member_ids:
            member = members_by_id[cid]
            cards.append(_player_card(member.player_name, member.main_class, member.subclass, member))
        else:
            cards.append(_monster_card(monsters_by_slot[cid]))
    return cards


async def _party_combat_embed(
    session: PartyDelveSession, log_text: str, current_actor: PartyMember, fight_intro: bool = False,
    attack_slot: int | None = None,
) -> tuple[discord.Embed, discord.File]:
    living_monsters = session.living_monsters()
    title = f"🗡️ {living_monsters[0].monster['name']}" if len(living_monsters) == 1 else "🗡️ Combat"
    if session.all_in_tier:
        title = f"♠️ All In {session.all_in_tier} · {title}"
    embed = discord.Embed(title=title, description=log_text, color=discord.Color.dark_red())
    _apply_room_header(embed, session.rooms_by_id[session.current_room_id], session.all_in_tier)
    for m in session.members:
        if m.knocked_out:
            status = "💀 Knocked out"
        elif m.user_id == current_actor.user_id:
            status = f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(m.hp, 0)}/{m.max_hp}\n🪙 Chips {m.chips}/{m.max_chips} ⬅️ acting now"
        else:
            status = f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(m.hp, 0)}/{m.max_hp}\n🪙 Chips {m.chips}/{m.max_chips}"
        if not m.knocked_out:
            status = _with_status(status, m)
        embed.add_field(name=f"{m.marker} {m.label}".strip(), value=status, inline=True)
    # Only the currently-acting member's target is shown -- every other member's independent
    # target choice isn't relevant to the embed until it's their own turn.
    target_slot = session.target_for(current_actor).slot if living_monsters else None
    for m in living_monsters:
        marker = " ⬅️ target" if len(living_monsters) > 1 and m.slot == target_slot else ""
        embed.add_field(name=m.name, value=_with_status(f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(m.hp, 0)}/{m.max_hp}{marker}", m), inline=True)
    room = session.rooms_by_id[session.current_room_id]
    attack = _attack_animation(living_monsters, attack_slot)
    render_result = await asyncio.to_thread(
        dungeon_render.render_room, session.rooms_visited, [m.monster for m in living_monsters],
        _room_background_path(session.delve, room), turn_order=_party_turn_order_cards(session),
        fight_intro=fight_intro, attack=attack, tags=_scene_tags(living_monsters),
    )
    file, image_url = _room_image_file(render_result)
    embed.set_image(url=image_url)
    return embed, file


async def _usable_items_for(session: PartyDelveSession, actor: PartyMember) -> list[dict]:
    held = await asyncio.to_thread(db.get_inventory, session.guild_id, actor.user_id)
    return [
        {**dungeon.CONSUMABLES[item_id], "held_qty": qty} for item_id, qty in held.items()
        if item_id in dungeon.CONSUMABLES and qty > 0 and dungeon.usable_in_combat(dungeon.CONSUMABLES[item_id])
    ]


async def _build_party_combat_view(session: PartyDelveSession, actor: PartyMember) -> "PartyCombatView":
    return PartyCombatView(session, actor, await _usable_items_for(session, actor))


async def _send_party_update(
    interaction: discord.Interaction | None, session: PartyDelveSession,
    embed: discord.Embed, file: discord.File | None, view: discord.ui.View | None,
    ping_user_id: int | None = None,
):
    """Party combat can advance from either a live interaction (a member's own action) or a
    timeout (a stalled member's turn getting skipped, with no interaction to respond to) -- this
    is the one place that branches on which. Deletes and resends the table message every turn
    (uno_view._update_public_table / blackjack_view._send_or_edit_round's own repost pattern)
    instead of editing in place, so the freshest turn always lands at the bottom of the channel
    rather than getting buried under other chat. When ping_user_id is given (a living member's own
    turn coming up), also drops a small standalone mention tagging them -- blackjack_view's own
    "your turn" ping -- deleting the previous turn's tag first. The _defer_if_needed here is
    normally a no-op -- every caller already deferred before building embed/file (the slow part,
    when it renders via dungeon_render.render_room) -- but stays as a safety net for a caller that
    doesn't render an image at all (e.g. a party-wipe/room-cleared embed) and so never had reason
    to defer earlier."""
    channel = session.message.channel if session.message is not None else interaction.channel
    # The very first update for a session (session.message still None) is the party-start click
    # turning the lobby message itself into the first room/combat display -- interaction.message is
    # that lobby message in that one case, standing in for session.message as "what to delete".
    old_message = session.message if session.message is not None else (interaction.message if interaction is not None else None)
    await _defer_if_needed(interaction)
    try:
        session.message = await channel.send(embed=embed, file=file, view=view)
    except discord.HTTPException:
        return
    if old_message is not None:
        try:
            await old_message.delete()
        except discord.HTTPException:
            pass
    if session.ping_message is not None:
        try:
            await session.ping_message.delete()
        except discord.HTTPException:
            pass
        session.ping_message = None
    if ping_user_id is not None:
        try:
            session.ping_message = await channel.send(f"<@{ping_user_id}> — your turn!")
        except discord.HTTPException:
            pass


def _party_share_mults(session: PartyDelveSession, member: PartyMember) -> tuple[float, float]:
    """A party member's own (loot_mult, chance_mult) *party-share* factor for one kill's rewards --
    doesn't touch `member.loot_mult` (gear/buff-driven) or the moon event multiplier, both applied
    by the caller on top of this. Every member gets a full share of gold and full drop chances,
    leader or not, so partying up never costs anyone loot (it used to be leader 1.0x / joiners
    0.5x outside raids). All In parties go further: drop chances rise with party size
    (all_in.party_drop_mult), since the high tiers are tuned around groups. `member` is unused now
    but kept so a per-member rule can come back without touching every caller."""
    if session.all_in_tier:
        return 1.0, all_in.party_drop_mult(len(session.members))
    return 1.0, 1.0


async def _advance_party_turns(
    interaction: discord.Interaction | None, session: PartyDelveSession, log_lines: list[str],
    is_room_entry: bool = False,
) -> None:
    """Party sibling of _advance_solo_turns: resolves consecutive automatic monster turns (per
    dungeon.preview_next_turns, scheduled across every living member AND every living monster at
    once -- member ids are real Discord user_ids, monster ids are their small 0-3 slot, so the two
    id spaces never collide) until either some living member's own turn comes up or the fight/room
    ends. Called both when entering/resuming a combat room (_build_party_room_display, log_lines
    seeded with room/monster flavor -- a fast enough monster group can land a hit before anyone's
    very first action, a real CTB ambush) and after a member's own action or a timed-out skip
    resolves (both advance that member's own turn_clock first, then call this). Always ends by
    sending exactly one response via _send_party_update -- the next acting member's own turn view,
    a party-wipe screen, or a room-cleared screen. A monster's own DoT-caused death is handled
    inline here (award the kill to every living member, `continue` the loop) rather than the old
    batch-collect-casualties pattern -- there's no longer a "round" to batch within.

    `is_room_entry` -- see _advance_solo_turns' own docstring, same idea: only True via
    _build_party_room_display, on every fresh combat-room arrival, and only actually plays if this
    loop's first rendered screen turns out to be a living member's own turn rather than a wipe/
    room-clear. `last_attacker_slot` is the same tracking/tradeoff as _advance_solo_turns' own --
    whichever monster most recently actually attacked (not skipped by CC, not dead before acting)
    gets its tackle animation on whichever render this loop ends on, suppressed on is_room_entry."""
    await _defer_if_needed(interaction)
    moon_effect = moon.effect_for("dungeon")
    player_moon_mult = _moon_combat_multiplier(moon_effect, "player")
    last_attacker_slot: int | None = None
    while True:
        if not session.living_monsters():
            await _present_party_room_result(interaction, session, log_lines)
            return

        if not session.living_members():
            killed_by_zgoolok = any(m.monster["id"] == "z_goolok" for m in session.monsters)
            members = list(session.members)
            for m in members:
                await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            _cleanup(session)
            embed = discord.Embed(
                title="💀 Your Party Has Fallen",
                description="\n".join(log_lines) + "\n\nEveryone's down — the party stumbles out empty-handed, "
                "losing every haul from this delve.",
                color=discord.Color.dark_red(),
            )
            await _send_party_update(interaction, session, embed, None, None)
            if killed_by_zgoolok:
                send = session.message.channel.send if session.message is not None else interaction.channel.send
                for m in members:
                    await achievements.try_award_many(send, session.guild_id, m.user_id, m.label, ["killed_by_zgoolok"])
            return

        combatants = [
            {"id": m.user_id, "speed": max(0, m.speed - m.speed_debuff), "clock": m.turn_clock}
            for m in session.living_members()
        ] + [
            {"id": m.slot, "speed": max(0, m.speed - m.speed_debuff), "clock": m.turn_clock}
            for m in session.living_monsters()
        ]
        next_id = dungeon.preview_next_turns(combatants, 1)[0]
        member_ids = {m.user_id for m in session.living_members()}

        if next_id in member_ids:
            # A living member's own turn -- tick their own timed effects right as it comes up (a
            # DoT can knock them out here, before they ever get to act). cc_type is read BEFORE the
            # tick (see _active_cc_type's own docstring).
            member = session.members_by_id[next_id]
            cc_type = _active_cc_type(member)
            monsters_before = session.living_monsters()
            _tick_timed_effects([member], log_lines, owned_on=monsters_before)
            await _settle_monster_turn_deaths(session, monsters_before, log_lines, player_moon_mult)
            _try_corner(member, log_lines)
            if member.hp <= 0:
                member.knocked_out = True
                log_lines.append(f"💀 **{member.label}** is knocked out!")
                continue
            if not session.living_monsters():
                continue  # their hex just finished the fight -- the top of the loop wraps it up
            if cc_type is not None:
                log_lines.append(_crowd_control_skip_line(member, cc_type))
                member.turn_clock += dungeon.turn_interval(max(1, member.speed - member.speed_debuff))
                continue
            embed, file = await _party_combat_embed(
                session, "\n".join(log_lines), member, fight_intro=is_room_entry,
                attack_slot=None if is_room_entry else last_attacker_slot,
            )
            view = await _build_party_combat_view(session, member)
            await _send_party_update(interaction, session, embed, file, view, ping_user_id=member.user_id)
            return

        monster = next(m for m in session.living_monsters() if m.slot == next_id)
        monster_cc_type = _active_cc_type(monster)
        monster_charmed = any(e["type"] == "charm" for e in monster.timed_effects)  # read before the tick, like cc
        _tick_timed_effects([monster], log_lines)
        monster.turn_clock += dungeon.turn_interval(max(1, monster.speed - monster.speed_debuff))
        if monster.hp <= 0:
            log_lines.append(f"**{monster.name}** succumbs to its wounds!")
            await _party_award(session, monster, log_lines, player_moon_mult)
            continue  # never got to act this turn -- loop re-checks living_monsters() at the top
        if monster_cc_type is not None:
            log_lines.append(_crowd_control_skip_line(monster, monster_cc_type))
            continue
        if monster_charmed:
            monsters_before = session.living_monsters()
            _charmed_turn(monster, monsters_before, log_lines)
            await _settle_monster_turn_deaths(session, monsters_before, log_lines, player_moon_mult)
            continue

        living = session.living_members()
        if not living:
            continue  # loop re-checks at the top and hits the party-wipe branch
        # Weighted by THIS monster's own threat table (dungeon.pick_target_by_threat), not a flat
        # coin flip -- who it's most likely to go after is a function of damage dealt against it
        # specifically and any taunt/lower_threat used, read live so a mid-fight swing changes the
        # very next pick.
        # A landed taunt overrides the weighted pick for this one turn (MonsterInstance.forced_target_id).
        forced_id, monster.forced_target_id = monster.forced_target_id, None
        if any(m.user_id == forced_id for m in living):
            target_id = forced_id
        else:
            target_id = dungeon.pick_target_by_threat(
                [{"id": m.user_id, "threat": monster.threat.get(m.user_id, 0)} for m in living]
            )
        threat_target = session.members_by_id[target_id]
        # A Minder covering this target takes the hit instead (single-target attacks only -- an aoe
        # skill still hits everyone in `living`). One hit, then the cover is spent.
        protector = threat_target.protector
        if protector is not None:
            threat_target.protector = None
            if not protector.knocked_out and protector is not threat_target:
                log_lines.append(f"🫂 **{protector.label}** steps in front of **{threat_target.label}**!")
                protector.intercepting = getattr(protector, "intercept_value", 0.5)
                threat_target = protector
        # `living` is only actually used as the target pool when the picked skill's own damage
        # effect is flagged "aoe" -- see _resolve_monster_attack's own docstring. Every other
        # skill (and a plain attack) still resolves to just the threat-picked `threat_target`.
        last_attacker_slot = monster.slot
        monsters_before = session.living_monsters()
        results, monster_skill, lifesteal_line, is_damage_action = _resolve_monster_attack(
            monster, living, threat_target, moon_effect, log_lines,
            monster_group=session.living_monsters(),
        )
        flavor = monster_skill.get("flavor") if monster_skill else None
        if len(results) > 1:
            verb = f"unleashes **{monster_skill['name']}** on the whole party!"
            log_lines.append(f"**{monster.name}** {verb}")
            if flavor:
                log_lines.append(f"> {flavor}")
            for target, monster_dmg, dodged in results:
                if dodged:
                    log_lines.append(f"**{target.label}** dodges the blast!")
                    _gain_meter(session.living_members(), "hype")
                    continue
                monster_dmg = _consume_guard_charge(target, monster_dmg, log_lines)
                if is_damage_action:
                    log_lines.append(f"**{target.label}** takes **{monster_dmg}** damage.")
                target.hp -= monster_dmg
                _on_damage_taken(target, monster_dmg, log_lines)
                _after_monster_hit(monster, target, monster_dmg, session.living_members(), log_lines)
                _try_corner(target, log_lines)
                if target.hp <= 0:
                    target.knocked_out = True
                    log_lines.append(f"💀 **{target.label}** is knocked out!")
        else:
            target, monster_dmg, dodged = results[0]
            if dodged:
                log_lines.append(f"**{target.label}** dodges **{monster.name}**'s attack!")
                _gain_meter(session.living_members(), "hype")
            else:
                monster_dmg = _consume_guard_charge(target, monster_dmg, log_lines)
                verb = f"unleashes **{monster_skill['name']}** on" if monster_skill else "strikes"
                dmg_clause = f" for **{monster_dmg}**" if is_damage_action else ""
                log_lines.append(f"**{monster.name}** {verb} **{target.label}**{dmg_clause}.")
                if flavor:
                    log_lines.append(f"> {flavor}")
                target.hp -= monster_dmg
                _on_damage_taken(target, monster_dmg, log_lines)
                _after_monster_hit(monster, target, monster_dmg, session.living_members(), log_lines)
                _try_corner(target, log_lines)
                if target.hp <= 0:
                    target.knocked_out = True
                    log_lines.append(f"💀 **{target.label}** is knocked out!")
        # Appended last, deliberately after every announcement/flavor/damage line above -- see
        # _resolve_monster_attack's own docstring for why this can't just be appended there.
        if lifesteal_line:
            log_lines.append(lifesteal_line)
        await _settle_monster_turn_deaths(session, monsters_before, log_lines, player_moon_mult)


async def _resolve_party_turn(
    interaction: discord.Interaction, session: PartyDelveSession, member: PartyMember,
    effects: list[dict], verb: str, log_lines: list[str], special: bool = False, is_plain_attack: bool = False,
    scales_with_caster: bool = True,
) -> bool:
    """Party sibling of _resolve_combat_turn: applies `effects` via _resolve_player_action (each
    effect independently single-target or AOE per its own "aoe" flag -- ally-aoe expands to
    `session.living_members()`, enemy-aoe expands to `session.living_monsters()`; a non-aoe
    ally-shaped effect lands on whichever living ally `member` currently has selected --
    session.ally_target_for, defaulting to themselves -- rather than always themselves), and on
    each kill runs the party's independent-per-member reward loop (every member at a full share --
    see _party_share_mults). Advances `member`'s own turn_clock, then hands off to
    _advance_party_turns for whatever happens next (automatic member/monster turns, in speed order,
    until some living member's own turn comes back around). `special` picks ATK vs. Magic for the
    damage roll's own output, same as _resolve_combat_turn; `is_plain_attack` forwards the same way
    too."""
    target = session.target_for(member)
    ally_target = session.ally_target_for(member)
    moon_effect = moon.effect_for("dungeon")
    player_moon_mult = _moon_combat_multiplier(moon_effect, "player")
    equipped_items = [dungeon.EQUIPMENT[iid] for iid in member.equipped.values()]
    hit = _resolve_player_action(
        member, session.living_members(), session.living_monsters(), target, effects, special, verb,
        member.label, f"{member.label}'s", "drains", player_moon_mult, equipped_items, True, log_lines,
        ally_target=ally_target, is_plain_attack=is_plain_attack, scales_with_caster=scales_with_caster,
    )

    member.turn_clock += dungeon.turn_interval(max(1, member.speed - member.speed_debuff))

    # An unrestricted "target" means this action could have damaged the caster or a living ally
    # instead of/alongside a monster -- knock out anyone that dropped to 0 the same way a monster's
    # own attack already would (_advance_party_turns' own living_members() filter picks this up on
    # its very next iteration, called at this function's tail regardless).
    for hit_member in hit:
        if isinstance(hit_member, PartyMember) and hit_member.hp <= 0 and not hit_member.knocked_out:
            hit_member.knocked_out = True
            log_lines.append(f"💀 **{hit_member.label}** is knocked out!")

    hit_monsters = [target for target in hit if isinstance(target, MonsterInstance)]
    for target in hit_monsters:
        if target.hp <= 0:
            log_lines.append(f"**{target.name} is defeated!**")
            await _party_award(session, target, log_lines, player_moon_mult)
    if hit_monsters and not session.living_monsters():
        await _present_party_room_result(interaction, session, log_lines)
        return True

    await _advance_party_turns(interaction, session, log_lines)
    return True


async def _skip_party_turn(session: PartyDelveSession, member: PartyMember):
    """A stalled member's turn timing out -- they simply pass (no damage dealt, no penalty beyond
    losing this turn) rather than forfeiting the whole party over one AFK player. Advances their
    own turn_clock exactly as a real action would (same clock-advance path _resolve_party_turn
    uses), then re-enters the auto-turn loop. PartyCombatView.on_timeout already guards against a
    stale/superseded view firing this twice (session.current_view is not self), so no separate
    "already resolved" check is needed here."""
    log_lines = [f"⌛ {member.label} takes too long and passes their turn."]
    member.turn_clock += dungeon.turn_interval(max(1, member.speed - member.speed_debuff))
    await _advance_party_turns(None, session, log_lines)


async def _handle_party_action(
    interaction: discord.Interaction, session: PartyDelveSession, member: PartyMember, skill: dict | None,
) -> bool:
    if skill is not None and skill["chip_cost"] > member.chips:
        await interaction.response.send_message("Not enough Chips to use that skill.", ephemeral=True)
        return False
    effects = dungeon.resolve_cast_effects(skill) if skill is not None else []
    special = bool(skill.get("special")) if skill is not None else False
    if skill is not None:
        member.chips -= skill["chip_cost"]
    verb = f"unleash **{skill['name']}**" if skill is not None else "attack"
    return await _resolve_party_turn(
        interaction, session, member, effects, verb, [], special, is_plain_attack=skill is None,
    )


async def _handle_party_use_item(
    interaction: discord.Interaction, session: PartyDelveSession, member: PartyMember, item: dict,
) -> bool:
    consumed = await asyncio.to_thread(db.consume_inventory_item, session.guild_id, member.user_id, item["id"], 1)
    if not consumed:
        await interaction.response.send_message("You don't have that anymore.", ephemeral=True)
        return False
    verb = f"use **{item['name']}**"
    effects = dungeon.resolve_cast_effects(item)
    return await _resolve_party_turn(
        interaction, session, member, effects, verb, [], item.get("special", False),
        scales_with_caster=False,
    )


async def _handle_party_cast_item(
    interaction: discord.Interaction, session: PartyDelveSession, member: PartyMember, item: dict,
) -> bool:
    """Party sibling of _handle_cast_item -- same once-per-fight-per-item gate, scoped to this
    member's own used_item_effects."""
    if item["id"] in member.used_item_effects:
        await interaction.response.send_message("You've already used that this fight.", ephemeral=True)
        return False
    member.used_item_effects.add(item["id"])
    effects = [e for e in item["effects"] if e["trigger"] == "on_use"]
    verb = f"unleash **{item['name']}**"
    return await _resolve_party_turn(
        interaction, session, member, effects, verb, [], item.get("special", False),
        scales_with_caster=False,
    )


class PartyAttackButton(discord.ui.Button):
    def __init__(self):
        # No explicit row -- see solo AttackButton's comment; lets Attack/skills auto-pack
        # around whatever fixed-row items PartyCombatView already added instead of crashing
        # once a build has enough unlocked skills to overflow row 0.
        super().__init__(label="Attack", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_party_action(interaction, session, self.view.actor, skill=None):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


class PartySkillButton(discord.ui.Button):
    def __init__(self, skill: dict, disabled: bool, actor=None, target=None):
        super().__init__(label=_skill_button_label(skill, actor, target), style=discord.ButtonStyle.success, disabled=disabled)
        self.skill = skill

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_party_action(interaction, session, self.view.actor, skill=self.skill):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


class PartyUseItemButton(discord.ui.Button):
    def __init__(self, item: dict):
        super().__init__(label=f"🧪 {_battle_item_label(item)}"[:80], style=discord.ButtonStyle.secondary, row=1)
        self.item = item

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_party_use_item(interaction, session, self.view.actor, self.item):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


class PartyUseItemSelect(discord.ui.Select):
    def __init__(self, items: list[dict]):
        options = _battle_item_options(items, solo=False)
        super().__init__(placeholder="🧪 Use an item...", options=options, row=1)

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        item = dungeon.CONSUMABLES[self.values[0]]
        if await _handle_party_use_item(interaction, session, self.view.actor, item):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


class PartyCastItemButton(discord.ui.Button):
    """Party sibling of CastItemButton -- disabled once its own id is in this member's own
    used_item_effects for this fight."""

    def __init__(self, item: dict, disabled: bool):
        super().__init__(label=f"✨ {item['name']}", style=discord.ButtonStyle.secondary, disabled=disabled, row=3)
        self.item = item

    async def callback(self, interaction: discord.Interaction):
        session = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't resolve the same turn twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        if await _handle_party_cast_item(interaction, session, self.view.actor, self.item):
            self.view.stop()
        else:
            session.current_view = self.view  # rejected without consuming the turn -- release the claim


class PartyTargetSelect(discord.ui.Select):
    """Party sibling of TargetSelect -- scoped to whichever member's turn it currently is; picking
    an option only updates that member's own entry in session.member_target_slots (see
    PartyDelveSession.target_for), so it never advances a turn_clock or costs a turn."""

    def __init__(self, session: PartyDelveSession, actor: PartyMember):
        target = session.target_for(actor)
        options = [
            discord.SelectOption(
                label=f"{m.name} ({m.hp}/{m.max_hp} HP)", value=str(m.slot),
                default=m.slot == target.slot,
            )
            for m in session.living_monsters()
        ]
        super().__init__(placeholder="🎯 Choose a target...", options=options, row=2)

    async def callback(self, interaction: discord.Interaction):
        session: PartyDelveSession = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't rebuild the view twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        session.member_target_slots[self.view.actor.user_id] = int(self.values[0])
        await _defer_if_needed(interaction)
        log_text = interaction.message.embeds[0].description or ""
        embed, file = await _party_combat_embed(session, log_text, self.view.actor)
        view = await _build_party_combat_view(session, self.view.actor)
        await _edit_response(interaction, embed=embed, attachments=[file], view=view)
        self.view.stop()


class PartyAllyTargetSelect(discord.ui.Select):
    """Lets the acting member choose which living ally (including themselves) their own
    ally-shaped, non-aoe effects (heal, buffs, cleanse, ...) resolve against next -- see
    PartyDelveSession.ally_target_for. Only shown when more than one living member exists (a solo
    player, or the last survivor of a thinned-out party, has no one else to pick). Same "picking an
    option costs no turn, just rebuilds this view in place" shape as PartyTargetSelect -- it only
    changes what a LATER Attack/Skill/Item click resolves against, so there's nothing to advance a
    turn_clock for yet."""

    def __init__(self, session: PartyDelveSession, actor: PartyMember):
        target = session.ally_target_for(actor)
        options = [
            discord.SelectOption(
                label=f"{m.label}{' (you)' if m.user_id == actor.user_id else ''} ({m.hp}/{m.max_hp} HP)",
                value=str(m.user_id), default=m.user_id == target.user_id,
            )
            for m in session.living_members()
        ]
        super().__init__(placeholder="💚 Choose an ally...", options=options, row=4)

    async def callback(self, interaction: discord.Interaction):
        session: PartyDelveSession = self.view.session
        if session.current_view is not self.view:
            return  # already acted on (e.g. a double-click) -- don't rebuild the view twice
        session.current_view = None  # claimed synchronously, before any await -- see RoomResultView.push_button
        session.member_ally_target_ids[self.view.actor.user_id] = int(self.values[0])
        await _defer_if_needed(interaction)
        log_text = interaction.message.embeds[0].description or ""
        embed, file = await _party_combat_embed(session, log_text, self.view.actor)
        view = await _build_party_combat_view(session, self.view.actor)
        await _edit_response(interaction, embed=embed, attachments=[file], view=view)
        self.view.stop()


class PartyCombatView(discord.ui.View):
    def __init__(self, session: PartyDelveSession, actor: PartyMember, usable_items: list[dict] | None = None):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        self.actor = actor
        # Fixed-row items go in first so their rows are already reserved by the time
        # Attack/skill buttons (no explicit row) get auto-packed -- see PartyAttackButton's comment.
        usable_items = usable_items or []
        if len(usable_items) == 1:
            self.add_item(PartyUseItemButton(usable_items[0]))
        elif len(usable_items) > 1:
            self.add_item(PartyUseItemSelect(usable_items))
        for item in castable_equipment(actor.equipped):
            self.add_item(PartyCastItemButton(item, disabled=item["id"] in actor.used_item_effects))
        if len(session.living_monsters()) > 1:
            self.add_item(PartyTargetSelect(session, actor))
        if len(session.living_members()) > 1:
            self.add_item(PartyAllyTargetSelect(session, actor))
        self.add_item(PartyAttackButton())
        for skill in actor.unlocked_skills:
            self.add_item(PartySkillButton(
                skill, disabled=skill["chip_cost"] > actor.chips, actor=actor, target=session.target_for(actor),
            ))
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.actor.user_id:
            await interaction.response.send_message(f"It's {self.actor.label}'s turn.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return  # superseded -- combat already moved on through some other path
        await _skip_party_turn(session, self.actor)


async def _apply_party_retreat(session: PartyDelveSession) -> discord.Embed:
    currency = db.get_currency_name(session.guild_id)
    payouts = []
    for m in session.members:
        balance = await asyncio.to_thread(db.update_balance, session.guild_id, m.user_id, m.loot_total)
        await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
        payouts.append(f"{m.label}: **{m.loot_total}** {currency} (balance **{balance}**)")
    _cleanup(session)
    return discord.Embed(title="🏃 Party Retreated Safely", description="\n".join(payouts), color=discord.Color.green())


# --- Party choice rooms ---------------------------------------------------------------------
# Resolved by the party leader alone (their own stats/inventory/cost/hp) -- same authority
# PartyRoomResultView already gives Push Deeper/Retreat. Letting each member pick independently
# would put party members in different rooms at once, breaking the single-shared-session
# invariant party mode depends on.


async def _party_choice_embed(session: PartyDelveSession, room: dict, description: str) -> tuple[discord.Embed, discord.File]:
    currency = db.get_currency_name(session.guild_id)
    # The leader pays every choice-action cost (_handle_party_choice_action), so theirs is what counts.
    leader = next(m for m in session.members if m.is_leader)
    if holdings := await _holdings_line(session.guild_id, leader.user_id, room, f"{leader.label} (leader) has"):
        description = f"{description}\n\n{holdings}"
    embed = discord.Embed(title="🚪 A Choice", description=description, color=discord.Color.blurple())
    for m in session.members:
        status = "💀 Knocked out" if m.knocked_out else f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(m.hp, 0)}/{m.max_hp}"
        embed.add_field(name=m.label, value=status, inline=True)
    for action in room["actions"]:
        lines = _action_summary_lines(action, currency)
        embed.add_field(name=action["label"], value="\n".join(lines) if lines else "—", inline=True)
    render_result = await asyncio.to_thread(
        dungeon_render.render_room, session.rooms_visited, [], _room_background_path(session.delve, room)
    )
    file, image_url = _room_image_file(render_result)
    embed.set_image(url=image_url)
    return embed, file


async def _build_party_choice_room_view(session: PartyDelveSession, room: dict) -> "PartyChoiceRoomView":
    leader = next(m for m in session.members if m.is_leader)
    character = {"main_class": leader.main_class, "subclass": leader.subclass}
    availability = []
    for action in room["actions"]:
        requires = action.get("requires")
        ok = True
        if requires is not None:
            ok = await quests.trigger_satisfied(session.guild_id, leader.user_id, requires, character=character)
        availability.append(ok)
    return PartyChoiceRoomView(session, leader, room, availability)


async def _build_party_room_display(
    interaction: discord.Interaction | None, session: PartyDelveSession, intro_text: str = "",
) -> None:
    """Party sibling of _build_room_display -- renders (and sends, via _send_party_update)
    whatever room the party is CURRENTLY on. A combat room doesn't just show a static view --
    entering one can resolve several automatic turns (any mix of members and monsters) before any
    human gets to act, so intro_text and the room's own flavor (_combat_intro_text) are seeded as
    the STARTING log lines and handed to _advance_party_turns, which does the actual
    rendering/sending for combat. The bare _defer_if_needed up top covers the non-combat branch
    too -- see _build_room_display's own docstring for why an animated background alone can be
    slow enough to need it."""
    await _defer_if_needed(interaction)
    room = session.rooms_by_id[session.current_room_id]
    if room["type"] == "combat":
        log_lines = [intro_text] if intro_text else []
        log_lines.append(_combat_intro_text(room, [m.monster for m in session.living_monsters()]))
        await _advance_party_turns(interaction, session, log_lines, is_room_entry=True)
    elif room["type"] == "roulette":
        description = f"*{room['prompt']}*"
        if intro_text:
            description = f"{intro_text}\n\n{description}"
        embed = discord.Embed(title="🎡 Place Your Bets", description=description, color=discord.Color.gold())
        for m in session.members:
            status = "💀 Knocked out" if m.knocked_out else "🎲 Ready to bet"
            embed.add_field(name=m.label, value=status, inline=True)
        render_result = await asyncio.to_thread(
            dungeon_render.render_room, session.rooms_visited, [], _room_background_path(session.delve, room),
        )
        file, image_url = _room_image_file(render_result)
        embed.set_image(url=image_url)
        view = RouletteView(session, room)
        await _send_party_update(interaction, session, embed, file, view)
    else:
        embed, file = await _party_choice_embed(session, room, room["prompt"])
        if intro_text:
            embed.description = f"{intro_text}\n\n{embed.description}"
        view = await _build_party_choice_room_view(session, room)
        await _send_party_update(interaction, session, embed, file, view)


async def _goto_party_room(interaction: discord.Interaction, session: PartyDelveSession, room_id: str, intro_text: str = ""):
    """Party sibling of _goto_room -- Push Deeper (after a combat victory) and a leader's choice
    action outcome both funnel through this."""
    session.rooms_visited += 1
    session._enter_room(room_id)
    await _build_party_room_display(interaction, session, intro_text)


async def _handle_party_choice_action(
    interaction: discord.Interaction, session: PartyDelveSession, leader: PartyMember, room: dict, action: dict,
    plays: int = 1,
) -> bool:
    """Party sibling of _handle_choice_action -- requires/cost still always gate against the
    leader's own class/inventory/currency (the leader is the one deciding to spend the party's
    resources). A stat-based check in a raid delve (session.delve["raid"]) rolls against the whole
    party's own average stat instead of any one member's (see _party_average_stat) -- an 8-person
    moment shouldn't hinge on whoever happens to be leader, or on picking one member to gamble the
    whole party's fate on. A non-raid delve keeps the original behavior: a member picker
    (PartyCheckActorPickerView) instead of always rolling against the leader's own stat -- see
    _resolve_party_choice_action for the part that actually rolls the check and applies its
    outcome. A single-survivor non-raid party skips the picker (nothing to choose) and resolves
    against that one member directly. A chance-check never shows the picker at all, stat-based or
    not, raid or not -- nobody's stat affects a flat coinflip, so there's nothing to choose between
    or average; it resolves straight against the leader."""
    requires = action.get("requires")
    if requires is not None:
        character = {"main_class": leader.main_class, "subclass": leader.subclass}
        satisfied = await quests.trigger_satisfied(session.guild_id, leader.user_id, requires, character=character)
        if not satisfied:
            await interaction.response.send_message("You don't meet the requirements for that.", ephemeral=True)
            return False

    cost = action.get("cost")
    if cost is not None:
        materials = {cost["item_id"]: cost.get("item_qty", 1)} if cost.get("item_id") else {}
        status, _balance = await asyncio.to_thread(
            db.craft_item, session.guild_id, leader.user_id, materials, cost.get("currency", 0)
        )
        if status != "ok":
            reason = "You can't afford that." if status == "broke" else "You don't have what that requires."
            await interaction.response.send_message(reason, ephemeral=True)
            return False

    living = session.living_members()
    check = action.get("check")
    if check is not None and "stat" in check and session.delve.get("raid"):
        await _resolve_party_choice_action(interaction, session, leader, leader, room, action, party_wide=True, plays=plays)
        return True
    if check is not None and "stat" in check and len(living) > 1:
        embed = discord.Embed(
            title="🎯 Who Attempts This?",
            description=f"Who in the party will attempt **{action['label']}**?",
            color=discord.Color.blurple(),
        )
        view = PartyCheckActorPickerView(session, leader, room, action, plays)
        await interaction.response.edit_message(embed=embed, attachments=[], view=view)
        return True

    actor = living[0] if living else leader
    await _resolve_party_choice_action(interaction, session, leader, actor, room, action, plays=plays)
    return True


async def _resolve_party_choice_action(
    interaction: discord.Interaction, session: PartyDelveSession, leader: PartyMember, actor: PartyMember,
    room: dict, action: dict, party_wide: bool = False, plays: int = 1,
):
    """The rest of a party choice action once requires/cost have already passed and (for a check)
    the party has settled on who's attempting it -- `actor` is that member (same as `leader` for a
    no-check action, or a single-survivor party). Rolls the check (if any) against `actor`'s own
    stat and applies hp_delta/knockout to `actor`, not `leader` -- letting the party's tankiest
    member step up for a rough check should mean *they* take the hit, not whoever happened to be
    clicking the button. A knocked-out actor is treated exactly like a combat knockout (skipped,
    party continues) rather than ending the delve -- unless it leaves nobody standing, the same
    full-wipe path _advance_party_turns already uses.

    `party_wide` (only ever True via _handle_party_choice_action's raid-delve branch) rolls the
    check once against _party_average_stat instead of `actor`'s own stat, and applies the resulting
    outcome to every currently-living member individually (each gets their own hp_delta/reward
    application, same "everyone shares the consequence" shape _award_kill's own party loop already
    uses) instead of just to `actor` -- `actor` is ignored entirely in this mode (still passed in as
    `leader` by the caller, since the check itself doesn't need a single attempter to roll against).
    A knockout still only wipes the party if EVERY living member goes down from it, not any one of
    them.

    `plays` > 1 (a repeatable play only, see _is_repeatable_play) rolls the same check that many
    times via _repeat_plays, with the same actor/party_wide/reward rules applied to every play."""
    log_lines = []
    check = action.get("check")

    def stat_for_check() -> int | None:
        if check is None or "chance" in check:
            return None
        if party_wide:
            return _party_average_stat(session, check["stat"])
        return _stat_value_for_check(actor, check["stat"])

    hp_targets = session.living_members() if party_wide else [actor]

    if plays > 1:
        outcomes = await _repeat_plays(
            session.guild_id, leader.user_id, action, plays,
            lambda: _roll_action_check(check, stat_for_check())[0],
            hp_targets, [t.label for t in hp_targets], log_lines,
        )
    else:
        if check is not None:
            success, roll_text = _roll_action_check(check, stat_for_check())
            verdict = "success!" if success else "failure!"
            if "chance" in check:
                log_lines.append(f"🎲 {actor.label}'s chance check: {roll_text} — {verdict}")
            elif party_wide:
                log_lines.append(
                    f"🎲 The party's average {dungeon.stat_label(check['stat'])} check (avg **{stat_for_check()}**): "
                    f"{roll_text} — {verdict}"
                )
            else:
                log_lines.append(f"🎲 {actor.label}'s {dungeon.stat_label(check['stat'])} check: {roll_text} — {verdict}")
            outcome = action["on_success"] if success else action["on_fail"]
        else:
            outcome = action["on_success"]

        if outcome.get("message"):
            log_lines.append(outcome["message"])

        hp_delta = outcome.get("hp_delta", 0)
        for target in hp_targets:
            if hp_delta:
                target.hp = min(target.max_hp, target.hp + hp_delta)
                verb = "recovers" if hp_delta > 0 else "takes"
                log_lines.append(f"{target.label} {verb} **{abs(hp_delta)}** HP.")
        outcomes = [(outcome, 1)]

    for played_outcome, count in outcomes:
        # Who collects the item/currency reward. `party_wide` already means "everyone shares the
        # consequence", so it spreads both. `reward_all` spreads ONLY the reward: an arcade cabinet
        # pays the whole group while a failed gamble still only hurts whoever pulled the lever,
        # which a single shared `targets` list couldn't express (see this function's own docstring).
        spread_reward = party_wide or bool(played_outcome.get("reward_all"))
        reward_targets = session.living_members() if spread_reward else [actor]
        for target in reward_targets:
            share = played_outcome
            # Scale a spread reward by the same party-share convention kills use (currently a full
            # share for everyone, see _party_share_mults). Only when reward_all is what's spreading
            # it: party_wide's existing "everyone gets the identical outcome" is untouched.
            if played_outcome.get("reward_all") and not party_wide and played_outcome.get("item_qty"):
                loot_mult, _chance_mult = _party_share_mults(session, target)
                if loot_mult != 1.0:
                    # max(1, ...) so a 1-unit payout never reads as "you won and got nothing".
                    share = {**played_outcome, "item_qty": max(1, round(played_outcome["item_qty"] * loot_mult))}
            await _apply_outcome_rewards(
                session.guild_id, target.user_id, target, _times_outcome(share, count), log_lines,
                label=target.label, all_in_tier=session.all_in_tier,
            )
    outcome = outcomes[-1][0]  # with several plays, both outcomes lead back to this room anyway

    for target in hp_targets:
        if target.hp <= 0 and not target.knocked_out:
            target.knocked_out = True
            log_lines.append(f"💀 **{target.label}** is knocked out!")

    if not session.living_members():
        for m in session.members:
            await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
        _cleanup(session)
        embed = discord.Embed(
            title="💀 Your Party Has Fallen",
            description="\n".join(log_lines) + "\n\nEveryone's down — the party stumbles out empty-handed, "
            "losing every haul from this delve.",
            color=discord.Color.dark_red(),
        )
        await interaction.response.edit_message(embed=embed, attachments=[], view=None)
        for played_outcome, _count in outcomes:
            await _award_party_choice_achievement(interaction, session, played_outcome)
        return

    next_room = outcome.get("next")
    if next_room is None:
        currency = db.get_currency_name(session.guild_id)
        payouts = []
        for m in session.members:
            balance = await asyncio.to_thread(db.update_balance, session.guild_id, m.user_id, m.loot_total)
            await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            payouts.append(f"{m.label}: **{m.loot_total}** {currency} (balance **{balance}**)")
        _cleanup(session)
        log_lines.extend(await _record_party_delve_clear(session, is_ending=True))
        embed = discord.Embed(
            title="🏆 Victory!",
            description="\n".join(log_lines) + "\n\nThe party has cleared the dungeon!\n" + "\n".join(payouts),
            color=discord.Color.gold(),
        )
        await interaction.response.edit_message(embed=embed, attachments=[], view=None)
        for played_outcome, _count in outcomes:
            await _award_party_choice_achievement(interaction, session, played_outcome)
        return

    await _present_party_choice_outcome(interaction, session, next_room, log_lines)
    for played_outcome, _count in outcomes:
        await _award_party_choice_achievement(interaction, session, played_outcome)


class PartyCheckActorSelect(discord.ui.Select):
    def __init__(self, session: PartyDelveSession, leader: PartyMember, room: dict, action: dict, plays: int = 1):
        options = [
            discord.SelectOption(label=f"{m.marker} {m.label}".strip(), value=str(m.user_id)) for m in session.living_members()
        ]
        super().__init__(placeholder="Choose who attempts this...", options=options, row=0)
        self.leader = leader
        self.room = room
        self.action = action
        self.plays = plays

    async def callback(self, interaction: discord.Interaction):
        session: PartyDelveSession = self.view.session
        actor = session.members_by_id[int(self.values[0])]
        await _resolve_party_choice_action(interaction, session, self.leader, actor, self.room, self.action, plays=self.plays)
        self.view.stop()


class PartyCheckActorPickerView(discord.ui.View):
    """Shown when the leader picks an action with a skill check, in place of resolving it against
    the leader's own stat right away -- lets the party send up whoever's actually best suited (or
    just whoever's turn it feels like it is), the same "make delegating feel like a real
    multiplayer decision" reasoning as PartyRoomResultView's own Push Deeper/Retreat call. Gated to
    the leader alone, same as every other party room-boundary decision -- picking who else attempts
    something is still the leader's call, not a free-for-all."""

    def __init__(self, session: PartyDelveSession, leader: PartyMember, room: dict, action: dict, plays: int = 1):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        self.add_item(PartyCheckActorSelect(session, leader, room, action, plays))
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        leader = next(m for m in self.session.members if m.is_leader)
        if interaction.user.id != leader.user_id:
            await interaction.response.send_message("Only the party leader can decide this.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        if session.message is None:
            for m in session.members:
                await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            _cleanup(session)
            return
        embed = await _apply_party_retreat(session)  # default to the safe choice if the leader doesn't respond
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


class PartyChoiceActionButton(discord.ui.Button):
    def __init__(self, action: dict, row: int, disabled: bool, style: discord.ButtonStyle = discord.ButtonStyle.primary):
        super().__init__(label=action["label"][:80], style=style, row=row, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        view = self.view

        async def handler(i, action, plays=1):
            return await _handle_party_choice_action(i, view.session, view.leader, view.room, action, plays)

        if await _maybe_open_bulk_buy(interaction, view, view.leader.user_id, self.action, handler):
            return
        if await handler(interaction, self.action):
            view.stop()


class PartyRetreatFromChoiceButton(discord.ui.Button):
    def __init__(self, row: int):
        super().__init__(label="Retreat with Loot", style=RETREAT_STYLE, row=row)

    async def callback(self, interaction: discord.Interaction):
        await _ask_retreat_confirm(interaction, self.view, _apply_party_retreat, _party_leader_id(self.view.session))


class PartyChoiceRoomView(discord.ui.View):
    """Every room-entry screen (this one and PartyRoomResultView) offers Retreat -- same reasoning
    as solo's ChoiceRoomView. Gated to the leader alone, like every other party room-boundary
    decision."""

    def __init__(self, session: PartyDelveSession, leader: PartyMember, room: dict, availability: list[bool]):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        self.leader = leader
        self.room = room
        for i, (action, ok) in enumerate(zip(room["actions"], availability)):
            self.add_item(PartyChoiceActionButton(action, row=min(3, i // 5), disabled=not ok, style=_choice_action_style(room)))
        self.add_item(PartyRetreatFromChoiceButton(row=4))
        _add_party_heal_button(self, session, row=4)
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _party_heal_allowed(interaction):
            return True
        if interaction.user.id != self.leader.user_id:
            await interaction.response.send_message("Only the party leader can decide this.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        if session.message is None:
            for m in session.members:
                await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            _cleanup(session)
            return
        embed = await _apply_party_retreat(session)
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


class PartyChoiceOutcomeView(discord.ui.View):
    """Party sibling of ChoiceOutcomeView -- same interstitial-before-transitioning idea, gated to
    the leader alone like every other party room-boundary decision (PartyChoiceRoomView/
    PartyRoomResultView)."""

    def __init__(self, session: PartyDelveSession, next_room_id: str):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        self.next_room_id = next_room_id
        _add_party_heal_button(self, session)
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _party_heal_allowed(interaction):
            return True
        leader = next(m for m in self.session.members if m.is_leader)
        if interaction.user.id != leader.user_id:
            await interaction.response.send_message("Only the party leader can decide this.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Continue", style=CONTINUE_STYLE)
    async def continue_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.session.current_view is not self:
            return  # already acted on (e.g. a double-click) -- don't re-enter the room twice
        self.session.current_view = None  # claimed synchronously, before any await -- see PartyRoomResultView.push_button
        await _goto_party_room(interaction, self.session, self.next_room_id)
        self.stop()

    @discord.ui.button(label="Retreat with Loot", style=RETREAT_STYLE)
    async def retreat_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _ask_retreat_confirm(interaction, self, _apply_party_retreat, _party_leader_id(self.session))

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        if session.message is None:
            for m in session.members:
                await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            _cleanup(session)
            return
        embed = await _apply_party_retreat(session)
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


class RouletteWedgeButton(discord.ui.Button):
    """One wedge of a "roulette" room's wheel (dungeon.py's room type) -- just forwards its own
    wedge number to RouletteView.handle_pick, which owns all the actual betting logic."""

    def __init__(self, wedge: int):
        super().__init__(label=str(wedge), style=discord.ButtonStyle.secondary, row=(wedge - 1) // 3)
        self.wedge = wedge

    async def callback(self, interaction: discord.Interaction):
        await self.view.handle_pick(interaction, self.wedge)


class RouletteView(discord.ui.View):
    """A raid-only set-piece room's betting screen (dungeon.py's "roulette" room type). Unlike
    every other view in this file -- gated to the leader, or to whoever's turn it is -- this one
    accepts a bet from ANY currently-living, non-knocked-out member: the whole point of the room is
    every raid member betting in parallel instead of one person deciding for the group (see
    dungeon_view's _party_average_stat docstring for the same idea applied to skill checks).
    Resolves the instant every living member has bet, or PARTY_ACTION_TIMEOUT after the view opens
    if stragglers never click -- a member who never bets is simply exempt from this wedge's outcome
    (see _resolve_roulette), not forced into one, so a timeout can't retroactively hurt someone who
    wasn't there to choose."""

    def __init__(self, session: PartyDelveSession, room: dict):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        self.room = room
        self.picks: dict[int, int] = {}
        self.resolved = False
        for wedge in range(1, ROULETTE_WEDGES + 1):
            self.add_item(RouletteWedgeButton(wedge))
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        member = self.session.members_by_id.get(interaction.user.id)
        if member is None:
            await interaction.response.send_message("You're not in this party.", ephemeral=True)
            return False
        if member.knocked_out:
            await interaction.response.send_message("You're knocked out — sit this one out.", ephemeral=True)
            return False
        return True

    async def handle_pick(self, interaction: discord.Interaction, wedge: int):
        if self.resolved or self.session.current_view is not self:
            await interaction.response.send_message("The wheel's already stopped.", ephemeral=True)
            return
        if interaction.user.id in self.picks:
            await interaction.response.send_message(
                f"You already bet wedge **{self.picks[interaction.user.id]}**.", ephemeral=True,
            )
            return
        self.picks[interaction.user.id] = wedge
        living_ids = {m.user_id for m in self.session.living_members()}
        if living_ids <= self.picks.keys():
            self.resolved = True
            self.session.current_view = None
            self.stop()
            await _resolve_roulette(interaction, self.session, self.room, self.picks)
        else:
            await interaction.response.send_message(
                f"🎲 You bet wedge **{wedge}**! Waiting on the rest of the party...", ephemeral=True,
            )

    async def on_timeout(self):
        if self.resolved or self.session.current_view is not self:
            return
        self.resolved = True
        self.session.current_view = None
        await _resolve_roulette(None, self.session, self.room, self.picks)


async def _resolve_roulette(
    interaction: discord.Interaction | None, session: PartyDelveSession, room: dict, picks: dict[int, int],
) -> None:
    """Reveals the wheel's landing wedge and applies room["hit_hp_delta"] (always negative -- see
    dungeon.py's own validation) to whoever bet it -- called either from RouletteView.handle_pick
    (everyone's in) or its on_timeout (stragglers never bet, simply exempt -- see RouletteView's own
    docstring). `interaction` is None on the timeout path, same "no live interaction to respond
    through" shape _send_party_update already branches on for a skipped party turn."""
    landing = random.randint(1, ROULETTE_WEDGES)
    hit_hp_delta = room["hit_hp_delta"]
    log_lines = [f"🎡 The wheel spins... and lands on **wedge {landing}**!"]
    living = session.living_members()
    for m in living:
        bet = picks.get(m.user_id)
        if bet == landing:
            m.hp = max(0, min(m.max_hp, m.hp + hit_hp_delta))
            log_lines.append(f"💥 **{m.label}** bet wedge {landing} and takes **{abs(hit_hp_delta)}** HP!")
            if m.hp <= 0:
                m.knocked_out = True
                log_lines.append(f"💀 **{m.label}** is knocked out!")
        elif bet is not None:
            log_lines.append(f"✅ **{m.label}** bet wedge {bet} and clears it clean.")
        else:
            log_lines.append(f"➖ **{m.label}** never placed a bet — exempt this round.")

    if not session.living_members():
        for m in session.members:
            await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
        _cleanup(session)
        embed = discord.Embed(
            title="💀 Your Party Has Fallen",
            description="\n".join(log_lines) + "\n\nEveryone's down — the party stumbles out empty-handed, "
            "losing every haul from this delve.",
            color=discord.Color.dark_red(),
        )
        await _send_party_update(interaction, session, embed, None, None)
        return

    next_room = room.get("next")
    if next_room is None:
        currency = db.get_currency_name(session.guild_id)
        payouts = []
        for m in session.members:
            balance = await asyncio.to_thread(db.update_balance, session.guild_id, m.user_id, m.loot_total)
            await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            payouts.append(f"{m.label}: **{m.loot_total}** {currency} (balance **{balance}**)")
        _cleanup(session)
        log_lines.extend(await _record_party_delve_clear(session, is_ending=True))
        embed = discord.Embed(
            title="🏆 Victory!",
            description="\n".join(log_lines) + "\n\nThe party has cleared the dungeon!\n" + "\n".join(payouts),
            color=discord.Color.gold(),
        )
        await _send_party_update(interaction, session, embed, None, None)
        return

    embed = discord.Embed(title="🎡 The Wheel Stops", description="\n".join(log_lines), color=discord.Color.blurple())
    view = PartyChoiceOutcomeView(session, next_room)
    await _send_party_update(interaction, session, embed, None, view)


async def _present_party_choice_outcome(
    interaction: discord.Interaction, session: PartyDelveSession, next_room_id: str, log_lines: list[str],
):
    currency = db.get_currency_name(session.guild_id)
    embed = discord.Embed(title="🚪 Onward", description="\n".join(log_lines), color=discord.Color.blurple())
    for m in session.members:
        status = "💀 Knocked out" if m.knocked_out else f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(m.hp, 0)}/{m.max_hp}"
        embed.add_field(name=m.label, value=f"{status} — {m.loot_total} {currency} so far", inline=True)
    view = PartyChoiceOutcomeView(session, next_room_id)
    await interaction.response.edit_message(embed=embed, attachments=[], view=view)


class PartyRoomResultView(discord.ui.View):
    """Push Deeper / Retreat is the party leader's call alone -- simplest default for a decision
    the user didn't specify who should make, avoiding one member unilaterally forcing a choice
    that affects everyone's accumulated stake."""

    def __init__(self, session: PartyDelveSession):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        _add_party_heal_button(self, session)
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _party_heal_allowed(interaction):
            return True
        leader = next(m for m in self.session.members if m.is_leader)
        if interaction.user.id != leader.user_id:
            await interaction.response.send_message("Only the party leader can decide this.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Push Deeper", style=CONTINUE_STYLE)
    async def push_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = self.session
        if session.current_view is not self:
            return  # already acted on -- a stray/duplicate click shouldn't re-derive room state
        room = session.rooms_by_id[session.current_room_id]
        next_room = session.group_next_override or room.get("next")
        if next_room is None:
            return  # room state doesn't match this stale view -- nothing sane to push into
        # Claimed here, synchronously (no await since the check above) -- see RoomResultView's
        # own push_button for why this can't wait for the next view's __init__ to do it instead.
        session.current_view = None
        await _goto_party_room(interaction, session, next_room, "The party presses deeper into the dungeon...")
        self.stop()

    @discord.ui.button(label="Retreat with Loot", style=RETREAT_STYLE)
    async def retreat_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _ask_retreat_confirm(interaction, self, _apply_party_retreat, _party_leader_id(self.session))

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        if session.message is None:
            for m in session.members:
                await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            _cleanup(session)
            return
        embed = await _apply_party_retreat(session)  # default to the safe choice if the leader doesn't respond
        try:
            await session.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass


async def _present_party_room_result(
    interaction: discord.Interaction | None, session: PartyDelveSession, log_lines: list[str],
):
    """`interaction` is optional -- a DoT tick can clear a room mid-_advance_party_turns even when
    that call originated from a timeout-skipped turn (_skip_party_turn calls _advance_party_turns
    with interaction=None) -- routes through _send_party_update, the same
    live-interaction-or-session.message split every other timeout-reachable party response already
    uses."""
    room = session.rooms_by_id[session.current_room_id]
    next_room = session.group_next_override or room.get("next")
    currency = db.get_currency_name(session.guild_id)

    embed = discord.Embed(title="🏆 Room Cleared!", description="\n".join(log_lines), color=discord.Color.gold())
    for m in session.members:
        status = "💀 Knocked out" if m.knocked_out else f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(m.hp, 0)}/{m.max_hp}"
        embed.add_field(name=m.label, value=f"{status} — {m.loot_total} {currency} so far", inline=True)

    unlocks = await _record_party_delve_clear(session, is_ending=next_room is None)
    if unlocks:
        embed.description += "\n" + "\n".join(unlocks)

    if next_room is None:
        payouts = []
        for m in session.members:
            balance = await asyncio.to_thread(db.update_balance, session.guild_id, m.user_id, m.loot_total)
            await asyncio.to_thread(db.set_current_hp, session.guild_id, m.user_id, m.hp)
            payouts.append(f"{m.label}: **{m.loot_total}** {currency} (balance **{balance}**)")
        _cleanup(session)
        embed.description += "\n\nThe party has cleared the dungeon!\n" + "\n".join(payouts)
        await _send_party_update(interaction, session, embed, None, None)
    else:
        embed.description += "\n\nThe party leader decides: retreat with the loot so far, or push deeper?"
        view = PartyRoomResultView(session)
        await _send_party_update(interaction, session, embed, None, view)
    if room.get("achievement_kind"):
        # interaction may be None (a timeout-skipped turn's DoT tick), so post to the channel.
        channel = session.message.channel if session.message is not None else interaction.channel
        await _award_room_achievement(
            channel.send, session.guild_id, room, [(m.user_id, m.label) for m in session.members],
        )


def _party_size_cap(delve: dict) -> int:
    """A delve's own max_party_size (dungeon_delves.json) if it set one, else the ordinary
    PARTY_SIZE_CAP -- lets a raid delve raise its lobby cap without touching every other party
    delve's behavior."""
    return delve.get("max_party_size", PARTY_SIZE_CAP)


def _build_lobby_embed(lobby: PartyLobby) -> discord.Embed:
    delve = lobby.delve
    roster_lines = [
        f"👑 {lobby.member_names[uid]}" if uid == lobby.leader_id else f"• {lobby.member_names[uid]}"
        for uid in lobby.member_ids
    ]
    if delve.get("raid"):
        energy_note = "Anyone can **Join** for free — everyone pays their own energy once the leader clicks Start Delve."
    else:
        energy_note = (
            f"Anyone can **Join** for free (no energy cost) — only {lobby.member_names[lobby.leader_id]} "
            f"spends energy, and only once they click Start Delve."
        )
    tier_note = f"\n\n{all_in.tier_summary(lobby.all_in_tier)}" if lobby.all_in_tier else ""
    tier_title = f" · ♠️ All In {lobby.all_in_tier}" if lobby.all_in_tier else ""
    embed = discord.Embed(
        title=f"👥 Party Forming — {delve['name']}{tier_title}",
        description=f"*{delve['flavor']}*\n\n{len(delve['rooms'])} rooms.{tier_note}\n\n{energy_note}",
        color=discord.Color.dark_purple() if lobby.all_in_tier else discord.Color.blurple(),
    )
    embed.add_field(name=f"Party ({len(lobby.member_ids)}/{_party_size_cap(delve)})", value="\n".join(roster_lines), inline=False)
    return embed


async def _spend_delve_energy(guild_id: int, user_id: int, delve: dict) -> bool:
    """Spends 1 delve energy and reports whether that succeeded -- unless this guild has delve
    test mode on (db.get_delve_test_mode, toggled by !setdelvetest), in which case starting a delve
    never costs energy at all, the same way test mode already makes every delve playable regardless
    of its own "active" flag (see dungeon.active_delves) -- a test server shouldn't have to `!rest`
    between playtests. The one place both DelveModeChoiceView's Solo button and a non-raid
    PartyLobbyView's Start Delve button spend the charge, so this rule only needs to live once --
    which is also why it's the one place a "hidden_until_discovered" delve gets marked found
    (db.set_flag_if_zero, same idempotent-claim shape as a dream's dream_claimed flag): discovery
    means actually committing to the delve, not just reaching this screen and backing out -- so
    it's only marked once the spend below actually succeeds (or test mode waives it), never on an
    out-of-energy attempt. A raid delve's Start Delve button uses _spend_delve_energy_party instead
    -- see its own docstring for why a single-user spend doesn't fit there."""
    spent = (
        await asyncio.to_thread(db.get_delve_test_mode, guild_id)
        or await asyncio.to_thread(db.spend_energy, guild_id, user_id, 1)
    )
    if spent and delve.get("hidden_until_discovered"):
        await asyncio.to_thread(db.set_flag_if_zero, guild_id, user_id, f"delve_discovered:{delve['id']}", 1)
    return spent


async def _spend_delve_energy_party(guild_id: int, user_ids: list[int], delve: dict) -> list[int]:
    """Raid sibling of _spend_delve_energy -- charges every member of the party 1 energy each
    instead of just the leader (see dungeon_delves.json's "raid" flag), atomically via
    db.spend_energy_all so a party where one of 8 people is short never leaves the other 7 already
    charged for a delve that didn't start. Test mode waives it the same way. Returns the list of
    user_ids who were short (empty means it succeeded and everyone's own hidden_until_discovered
    flag, if any, just got marked -- same idempotent-claim-on-actual-commit rule as the solo/
    leader-only version)."""
    if await asyncio.to_thread(db.get_delve_test_mode, guild_id):
        short: list[int] = []
    else:
        short = await asyncio.to_thread(db.spend_energy_all, guild_id, user_ids, 1)
    if not short and delve.get("hidden_until_discovered"):
        for user_id in user_ids:
            await asyncio.to_thread(db.set_flag_if_zero, guild_id, user_id, f"delve_discovered:{delve['id']}", 1)
    return short


class PartyLobbyView(discord.ui.View):
    def __init__(self, lobby: PartyLobby):
        super().__init__(timeout=PARTY_LOBBY_TIMEOUT)
        self.lobby = lobby
        lobby.current_view = self

    async def on_timeout(self):
        lobby = self.lobby
        if lobby.current_view is not self:
            return
        _cleanup(lobby)
        if lobby.message is None:
            return
        embed = discord.Embed(
            title="👥 Party Disbanded",
            description="Nobody started the delve in time — no energy was spent.",
            color=discord.Color.dark_grey(),
        )
        try:
            await lobby.message.edit(embed=embed, view=None)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Join", style=discord.ButtonStyle.success)
    async def join_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        lobby = self.lobby
        user_id = interaction.user.id
        if user_id in lobby.member_ids:
            await interaction.response.send_message("You're already in this party.", ephemeral=True)
            return
        if len(lobby.member_ids) >= _party_size_cap(lobby.delve):
            await interaction.response.send_message("This party is full.", ephemeral=True)
            return
        if user_id in active_delves or user_id in busy_players:
            await interaction.response.send_message("Finish up whatever you're already doing first.", ephemeral=True)
            return
        character = await asyncio.to_thread(db.get_character, lobby.guild_id, user_id)
        if character is None:
            await interaction.response.send_message(
                "You don't have a character yet — run `!class` to pick one first.", ephemeral=True
            )
            return
        if character["current_hp"] <= 0:
            await interaction.response.send_message(
                "You're too beat up to delve — run `!rest` to heal first.", ephemeral=True
            )
            return
        if lobby.all_in_tier:
            # You can only join an All In tier you've unlocked yourself (and can enter), so a carry
            # moves someone up at most one tier per clear instead of skipping straight to the top.
            progress = await asyncio.to_thread(
                db.get_flag, lobby.guild_id, user_id, all_in.progress_flag_key(lobby.delve["id"]),
            )
            if all_in.available_tier(character["level"], progress) < lobby.all_in_tier:
                await interaction.response.send_message(
                    f"This party is running **All In {lobby.all_in_tier}**, which you haven't unlocked for "
                    f"this delve (you need level {all_in.all_in_level()} and a clear of the tier below it).",
                    ephemeral=True,
                )
                return
        lobby.member_ids.append(user_id)
        lobby.member_names[user_id] = interaction.user.display_name
        active_delves[user_id] = lobby
        busy_players.add(user_id)
        await interaction.response.edit_message(embed=_build_lobby_embed(lobby), view=self)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.secondary)
    async def leave_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        lobby = self.lobby
        user_id = interaction.user.id
        if user_id == lobby.leader_id:
            await interaction.response.send_message("You're leading this party — Cancel it instead.", ephemeral=True)
            return
        if user_id not in lobby.member_ids:
            await interaction.response.send_message("You're not in this party.", ephemeral=True)
            return
        lobby.member_ids.remove(user_id)
        del lobby.member_names[user_id]
        active_delves.pop(user_id, None)
        busy_players.discard(user_id)
        await interaction.response.edit_message(embed=_build_lobby_embed(lobby), view=self)

    @discord.ui.button(label="Start Delve", style=discord.ButtonStyle.primary)
    async def start_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        lobby = self.lobby
        if interaction.user.id != lobby.leader_id:
            await interaction.response.send_message("Only the party leader can start the delve.", ephemeral=True)
            return
        if lobby.delve.get("raid"):
            short = await _spend_delve_energy_party(lobby.guild_id, lobby.member_ids, lobby.delve)
            if short:
                names = ", ".join(lobby.member_names[uid] for uid in short)
                await interaction.response.send_message(
                    f"Can't start — out of energy: {names}. This is a raid delve, so everyone needs "
                    f"1 energy of their own, not just the leader.",
                    ephemeral=True,
                )
                return
        else:
            has_energy = await _spend_delve_energy(lobby.guild_id, lobby.leader_id, lobby.delve)
            if not has_energy:
                await interaction.response.send_message("You're out of energy — run `!rest` to refill it.", ephemeral=True)
                return

        members = []
        for uid in lobby.member_ids:
            is_leader = uid == lobby.leader_id
            character = lobby.leader_character if is_leader else await asyncio.to_thread(db.get_character, lobby.guild_id, uid)
            equipped = await asyncio.to_thread(db.get_equipped_items, lobby.guild_id, uid)
            housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, lobby.guild_id, uid)
            members.append(PartyMember(
                lobby.guild_id, uid, lobby.member_names[uid], character, equipped, is_leader,
                housing_bonuses.get("stat_bonus", {}),
            ))

        await _defer_if_needed(interaction)
        await _setup_member_identity(interaction.guild, members)
        delve = await _full_moon_ambush(lobby.guild_id, lobby.leader_id, lobby.delve, lobby.all_in_tier)
        session = PartyDelveSession(lobby.guild_id, delve, members, lobby.all_in_tier)
        for uid in lobby.member_ids:
            active_delves[uid] = session  # swap PartyLobby -> PartyDelveSession in place, ids stay registered throughout
        await _build_party_room_display(interaction, session)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        lobby = self.lobby
        if interaction.user.id != lobby.leader_id:
            await interaction.response.send_message("Only the party leader can cancel.", ephemeral=True)
            return
        _cleanup(lobby)
        embed = discord.Embed(title="👥 Party Cancelled", description="No energy was spent.", color=discord.Color.dark_grey())
        await interaction.response.edit_message(embed=embed, view=None)
        self.stop()


# --- Dueling (1v1 PvP) ---------------------------------------------------------------------------
# Player-vs-player combat reusing the same combat engine as PvE (_resolve_player_action,
# EFFECT_HANDLERS, dungeon.preview_next_turns/turn_interval) -- each duelist is literally a
# PartyMember (guild_id/user_id/player_name/character/equipped/is_leader -- is_leader/loot_mult/
# loot_total go unused here, harmless), so every combat stat (atk/def_/spatk/speed + all
# debuffs, timed_effects, guard_charge, hp/max_hp, chips/max_chips, unlocked_skills,
# used_item_effects, .label) already exists with zero new class needed. A duel never touches either
# player's real persisted current_hp -- both start fresh at their own full HP each duel, and
# nothing carries over afterward except an optional currency wager (both sides stake the same
# amount at Accept time, winner takes the pot). No energy cost, no XP/loot, no moon-effect nudge
# (that's a player-vs-monster balance lever with no "monster side" to favor in a PvP fight).
# Level itself must never decide a duel -- both PartyMembers are built with the SAME
# effective_level (the higher of the two duelists' real levels, see accept_button), so stats and
# skill unlocks are identical regardless of who's actually higher level. Equipment and housing
# stat bonuses are ignored too (both duelists fight with an empty loadout and no house bonus, see
# accept_button), so gear and houses can't decide a duel either.
# PvP is tuned separately from PvE (duel.py / dungeon_duel.json, plus each skill's optional
# duel_effects/duel_chip_cost) and applied in _apply_duel_rules. A hit from the other duelist fires
# the same player-was-hit reactions a monster's does (_resolve_player_action's `pvp`), and a taunt
# Goads (next turn Attack only) since there's no threat to sway -- see _goad/_begin_duel_turn.
# duel_sim.py mirrors this turn flow for balance work: keep the two in step.
DUEL_CHALLENGE_TIMEOUT = 120  # 2 minutes to accept/decline -- shorter than a party lobby (only one
# specific other person needs to respond, not "gather a group")
DUEL_COMEBACK_HP_THRESHOLD = 0.10  # <=10% max HP at any point counts as "was on the ropes"
DUEL_STREAK_TIERS = [3, 5, 10]  # consecutive-win achievement thresholds, see achievements.py


def _apply_duel_rules(member: "PartyMember", level: int) -> None:
    """Turns a freshly built PartyMember into a duelist: stats pulled toward the field average
    (duel.pulled_stats), full HP, and every skill swapped for its duel version (duel.duel_skill).
    The one place a duelist's PvP-specific setup lives -- duel_sim.py calls it too."""
    current = {stat: getattr(member, attr) for stat, attr in duel.DUEL_STATS.items()}
    for stat, value in duel.pulled_stats(current, level).items():
        setattr(member, duel.DUEL_STATS[stat], value)
    member.hp = member.max_hp
    member.base_stats = _stat_snapshot(member)
    member.unlocked_skills = [duel.duel_skill(s) for s in member.unlocked_skills]


def _duel_turn_skip_line(actor: "PartyMember") -> str | None:
    """Whether `actor`'s coming duel turn is lost, as the log line saying so (None = they act).
    Read BEFORE the turn's tick, like _active_cc_type. A stun/sap skips it; so does being Smitten,
    since a duelist has no allies to turn on -- the same rule as a lone monster (_charmed_turn).
    Never two turns in a row (`lost_last_turn`, set by the caller on a skip and cleared by
    _begin_duel_turn), so a faster duelist can't stun-lock a slower one -- same rule as Goaded."""
    if actor.lost_last_turn:
        return None
    cc_type = _active_cc_type(actor)
    if cc_type is not None:
        return _crowd_control_skip_line(actor, cc_type)
    if any(e["type"] == "charm" for e in actor.timed_effects):
        return f"💘 {_actor_label(actor)} is too smitten to fight and just stands there."
    return None


def _begin_duel_turn(actor: "PartyMember") -> None:
    """Runs as `actor`'s duel turn is offered (after any stun skip): a pending Goad makes THIS turn
    Attack only and leaves them immune to the next Goad; a free turn clears that immunity. Shared
    with duel_sim.py so the sim plays the same rule."""
    actor.attack_only = actor.goaded
    actor.goad_immune = actor.goaded
    actor.goaded = False
    actor.lost_last_turn = False


class DuelChallenge:
    """Pending state between !duel and the target accepting/declining -- a separate class from
    DuelSession (same reasoning as PartyLobby/PartyDelveSession) so combat-only state never exists
    half-initialized during the accept window."""

    def __init__(
        self, guild_id: int, challenger_id: int, challenger_name: str, target_id: int, target_name: str, wager: int,
    ):
        self.guild_id = guild_id
        self.challenger_id = challenger_id
        self.challenger_name = challenger_name
        self.target_id = target_id
        self.target_name = target_name
        self.wager = wager
        self.message: discord.Message | None = None
        self.current_view: discord.ui.View | None = None

    def all_user_ids(self) -> list[int]:
        return [self.challenger_id, self.target_id]


class DuelSession:
    """Combat state for an active duel, built the moment the target accepts. Always exactly two
    combatants -- no knockout-and-keep-fighting like a party; the duel ends the instant either
    side's hp drops to 0 (see _end_duel)."""

    def __init__(self, guild_id: int, challenger: PartyMember, opponent: PartyMember, wager: int):
        self.guild_id = guild_id
        self.challenger = challenger
        self.opponent = opponent
        self.wager = wager
        self.message: discord.Message | None = None
        self.current_view: discord.ui.View | None = None

    def all_user_ids(self) -> list[int]:
        return [self.challenger.user_id, self.opponent.user_id]

    def other(self, duelist: PartyMember) -> PartyMember:
        return self.opponent if duelist is self.challenger else self.challenger


def build_duel_challenge_embed(challenge: DuelChallenge) -> discord.Embed:
    wager_line = f"\n💰 Wager: **{challenge.wager}** each" if challenge.wager else ""
    return discord.Embed(
        title="⚔️ Duel Challenge",
        description=f"**{challenge.challenger_name}** has challenged **{challenge.target_name}** to a duel!{wager_line}",
        color=discord.Color.gold(),
    )


class DuelChallengeView(discord.ui.View):
    def __init__(self, challenge: DuelChallenge):
        super().__init__(timeout=DUEL_CHALLENGE_TIMEOUT)
        self.challenge = challenge
        challenge.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.challenge.target_id:
            await interaction.response.send_message("This challenge isn't addressed to you.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        challenge = self.challenge
        if challenge.current_view is not self:
            return  # superseded -- already accepted/declined through some other path
        _cleanup(challenge)
        if challenge.message is None:
            return
        embed = discord.Embed(
            title="⚔️ Duel Challenge Expired",
            description=f"**{challenge.target_name}** didn't respond in time.",
            color=discord.Color.dark_grey(),
        )
        try:
            await challenge.message.edit(embed=embed, view=None)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success)
    async def accept_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        challenge = self.challenge
        guild_id = challenge.guild_id

        target_character = await asyncio.to_thread(db.get_character, guild_id, challenge.target_id)
        if target_character is None:
            await interaction.response.send_message(
                "You don't have a character yet — run `!class` to pick one first.", ephemeral=True
            )
            return
        challenger_character = await asyncio.to_thread(db.get_character, guild_id, challenge.challenger_id)
        if challenger_character is None:
            # Extremely unlikely (the challenger somehow lost their character between challenging
            # and now) -- cancel cleanly rather than build a broken duelist.
            _cleanup(challenge)
            embed = discord.Embed(
                title="⚔️ Duel Cancelled", description="The challenger no longer has a character.",
                color=discord.Color.dark_grey(),
            )
            await interaction.response.edit_message(embed=embed, view=None)
            self.stop()
            return

        wager = challenge.wager
        if wager:
            currency = db.get_currency_name(guild_id)
            status, _ = await asyncio.to_thread(db.spend_currency, guild_id, challenge.challenger_id, wager)
            if status != "ok":
                _cleanup(challenge)
                embed = discord.Embed(
                    title="⚔️ Duel Cancelled",
                    description=f"**{challenge.challenger_name}** can no longer afford the **{wager}** {currency} wager.",
                    color=discord.Color.dark_grey(),
                )
                await interaction.response.edit_message(embed=embed, view=None)
                self.stop()
                return
            status, _ = await asyncio.to_thread(db.spend_currency, guild_id, challenge.target_id, wager)
            if status != "ok":
                await asyncio.to_thread(db.update_balance, guild_id, challenge.challenger_id, wager)  # refund
                _cleanup(challenge)
                embed = discord.Embed(
                    title="⚔️ Duel Cancelled",
                    description=f"**{challenge.target_name}** can't afford the **{wager}** {currency} wager.",
                    color=discord.Color.dark_grey(),
                )
                await interaction.response.edit_message(embed=embed, view=None)
                self.stop()
                return

        # Both duelists fight at whichever real level is higher -- level itself must never decide a
        # duel's outcome (see this module's own "Dueling" section comment above).
        duel_level = max(challenger_character["level"], target_character["level"])
        # Duels ignore equipment (an empty loadout: no gear stats, on-hit procs or castable gear)
        # and housing stat bonuses, so a duel is class/skill vs class/skill.
        challenger = PartyMember(
            guild_id, challenge.challenger_id, challenge.challenger_name, challenger_character, {}, True,
            None, duel_level,
        )
        opponent = PartyMember(
            guild_id, challenge.target_id, interaction.user.display_name, target_character, {}, True,
            None, duel_level,
        )
        # Duel stats/skills, and full HP (PartyMember.__init__ starts hp wherever the last delve
        # left off, the right rule for a party delve but not a duel).
        for duelist in (challenger, opponent):
            _apply_duel_rules(duelist, duel_level)
        await _defer_if_needed(interaction)
        await _setup_member_identity(interaction.guild, [challenger, opponent])

        session = DuelSession(guild_id, challenger, opponent, wager)
        for uid in session.all_user_ids():
            active_delves[uid] = session  # swap DuelChallenge -> DuelSession in place, ids stay reserved throughout
        log_lines = [f"**{challenger.label}** and **{opponent.label}** step into the ring!"]
        await _advance_duel_turns(interaction, session, log_lines)
        session.message = await interaction.original_response()
        self.stop()

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        challenge = self.challenge
        _cleanup(challenge)
        embed = discord.Embed(
            title="⚔️ Duel Declined", description=f"**{challenge.target_name}** declined the duel.",
            color=discord.Color.dark_grey(),
        )
        await interaction.response.edit_message(embed=embed, view=None)
        self.stop()


async def _send_duel_update(
    interaction: discord.Interaction | None, session: DuelSession, embed: discord.Embed,
    file: discord.File | None, view: discord.ui.View | None,
):
    """Duel sibling of _send_party_update -- a duel can advance from either a live interaction (a
    duelist's own action) or a timeout (a stalled duelist's turn getting skipped). Routes through
    _edit_response rather than a raw edit_message -- _advance_duel_turns already deferred before
    building embed/file (the slow part, when it renders via dungeon_render.render_room), so this
    picks whichever of edit_message/edit_original_response is actually still valid."""
    attachments = [file] if file else []
    if interaction is not None:
        await _edit_response(interaction, embed=embed, attachments=attachments, view=view)
        return
    if session.message is None:
        return
    # session.message is an InteractionMessage (the accept click's original_response), whose own
    # edit() goes through that interaction's webhook token -- dead 15 minutes after Accept, which
    # silently froze any longer duel on its first timeout skip. A channel partial message edits
    # with the bot's own token instead, so it never expires.
    message = session.message.channel.get_partial_message(session.message.id)
    try:
        await message.edit(embed=embed, attachments=attachments, view=view)
    except discord.HTTPException as e:
        print(f"[duel] couldn't update duel message {session.message.id}: {e}")


# The duel arena's background -- reuses the "Slug Dome" room's own art (rooms.json's slug_dome
# entry), an arena that already exists for exactly this look. Fixed for now rather than admin-
# configurable (unlike a real room's background_path) -- easy to promote to a setting later if a
# second arena backdrop is ever wanted.
DUEL_ARENA_BACKGROUND = "assets/rooms/slug_dome.jpg"


def _duel_turn_order_cards(session: DuelSession) -> list[dict]:
    duelists = [session.challenger, session.opponent]
    combatants = [{"id": d.user_id, "speed": max(0, d.speed - d.speed_debuff), "clock": d.turn_clock} for d in duelists]
    duelists_by_id = {d.user_id: d for d in duelists}
    order = dungeon.preview_next_turns(combatants, TURN_ORDER_PREVIEW_COUNT)
    return [
        _player_card(duelists_by_id[cid].player_name, duelists_by_id[cid].main_class, duelists_by_id[cid].subclass, duelists_by_id[cid])
        for cid in order
    ]


async def _duel_combat_embed(
    session: DuelSession, log_text: str, current_actor: PartyMember,
) -> tuple[discord.Embed, discord.File]:
    embed = discord.Embed(title="⚔️ Duel", description=log_text, color=discord.Color.dark_red())
    if session.wager:
        embed.add_field(name="💰 Wager", value=f"{session.wager} each ({session.wager * 2} to the winner)", inline=False)
    for d in (session.challenger, session.opponent):
        marker = " ⬅️ acting now" if d.user_id == current_actor.user_id else ""
        embed.add_field(
            name=f"{d.marker} {d.label}".strip(),
            value=_with_status(f"{dungeon.stat_emoji('hp')} {dungeon.stat_label('hp')} {max(d.hp, 0)}/{d.max_hp}\n🪙 Chips {d.chips}/{d.max_chips}{marker}", d),
            inline=True,
        )
    render_result = await asyncio.to_thread(
        dungeon_render.render_room, 1, [], DUEL_ARENA_BACKGROUND, label="Duel", turn_order=_duel_turn_order_cards(session)
    )
    file, image_url = _room_image_file(render_result, basename="duel")
    embed.set_image(url=image_url)
    return embed, file


async def _end_duel(
    interaction: discord.Interaction | None, session: DuelSession, winner: PartyMember | None, log_lines: list[str],
) -> None:
    """Ends the duel, pays out the wager (if any), and logs both duelists' outcomes as bets
    (db.log_bet, game="duel") -- same tiered win/loss achievement tracking every casino game
    already gets (achievements.GAMES' "duel" bucket), unlike a dungeon delve's own loot, which is
    PvE income, not a wager, and deliberately does NOT go through log_bet at all. `winner=None` is
    for a simultaneous double-KO -- genuinely reachable now that an effect's own "target" can aim
    damage at the caster themselves with no restriction (a skill that hurts both the caster and the
    opponent in one cast can drop both to 0 in the same turn -- see _resolve_duel_turn's own
    actor.hp/opponent.hp check order); a draw logs both sides at net 0 (like a blackjack push)
    rather than skipping the log entirely, and (unlike a decisive win/loss below) genuinely earns no
    win/loss achievement kind either way, since a draw really has no winner. Also updates ELO
    duel_rating (db.apply_duel_result -- a draw still moves it, a half-win each side) and, for a
    decisive result, the winner's duel_streak flag/streak achievements and comeback_duel_win."""
    currency = db.get_currency_name(session.guild_id)
    send = interaction.followup.send if interaction is not None else session.message.channel.send
    win_kinds: list[str] = []
    loss_kinds: list[str] = []
    if winner is None:
        if session.wager:
            await asyncio.to_thread(db.update_balance, session.guild_id, session.challenger.user_id, session.wager)
            await asyncio.to_thread(db.update_balance, session.guild_id, session.opponent.user_id, session.wager)
        await asyncio.to_thread(db.log_bet, session.guild_id, session.challenger.user_id, "duel", session.wager, 0)
        await asyncio.to_thread(db.log_bet, session.guild_id, session.opponent.user_id, "duel", session.wager, 0)
        # A draw moves ELO by a half-win each (see apply_duel_result) but is streak-neutral --
        # neither duelist's duel_streak flag changes, same "no winner, no loser" precedent as the
        # missing win/loss achievement kind below.
        await asyncio.to_thread(
            db.apply_duel_result, session.guild_id, session.challenger.user_id, session.opponent.user_id, 0.5
        )
        title = "⚔️ Draw!"
        refund_note = " Wagers refunded." if session.wager else ""
        description = "\n".join(log_lines) + f"\n\nBoth duelists go down together.{refund_note}"
    else:
        loser = session.other(winner)
        payout_line = ""
        if session.wager:
            pot = session.wager * 2
            await asyncio.to_thread(db.update_balance, session.guild_id, winner.user_id, pot)
            payout_line = f"\n\n💰 **{winner.label}** wins **{pot}** {currency}!"
        await asyncio.to_thread(db.log_bet, session.guild_id, winner.user_id, "duel", session.wager, session.wager)
        await asyncio.to_thread(db.log_bet, session.guild_id, loser.user_id, "duel", session.wager, -session.wager)
        await asyncio.to_thread(db.apply_duel_result, session.guild_id, winner.user_id, loser.user_id, 1.0)
        # A duel always has a winner/loser, wagered or not -- pass is_win explicitly so win/loss
        # counting and the win_duel/tiered achievements fire even at net == 0 (the default,
        # wagerless case), unlike every other game's push-at-net-0 semantics.
        win_kinds = achievements.kinds_for_bet("duel", session.wager, is_win=True)
        win_kinds += await achievements.record_and_check(session.guild_id, winner.user_id, "duel", session.wager, is_win=True)
        loss_kinds = achievements.kinds_for_bet("duel", -session.wager, is_win=False)
        loss_kinds += await achievements.record_and_check(session.guild_id, loser.user_id, "duel", -session.wager, is_win=False)
        # Streak/comeback achievements -- not bet-outcome-based, so they're not something
        # kinds_for_bet/record_and_check can pick up automatically; awarded directly here instead,
        # per achievements.py's own module docstring on how to add a non-bet-based one.
        streak = await asyncio.to_thread(db.increment_flag, session.guild_id, winner.user_id, "duel_streak")
        await asyncio.to_thread(db.set_flag, session.guild_id, loser.user_id, "duel_streak", 0)
        win_kinds += [f"duel_streak_{tier}" for tier in DUEL_STREAK_TIERS if streak >= tier]
        if winner.was_low_hp:
            win_kinds.append("comeback_duel_win")
        title = f"⚔️ {winner.label} wins!"
        description = "\n".join(log_lines) + f"\n\n💀 **{loser.label}** is defeated.{payout_line}"
    embed = discord.Embed(title=title, description=description, color=discord.Color.gold())
    _cleanup(session)
    await _send_duel_update(interaction, session, embed, None, None)

    if win_kinds:
        await achievements.try_award_many(send, session.guild_id, winner.user_id, winner.player_name, win_kinds)
    if loss_kinds:
        await achievements.try_award_many(send, session.guild_id, loser.user_id, loser.player_name, loss_kinds)


async def _advance_duel_turns(interaction: discord.Interaction | None, session: DuelSession, log_lines: list[str]) -> None:
    """Duel sibling of _advance_party_turns -- far simpler, since both combatants are real players:
    there's no monster branch to auto-resolve, every turn just shows whoever's turn it is next.
    Always ends by sending exactly one response via _send_duel_update (a bare _defer_if_needed up
    top buys the full followup window in case the render is slow) -- the next duelist's own turn
    view, or the duel's end screen."""
    await _defer_if_needed(interaction)
    duelists = [session.challenger, session.opponent]
    combatants = [{"id": d.user_id, "speed": max(0, d.speed - d.speed_debuff), "clock": d.turn_clock} for d in duelists]
    next_id = dungeon.preview_next_turns(combatants, 1)[0]
    actor = session.challenger if next_id == session.challenger.user_id else session.opponent
    opponent = session.other(actor)

    # Tick the incoming actor's own timed effects right as their turn comes up (a self-inflicted
    # dot could finish them here, before they ever get to act) -- same point _advance_party_turns
    # ticks a member's/monster's own timed_effects. cc_type is read BEFORE the tick (see
    # _active_cc_type's own docstring).
    skip_line = _duel_turn_skip_line(actor)
    _tick_timed_effects([actor], log_lines, owned_on=[opponent])
    for d in (actor, opponent):
        _try_corner(d, log_lines)
    if actor.hp <= 0 and opponent.hp <= 0:
        await _end_duel(interaction, session, None, log_lines)
        return
    if actor.hp <= 0:
        await _end_duel(interaction, session, opponent, log_lines)
        return
    if opponent.hp <= 0:  # their hex came due on the opponent
        await _end_duel(interaction, session, actor, log_lines)
        return
    if skip_line is not None:
        log_lines.append(skip_line)
        actor.lost_last_turn = True
        actor.turn_clock += dungeon.turn_interval(max(1, actor.speed - actor.speed_debuff))
        await _advance_duel_turns(interaction, session, log_lines)
        return

    _begin_duel_turn(actor)
    embed, file = await _duel_combat_embed(session, "\n".join(log_lines), actor)
    view = await _build_duel_combat_view(session, actor)
    await _send_duel_update(interaction, session, embed, file, view)


async def _resolve_duel_turn(
    interaction: discord.Interaction, session: DuelSession, actor: PartyMember, effects: list[dict],
    verb: str, log_lines: list[str], special: bool = False, is_plain_attack: bool = False,
    scales_with_caster: bool = True,
) -> bool:
    """Duel sibling of _resolve_party_turn -- always exactly one possible opponent (the other
    duelist), no threat gain (PvP has no monster threat table), no moon multiplier, but a duel-only
    crit chance (duel.crit_chance()) PvE never rolls. Never needs to inspect _resolve_player_action's
    own return value (no loot/kill-award loop the way PvE has) -- an unrestricted "target" only
    ever means `actor` could now damage themselves instead of/besides `opponent` (a duel's own
    "ally" is always just the caster, nothing else to redirect to), and both duelists' hp is
    checked directly below regardless of who dealt the damage."""
    opponent = session.other(actor)
    equipped_items = [dungeon.EQUIPMENT[iid] for iid in actor.equipped.values()]
    _resolve_player_action(
        actor, [actor], [opponent], opponent, effects, special, verb,
        actor.label, f"{actor.label}'s", "drains", duel.damage_multiplier(), equipped_items, False, log_lines,
        is_plain_attack=is_plain_attack, crit_chance=duel.crit_chance(),
        scales_with_caster=scales_with_caster, pvp=True,
    )

    actor.turn_clock += dungeon.turn_interval(max(1, actor.speed - actor.speed_debuff))
    for d in (actor, opponent):  # a Counter can drop the attacker too
        _try_corner(d, log_lines)

    # Comeback-achievement tracking: catches a dip that happened THIS action, whichever duelist it
    # landed on -- checked every turn (not just the last one) so a comeback several turns before
    # the winning blow still counts.
    for d in (actor, opponent):
        if 0 < d.hp <= d.max_hp * DUEL_COMEBACK_HP_THRESHOLD:
            d.was_low_hp = True

    if actor.hp <= 0 and opponent.hp <= 0:
        await _end_duel(interaction, session, None, log_lines)
        return True
    if actor.hp <= 0:
        await _end_duel(interaction, session, opponent, log_lines)
        return True
    if opponent.hp <= 0:
        await _end_duel(interaction, session, actor, log_lines)
        return True

    await _advance_duel_turns(interaction, session, log_lines)
    return True


async def _skip_duel_turn(session: DuelSession, actor: PartyMember):
    """Mirrors _skip_party_turn -- a stalled duelist's turn just passes, no forfeit."""
    log_lines = [f"⌛ {actor.label} takes too long and passes their turn."]
    actor.turn_clock += dungeon.turn_interval(max(1, actor.speed - actor.speed_debuff))
    await _advance_duel_turns(None, session, log_lines)


_GOADED_REFUSAL = "You're Goaded: this turn it's Attack or nothing."


async def _handle_duel_action(
    interaction: discord.Interaction, session: DuelSession, actor: PartyMember, skill: dict | None,
) -> bool:
    if skill is not None and actor.attack_only:
        await interaction.response.send_message(_GOADED_REFUSAL, ephemeral=True)
        return False
    if skill is not None and skill["chip_cost"] > actor.chips:
        await interaction.response.send_message("Not enough Chips to use that skill.", ephemeral=True)
        return False
    effects = dungeon.resolve_cast_effects(skill) if skill is not None else []
    special = bool(skill.get("special")) if skill is not None else False
    if skill is not None:
        actor.chips -= skill["chip_cost"]
    verb = f"unleash **{skill['name']}**" if skill is not None else "attack"
    return await _resolve_duel_turn(
        interaction, session, actor, effects, verb, [], special, is_plain_attack=skill is None,
    )


async def _handle_duel_use_item(
    interaction: discord.Interaction, session: DuelSession, actor: PartyMember, item: dict,
) -> bool:
    if actor.attack_only:
        await interaction.response.send_message(_GOADED_REFUSAL, ephemeral=True)
        return False
    consumed = await asyncio.to_thread(db.consume_inventory_item, session.guild_id, actor.user_id, item["id"], 1)
    if not consumed:
        await interaction.response.send_message("You don't have that anymore.", ephemeral=True)
        return False
    verb = f"use **{item['name']}**"
    effects = dungeon.resolve_cast_effects(item)
    return await _resolve_duel_turn(
        interaction, session, actor, effects, verb, [], item.get("special", False),
        scales_with_caster=False,
    )


async def _handle_duel_cast_item(
    interaction: discord.Interaction, session: DuelSession, actor: PartyMember, item: dict,
) -> bool:
    if actor.attack_only:
        await interaction.response.send_message(_GOADED_REFUSAL, ephemeral=True)
        return False
    if item["id"] in actor.used_item_effects:
        await interaction.response.send_message("You've already used that this fight.", ephemeral=True)
        return False
    actor.used_item_effects.add(item["id"])
    effects = [e for e in item["effects"] if e["trigger"] == "on_use"]
    verb = f"unleash **{item['name']}**"
    return await _resolve_duel_turn(
        interaction, session, actor, effects, verb, [], item.get("special", False),
        scales_with_caster=False,
    )


class DuelAttackButton(discord.ui.Button):
    def __init__(self):
        # No explicit row -- see solo AttackButton's comment; lets Attack/skills auto-pack
        # around whatever fixed-row items DuelCombatView already added instead of crashing
        # once a build has enough unlocked skills to overflow row 0.
        super().__init__(label="Attack", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        if await _handle_duel_action(interaction, self.view.session, self.view.actor, skill=None):
            self.view.stop()


class DuelSkillButton(discord.ui.Button):
    def __init__(self, skill: dict, disabled: bool, actor=None, target=None):
        super().__init__(label=_skill_button_label(skill, actor, target), style=discord.ButtonStyle.success, disabled=disabled)
        self.skill = skill

    async def callback(self, interaction: discord.Interaction):
        if await _handle_duel_action(interaction, self.view.session, self.view.actor, skill=self.skill):
            self.view.stop()


class DuelUseItemButton(discord.ui.Button):
    def __init__(self, item: dict):
        super().__init__(label=f"🧪 {_battle_item_label(item)}"[:80], style=discord.ButtonStyle.secondary, row=1)
        self.item = item

    async def callback(self, interaction: discord.Interaction):
        if await _handle_duel_use_item(interaction, self.view.session, self.view.actor, self.item):
            self.view.stop()


class DuelUseItemSelect(discord.ui.Select):
    def __init__(self, items: list[dict]):
        options = _battle_item_options(items, solo=True)
        super().__init__(placeholder="🧪 Use an item...", options=options, row=1)

    async def callback(self, interaction: discord.Interaction):
        item = dungeon.CONSUMABLES[self.values[0]]
        if await _handle_duel_use_item(interaction, self.view.session, self.view.actor, item):
            self.view.stop()


class DuelCastItemButton(discord.ui.Button):
    def __init__(self, item: dict, disabled: bool):
        super().__init__(label=f"✨ {item['name']}", style=discord.ButtonStyle.secondary, disabled=disabled, row=3)
        self.item = item

    async def callback(self, interaction: discord.Interaction):
        if await _handle_duel_cast_item(interaction, self.view.session, self.view.actor, self.item):
            self.view.stop()


async def _build_duel_combat_view(session: DuelSession, actor: PartyMember) -> "DuelCombatView":
    return DuelCombatView(session, actor, await _usable_items_for(session, actor))


class DuelCombatView(discord.ui.View):
    def __init__(self, session: DuelSession, actor: PartyMember, usable_items: list[dict] | None = None):
        super().__init__(timeout=PARTY_ACTION_TIMEOUT)
        self.session = session
        self.actor = actor
        # Fixed-row items go in first so their rows are already reserved by the time
        # Attack/skill buttons (no explicit row) get auto-packed -- see DuelAttackButton's comment.
        # Goaded (see _begin_duel_turn): Attack is the only thing on offer this turn. The handlers
        # refuse anything else too, so a stale view can't sneak a skill through.
        usable_items = [] if actor.attack_only else (usable_items or [])
        if len(usable_items) == 1:
            self.add_item(DuelUseItemButton(usable_items[0]))
        elif len(usable_items) > 1:
            self.add_item(DuelUseItemSelect(usable_items))
        for item in castable_equipment(actor.equipped):
            self.add_item(DuelCastItemButton(item, disabled=actor.attack_only or item["id"] in actor.used_item_effects))
        self.add_item(DuelAttackButton())
        for skill in actor.unlocked_skills:
            self.add_item(DuelSkillButton(
                skill, disabled=actor.attack_only or skill["chip_cost"] > actor.chips, actor=actor,
            ))
        # No target-select -- there's only ever one possible opponent in a 1v1 duel.
        session.current_view = self

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.actor.user_id:
            await interaction.response.send_message(f"It's {self.actor.label}'s turn.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        session = self.session
        if session.current_view is not self:
            return
        await _skip_duel_turn(session, self.actor)


async def start_duel(guild_id: int, challenger_id: int, challenger_name: str, target_id: int, target_name: str, wager: int) -> DuelChallenge:
    """Registers both players (active_delves/busy_players, mirroring how opening a party lobby
    already reserves everyone in it) and returns the pending DuelChallenge -- bot.py's !duel command
    builds the challenge embed + DuelChallengeView around this and sends it."""
    challenge = DuelChallenge(guild_id, challenger_id, challenger_name, target_id, target_name, wager)
    for uid in challenge.all_user_ids():
        active_delves[uid] = challenge
        busy_players.add(uid)
    return challenge


class DuelWagerModal(discord.ui.Modal):
    """Collects the (optional) wager once a target's already picked (DuelTargetSelect) -- a
    second step, since unlike ranch_view.HorsePickerSelect's one-argument case, !duel needs two
    collected values (who + how much) and a Select's own callback can only hand back the one
    value it collected itself. Blank means no wager, matching !duel's own default of 0 when typed
    out in full."""

    def __init__(self, on_pick, target: discord.Member):
        super().__init__(title=f"Duel {target.display_name}"[:45])  # Discord's modal title cap
        self.on_pick = on_pick
        self.target = target
        self.wager_input = discord.ui.TextInput(
            label="Wager (optional)", placeholder="e.g. 100 — leave blank for none", required=False,
        )
        self.add_item(self.wager_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.wager_input.value.strip()
        if not raw:
            wager = 0
        else:
            try:
                wager = int(raw)
            except ValueError:
                await interaction.response.send_message("Enter a whole number.", ephemeral=True)
                return
        await interaction.response.defer()
        await self.on_pick(hub_ui.InteractionContext(interaction), self.target, wager)


class DuelTargetSelect(discord.ui.UserSelect):
    """Presented by !duel's own response when called with no target (see bot.py's duel_cmd) --
    NOT constructed by room_view.py, same reasoning as ranch_view.HorsePickerSelect: an Arena
    room's Duel button stays a plain zero-arg command wrapper like every other room button, and
    !duel's own response is what supplies the richer picker UI, not the room. Uses Discord's
    native user-picker component (discord.ui.UserSelect) rather than an enumerated dropdown --
    unlike a horse roster, "any other player in the server" has no fixed short list to enumerate.
    Picking someone opens DuelWagerModal for the second (wager) argument."""

    def __init__(self, on_pick):
        super().__init__(placeholder="Choose who to duel...")
        self.on_pick = on_pick

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(DuelWagerModal(self.on_pick, self.values[0]))


def build_duel_target_picker(on_pick) -> discord.ui.View:
    """A one-off View wrapping DuelTargetSelect -- what !duel sends back when called with no
    target (bare !duel, or an Arena room's Duel button, which can only ever invoke a command with
    zero collected args). Lives here, not bot.py, same "view modules build UI, bot.py only
    invokes commands" boundary ranch_view.build_horse_picker already established."""
    view = discord.ui.View(timeout=120)
    view.add_item(DuelTargetSelect(on_pick))
    return view


class DelveModeChoiceView(discord.ui.View):
    """Shown every time !delve resolves which delve to run (typed, pinned via a room button, or
    picked from DelvePickerView) -- the player chooses to delve alone (unchanged existing flow) or
    open a party others can join for free. Energy is only ever spent once a delve actually starts
    (Solo here, or Start Delve in the lobby), never just for opening this choice.

    A "raid" delve (dungeon_delves.json) drops the Solo Delve button entirely -- its own party-wide
    check convention (_party_average_stat) and set-piece rooms (RouletteView's parallel betting)
    are built around a real multi-person party and degrade to nonsense alone, so there's no solo
    path into one at all rather than a solo path that quietly plays worse."""

    def __init__(
        self, guild_id: int, user_id: int, character: dict, delve: dict,
        all_in_max: int = 0, all_in_note: str | None = None,
    ):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.user_id = user_id
        self.character = character
        self.delve = delve
        # All In: the chosen tier (0 = Normal) and the highest tier this player may pick here. The
        # Mode select only exists once something is actually unlocked.
        self.all_in_tier = 0
        self.all_in_max = all_in_max
        self.all_in_note = all_in_note
        if delve.get("raid"):
            self.remove_item(self.solo_button)
        if all_in_max > 0:
            self.add_item(AllInTierSelect(self))

    def build_embed(self) -> discord.Embed:
        delve = self.delve
        lines = [f"*{delve['flavor']}*", f"{len(delve['rooms'])} rooms."]
        if self.all_in_tier:
            lines.append(all_in.tier_summary(self.all_in_tier))
        elif self.all_in_note:
            lines.append(self.all_in_note)
        lines.append("Delve alone, or start a party others can join for free (no energy cost to join).")
        title_suffix = f" · ♠️ All In {self.all_in_tier}" if self.all_in_tier else ""
        return discord.Embed(
            title=f"🗡️ {delve['name']}{title_suffix}",
            description="\n\n".join(lines),
            color=discord.Color.dark_purple() if self.all_in_tier else discord.Color.blurple(),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your delve to start.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="⚔️ Solo Delve", style=discord.ButtonStyle.primary)
    async def solo_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.user_id in active_delves:
            await interaction.response.send_message("You're already tied up in a delve — finish or leave it first.", ephemeral=True)
            return
        has_energy = await _spend_delve_energy(self.guild_id, self.user_id, self.delve)
        if not has_energy:
            await interaction.response.send_message("You're out of energy — run `!rest` to refill it.", ephemeral=True)
            return
        delve = await _full_moon_ambush(self.guild_id, self.user_id, self.delve, self.all_in_tier)
        session = await _new_delve_session(self.guild_id, self.user_id, self.character, delve, self.all_in_tier)
        try:
            await _build_room_display(interaction, session)
        except Exception:
            # First render can fail (e.g. a stale/expired interaction token) after
            # registration already claimed active_delves/busy_players -- without this the
            # player is permanently wedged as "in a delve" with a session that never rendered.
            _cleanup(session)
            raise
        session.message = await interaction.original_response()
        self.stop()

    @discord.ui.button(label="👥 Start Party", style=discord.ButtonStyle.secondary)
    async def party_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.user_id in active_delves:
            await interaction.response.send_message("You're already tied up in a delve — finish or leave it first.", ephemeral=True)
            return
        lobby = PartyLobby(
            self.guild_id, self.user_id, interaction.user.display_name, self.character, self.delve,
            self.all_in_tier,
        )
        active_delves[self.user_id] = lobby
        busy_players.add(self.user_id)
        view = PartyLobbyView(lobby)
        try:
            await interaction.response.edit_message(embed=_build_lobby_embed(lobby), view=view)
        except Exception:
            _cleanup(lobby)
            raise
        lobby.message = await interaction.original_response()
        self.stop()


class AllInTierSelect(discord.ui.Select):
    """The Mode dropdown on DelveModeChoiceView: Normal, or any All In tier this player has
    unlocked for this delve. Part of !delve's own flow (not a room), so it's the command presenting
    its own picker, per CLAUDE.md's rooms rule."""

    def __init__(self, choice_view: "DelveModeChoiceView"):
        options = [discord.SelectOption(label="Normal", value="0", default=True)]
        for tier in range(1, choice_view.all_in_max + 1):
            options.append(discord.SelectOption(
                label=f"All In {tier}", value=str(tier), emoji="♠️",
                description=f"Level {all_in.all_in_level()} monsters, harder each tier, better loot",
            ))
        super().__init__(placeholder="Mode...", options=options, row=1)
        self.choice_view = choice_view

    async def callback(self, interaction: discord.Interaction):
        self.choice_view.all_in_tier = int(self.values[0])
        for option in self.options:
            option.default = option.value == self.values[0]
        await interaction.response.edit_message(embed=self.choice_view.build_embed(), view=self.choice_view)


async def build_mode_choice_display(
    guild_id: int, user_id: int, character: dict, delve: dict,
) -> tuple[discord.Embed, DelveModeChoiceView]:
    progress = await asyncio.to_thread(db.get_flag, guild_id, user_id, all_in.progress_flag_key(delve["id"]))
    all_in_max = all_in.available_tier(character["level"], progress)
    cap = all_in.all_in_level()
    if all_in_max:
        note = f"♠️ **All In** unlocked up to tier {all_in_max}. Pick a Mode below."
    elif progress and character["level"] < cap:
        note = f"♠️ **All In** is unlocked for this delve. Enter it once you reach level {cap}."
    elif character["level"] >= cap:
        note = "♠️ Clear this delve once to unlock **All In**."
    else:
        note = None
    view = DelveModeChoiceView(guild_id, user_id, character, delve, all_in_max, note)
    return view.build_embed(), view


async def _full_moon_ambush(guild_id: int, user_id: int, delve: dict, all_in_tier: int = 0) -> dict:
    """The delve that actually starts: usually `delve`, but on a full moon anyone Tainted or worse
    has necromancy.alpha_chance(curse) of getting Da Alpha's delve instead. Called
    after energy is spent, so the swap costs what the original would have. Raids and All In runs
    are never swapped. Wearing his Collar (necromancy.ALPHA_COLLAR_ITEM) gets the tamed scene
    delve instead of the fight, when that delve exists."""
    alpha = dungeon.DELVES.get(necromancy.ALPHA_DELVE_ID)
    tamed = dungeon.DELVES.get(necromancy.ALPHA_TAMED_DELVE_ID)
    if alpha is None or delve.get("raid") or delve in (alpha, tamed) or all_in_tier:
        return delve
    if moon.current_phase()[0] != "full_moon":
        return delve
    curse = await asyncio.to_thread(db.get_flag, guild_id, user_id, necromancy.CURSE_FLAG)
    if random.random() >= necromancy.alpha_chance(curse):
        return delve
    if tamed is not None:
        equipped = await asyncio.to_thread(db.get_equipped_items, guild_id, user_id)
        if any(item_id.split("@")[0] == necromancy.ALPHA_COLLAR_ITEM for item_id in equipped.values()):
            return tamed
    return alpha


async def _new_delve_session(
    guild_id: int, user_id: int, character: dict, delve: dict, all_in_tier: int = 0,
) -> DelveSession:
    """Session construction + active_delves/busy_players registration for a solo delve -- shared
    by DelveModeChoiceView's Solo Delve button regardless of whether it's editing the mode-choice
    message in place or (via DelvePickerView -> DelveConfirmButton -> this same choice) a message
    that started life as the multi-delve picker."""
    equipped = await asyncio.to_thread(db.get_equipped_items, guild_id, user_id)
    housing_bonuses = await asyncio.to_thread(housing.get_house_bonuses, guild_id, user_id)
    session = DelveSession(
        guild_id, user_id, character, equipped, delve, housing_bonuses.get("stat_bonus", {}), all_in_tier,
    )
    active_delves[session.user_id] = session
    busy_players.add(session.user_id)
    return session


class DelveSelect(discord.ui.Select):
    def __init__(self, picker: "DelvePickerView"):
        options = [
            discord.SelectOption(label=d["name"], value=d_id, description=f"{len(d['rooms'])} rooms")
            for d_id, d in list(
                dungeon.active_delves(include_inactive=picker.test_mode, discovered_ids=picker.discovered_ids).items()
            )[:25]
        ]
        super().__init__(placeholder="Choose a delve...", options=options, row=0)
        self.picker = picker

    async def callback(self, interaction: discord.Interaction):
        self.picker.delve_id = self.values[0]
        for option in self.options:
            option.default = option.value == self.values[0]
        await interaction.response.edit_message(embed=self.picker.build_embed(), view=self.picker)


class DelvePickerView(discord.ui.View):
    """Shown by !delve only when there's more than one active delve (dungeon.active_delves()) to
    choose between -- a single-active-delve server never sees this. Either way, once a delve is
    settled on, the player lands on the same DelveModeChoiceView (Solo/Party) as every other
    !delve entry path."""

    def __init__(
        self, guild_id: int, user_id: int, character: dict, test_mode: bool = False,
        discovered_ids: set[str] | None = None,
    ):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.user_id = user_id
        self.character = character
        self.test_mode = test_mode
        self.discovered_ids = discovered_ids
        self.delve_id: str | None = None
        self.add_item(DelveSelect(self))
        self.add_item(DelveConfirmButton(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your delve to start.", ephemeral=True)
            return False
        return True

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(title="🗡️ Choose a Delve", color=discord.Color.blurple())
        if self.delve_id:
            delve = dungeon.DELVES[self.delve_id]
            embed.description = f"*{delve['flavor']}*\n\n{len(delve['rooms'])} rooms."
        else:
            embed.description = "Pick which dungeon to run, then confirm."
        return embed


class DelveConfirmButton(discord.ui.Button):
    def __init__(self, picker: DelvePickerView):
        super().__init__(label="Delve", style=discord.ButtonStyle.success, row=1)
        self.picker = picker

    async def callback(self, interaction: discord.Interaction):
        picker = self.picker
        if not picker.delve_id:
            await interaction.response.send_message("Pick a delve first.", ephemeral=True)
            return

        # No energy spent here -- picking which delve to run isn't committing to it yet. The
        # Solo/Party choice (same one !delve shows for every other entry path) is what actually
        # spends energy, once the player picks Solo or a party's leader clicks Start Delve.
        delve = dungeon.DELVES[picker.delve_id]
        embed, view = await build_mode_choice_display(picker.guild_id, picker.user_id, picker.character, delve)
        await interaction.response.edit_message(embed=embed, view=view)
        picker.stop()


async def build_delve_picker_display(
    guild_id: int, user_id: int, character: dict, test_mode: bool = False,
    discovered_ids: set[str] | None = None,
) -> tuple[discord.Embed, DelvePickerView]:
    view = DelvePickerView(guild_id, user_id, character, test_mode, discovered_ids)
    return view.build_embed(), view


class ClassSelect(discord.ui.Select):
    def __init__(self, picker: "ClassPickerView"):
        options = [
            discord.SelectOption(label=label, value=value, description=desc)
            for value, label, desc in _class_options()
        ]
        super().__init__(placeholder="Choose your class...", options=options, row=0)
        self.picker = picker

    async def callback(self, interaction: discord.Interaction):
        self.picker.main_class = self.values[0]
        for option in self.options:
            option.default = option.value == self.values[0]
        await interaction.response.edit_message(embed=self.picker.build_embed(), view=self.picker)


class SubclassSelect(discord.ui.Select):
    def __init__(self, picker: "SubclassPickerView"):
        options = [
            discord.SelectOption(label=label, value=value, description=desc)
            for value, label, desc in _subclass_options(picker.main_class)
            if value != picker.character["subclass"]
        ]
        super().__init__(placeholder="Choose your subclass...", options=options, row=1)
        self.picker = picker

    async def callback(self, interaction: discord.Interaction):
        self.picker.subclass = self.values[0]
        for option in self.options:
            option.default = option.value == self.values[0]
        await interaction.response.edit_message(embed=self.picker.build_embed(), view=self.picker)


class ClassPickerView(discord.ui.View):
    """One-time base-class creation -- picks only the main class (face rank); the subclass (suit)
    comes later via SubclassPickerView, which !class offers once the character reaches
    dungeon.subclass_unlock_level() and has completed dungeon.subclass_unlock_quest().
    Permanent once created -- see dungeon.NO_SUBCLASS for how a subclass-less character's stats/
    skills resolve in the meantime."""

    def __init__(self, guild_id: int, user_id: int):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.user_id = user_id
        self.main_class: str | None = None
        self.add_item(ClassSelect(self))
        self.add_item(ClassConfirmButton(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your character to create.", ephemeral=True)
            return False
        return True

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(title="🗡️ Choose Your Class", color=discord.Color.blurple())
        embed.description = (
            "This choice is **permanent** — pick a class, then confirm. Reach level "
            f"{dungeon.subclass_unlock_level()} and a subclass is waiting for you."
        )
        for cid, entry in dungeon.CLASSES.items():
            skill = dungeon.unlocked_skills(cid, dungeon.NO_SUBCLASS, 1)[0]
            embed.add_field(
                name=entry["display_name"],
                value=f"*{entry['flavor']}*\n"
                      f"**Role:** {entry['picker_blurb']}\n"
                      f"**First skill — {skill['name']}:** {skill['flavor']}",
                inline=False,
            )
        if self.main_class:
            name = dungeon.display_name(self.main_class, dungeon.NO_SUBCLASS)
            stats = dungeon.compute_stats(self.main_class, dungeon.NO_SUBCLASS)
            skill = dungeon.unlocked_skills(self.main_class, dungeon.NO_SUBCLASS, 1)[0]
            embed.add_field(
                name=f"Preview: {name}",
                value=f"{_core_stat_line(stats)}\n"
                      f"{_dodge_resist_line(stats['def'], stats['spatk'], stats['speed'])}\n"
                      f"Skill: **{skill['name']}** — {skill['flavor']}",
                inline=False,
            )
        return embed


class ClassConfirmButton(discord.ui.Button):
    def __init__(self, picker: ClassPickerView):
        super().__init__(label="Confirm", style=discord.ButtonStyle.success, row=2)
        self.picker = picker

    async def callback(self, interaction: discord.Interaction):
        picker = self.picker
        if not picker.main_class:
            await interaction.response.send_message("Pick a class first.", ephemeral=True)
            return

        stats = dungeon.compute_stats(picker.main_class, dungeon.NO_SUBCLASS)
        created = await asyncio.to_thread(
            db.create_character, picker.guild_id, picker.user_id, picker.main_class, dungeon.NO_SUBCLASS,
            stats["hp"], stats["atk"], stats["def"], stats["spatk"], stats["speed"],
        )
        if not created:
            await interaction.response.send_message("You already have a character.", ephemeral=True)
            return

        name = dungeon.display_name(picker.main_class, dungeon.NO_SUBCLASS)
        embed = discord.Embed(
            title=f"✅ You are now a {name}!",
            description=f"{_core_stat_line(stats)}\n"
                        f"{_dodge_resist_line(stats['def'], stats['spatk'], stats['speed'])}\n\n"
                        f"Use `!delve` to enter the dungeon. Reach level "
                        f"{dungeon.subclass_unlock_level()} and a subclass is waiting for you.",
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=None)
        picker.stop()


class SubclassPickerView(discord.ui.View):
    """Picks a character's subclass for the first time -- bot.py's class_cmd only offers it once
    they've reached dungeon.subclass_unlock_level() and completed dungeon.subclass_unlock_quest().
    Picking one also lifts their level cap (dungeon.max_level(subclass)). Base-class skills stay:
    dungeon.unlocked_skills layers the subclass's skills on top, upgrading the ones a subclass
    skill "replaces" -- nothing to persist beyond the stored subclass itself. Permanent once picked,
    same one-shot guard shape as ClassPickerView/db.create_character (see db.choose_subclass).

    A character who already has a subclass gets the same picker in change mode instead (opened by
    SubclassChangeButton on their !class sheet): their current subclass is left out of the Select,
    and confirming swaps it via db.change_subclass for dungeon.subclass_change_cost(changes_made)."""

    def __init__(self, guild_id: int, user_id: int, character: dict, changes_made: int = 0, currency_name: str = ""):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.user_id = user_id
        self.character = character
        self.main_class = character["main_class"]
        self.level = character["level"]
        self.changing = character["subclass"] != dungeon.NO_SUBCLASS
        self.changes_made = changes_made
        self.cost = dungeon.subclass_change_cost(changes_made) if self.changing else 0
        self.currency_name = currency_name
        self.subclass: str | None = None
        self.add_item(SubclassSelect(self))
        self.add_item(SubclassConfirmButton(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your character.", ephemeral=True)
            return False
        return True

    def build_embed(self) -> discord.Embed:
        if self.changing:
            current = dungeon.display_name(self.main_class, self.character["subclass"])
            price = "**free** this time" if self.cost == 0 else f"**{self.cost:,} {self.currency_name}**"
            next_cost = dungeon.subclass_change_cost(self.changes_made + 1)
            embed = discord.Embed(title="🎴 Change Your Subclass", color=discord.Color.blurple())
            embed.description = (
                f"Current subclass: **{current}**. Switching costs {price}, and the next switch after this one "
                f"costs {next_cost:,}. Your subclass stats and skills move to the new suit; your level "
                "and gear stay. Pick a subclass, then confirm."
            )
        else:
            embed = discord.Embed(title="🎴 Choose Your Subclass", color=discord.Color.blurple())
            embed.description = (
                f"Level {self.level}. You keep your skills: a subclass upgrades some of them and adds "
                "new ones as you level, and your level cap rises to "
                f"{dungeon.LEVELING['global']['subclass_max_level']}. You can change it later, "
                "for a price. Pick a subclass, then confirm."
            )
        for sid, entry in dungeon.SUBCLASSES.items():
            if sid == self.character["subclass"]:
                continue
            build = dungeon.CLASS_BUILDS[f"{self.main_class}_{sid}"]
            embed.add_field(
                name=f"{entry['symbol']} {build['display_name']}",
                value=f"**{build['picker_blurb']}**\n*{build['flavor']}*\n"
                      f"{_subclass_skill_summary(self.main_class, sid)}",
                inline=False,
            )
        if self.subclass:
            # The old subclass's modifier comes back off first (zero for NO_SUBCLASS on a first pick).
            old = dungeon.subclass_entry(self.character["subclass"])
            mod = dungeon.SUBCLASSES[self.subclass]
            name = dungeon.display_name(self.main_class, self.subclass)
            stats = {
                stat: self.character[stat] - old[stat] + mod[stat]
                for stat in ("hp", "atk", "def", "spatk", "speed")
            }
            stats["chips"] = dungeon.compute_stats(self.main_class, self.subclass)["chips"]
            skill_lines = "\n".join(
                f"Upgrade: {base['name']} → **{upgrade['name']}**: {upgrade['flavor']}"
                for base, upgrade in dungeon.skill_upgrades(self.main_class, self.subclass, self.level)
            )
            embed.add_field(
                name=f"Preview: {name}",
                value=f"{_core_stat_line(stats)}\n"
                      f"{_dodge_resist_line(stats['def'], stats['spatk'], stats['speed'])}\n"
                      f"{skill_lines}",
                inline=False,
            )
        return embed


class SubclassConfirmButton(discord.ui.Button):
    def __init__(self, picker: SubclassPickerView):
        super().__init__(label="Confirm", style=discord.ButtonStyle.success, row=2)
        self.picker = picker

    async def callback(self, interaction: discord.Interaction):
        picker = self.picker
        if not picker.subclass:
            await interaction.response.send_message("Pick a subclass first.", ephemeral=True)
            return
        if picker.changing:
            await self._change(interaction)
            return

        mod = dungeon.SUBCLASSES[picker.subclass]
        chosen = await asyncio.to_thread(
            db.choose_subclass, picker.guild_id, picker.user_id, picker.subclass,
            mod["hp"], mod["atk"], mod["def"], mod["spatk"], mod["speed"],
        )
        if not chosen:
            await interaction.response.send_message("You've already picked a subclass.", ephemeral=True)
            return

        name = dungeon.display_name(picker.main_class, picker.subclass)
        upgrade_lines = "\n".join(
            f"{base['name']} → **{upgrade['name']}**"
            for base, upgrade in dungeon.skill_upgrades(picker.main_class, picker.subclass, picker.level)
        )
        embed = discord.Embed(
            title=f"✅ You are now a {name}!",
            description=f"Your subclass is locked in. Skills upgraded:\n{upgrade_lines}\n\n"
                        f"More skills unlock as you level, and you can now reach level "
                        f"{dungeon.max_level(picker.subclass)}. Use `!skills` to see them all.",
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=None)
        picker.stop()

    async def _change(self, interaction: discord.Interaction):
        picker = self.picker
        # A live session copied the subclass (and its skills) when it started -- swapping under it
        # would leave the fight running on the old build.
        if picker.user_id in active_delves or picker.user_id in busy_players:
            await interaction.response.send_message("Finish what you're in the middle of first.", ephemeral=True)
            return
        old_subclass = picker.character["subclass"]
        old, new = dungeon.SUBCLASSES[old_subclass], dungeon.SUBCLASSES[picker.subclass]
        status, balance = await asyncio.to_thread(
            db.change_subclass, picker.guild_id, picker.user_id, old_subclass, picker.subclass,
            *(new[stat] - old[stat] for stat in ("hp", "atk", "def", "spatk", "speed")),
            dungeon.SUBCLASS_CHANGES_FLAG, picker.changes_made, picker.cost,
        )
        if status == "broke":
            await interaction.response.send_message(
                f"That costs {picker.cost:,} {picker.currency_name} and you have {balance:,}.", ephemeral=True
            )
            return
        if status == "stale":
            await interaction.response.edit_message(
                content="Your subclass changed since this opened. Run `!class` again.", embed=None, view=None
            )
            picker.stop()
            return

        name = dungeon.display_name(picker.main_class, picker.subclass)
        paid = "No charge this time." if picker.cost == 0 else f"Paid {picker.cost:,} {picker.currency_name}."
        embed = discord.Embed(
            title=f"✅ You are now a {name}!",
            description=f"{paid} Next change costs {dungeon.subclass_change_cost(picker.changes_made + 1):,}.\n"
                        f"Use `!skills` to see your new skill line.",
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(embed=embed, view=None)
        picker.stop()


class SubclassChangeButton(discord.ui.Button):
    """On a subclassed character's !class sheet -- opens SubclassPickerView in change mode, privately.
    Re-reads the character and change count on click rather than trusting the sheet's snapshot."""

    def __init__(self, user_id: int, cost: int, currency_name: str):
        label = "Change Subclass (free)" if cost == 0 else f"Change Subclass ({cost:,} {currency_name})"
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.user_id = user_id

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your character.", ephemeral=True)
            return
        guild_id = interaction.guild.id
        character = await asyncio.to_thread(db.get_character, guild_id, self.user_id)
        changes = await asyncio.to_thread(db.get_flag, guild_id, self.user_id, dungeon.SUBCLASS_CHANGES_FLAG)
        currency = await asyncio.to_thread(db.get_currency_name, guild_id)
        picker = SubclassPickerView(guild_id, self.user_id, character, changes, currency)
        await interaction.response.send_message(embed=picker.build_embed(), view=picker, ephemeral=True)


def build_subclass_change_view(user_id: int, changes_made: int, currency_name: str) -> discord.ui.View:
    """The one-button view bot.py's class_cmd attaches to a subclassed character's sheet."""
    view = discord.ui.View(timeout=300)
    view.add_item(SubclassChangeButton(user_id, dungeon.subclass_change_cost(changes_made), currency_name))
    return view


async def extra_embed_fields(guild_id: int, user_id: int) -> list[tuple[str, str, bool]]:
    """room_view.py's dungeon specialization hook -- the energy field, a live per-player DB read a
    generic room embed has no way to know about on its own."""
    energy = await asyncio.to_thread(db.get_energy, guild_id, user_id)
    return [("⚡ Energy", f"{energy}/{db.ENERGY_CAP} — 1 per delve, +{db.ENERGY_REST_GAIN} per `!rest`", False)]


