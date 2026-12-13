"""Dungeon RPG: pure logic and content (no discord import), mirroring horserace.py's split
between game logic here and Discord UI in dungeon_view.py.

Characters are a permanent one-time choice: a main class (face rank) x a subclass (suit) = 16
builds. Combat is deliberately lightweight -- HP/ATK/DEF/Magic(spatk)/Speed plus a per-delve Chips
pool (the casino's on-theme name for what a JRPG would call mana), no persistent status effects.
Magic (the internal field is still called `spatk`, "Magic" is just its current display label, see
stat_label) is a second offense stat, parallel to ATK -- a skill flagged "special"
(dungeon_skills.json's optional `special` field, defaulting to Physical/False) rolls its damage
against Magic instead of ATK; the plain Attack action uses the class's own `attack_stat`
(dungeon_classes.json, see attack_is_special). DEF mitigates every
incoming hit, physical or magic alike (there's no separate special-defense stat any more -- SpDef
was retired). What a target can avoid depends on what's landing, never on the skill: damage is
avoided via DEF (Dodge), status effects and debuffs via Magic (Resist) -- see
dungeon_view._defended_dodge_chance. Speed drives turn order (see preview_next_turns below) -- a Final Fantasy X-style
Conditional Turn-Based queue, not a real-time gauge: turn order is a deterministic, precomputable
"next N turns" list derived purely from each combatant's own speed, resolved turn-by-turn between
discrete player actions, never live-filling. Skills cost Chips (dungeon_skills.json's chip_cost)
rather than being limited to one use per fight -- Chips refill to max once at the start of a delve
and are never spent outside combat, so the same pool is spent down across every fight in that delve
(a multi-fight delve rewards pacing Chips, not just burning them turn one) -- tracked only on the
in-memory delve session (DelveSession/PartyMember), never persisted to the DB. Skills unlock automatically as the character
levels. Each of the 16 builds has its own skill line (dungeon_skills.json, see SKILLS below) rather
than sharing one ability per class. Monster content lives in dungeon_monsters.json (not here)
specifically so new monsters can be added without touching this file -- see MONSTERS below.
"""

import json
import math
import os
import random

import achievements
import horse_clothes

# Base stats, display identity, and per-level growth for the four main classes -- editable through
# the admin panel's Classes page (dungeon_classes.json) rather than hardcoded here, same "content is
# data" pattern as every other registry in this file. Fixed 4-id roster (fighter/healer/mage/rogue):
# a class's fields can be edited but the id itself can't be added/removed/renamed, since it's
# referenced everywhere (dungeon_skills.json's main_class, every characters DB row, quest triggers)
# -- see _load_classes' id-set check. Growth (level_hp_gain etc.) used to be one flat rate shared by
# every class; it's per-class now, looked up by dungeon_view._award_kill on each level-up. Speed
# is the one stat with NO level_*_gain -- it's flat (class base + a one-time subclass modifier),
# only ever moving from there via equipment/housing bonuses or an in-fight buff/debuff, never from
# leveling. This was a deliberate design change (speed's own dodge/resist bonus, see
# dungeon_view._defended_dodge_chance, is meant to differentiate the fast class meaningfully and
# permanently -- if speed also grew with level at the same flat rate every class already shares for
# every other stat, the gap would shrink and eventually vanish as everyone's speed climbed past
# SPEED_DODGE_CAP).
_CLASSES_PATH = os.path.join(os.path.dirname(__file__), "dungeon_classes.json")
_REQUIRED_CLASS_FIELDS = {
    "id", "display_name", "rank", "picker_blurb", "flavor",
    "hp", "atk", "def", "spatk", "chips", "speed", "attack_stat",
    "level_hp_gain", "level_atk_gain", "level_def_gain", "level_spatk_gain",
}
_REQUIRED_CLASS_IDS = {"fighter", "healer", "mage", "rogue"}
# A class's `attack_stat` is which stat its plain Attack rolls against: "atk" (Hustle) or "spatk"
# (Moxie). See attack_is_special.
ATTACK_STATS = ("atk", "spatk")


def attack_is_special(main_class: str) -> bool:
    """Whether `main_class`'s plain Attack rolls against Magic (Moxie) instead of ATK (Hustle)."""
    return CLASSES[main_class]["attack_stat"] == "spatk"


def _load_classes(path: str = _CLASSES_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    classes: dict[str, dict] = {}
    ranks_seen: dict[str, str] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_CLASS_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_classes.json: class {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in classes:
            raise ValueError(f"dungeon_classes.json: duplicate class id {entry_id!r}")
        if entry["rank"] in ranks_seen:
            raise ValueError(
                f"dungeon_classes.json: rank {entry['rank']!r} used by both "
                f"{ranks_seen[entry['rank']]!r} and {entry_id!r}"
            )
        ranks_seen[entry["rank"]] = entry_id
        if entry["hp"] < 1:
            raise ValueError(f"dungeon_classes.json: class {entry_id!r} hp must be >= 1")
        if entry["attack_stat"] not in ATTACK_STATS:
            raise ValueError(
                f"dungeon_classes.json: class {entry_id!r} attack_stat must be one of {list(ATTACK_STATS)}"
            )
        classes[entry_id] = entry
    ids = set(classes)
    if ids != _REQUIRED_CLASS_IDS:
        raise ValueError(
            f"dungeon_classes.json must contain exactly these ids: {sorted(_REQUIRED_CLASS_IDS)} "
            f"(got {sorted(ids)}) -- classes can be edited but not added, removed, or renamed"
        )
    return classes


CLASSES = _load_classes()

# Subclass (suit) stat modifiers and display identity -- editable through the admin panel's
# Subclasses page (dungeon_subclasses.json). Fixed 4-id roster like CLASSES above (clubs/spades/
# hearts/diamonds), same reasoning -- see _load_subclasses.
#
# dungeon.NO_SUBCLASS below is a synthetic zero-modifier pseudo-entry for "hasn't picked a subclass
# yet", deliberately NOT one of the 4 JSON rows: injecting it into this same registry would leak a
# ghost 5th row into the admin panel's Subclasses list, and saving that row would bake "none" into
# the file as a real id, which the fixed-roster check above would then reject on next load. Use
# subclass_entry(subclass_id) instead of indexing SUBCLASSES directly wherever a subclass-less
# character must also work (compute_stats, a build's loot_mult/max_chips, its suit symbol) --
# SUBCLASSES[subclass_id] directly is only safe where subclass is already known to be a real pick.
_SUBCLASSES_PATH = os.path.join(os.path.dirname(__file__), "dungeon_subclasses.json")
_REQUIRED_SUBCLASS_FIELDS = {
    "id", "symbol", "archetype_label", "picker_blurb",
    "hp", "atk", "def", "spatk", "chips", "speed", "loot_mult",
}
_REQUIRED_SUBCLASS_IDS = {"clubs", "spades", "hearts", "diamonds"}


def _load_subclasses(path: str = _SUBCLASSES_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    subclasses: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_SUBCLASS_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_subclasses.json: subclass {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in subclasses:
            raise ValueError(f"dungeon_subclasses.json: duplicate subclass id {entry_id!r}")
        if entry["loot_mult"] <= 0:
            raise ValueError(f"dungeon_subclasses.json: subclass {entry_id!r} loot_mult must be > 0")
        subclasses[entry_id] = entry
    ids = set(subclasses)
    if ids != _REQUIRED_SUBCLASS_IDS:
        raise ValueError(
            f"dungeon_subclasses.json must contain exactly these ids: {sorted(_REQUIRED_SUBCLASS_IDS)} "
            f"(got {sorted(ids)}) -- subclasses can be edited but not added, removed, or renamed"
        )
    return subclasses


SUBCLASSES = _load_subclasses()

# When a character can pick a subclass is content, not a constant here -- see subclass_unlock_level/
# subclass_unlock_quest (dungeon_leveling.json) further down.

NO_SUBCLASS = "none"
_NO_SUBCLASS_ENTRY = {
    "id": NO_SUBCLASS, "symbol": "", "archetype_label": "", "picker_blurb": "",
    "hp": 0, "atk": 0, "def": 0, "spatk": 0, "chips": 0, "speed": 0, "loot_mult": 1.0,
}


def subclass_entry(subclass_id: str) -> dict:
    """SUBCLASSES[subclass_id], except for NO_SUBCLASS -- see SUBCLASSES' own comment for why that
    sentinel is never actually a member of SUBCLASSES itself."""
    return _NO_SUBCLASS_ENTRY if subclass_id == NO_SUBCLASS else SUBCLASSES[subclass_id]


# The 16-name grid -- editable through the admin panel's Class Builds page
# (dungeon_class_builds.json). Fixed roster: exactly one row per real (main_class, subclass) combo,
# id "{main_class}_{subclass}" -- see _load_class_builds.
_CLASS_BUILDS_PATH = os.path.join(os.path.dirname(__file__), "dungeon_class_builds.json")
_REQUIRED_BUILD_FIELDS = {"id", "main_class", "subclass", "display_name", "picker_blurb", "flavor"}


def _load_class_builds(path: str = _CLASS_BUILDS_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    builds: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_BUILD_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_class_builds.json: build {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in builds:
            raise ValueError(f"dungeon_class_builds.json: duplicate build id {entry_id!r}")
        if entry["main_class"] not in CLASSES:
            raise ValueError(
                f"dungeon_class_builds.json: build {entry_id!r} has unknown main_class {entry['main_class']!r}"
            )
        if entry["subclass"] not in SUBCLASSES:
            raise ValueError(
                f"dungeon_class_builds.json: build {entry_id!r} has unknown subclass {entry['subclass']!r}"
            )
        expected_id = f"{entry['main_class']}_{entry['subclass']}"
        if entry_id != expected_id:
            raise ValueError(f"dungeon_class_builds.json: build id {entry_id!r} must be {expected_id!r}")
        # Doubles as the subclass picker's dropdown option description, which Discord caps at 100.
        if not 0 < len(entry["picker_blurb"]) <= 100:
            raise ValueError(f"dungeon_class_builds.json: build {entry_id!r} picker_blurb must be 1-100 characters")
        builds[entry_id] = entry
    required_ids = {f"{mc}_{sc}" for mc in CLASSES for sc in SUBCLASSES}
    if set(builds) != required_ids:
        raise ValueError(
            f"dungeon_class_builds.json must contain exactly these ids: {sorted(required_ids)} "
            f"(got {sorted(builds)}) -- builds can be edited but not added, removed, or renamed"
        )
    return builds


CLASS_BUILDS = _load_class_builds()


def display_name(main_class: str, subclass: str) -> str:
    if subclass == NO_SUBCLASS:
        return CLASSES[main_class]["display_name"]
    return CLASS_BUILDS[f"{main_class}_{subclass}"]["display_name"]


def compute_stats(main_class: str, subclass: str) -> dict:
    """Snapshotted once at character creation (see db.create_character) rather than recomputed
    on every read, so a character's power stays stable even if these base numbers get
    rebalanced later."""
    base = CLASSES[main_class]
    mod = subclass_entry(subclass)
    return {
        "hp": base["hp"] + mod["hp"],
        "atk": base["atk"] + mod["atk"],
        "def": base["def"] + mod["def"],
        "spatk": base["spatk"] + mod["spatk"],
        "chips": base["chips"] + mod["chips"],
        "speed": base["speed"] + mod["speed"],
        "loot_mult": mod["loot_mult"],
    }


def compute_stats_at_level(main_class: str, subclass: str, level: int) -> dict:
    """Full permanent stats (hp/atk/def/spatk/speed) for a character of this class/subclass
    at an arbitrary level -- compute_stats' level-1 base plus (level-1) levels' worth of the
    class's own level_*_gain growth (CLASSES[main_class], no subclass component -- a subclass
    modifier only ever applies once, at creation, same as compute_stats itself), the same formula
    add_xp applies incrementally through normal play (dungeon_view._award_kill) just computed
    directly for a target level instead of walked level-up by level-up. Used by the admin panel's
    Player Debug page so setting a character's level there keeps atk/def/etc consistent with it,
    rather than leaving them at whatever they were before. speed has no growth term -- it's flat
    (see _REQUIRED_CLASS_FIELDS' own comment), so compute_stats' own base+subclass speed is already
    final regardless of level."""
    base = compute_stats(main_class, subclass)
    growth = CLASSES[main_class]
    levels = max(0, level - 1)
    return {
        "hp": base["hp"] + growth["level_hp_gain"] * levels,
        "atk": base["atk"] + growth["level_atk_gain"] * levels,
        "def": base["def"] + growth["level_def_gain"] * levels,
        "spatk": base["spatk"] + growth["level_spatk_gain"] * levels,
        "speed": base["speed"],
    }


# --- Monster content -------------------------------------------------------------------------
# Loaded once at import time from dungeon_monsters.json, which is meant to be hand-edited to add
# new monsters -- no code change should ever be required just to add content. Validated loudly
# (raises on any malformed entry) so a bad edit breaks bot startup immediately rather than
# surfacing as a confusing runtime error mid-delve.
#
# `drops` is an optional list of {kind, item_id, chance} -- each monster's own explicit loot
# table, replacing the old tier-wide weighted roll (see roll_drops below). Loaded after
# EQUIPMENT/MATERIALS/CONSUMABLES since a monster's drops get cross-validated against whichever
# registry its `kind` points into -- except "housing_item", which can't be: dungeon.py can't
# import housing.py (housing.py already imports this module, and quests.py, which also imports
# this module -- either reverse direction would be circular). That one kind's item_id is checked
# later instead, by quests.validate_monster_drop_housing_items, the same deferred "module that can
# see both" story as npc shop entries/recipe outputs referencing a housing_item.

_MONSTERS_PATH = os.path.join(os.path.dirname(__file__), "dungeon_monsters.json")
# A monster with `mirror_hits_to_kill` set scales itself to whoever it's fighting, at spawn, off
# their live fight stats (level + gear + housing), so out-leveling or out-gearing it never works.
# Each stat is only ever raised above the authored one, never lowered. The other mirror_* fields
# are optional, with these defaults.
MIRROR_DEFAULTS = {"mirror_hits_to_die": 2.0, "mirror_def_ratio": 0.6, "mirror_speed_bonus": 5}


_REQUIRED_MONSTER_FIELDS = {
    "id", "name", "hp", "atk", "def", "spatk", "spd", "shape", "color", "flavor", "loot_min", "loot_max",
}
DROP_KINDS = ("equipment", "material", "consumable", "housing_item", "quest_item")
# kind -> its registry, for the three kinds dungeon.py can resolve itself ("housing_item" is the
# one exception -- see DROP_KINDS' own comment). Built fresh on every call rather than once at
# import time, so it never captures a registry that's since gone stale from a hot-reloaded save.
def _drop_registries() -> dict[str, dict]:
    return {"equipment": EQUIPMENT, "material": MATERIALS, "consumable": CONSUMABLES}


def _validate_monster_drops(drops, context: str):
    for drop in drops:
        kind = drop.get("kind")
        if kind not in DROP_KINDS:
            raise ValueError(f"{context} has a drop with unknown kind {kind!r}")
        item_id = drop.get("item_id")
        chance = drop.get("chance")
        if not isinstance(chance, (int, float)) or not (0 < chance <= 1):
            raise ValueError(f"{context} has a drop for {item_id!r} with chance not in (0, 1]")
        # Optional condition (any TRIGGER_SCHEMAS shape, e.g. flag_at_least on a quest's own
        # progress flag) gating whether this drop is even eligible to roll -- only checked
        # structurally here (dungeon.py can't import quests.py, same circular-import story as
        # "housing_item" below); real shape validation happens in quests.py's own inline
        # cross-validation pass at import time (right alongside its delve-choice-action "requires"
        # check), and the actual gating check happens at drop-roll time in
        # dungeon_view._award_kill (dungeon.roll_drops itself has no db/quest access).
        if "requires" in drop and not isinstance(drop["requires"], dict):
            raise ValueError(f"{context} has a drop for {item_id!r} with a non-dict 'requires'")
        # Optional "once": a player can only ever get this item from a drop one time, from any
        # monster -- tracked by the flag drop_once_flag_key(item_id), checked and set at award time
        # in dungeon_view._award_kill.
        if "once" in drop and not isinstance(drop["once"], bool):
            raise ValueError(f"{context} has a drop for {item_id!r} with a non-bool 'once'")
        if kind in ("housing_item", "quest_item"):
            # deferred -- see quests.validate_monster_drop_housing_items / validate_monster_drop_quest_items
            # (QUEST_ITEMS lives in quests.py, which imports this module)
            continue
        registry = _drop_registries()[kind]
        if item_id not in registry:
            raise ValueError(f"{context} has a drop referencing unknown {kind} {item_id!r}")
        if kind == "equipment" and registry[item_id].get("quest_only"):
            raise ValueError(f"{context} has a drop referencing quest_only equipment {item_id!r}")


def drop_once_flag_key(item_id: str) -> str:
    """The flag a "once" drop sets when it lands (keyed by item, not monster, so two monsters
    sharing a once-drop still only ever give it once)."""
    return f"drop_once:{item_id}"


def _load_monsters(path: str = _MONSTERS_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    monsters: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_MONSTER_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in monsters:
            raise ValueError(f"dungeon_monsters.json: duplicate monster id {entry_id!r}")
        for field in ("hp", "atk", "def", "spatk", "spd", "loot_min", "loot_max"):
            if entry[field] < 0:
                raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} has negative {field}")
        if entry["loot_min"] > entry["loot_max"]:
            raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} has loot_min > loot_max")
        if "intended_level" in entry and (not isinstance(entry["intended_level"], int) or entry["intended_level"] < 1):
            raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} intended_level must be a positive int")
        if "attack_chance" in entry and (
            not isinstance(entry["attack_chance"], (int, float)) or entry["attack_chance"] < 0
        ):
            raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} attack_chance must be a number >= 0")
        if "sprite_scale" in entry and (
            not isinstance(entry["sprite_scale"], (int, float)) or entry["sprite_scale"] <= 0
        ):
            raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} sprite_scale must be a positive number")
        if "loot_message" in entry:
            try:
                entry["loot_message"].format(loot=1, currency="x")
            except (AttributeError, KeyError, IndexError, ValueError) as e:
                raise ValueError(
                    f"dungeon_monsters.json: monster {entry_id!r} loot_message must be text using only "
                    f"{{loot}} and {{currency}} ({e})"
                ) from None
        for field in ("mirror_hits_to_kill", *MIRROR_DEFAULTS):
            if field in entry and (
                isinstance(entry[field], bool) or not isinstance(entry[field], (int, float)) or entry[field] < 0
            ):
                raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} {field} must be a number >= 0")
        if entry.get("mirror_hits_to_die") == 0:
            raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} mirror_hits_to_die must be above 0")
        if "sprite_overlay" in entry and not isinstance(entry["sprite_overlay"], bool):
            raise ValueError(f"dungeon_monsters.json: monster {entry_id!r} sprite_overlay must be true/false")
        if entry.get("skills"):
            for skill in entry["skills"]:
                _validate_monster_skill(skill, f"dungeon_monsters.json: monster {entry_id!r}")
        _validate_monster_drops(entry.get("drops", []), f"dungeon_monsters.json: monster {entry_id!r}")
        monsters[entry_id] = entry
    return monsters


def roll_drops(monster: dict, chance_mult: float = 1.0) -> list[dict]:
    """Rolls this monster's own `drops` list (see _validate_monster_drops) -- each entry's chance
    is an independent roll, so a single kill can land any number of its configured drops (zero,
    one, or several), unlike the old shared tier table where equipment and material were exactly
    one roll each. Returns the full item dict for each hit, tagged with its `kind` so the caller
    knows which registry (and which downstream handling -- equip-or-store vs. inventory-add) it
    came from -- except a "housing_item" hit, which is just {"id": ..., "_drop_kind":
    "housing_item"} with nothing else filled in, since dungeon.py can't resolve HOUSING_ITEMS
    itself (see DROP_KINDS' own comment). dungeon_view._award_kill already imports housing
    directly and resolves the rest (name, ...) itself for that one kind. `chance_mult` scales every
    configured chance uniformly -- used to halve drop odds for a party delve's non-leader members,
    1.0 (unchanged) for everyone else."""
    hits = []
    for drop in monster.get("drops", []):
        if random.random() > drop["chance"] * chance_mult:
            continue
        if drop["kind"] in ("housing_item", "quest_item"):  # resolved by the caller, see docstring
            hits.append({"id": drop["item_id"], "_drop_kind": drop["kind"]})
            continue
        registry = _drop_registries()[drop["kind"]]
        item = dict(registry[drop["item_id"]])
        item["_drop_kind"] = drop["kind"]
        hits.append(item)
    return hits


# --- Delve content ---------------------------------------------------------------------------
# A delve is a named dungeon layout: a room GRAPH, not a flat sequence. Rooms are addressed by id
# (unique within the delve); each room's own "next" (a combat room) or its actions' own outcomes
# (a choice room) name which room comes after it, so a delve can fork into multiple paths,
# reconverge, or dead-end back on itself -- a flat list-with-implicit-next-index can only ever
# express one successor per position, which can't represent a fork at all. `start_room` says which
# room id a session begins at, since room order is no longer implicit.
#
# Two room types:
#   "combat": {"id", "type": "combat", "monster_groups": [{"monsters": [...], "chance"?}, ...],
#              "background_path"?, "next"?, "prompt"?, "achievement_kind"?}
#     achievement_kind (optional) is awarded to every fighter, party members included, when the
#     room's fight is won (dungeon_view._award_room_achievement).
#     monster_groups is a list of possible monster groups for this room -- one group ("monsters", a
#     list of monster ids, all of which spawn together) is picked each visit via a weighted random
#     choice, see pick_monster_group. "chance" is the exact same relative-weight convention a
#     monster's own "skills" list already uses (dungeon.pick_monster_action) -- NOT a 0-1
#     probability, optional per group and defaulting to DEFAULT_MONSTER_GROUP_CHANCE (so an
#     untouched group is on equal footing with every other untouched group, same as today's uniform
#     random.choice used to be); lower it on one group to make it a rare encounter relative to the
#     room's other groups. RECONSTRUCTION NOTE: this list-of-groups shape (vs. a single flat list of
#     monster-id alternatives) is inferred from the live dungeon_monsters.json/dungeon_view.py
#     call site after an accidental truncation of this file -- the original wording/comment here
#     was not recovered, only the JSON shape and the one call site. next is another room's id, or
#     absent -- absent means clearing this room's monsters wins the delve (same semantics as
#     today's "last room", just explicit now instead of positional). prompt (optional, unlike a
#     choice room's required one) introduces the room itself -- shown once, right when the room is
#     entered, ahead of the monsters' own flavor text (see dungeon_view._combat_intro_text) --
#     purely flavor, never read by combat logic itself. party_extra_monster (optional, a monster
#     id) spawns one extra instance of that monster alongside this group, but ONLY in a party delve
#     with at least PARTY_EXTRA_MONSTER_MIN_SIZE living members (dungeon_view.PartyDelveSession.
#     _enter_room) -- solo/duo never see it. Exists so a group that got its monster COUNT cut for a
#     solo-sized action economy (e.g. a fixed 3-monster trio split into 2-monster pairs -- see the
#     "balance: fix Angry Gnomes/A Private Bath's overtuned naked-gnome trio" and "rework The
#     Bathhouse to 2-monster groups" commits) can still put its full trio back in front of a big
#     enough party, instead of a full party finding every such room trivial forever.
#   "choice": {"id", "type": "choice", "prompt": str, "actions": [...], "background_path"?}
#     a non-combat room: flavor text plus a menu of player-chosen actions (see _validate_action),
#     each carrying its own optional gate/cost/skill-check and its own next-room outcome -- this is
#     where actual branching happens, not on combat rooms. Each action can also carry its own
#     optional "x"/"y" (numbers) -- where the admin panel's flowchart editor drew that action's own
#     connector box, same presentational-only role as a delve's top-level "layout" for rooms, just
#     carried directly on the action instead of in an external dict (an action has no stable id of
#     its own to key such a dict by -- its position within "actions" can shift as rows are added/
#     removed/reordered, unlike a room id).
#   "roulette": {"id", "type": "roulette", "prompt": str, "hit_hp_delta": negative int,
#                "background_path"?, "next"?}
#     party-only set-piece room (dungeon_view.PartyDelveSession only -- a solo delve can never reach
#     one, see DelveModeChoiceView hiding Solo Delve for a "raid"-flagged delve): every living party
#     member bets on one of dungeon_view.ROULETTE_WEDGES wedges in parallel, then one shared reveal
#     -- whoever bet the landing wedge takes hit_hp_delta (always negative, this is a "you got hit"
#     amount, not a real threat -- see dungeon_view._resolve_roulette), everyone else clears it
#     clean. next is another room's id, or absent to win the delve, same convention as a combat
#     room's own next.
# background_path (either room type) optionally overrides the delve's own top-level
# background_path for just that room -- a room without one falls back to the delve's (see
# dungeon_view.py's _room_background_path).
#
# layout (optional, top-level on the delve, not per-room): {room_id: {"x": number, "y": number}},
# written by the admin panel's flowchart editor to remember where each room's box was dragged to on
# the canvas. Purely presentational -- dungeon_view.py's traversal only ever does
# rooms_by_id(delve)[current_room_id] lookups and never reads this, and it has no bearing on the
# edges/reachability graph below. A room with no entry here just hasn't been positioned yet (the
# editor falls back to a default grid slot); layout is never required to cover every room.
#
# active (optional, top-level, bool, default True if absent): whether this delve is offered to
# players at all -- see active_delves() below, the one place that's decided. An inactive delve
# still lives in DELVES and is still structurally validated here (known ids, valid action shapes,
# etc. -- protects against a crash the moment any code touches it), but is exempt from the
# reachability check below, since a delve mid-construction in the admin panel is legitimately
# unreachable-riddled for most of that process and still needs to be saveable. Flip it back to
# active once it's actually finished.
#
# Loaded after MONSTERS/MATERIALS/CONSUMABLES since a delve's rooms get cross-validated against
# them (an unknown monster/material/consumable id would otherwise only surface as a crash mid-
# delve, not at startup where a bad edit belongs) -- see the load order note near CONSUMABLES
# below for why DELVES is actually instantiated after that registry despite this section coming
# first in the file. A choice room's "requires" (any trigger type) and a quest_item cost's item id
# can NOT be validated here at all -- dungeon.py can't import quests.py without a cycle, the same
# constraint npcs.py's own visible_trigger already lives under. See quests.py's own post-load
# cross-validation pass for that half; _load_delves below only checks that "requires"/quest_item
# costs are shaped like plain dicts, nothing about their actual contents.

ROOM_TYPES = ("combat", "choice", "roulette")
# which of a character's own stats a skill check can roll against -- every stat compute_effective_stats
# produces, so a check can be calibrated against any of them, not just the original atk/def/hp trio.
CHECK_STATS = ("hp", "atk", "def", "spatk", "speed")
ACTION_COST_ITEM_KINDS = ("material", "consumable", "quest_item")
# An outcome can additionally hand over equipment, which a cost can't take: equipment lives in its
# own table (db.store_equipment_item / equipment_inventory) rather than the generic inventory a
# cost spends from, so "pay me a sword" has no working counterpart and stays unsupported. This is
# what lets a prize counter stock real gear instead of only consumables -- see the arcade in
# dungeon_delves.json.
ACTION_OUTCOME_ITEM_KINDS = ACTION_COST_ITEM_KINDS + ("equipment",)
_REQUIRED_ROOM_FIELDS_BY_TYPE = {
    "combat": {"monster_groups"}, "choice": {"prompt", "actions"}, "roulette": {"prompt", "hit_hp_delta"},
}
_OPTIONAL_ROOM_FIELDS_BY_TYPE = {
    "combat": {"background_path", "next", "prompt", "achievement_kind"}, "choice": {"background_path"},
    "roulette": {"background_path", "next"},
}

_DELVES_PATH = os.path.join(os.path.dirname(__file__), "dungeon_delves.json")
_REQUIRED_DELVE_FIELDS = {"id", "name", "flavor", "rooms", "start_room"}
# currency_delta/item_* let an outcome give (positive) or take (negative) currency/an item on top of
# hp_delta -- item_qty's sign is what decides give vs. take, same single-field convention as
# hp_delta/currency_delta rather than separate give/take fields. achievement_kind awards that
# achievement.py achievement (must already be a known ACHIEVEMENTS entry -- new kinds are still
# defined there, same as every other achievement, not authorable from delve content) via the same
# achievements.try_award_many every other award site uses -- idempotent per user, and (see
# dungeon_view.py) shared with every living party member for a party delve, not just whoever
# attempted the action.
_ACTION_OUTCOME_KEYS = {
    "next", "hp_delta", "message", "currency_delta", "item_kind", "item_id", "item_qty",
    "achievement_kind", "reward_all",
}


def _validate_action(action: dict, context: str) -> None:
    """One action within a choice room -- see the module docstring above for the full shape.
    Doesn't touch "requires" contents (opaque here, see module docstring) or whether cost/outcome
    "next" room ids actually exist (checked by the caller, which has the full room-id set)."""
    if not action.get("label"):
        raise ValueError(f"{context}: missing a label")

    # x/y (both optional): where the admin panel's flowchart editor drew this action's own
    # connector box on the canvas -- purely presentational, exactly like a delve's top-level
    # "layout" (see the module docstring), just carried directly on the action instead of in an
    # external dict, since an action has no stable id of its own to key such a dict by (its
    # position within "actions" can shift as rows are added/removed/reordered, unlike a room id).
    for key in ("x", "y"):
        if key in action and not isinstance(action[key], (int, float)):
            raise ValueError(f"{context}: {key} must be a number")
    if action.get("requires") is not None and not isinstance(action["requires"], dict):
        raise ValueError(f"{context}: requires must be an object")

    cost = action.get("cost")
    if cost is not None:
        if not cost.get("currency") and not cost.get("item_id"):
            raise ValueError(f"{context}: cost must set currency and/or item_id")
        if "currency" in cost and cost["currency"] <= 0:
            raise ValueError(f"{context}: cost currency must be positive")
        if cost.get("item_id"):
            item_kind = cost.get("item_kind")
            if item_kind not in ACTION_COST_ITEM_KINDS:
                raise ValueError(f"{context}: cost with an item_id needs item_kind in {ACTION_COST_ITEM_KINDS}")
            if item_kind == "material" and cost["item_id"] not in MATERIALS:
                raise ValueError(f"{context}: cost references unknown material {cost['item_id']!r}")
            if item_kind == "consumable" and cost["item_id"] not in CONSUMABLES:
                raise ValueError(f"{context}: cost references unknown consumable {cost['item_id']!r}")
            # quest_item existence is checked by quests.py's cross-validation pass (see module docstring)
            if cost.get("item_qty", 1) <= 0:
                raise ValueError(f"{context}: cost item_qty must be positive")

    check = action.get("check")
    if check is not None:
        if "chance" in check:
            chance = check["chance"]
            if not isinstance(chance, (int, float)) or not (0 < chance <= 1):
                raise ValueError(f"{context}: check chance must be a number in (0, 1]")
            unknown_check = check.keys() - {"chance"}
            if unknown_check:
                raise ValueError(f"{context}: check has unknown field(s): {sorted(unknown_check)}")
        else:
            if check.get("stat") not in CHECK_STATS:
                raise ValueError(f"{context}: check stat must be one of {CHECK_STATS}")
            if not isinstance(check.get("dc"), (int, float)) or check["dc"] <= 0:
                raise ValueError(f"{context}: check dc must be a positive number")

    if "on_success" not in action:
        raise ValueError(f"{context}: missing on_success")
    if check is not None and "on_fail" not in action:
        raise ValueError(f"{context}: has a check but no on_fail")
    if check is None and "on_fail" in action:
        raise ValueError(f"{context}: has on_fail but no check to fail against")
    for key in ("on_success", "on_fail"):
        outcome = action.get(key)
        if outcome is None:
            continue
        unknown = outcome.keys() - _ACTION_OUTCOME_KEYS
        if unknown:
            raise ValueError(f"{context}: {key} has unknown field(s): {sorted(unknown)}")
        if "hp_delta" in outcome and not isinstance(outcome["hp_delta"], int):
            raise ValueError(f"{context}: {key}.hp_delta must be an int")
        if "currency_delta" in outcome:
            if not isinstance(outcome["currency_delta"], int) or outcome["currency_delta"] == 0:
                raise ValueError(f"{context}: {key}.currency_delta must be a nonzero int")
        if "item_id" in outcome:
            item_kind = outcome.get("item_kind")
            if item_kind not in ACTION_OUTCOME_ITEM_KINDS:
                raise ValueError(f"{context}: {key} with an item_id needs item_kind in {ACTION_OUTCOME_ITEM_KINDS}")
            if item_kind == "material" and outcome["item_id"] not in MATERIALS:
                raise ValueError(f"{context}: {key} references unknown material {outcome['item_id']!r}")
            if item_kind == "consumable" and outcome["item_id"] not in CONSUMABLES:
                raise ValueError(f"{context}: {key} references unknown consumable {outcome['item_id']!r}")
            if item_kind == "equipment":
                if outcome["item_id"] not in EQUIPMENT:
                    raise ValueError(f"{context}: {key} references unknown equipment {outcome['item_id']!r}")
                # Same rule monster drops follow: quest_only gear is handed out by its own quest,
                # never found or bought, or the quest's reward stops being the reason to do it.
                if EQUIPMENT[outcome["item_id"]].get("quest_only"):
                    raise ValueError(f"{context}: {key} references quest_only equipment {outcome['item_id']!r}")
            # quest_item existence is checked by quests.py's cross-validation pass (see module docstring)
            if not isinstance(outcome.get("item_qty"), int) or outcome["item_qty"] == 0:
                raise ValueError(f"{context}: {key}.item_qty must be a nonzero int")
            # A negative qty means "take it back", which routes through the generic inventory --
            # equipment isn't in there, so a take would silently do nothing. Reject it at load
            # instead of shipping an action that looks like it confiscates a sword and doesn't.
            if item_kind == "equipment" and outcome["item_qty"] < 0:
                raise ValueError(f"{context}: {key} cannot take equipment away (item_qty must be positive)")
        elif "item_kind" in outcome or "item_qty" in outcome:
            raise ValueError(f"{context}: {key} has item_kind/item_qty but no item_id")
        if "achievement_kind" in outcome and outcome["achievement_kind"] not in achievements.BY_KIND:
            raise ValueError(f"{context}: {key} references unknown achievement {outcome['achievement_kind']!r}")
        # reward_all (optional bool): in a PARTY delve, hand this outcome's item/currency reward to
        # every living member rather than only whoever attempted the action -- each share scaled by
        # dungeon_view._party_share_mults (currently a full share for every member). hp_delta is deliberately NOT spread: an arcade cabinet can
        # pay the whole group while a failed gamble still only hurts the member who took it. No
        # effect on a solo delve, which has one actor by definition.
        if "reward_all" in outcome and not isinstance(outcome["reward_all"], bool):
            raise ValueError(f"{context}: {key}.reward_all must be true/false")


def _load_delves(path: str = _DELVES_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    delves: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_DELVE_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_delves.json: delve {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in delves:
            raise ValueError(f"dungeon_delves.json: duplicate delve id {entry_id!r}")
        rooms = entry["rooms"]
        if not rooms:
            raise ValueError(f"dungeon_delves.json: delve {entry_id!r} has empty rooms")

        room_ids: set[str] = set()
        for room in rooms:
            room_id = room.get("id")
            if not room_id:
                raise ValueError(f"dungeon_delves.json: delve {entry_id!r} has a room with no id")
            if room_id in room_ids:
                raise ValueError(f"dungeon_delves.json: delve {entry_id!r} has duplicate room id {room_id!r}")
            room_ids.add(room_id)
            room_type = room.get("type")
            if room_type not in ROOM_TYPES:
                raise ValueError(
                    f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has unknown type {room_type!r}"
                )
            allowed = _REQUIRED_ROOM_FIELDS_BY_TYPE[room_type] | _OPTIONAL_ROOM_FIELDS_BY_TYPE[room_type] | {"id", "type"}
            missing_room = _REQUIRED_ROOM_FIELDS_BY_TYPE[room_type] - room.keys()
            if missing_room:
                raise ValueError(
                    f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} missing field(s): {sorted(missing_room)}"
                )
            unknown_room = room.keys() - allowed
            if unknown_room:
                raise ValueError(
                    f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has unknown field(s): {sorted(unknown_room)}"
                )
            if "achievement_kind" in room and room["achievement_kind"] not in achievements.BY_KIND:
                raise ValueError(
                    f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} references unknown achievement "
                    f"{room['achievement_kind']!r}"
                )

        if entry["start_room"] not in room_ids:
            raise ValueError(
                f"dungeon_delves.json: delve {entry_id!r} start_room {entry['start_room']!r} is not a room here"
            )

        # Optional: the room whose fight counts as "clearing" this delve for All In unlocks (see
        # dungeon_view._counts_as_clear). Must be a real combat room here.
        boss_room = entry.get("boss_room")
        if boss_room is not None:
            boss = next((r for r in entry["rooms"] if r.get("id") == boss_room), None)
            if boss is None or boss.get("type") != "combat":
                raise ValueError(
                    f"dungeon_delves.json: delve {entry_id!r} boss_room {boss_room!r} must be a combat room here"
                )
        if "all_in_difficulty" in entry:
            value = entry["all_in_difficulty"]
            if not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"dungeon_delves.json: delve {entry_id!r} all_in_difficulty must be a number > 0")

        if "active" in entry and not isinstance(entry["active"], bool):
            raise ValueError(f"dungeon_delves.json: delve {entry_id!r} active must be true/false")

        # A delve found only via a room's own Delve button (rooms.json), not typed/listed at all
        # until then -- see active_delves' own "discovered_ids" param for the list-visibility half
        # of this, and delve_cmd's "unlock_trigger" check (bot.py) for the "can't just type the id
        # either" half. unlock_trigger itself is opaque here (any TRIGGER_SCHEMAS type) -- dungeon.py
        # can't import quests.py to validate it (same circular-import story as a delve action's own
        # "requires"), so it's cross-validated there instead, right alongside that.
        if "hidden_until_discovered" in entry and not isinstance(entry["hidden_until_discovered"], bool):
            raise ValueError(f"dungeon_delves.json: delve {entry_id!r} hidden_until_discovered must be true/false")

        if "raid" in entry and not isinstance(entry["raid"], bool):
            raise ValueError(f"dungeon_delves.json: delve {entry_id!r} raid must be true/false")

        if "max_party_size" in entry:
            size = entry["max_party_size"]
            if not isinstance(size, int) or isinstance(size, bool) or size < 2:
                raise ValueError(f"dungeon_delves.json: delve {entry_id!r} max_party_size must be an integer >= 2")

        layout = entry.get("layout")
        if layout is not None:
            if not isinstance(layout, dict):
                raise ValueError(f"dungeon_delves.json: delve {entry_id!r} layout must be an object")
            for room_id, pos in layout.items():
                if room_id not in room_ids:
                    raise ValueError(
                        f"dungeon_delves.json: delve {entry_id!r} layout references unknown room {room_id!r}"
                    )
                if not isinstance(pos, dict) or pos.keys() != {"x", "y"}:
                    raise ValueError(
                        f"dungeon_delves.json: delve {entry_id!r} layout for room {room_id!r} must be an "
                        f"object with exactly x and y"
                    )
                if not all(isinstance(pos[k], (int, float)) for k in ("x", "y")):
                    raise ValueError(
                        f"dungeon_delves.json: delve {entry_id!r} layout for room {room_id!r} has non-numeric x/y"
                    )

        # Every "next"-shaped edge (a combat room's own, or a choice action's on_success/on_fail),
        # collected as we validate each room -- reused below for the reachability pass.
        edges: dict[str, list[str]] = {rid: [] for rid in room_ids}
        for room in rooms:
            room_id = room["id"]
            if room["type"] == "combat":
                monster_groups = room["monster_groups"]
                if not monster_groups:
                    raise ValueError(f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has no monster_groups")
                for group in monster_groups:
                    if not isinstance(group, dict) or "monsters" not in group:
                        raise ValueError(
                            f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has a monster group "
                            f"that isn't a {{monsters, chance?}} object"
                        )
                    monsters = group["monsters"]
                    if not monsters:
                        raise ValueError(f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has an empty monster group")
                    for monster_id in monsters:
                        if monster_id not in MONSTERS:
                            raise ValueError(
                                f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                                f"references unknown monster {monster_id!r}"
                            )
                    if "chance" in group:
                        chance = group["chance"]
                        if not isinstance(chance, (int, float)) or chance < 0:
                            raise ValueError(
                                f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                                f"has a monster group chance that must be a number >= 0"
                            )
                    # Optional per-group override of the room's own "next" -- lets which group gets
                    # rolled send the player down a different path, not just change the monsters.
                    # Same edges/reachability treatment as the room's own next below.
                    if "next" in group:
                        group_next = group["next"]
                        if group_next not in room_ids:
                            raise ValueError(
                                f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                                f"monster group next {group_next!r} is not a room here"
                            )
                        edges[room_id].append(group_next)
                    # x/y (both optional): where the admin panel's flowchart editor drew this
                    # group's own connector node -- same "purely presentational" story as an
                    # action's own x/y (see _validate_action).
                    for pos_key in ("x", "y"):
                        if pos_key in group and not isinstance(group[pos_key], (int, float)):
                            raise ValueError(
                                f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                                f"monster group {pos_key} must be a number"
                            )
                    # "fork" (optional bool): purely a UI toggle (admin_server.py's Fork checkbox,
                    # syncGroupNodes) for whether this group gets its own canvas node -- has no
                    # effect here or at runtime either way, "next" is what actually matters.
                    if "fork" in group and not isinstance(group["fork"], bool):
                        raise ValueError(
                            f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                            f"monster group fork must be true/false"
                        )
                    # "party_extra_monster" (optional monster id) -- see this section's own module
                    # docstring above for what it does at runtime; validated here the same way each
                    # entry of "monsters" already is.
                    if "party_extra_monster" in group and group["party_extra_monster"] not in MONSTERS:
                        raise ValueError(
                            f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                            f"monster group party_extra_monster references unknown monster "
                            f"{group['party_extra_monster']!r}"
                        )
                next_room = room.get("next")
                if next_room is not None:
                    if next_room not in room_ids:
                        raise ValueError(
                            f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                            f"next {next_room!r} is not a room here"
                        )
                    edges[room_id].append(next_room)
                # No "every group must have a next if the room doesn't" rule -- a room with no next
                # (and a group that doesn't override it) is the ordinary "this fight can win the
                # delve" case, same as today; a group's own override just lets THAT roll continue
                # deeper instead, it's not required to.
            elif room["type"] == "roulette":
                if not room.get("prompt"):
                    raise ValueError(f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has no prompt")
                hit_hp_delta = room["hit_hp_delta"]
                if not isinstance(hit_hp_delta, int) or isinstance(hit_hp_delta, bool) or hit_hp_delta >= 0:
                    raise ValueError(
                        f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} hit_hp_delta must be a negative integer"
                    )
                next_room = room.get("next")
                if next_room is not None:
                    if next_room not in room_ids:
                        raise ValueError(
                            f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} "
                            f"next {next_room!r} is not a room here"
                        )
                    edges[room_id].append(next_room)
            else:  # choice
                if not room.get("prompt"):
                    raise ValueError(f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has no prompt")
                actions = room.get("actions")
                if not actions:
                    raise ValueError(f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} has no actions")
                for i, action in enumerate(actions):
                    context = f"dungeon_delves.json: delve {entry_id!r} room {room_id!r} action {i}"
                    _validate_action(action, context)
                    for key in ("on_success", "on_fail"):
                        outcome = action.get(key)
                        next_room = outcome.get("next") if outcome else None
                        if next_room is not None:
                            if next_room not in room_ids:
                                raise ValueError(f"{context}: {key}.next {next_room!r} is not a room here")
                            edges[room_id].append(next_room)

        # Every authored room must be reachable from start_room -- an unreachable room is almost
        # certainly a content bug (a dangling fork, a copy-paste leftover), the same strictness
        # this codebase already applies elsewhere (e.g. every build needs a level-1 skill). A room
        # with no outgoing edges at all (a legitimate dead end/final room) is fine either way.
        #
        # Only enforced for an *active* delve (entry.get("active", True) -- absent/missing means
        # active, so every delve authored before this field existed keeps behaving exactly as it
        # always did). A delve being actively built in the admin panel's flowchart editor is
        # legitimately unreachable-riddled for most of that process -- rooms get added before
        # they're wired up, choice actions before their outcomes are connected -- and requiring
        # full reachability on every single save made it impossible to save that work in progress
        # at all. Flip a delve to inactive while building it (see admin_schemas.py's "active"
        # field) and this check no longer blocks the save; flip it back once it's actually done,
        # at which point this same check is what confirms it's really finished. Structural
        # correctness (known room/monster/material ids, valid action shapes, etc.) is never
        # relaxed by this flag -- those protect against a crash the moment any code touches this
        # delve, active or not, e.g. from the admin panel's own list view.
        if entry.get("active", True):
            seen = {entry["start_room"]}
            frontier = [entry["start_room"]]
            while frontier:
                for neighbor in edges[frontier.pop()]:
                    if neighbor not in seen:
                        seen.add(neighbor)
                        frontier.append(neighbor)
            unreachable = room_ids - seen
            if unreachable:
                raise ValueError(
                    f"dungeon_delves.json: delve {entry_id!r} has unreachable room(s): {sorted(unreachable)}"
                )

        delves[entry_id] = entry
    return delves


def active_delves(include_inactive: bool = False, discovered_ids: set[str] | None = None) -> dict[str, dict]:
    """Every delve actually offered to players -- the one place "is this delve playable" is
    decided, so a new delve-selection surface (a command, a picker view, ...) never needs its own
    copy of the "active" check. See _load_delves' module-docstring-adjacent comment on the
    "active" field for why an inactive delve can still be saved (and still lives in DELVES) despite
    never showing up here. `include_inactive` is for a guild with delve_test_mode on (db.py) --
    testers get to see/play a delve before it's flipped active for everyone else.

    `discovered_ids` additionally hides a "hidden_until_discovered" delve from this list unless its
    id is in the set -- the room-button-only discovery flow (bot.py's delve_cmd,
    dungeon_view._spend_delve_energy). Left as None (the default) for callers with no per-player
    context at all (skill_balance.py's offline balance analysis, which wants every playable delve
    regardless of who's found what) -- None means "don't apply this filter", not "nothing's been
    discovered"."""
    if include_inactive:
        pool = dict(DELVES)
    else:
        pool = {delve_id: delve for delve_id, delve in DELVES.items() if delve.get("active", True)}
    if discovered_ids is None:
        return pool
    return {
        delve_id: delve for delve_id, delve in pool.items()
        if not delve.get("hidden_until_discovered") or delve_id in discovered_ids
    }


def rooms_by_id(delve: dict) -> dict[str, dict]:
    return {room["id"]: room for room in delve["rooms"]}


DEFAULT_MONSTER_GROUP_CHANCE = 1.0


def pick_monster_group(room: dict) -> dict:
    """Picks one of this room's monster_groups (weighted by each group's own "chance", defaulting
    to DEFAULT_MONSTER_GROUP_CHANCE -- same relative-weight convention as pick_monster_action's own
    weights, so a "rare encounter" group is just a smaller number next to the room's other groups),
    returning the chosen group with its "monsters" resolved from ids to full monster dicts (the
    whole group spawns together) -- everything else on the group (its own optional "next" override,
    "x"/"y") is passed through untouched, so a caller that needs to know which group actually got
    picked (dungeon_view.py's DelveSession/PartyDelveSession, to resolve the group's own next
    override once combat ends) doesn't have to re-roll or duplicate this weighting itself.
    RECONSTRUCTION NOTE: the underlying list-of-groups shape was rebuilt after an accidental
    truncation of this file, inferred from dungeon_view.py's call site and dungeon_monsters.json's
    shape; weighting (and later, the per-group next override) was added on top of that
    reconstruction."""
    weights = [g.get("chance", DEFAULT_MONSTER_GROUP_CHANCE) for g in room["monster_groups"]]
    group = random.choices(room["monster_groups"], weights=weights, k=1)[0]
    return {**group, "monsters": [MONSTERS[monster_id] for monster_id in group["monsters"]]}


# --- Leveling ------------------------------------------------------------------------------
# XP is awarded per monster kill, scaled by monster difficulty (deeper/tougher = more XP, same
# "push deeper pays off more" logic already driving loot). Leveling grants automatic flat stat
# growth -- no player choice -- applied by mutating the character's stored stats in place
# (db.add_xp), the same way horse training already grows a horse's stats via db.train_horse. Growth
# itself is per-class now (CLASSES' own level_hp_gain/level_atk_gain/... fields above, looked up by
# dungeon_view._award_kill on each level-up) -- xp_per_level and max_level below are the two numbers
# still shared by every class, editable through the admin panel's Leveling page (dungeon_leveling.json)
# since they're pacing knobs, not balance-between-classes ones, so they don't fit as per-class fields.
_LEVELING_PATH = os.path.join(os.path.dirname(__file__), "dungeon_leveling.json")
_REQUIRED_LEVELING_FIELDS = {"id", "xp_per_level", "max_level", "subclass_unlock_level", "subclass_max_level"}


def _load_leveling(path: str = _LEVELING_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    leveling: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_LEVELING_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_leveling.json: entry {entry_id!r} missing field(s): {sorted(missing)}")
        if entry["xp_per_level"] < 1:
            raise ValueError(f"dungeon_leveling.json: entry {entry_id!r} xp_per_level must be >= 1")
        if entry["max_level"] < 1:
            raise ValueError(f"dungeon_leveling.json: entry {entry_id!r} max_level must be >= 1")
        if not 1 <= entry["subclass_unlock_level"] <= entry["max_level"]:
            raise ValueError(
                f"dungeon_leveling.json: entry {entry_id!r} subclass_unlock_level must be between 1 and max_level"
            )
        if entry["subclass_max_level"] < entry["max_level"]:
            raise ValueError(
                f"dungeon_leveling.json: entry {entry_id!r} subclass_max_level must be >= max_level"
            )
        base_cost = entry.get("subclass_change_base_cost", 0)
        max_cost = entry.get("subclass_change_max_cost", 0)
        if not isinstance(base_cost, int) or base_cost < 0 or not isinstance(max_cost, int) or max_cost < 0:
            raise ValueError(
                f"dungeon_leveling.json: entry {entry_id!r} subclass_change_base_cost/max_cost must be ints >= 0"
            )
        if max_cost < base_cost:
            raise ValueError(
                f"dungeon_leveling.json: entry {entry_id!r} subclass_change_max_cost must be >= subclass_change_base_cost"
            )
        leveling[entry_id] = entry
    if set(leveling) != {"global"}:
        raise ValueError(
            f'dungeon_leveling.json must contain exactly one entry with id "global" (got {sorted(leveling)})'
        )
    return leveling


LEVELING = _load_leveling()

# Player-facing display name (and emoji) for each stat/combat-concept -- editable through the admin
# panel's Stat Labels page (dungeon_stat_labels.json) so a reflavor (e.g. spatk -> "Magic") is a
# content edit, never a code change. Fixed roster, same "editable but not addable/removable" story
# as CLASSES/SUBCLASSES -- these ids are wired directly to real stat fields/mechanics elsewhere in
# the code (dodge/resist aren't backed by a stored field, but ARE real player-facing concepts that
# get the same rename treatment), so an unknown id here would be meaningless and a missing one
# would silently break every display call site that looks it up.
_STAT_LABELS_PATH = os.path.join(os.path.dirname(__file__), "dungeon_stat_labels.json")
_REQUIRED_STAT_LABEL_FIELDS = {"id", "label"}
# The battle screen's status line (dungeon_view._status_text) names combat statuses with these too,
# so "Stunned"/"Festering"/... reflavor the same way the stats do.
_REQUIRED_STAT_LABEL_IDS = {
    "hp", "atk", "def", "spatk", "speed", "chips", "dodge", "resist",
    "stun", "sap", "dot", "hot", "guard", "charge", "hex", "hype",
    "barrier", "grudge", "counter", "covered", "tab", "corner", "plate", "hook",
    "tells", "contract", "charm", "pot", "workmans_comp", "goaded",
}


def _load_stat_labels(path: str = _STAT_LABELS_PATH) -> dict[str, dict]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    labels: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_STAT_LABEL_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_stat_labels.json: entry {entry_id!r} missing field(s): {sorted(missing)}")
        if not entry["label"]:
            raise ValueError(f"dungeon_stat_labels.json: entry {entry_id!r} label must not be empty")
        labels[entry_id] = entry
    if set(labels) != _REQUIRED_STAT_LABEL_IDS:
        raise ValueError(
            f"dungeon_stat_labels.json must contain exactly these ids: {sorted(_REQUIRED_STAT_LABEL_IDS)} "
            f"(got {sorted(labels)}) -- labels can be edited but not added, removed, or renamed"
        )
    return labels


STAT_LABELS = _load_stat_labels()


def stat_label(key: str) -> str:
    """The current player-facing name for stat/concept `key` (hp/atk/def/spatk/speed/chips/dodge/
    resist) -- falls back to `key.upper()` for anything not in STAT_LABELS (defensive only; every
    real caller passes one of the fixed roster ids, which always resolves)."""
    entry = STAT_LABELS.get(key)
    return entry["label"] if entry else key.upper()


def stat_emoji(key: str) -> str:
    """The current player-facing emoji for stat/concept `key`, same admin-editable source as
    stat_label -- falls back to "" (no emoji prefix) for anything not in STAT_LABELS or with no
    emoji set, since "emoji" is optional on a dungeon_stat_labels.json row."""
    entry = STAT_LABELS.get(key)
    return entry.get("emoji", "") if entry else ""


def xp_for_monster(monster: dict) -> int:
    """RECONSTRUCTION NOTE: this file was accidentally truncated and this function's real body
    (which took a room/monster "tier" 1-3 mapped to 10/20/40 XP) was not recovered. monsters no
    longer carry a tier field at all (see _REQUIRED_MONSTER_FIELDS) -- real content now uses an
    optional intended_level (observed range 1-30 in dungeon_monsters.json) instead, so this is a
    straight-line placeholder (10 XP per intended_level, defaulting to 1) preserving the old
    tier-1 rate as a floor. Needs a real balance pass against actual leveling curve/xp_to_next_level."""
    return 10 * monster.get("intended_level", 1)


def xp_to_next_level(level: int) -> int:
    """XP required to advance from `level` to `level + 1`."""
    return LEVELING["global"]["xp_per_level"] * level


def max_level(subclass: str = NO_SUBCLASS) -> int:
    """The current level cap -- editable through the admin panel's Leveling page
    (dungeon_leveling.json's "global" entry) same as xp_per_level, so raising it later is a content
    edit, not a code change. A character with a real subclass gets subclass_max_level instead --
    picking a subclass (only possible at subclass_unlock_level) is what lifts the cap."""
    if subclass != NO_SUBCLASS:
        return LEVELING["global"]["subclass_max_level"]
    return LEVELING["global"]["max_level"]


def subclass_unlock_level() -> int:
    """The level a base-class character must reach before !class offers the subclass picker (the
    unlock quest, LEVELING's subclass_unlock_quest, is the other half of the gate) -- also the
    level every subclass build's entry skill unlocks at (see _build_skills_by_combo)."""
    return LEVELING["global"]["subclass_unlock_level"]


def subclass_unlock_quest() -> str | None:
    """The quests.json id a player must complete before !class offers the subclass picker, or None
    while none is configured -- in which case the picker stays closed for everyone. Cross-validated
    against QUESTS_BY_ID at the bottom of quests.py (this module can't import quests -- circular)."""
    return LEVELING["global"].get("subclass_unlock_quest") or None


# flags-table key counting how many times a character has swapped subclass -- what prices the next one.
SUBCLASS_CHANGES_FLAG = "subclass_changes"


def subclass_change_cost(changes_made: int) -> int:
    """Price of a character's next subclass change, given how many they've already made: the first
    is free, then subclass_change_base_cost doubling each time, capped at subclass_change_max_cost
    (both in dungeon_leveling.json). Never resets."""
    if changes_made <= 0:
        return 0
    base = LEVELING["global"].get("subclass_change_base_cost", 0)
    cap = LEVELING["global"].get("subclass_change_max_cost", 0)
    # Exponent clamped so a long-lived character's count can't build an enormous int just to be capped.
    return min(cap, base * 2 ** min(changes_made - 1, 32))


# --- Skills ----------------------------------------------------------------------------------
# Each main class has a base skill line (subclass NO_SUBCLASS), and each of the 16 (main_class,
# subclass) builds layers its own skills on top of it (upgrading base skills via "replaces", see
# unlocked_skills), all loaded from dungeon_skills.json so new skills are a JSON edit, not a code
# change -- same registry pattern as MONSTERS/EQUIPMENT above. A skill unlocks automatically once the character's level (already
# tracked in the characters table) reaches its unlock_level; there's no player choice and nothing
# extra to persist -- unlocked_skills below derives the answer live from level.
#
# A skill's `effects` is a list of {"type": ..., **params} entries built from a small fixed set
# of reusable primitives (EFFECT_PARAM_SCHEMAS) rather than bespoke per-skill code, so combining
# 1-2 primitives is how skills stay distinct from each other. dungeon_view.py's EFFECT_HANDLERS
# is what actually interprets these during combat; this module only validates their shape.

_SKILLS_PATH = os.path.join(os.path.dirname(__file__), "dungeon_skills.json")
_REQUIRED_SKILL_FIELDS = {"id", "main_class", "subclass", "unlock_level", "name", "flavor", "chip_cost"}

# type -> (required param names, optional param names, fraction param names). Fraction params
# must be in (0, 1] (they scale a max-HP heal, a damage reduction, etc); every other numeric
# param just needs to be > 0 (a raw multiplier, a flat stat delta, ...). Shared with consumables
# (dungeon_consumables.json) via _validate_effects, so there is exactly one definition of what an
# effect is, used by every kind of content that can carry one.
EFFECT_PARAM_SCHEMAS = {
    "damage_multiplier": ({"value"}, set(), set()),
    # Execute-style bonus: multiplies mods["multiplier"] by base + scale * (the target's missing
    # HP fraction), read live off the resolved target at cast time -- ENEMY_TARGETED (see that set
    # below), not MODS_ONLY, specifically so its handler receives the real target instead of the
    # None every MODS_ONLY handler gets before targets are even chosen. Always paired with a
    # damage_multiplier/extra_attack in the same effects list (enforced in _validate_effects
    # below) -- alone it's a silent no-op, since it never sets is_damage_action itself.
    "execute_multiplier": ({"base", "scale"}, set(), set()),
    # overheal_barrier (0-1, optional): Comps -- this fraction of any healing past full HP becomes
    # a Barrier on the healed ally instead of being wasted (dungeon_view._add_barrier).
    "heal_fraction": ({"value"}, {"overheal_barrier"}, {"value", "overheal_barrier"}),
    "guard": ({"reduction"}, set(), {"reduction"}),
    "lifesteal_fraction": ({"value"}, set(), {"value"}),
    "def_shred": ({"value"}, set(), set()),
    "extra_attack": (set(), {"multiplier"}, set()),
    "atk_buff": ({"value"}, set(), set()),
    "def_buff": ({"value"}, set(), set()),
    "spatk_buff": ({"value"}, set(), set()),
    # Raises max HP (and current HP by the same amount, a fortify rather than just extra
    # headroom) -- mirrors the other *_buff entries, no equivalent "hp_debuff" (nothing currently
    # authors a max-HP-lowering effect, unlike ATK/DEF/Magic which already had def_shred).
    "hp_buff": ({"value"}, set(), set()),
    # Restores Chips, capped at the target's own max_chips (dungeon_view._effect_chip_gain) -- the
    # "charge" half of a spend-then-recharge skill pair (e.g. a cheap SpAtk poke that funds the next
    # real spell), not itself gated by chip_cost's own floor now that that's 0-allowed.
    "chip_gain": ({"value"}, set(), set()),
    # Raises speed for the rest of the fight -- turn order (preview_next_turns) reads this live at
    # every scheduling point, never cached, so a mid-fight speed_buff changes future turn
    # frequency immediately without needing to reschedule anything already queued.
    "speed_buff": ({"value"}, set(), set()),
    # Debuffs mirroring def_shred (permanent for the fight, no duration) -- there's no separate
    # "def_debuff" type since def_shred already fills that role.
    "atk_debuff": ({"value"}, set(), set()),
    "spatk_debuff": ({"value"}, set(), set()),
    # Lowers speed for the rest of the fight -- same "read live, never cached" story as speed_buff
    # above, just subtracted (DelveSession/PartyMember/MonsterInstance already carry a
    # speed_debuff field and every turn-order/turn-interval call site already reads
    # speed - speed_debuff; this type was the only thing missing to ever actually set it).
    "speed_debuff": ({"value"}, set(), set()),
    # Threat manipulation (see the "Party threat" section below) -- raises/lowers the actor's own
    # standing in a monster's threat table (dungeon_view.MonsterInstance.threat). Enemy-targeted
    # like atk_debuff/def_shred (ENEMY_TARGETED_EFFECT_TYPES below) -- single-target by default
    # (only current_target's table), "aoe": true hits every living monster's table at once.
    # Player-only: dungeon._validate_monster_skill explicitly rejects both on a monster's own skill
    # (players already pick their own attack target directly, so there's no equivalent "who do I
    # attack" ambiguity for a monster to need swaying). Allowed on equipment under all three
    # triggers (CONSTANT_EQUIPMENT_EFFECT_TYPES/ON_HIT_EQUIPMENT_EFFECT_TYPES below) -- on_hit/
    # on_use dispatch through EFFECT_HANDLERS exactly like a skill/consumable cast would; "constant"
    # is the one case with no in-fight cast to piggyback on, see constant_threat_bonus below.
    "taunt": ({"value"}, set(), set()),
    "lower_threat": ({"value"}, set(), set()),
    # Genuinely temporary effects (N rounds, ticked by dungeon_view._tick_timed_effects) rather
    # than permanent-for-fight -- "duration" is validated as a positive int by _validate_effects
    # below (turns can't be fractional, unlike every other numeric param here).
    "dodge_buff": ({"value", "duration"}, set(), {"value"}),
    "resist_buff": ({"value", "duration"}, set(), {"value"}),
    "dot": ({"value", "duration"}, set(), set()),
    "hot": ({"value", "duration"}, {"overheal_barrier"}, {"value", "overheal_barrier"}),
    # Crowd control -- also genuinely temporary (ticked by dungeon_view._tick_timed_effects) like
    # the four above, but ENEMY_TARGETED (as dot is) rather than ally-shaped (see that set below): they land on
    # current_target/every monster, not the caster. No "value" param -- there's nothing to scale,
    # just "skip this many of the target's own turns." Sap breaks the instant its target takes ANY
    # damage, including from the very same action that applied it (dungeon_view._break_sap runs at
    # every point damage lands on any entity, with no way to except "this hit doesn't count because
    # it's the one that just inflicted Sap") -- so a skill pairing direct damage with Sap on the
    # same cast will see the Sap broken immediately; author Sap as a pure-utility effect if it's
    # meant to actually hold. Stun has no such condition -- it always lasts its full duration.
    "sap": ({"duration"}, set(), set()),
    "stun": ({"duration"}, set(), set()),
    # Ally-shaped (unlike sap/stun above) -- a cleanse targets the caster, or (per its own "aoe")
    # every living party member, same as heal_fraction/the *_buff family. No params at all -- there's
    # nothing to scale, it's a pure "remove this category of active timed effect" toggle. Two
    # separate types rather than one "cleanse everything bad" effect so a skill/consumable can be
    # authored as DoT-cleanse-only or CC-cleanse-only (e.g. a cheap early-game antidote that can't
    # also break a Stun) instead of always doing both.
    "cleanse_dot": (set(), set(), set()),
    "cleanse_cc": (set(), set(), set()),
    # Class resources -- a combatant-held resource built up by one skill and spent by another (see
    # dungeon_view's "Class resources" section). Player-only (_MONSTER_SKILL_EXCLUDED_EFFECT_TYPES)
    # and never an equipment on_hit proc; self-targeted by default (SELF_DEFAULT_EFFECT_TYPES).
    #
    # charge: stores a damage multiplier that the caster's NEXT damaging special (Magic) skill
    # spends on every one of its hits. value = the multiplier after one cast. Recasting while
    # charged adds a stack (up to max_stacks, default 1), each worth +step more. Stacks past
    # safe_stacks (default max_stacks, i.e. no risk) can short out: short_chance (0-1) to lose the
    # whole charge and take short_damage (0-1) of max HP as self-damage instead.
    "charge": (
        {"value"}, {"step", "max_stacks", "safe_stacks", "short_chance", "short_damage"},
        {"short_chance", "short_damage"},
    ),
    # overload: push-your-luck charge. Each cast rolls a fresh multiplier between min and max,
    # replacing the last roll; every reroll (a cast while already overloaded) first risks a bust,
    # bust_chance (0-1) per roll already made -- busting loses the charge and stuns the caster
    # for bust_stun turns (default 2).
    "overload": ({"min", "max"}, {"bust_chance", "bust_stun"}, {"bust_chance"}),
    # hex: marks an enemy for `duration` of its own turns. Every point of damage it takes meanwhile,
    # from anyone in the party (hits, on-hit procs, DoT ticks), is stored; when the hex runs out it
    # detonates for `value` (0-1) of the stored total, capped at `cap` (0-1) of its max HP if set.
    "hex": ({"duration", "value"}, {"cap"}, {"value", "cap"}),
    # hype_spend: spends the caster's Hype (built by every party hit and dodge, up to max_points,
    # default 10, while they have a hype_spend skill unlocked) on this cast's damage: x(1 +
    # per_point x Hype). Must share its effects list with a damage_multiplier/extra_attack.
    "hype_spend": ({"per_point"}, {"max_points"}, set()),
    # grudge_spend: same shape as hype_spend, spending the fighter's Grudge -- 1 point per monster
    # hit they take (up to max_points, default 10) while they have a grudge_spend skill unlocked.
    "grudge_spend": ({"per_point"}, {"max_points"}, set()),
    # counter: for `duration` of the caster's own turns, every monster hit they take is punched
    # back at the attacker for `value` (0-1) of the damage. Defaults to target self.
    "counter": ({"value", "duration"}, set(), {"value"}),
    # workmans_comp: for `duration` of the caster's own turns, every monster hit they take (that lands,
    # not dodged) refunds `value` Chips, for at most `max_hits` hits (default 3). Defaults to target self.
    "workmans_comp": ({"value", "duration"}, {"max_hits"}, set()),
    # blood_in_water: one extra hit of `multiplier` for each thing true of the target -- it's
    # slowed at all, it's under half HP, it's slowed as far as it can go. Scales a damage roll like
    # execute_multiplier, so it has the same pairing rules.
    "blood_in_water": ({"multiplier"}, set(), set()),
    # intercept: the chosen ally's next single-target monster hit lands on the caster instead, and
    # `value` (0-1) of the damage the caster takes becomes a Barrier on every living party member.
    "intercept": ({"value"}, set(), {"value"}),
    # collect_tab: monsters that hit someone with this skill unlocked run up a Tab (the damage they
    # dealt). This cashes the target's Tab in as `value` x Tab bonus damage on this hit and clears
    # it. An uncashed Tab instead raises that monster's loot when it dies: +loot_per_point (default
    # 0.01) per point, capped at +loot_cap (default 0.5). Pairs with a damage effect like execute.
    "collect_tab": ({"value"}, {"loot_per_point", "loot_cap"}, {"loot_per_point", "loot_cap"}),
    # corner: once per fight, the ally this lands on gets back up at `value` (0-1) of max HP the
    # first time they'd drop to 0 in combat.
    "corner": ({"value"}, set(), {"value"}),
    # pass_the_buck: strips every Stun/Sap/DoT and stat debuff off every living ally and puts it on
    # the target enemy instead. Resisted like any other status aimed at an enemy.
    "pass_the_buck": (set(), set(), set()),
    # plate_spend: the Collection Plate -- healing past full HP from the caster's own heals and HoTs
    # fills it (up to their max HP) while they have this skill. Spending it heals every living ally
    # for `value` x Plate and deals the same to every enemy, then empties it.
    "plate_spend": ({"value"}, set(), set()),
    # hook: the enemy is Hooked for `duration` of its turns -- every hit anyone in the party lands on
    # it drains `value` (0-1) of the damage back to the attacker as HP (overflow becomes Barrier), and
    # the drain grows by `growth` (0-1) each of its turns.
    "hook": ({"value", "duration"}, {"growth"}, {"value", "growth"}),
    # tells_spend: a rogue's finisher. Every hit a rogue with this skill unlocked lands adds 1 Tell
    # to that target (+stunned_bonus more if it's stunned), up to max_points (default 5). This spends
    # the target's Tells for x(1 + per_point x Tells) on this hit; at stun_at+ Tells it also stuns
    # the target for 2 turns, no resist. Pairs with a non-aoe damage effect like execute.
    "tells_spend": ({"per_point"}, {"max_points", "stunned_bonus", "stun_at"}, set()),
    # contract: puts a contract out on the target. Each of the caster's hits on it does +value
    # (0-1) more damage than the last, up to +max_bonus (default 0.5); killing it gives the caster
    # an immediate extra turn.
    "contract": ({"value"}, {"max_bonus"}, {"value", "max_bonus"}),
    # charm: the target is Smitten for `duration` of its own turns -- on each, it attacks one of
    # its own allies instead (or just stands there swooning if it has none).
    "charm": ({"duration"}, set(), set()),
    # pot_add / pot_cash: The Pot. pot_add raises the caster's pot by `value` (up to `max`,
    # default 3); pot_cash multiplies this hit by x(1 + pot) and empties it. Pot resets each fight.
    "pot_add": ({"value"}, {"max"}, set()),
    "pot_cash": (set(), set(), set()),
}

# Which handler-calling-convention an effect type uses, for dungeon_view.py's dispatch -- three
# buckets, not two. This USED to also be what decided *who* an effect could ever hit (a stun could
# only ever land on an enemy, a heal only ever on an ally) -- that restriction is gone (see "target"
# below, and dungeon_view._resolve_player_action); these sets now only decide *how* an effect is
# invoked and, for MODS_ONLY specifically, that it participates in the damage roll at all:
#   - MODS_ONLY: configures the attack itself (a multiplier, an extra hit, a lifesteal fraction of
#     whatever damage ends up dealt) rather than being applied to an entity directly -- the damage
#     roll it configures now targets whichever entity/entities its own "target" (defaulting to
#     "enemy") resolves to, self and allies fully included.
#   - ENEMY_TARGETED: EFFECT_HANDLERS[type] is called as (actor, entity, ...) -- `entity` is
#     whichever this effect's own "target" (defaulting to "enemy") resolves to. The name is legacy
#     (every type in this set used to be enemy-only); it's really "second-argument-shaped" now.
#   - everything else (not in either set above) is "first-argument-shaped": EFFECT_HANDLERS[type] is
#     called as (entity, None, ...), `entity` again resolved from this effect's own "target"
#     (defaulting to "ally").
# "aoe" (validated below) still means "every living entity in whichever pool 'target' resolved to"
# regardless of bucket. Dodge-gating now follows resolved target, not bucket: anything resolving to
# "enemy" is dodge-gated (matching every enemy-shaped effect's existing behavior); "self"/"ally"
# never are (a self-heal, or now a self-inflicted stun, was never really "the attack" that could be
# dodged) -- see dungeon_view._resolve_player_action.
MODS_ONLY_EFFECT_TYPES = {
    "damage_multiplier", "extra_attack", "lifesteal_fraction", "hype_spend", "grudge_spend", "pot_cash",
}
# ENEMY_TARGETED types that only scale this action's own damage roll against their target (never
# a status on it) -- avoided by Dodge with the hit, never separately Resisted, and they need a real
# damage effect next to them that isn't aoe (their bonus is computed against one specific target).
TARGET_DAMAGE_SCALER_TYPES = {"execute_multiplier", "blood_in_water", "collect_tab", "tells_spend"}
# The MODS_ONLY types that actually establish a damage roll (mirrors dungeon_view.DAMAGE_EFFECT_TYPES).
_DAMAGE_ROLL_EFFECT_TYPES = {"damage_multiplier", "extra_attack"}
# Resource-building types that default to the caster themselves rather than "ally" (which in a
# party means whichever ally is selected) -- charging up a teammate by accident would be a trap.
SELF_DEFAULT_EFFECT_TYPES = {"charge", "overload", "counter", "workmans_comp", "plate_spend", "pot_add"}
# Params that count turns or stacks -- validated as positive ints, like "duration".
_INT_EFFECT_PARAMS = {"duration", "max_stacks", "safe_stacks", "bust_stun", "max_points", "stunned_bonus", "stun_at", "max_hits"}
ENEMY_TARGETED_EFFECT_TYPES = {
    "atk_debuff", "spatk_debuff", "speed_debuff", "def_shred",
    "taunt", "lower_threat", "sap", "stun", "execute_multiplier", "hex", "blood_in_water", "collect_tab",
    "pass_the_buck", "hook", "tells_spend", "contract", "charm",
    # dot used to be ally-shaped (left over from when it sat next to hot), so an effect with no
    # explicit "target" -- curse_the_table, every on_hit weapon proc -- festered on the caster.
    "dot",
}

# Who an effect lands on -- fully decoupled from its type (dungeon_view._resolve_player_action):
# "self" (the caster, always singular, "aoe" is a no-op), "ally" (whichever living ally the caster
# currently has selected, dungeon_view.PartyDelveSession.ally_target_for -- defaults to the caster
# themselves outside a party -- or every living ally with "aoe"), "enemy" (current_target, or every
# living enemy with "aoe"). Every effect type can use every target -- a self-inflicted stun, a heal
# aimed at the enemy, a damage_multiplier that hurts an ally, all equally legal now. Optional per
# effect; absent means default_effect_target's type-based default, which reproduces every existing
# skill/consumable/monster-skill's behavior exactly as authored before "target" existed.
EFFECT_TARGETS = ("self", "ally", "enemy")


def default_effect_target(effect_type: str) -> str:
    """The target an effect resolves to when it doesn't set "target" explicitly -- reproduces
    exactly what every effect type already did before targeting became an explicit per-effect
    choice, so no existing content needs touching. MODS_ONLY/ENEMY_TARGETED types default to
    "enemy" (their old exclusive target); everything else defaults to "ally" (its old exclusive
    target -- "ally" alone, non-aoe, already means "self" via ally_target_for's own default)."""
    if effect_type in MODS_ONLY_EFFECT_TYPES or effect_type in ENEMY_TARGETED_EFFECT_TYPES:
        return "enemy"
    if effect_type in SELF_DEFAULT_EFFECT_TYPES:
        return "self"
    return "ally"


def _validate_effects(effects, context: str):
    """Shared by skill and consumable loading -- `context` is a f-string-ready label (e.g.
    "dungeon_skills.json: skill 'foo'") prefixed onto every error so a bad JSON edit points
    straight at the offending entry.

    "aoe" is a universal optional bool on every effect entry, of every type -- whether THIS effect
    hits its usual single target or every living entity in whichever pool "target" (see below)
    resolved to instead. Validated here, separately from the required/optional/fraction machinery
    below (that's all numeric-param shaped; "aoe" is the first non-numeric param this function ever
    needed), and excluded from `params` before the required/unknown-param checks so it's never
    treated as an unknown param on any type, nor forced into any type's own required/optional list.

    "target" is a universal optional enum ("self"/"ally"/"enemy", EFFECT_TARGETS) picking WHO this
    effect lands on, fully decoupled from its type -- no restriction of any kind on which type can
    use which target, unlike the "self_only" flag this replaced (which only ever worked on an
    ally-shaped effect). Absent means default_effect_target(effect_type)'s type-based default,
    which reproduces exactly what every effect type already did before "target" existed, so no
    existing content needs touching. See dungeon_view._resolve_player_action for how a resolved
    "enemy" target is dodge-gated and "self"/"ally" never are, regardless of the effect's own type.

    "chance" is a universal optional 0-1 probability, independently rolled per effect at cast time
    (dungeon_view.resolve_cast_effects) -- absent means "always fires" (probability 1), same as
    every effect authored before this existed. Two effects on the same skill each with their own
    "chance" are independent Bernoulli trials, not alternatives -- a 50%-stun + 75%-damage skill can
    land both, either, or neither. This is deliberately the same param name equipment's own on_hit
    trigger already uses for an identical concept (an independent per-effect fire probability) --
    equipment strips its own "chance" out of each effect dict before ever reaching this function
    (see _validate_equipment_effects), so the two never collide despite sharing a name. For
    choosing between mutually-exclusive alternatives ("50% this OR 50% that") see effect_groups
    instead (_validate_effect_groups) -- a different mechanism, relative weights instead of
    independent probabilities, same distinction pick_monster_group's group "chance"
    (relative weight) already draws against this same param name."""
    if not effects:
        raise ValueError(f"{context} has empty effects")
    for effect in effects:
        effect_type = effect.get("type")
        if effect_type not in EFFECT_PARAM_SCHEMAS:
            raise ValueError(f"{context} has unknown effect type {effect_type!r}")
        required, optional, fraction_params = EFFECT_PARAM_SCHEMAS[effect_type]
        if "aoe" in effect and not isinstance(effect["aoe"], bool):
            raise ValueError(f"{context} effect {effect_type!r} param 'aoe' must be a bool")
        if "chance" in effect:
            chance = effect["chance"]
            if not isinstance(chance, (int, float)) or not (0 < chance <= 1):
                raise ValueError(f"{context} effect {effect_type!r} param 'chance' must be in (0, 1]")
        if "target" in effect and effect["target"] not in EFFECT_TARGETS:
            raise ValueError(f"{context} effect {effect_type!r} param 'target' must be one of {EFFECT_TARGETS}")
        params = effect.keys() - {"type", "aoe", "target", "chance"}
        missing = required - params
        if missing:
            raise ValueError(f"{context} effect {effect_type!r} missing param(s): {sorted(missing)}")
        unknown = params - required - optional
        if unknown:
            raise ValueError(f"{context} effect {effect_type!r} has unknown param(s): {sorted(unknown)}")
        for param in params:
            value = effect[param]
            if param in _INT_EFFECT_PARAMS:
                if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                    raise ValueError(f"{context} effect {effect_type!r} param {param!r} must be a positive int")
            elif param in fraction_params and not (0 < value <= 1):
                raise ValueError(f"{context} effect {effect_type!r} param {param!r} must be in (0, 1]")
            elif param not in fraction_params and value <= 0:
                raise ValueError(f"{context} effect {effect_type!r} param {param!r} must be > 0")
        if effect_type == "charge" and effect.get("safe_stacks", 1) > effect.get("max_stacks", 1):
            raise ValueError(f"{context} effect 'charge' safe_stacks can't exceed max_stacks")
        if effect_type == "overload" and effect["min"] > effect["max"]:
            raise ValueError(f"{context} effect 'overload' min can't exceed max")

    # execute_multiplier only ever mutates mods["multiplier"] for a damage roll another effect in
    # this same list establishes -- alone it's a silent no-op (dungeon_view.DAMAGE_EFFECT_TYPES
    # deliberately excludes it from ever setting is_damage_action), so require a real damage effect
    # alongside it. It also can't safely share a list with an AOE damage effect: mods["multiplier"]
    # is one shared scalar applied to every AOE target, but execute_multiplier's value is computed
    # against exactly the one enemy its own target/aoe resolved to -- mixing the two would silently
    # apply one target's execute bonus to every other AOE target too.
    for spender in ("hype_spend", "grudge_spend", "pot_cash"):
        if any(e.get("type") == spender for e in effects) and not any(
            e.get("type") in _DAMAGE_ROLL_EFFECT_TYPES for e in effects
        ):
            raise ValueError(f"{context} has a {spender} with no damage_multiplier/extra_attack to boost")
    for scaler in sorted(TARGET_DAMAGE_SCALER_TYPES - {"execute_multiplier"}):
        if any(e.get("type") == scaler for e in effects):
            damage_effects = [e for e in effects if e.get("type") in _DAMAGE_ROLL_EFFECT_TYPES]
            if not damage_effects:
                raise ValueError(f"{context} has a {scaler} with no damage_multiplier/extra_attack in the same effects")
            if any(e.get("aoe") for e in damage_effects):
                raise ValueError(f"{context} pairs {scaler} with an aoe damage effect -- its bonus is per-target")
    if any(e.get("type") == "execute_multiplier" for e in effects):
        damage_effects = [e for e in effects if e.get("type") in _DAMAGE_ROLL_EFFECT_TYPES]
        if not damage_effects:
            raise ValueError(
                f"{context} has an execute_multiplier with no damage_multiplier/extra_attack in "
                f"the same effects -- it would never do anything"
            )
        if any(e.get("aoe") for e in damage_effects):
            raise ValueError(
                f"{context} pairs execute_multiplier with an aoe damage_multiplier/extra_attack -- "
                f"its target-specific bonus can't be shared across multiple AOE targets"
            )


def _validate_effect_groups(effect_groups, context: str) -> None:
    """The alternative to a flat "effects" list -- a list of {"chance"?, "effects"} groups, exactly
    ONE of which is chosen at cast time via a weighted random pick (dungeon_view.
    resolve_cast_effects) -- the group's own "chance" is a relative WEIGHT against its sibling
    groups, the same convention pick_monster_group's own monster_groups and a monster's own "skills"
    list already use (NOT the independent per-effect probability _validate_effects' "chance"
    means -- see that function's own docstring for the full distinction). This is how a "50% this
    OR 50% that" skill is authored. It is NOT how "50% chance of X, independently also 75% chance
    of Y" is authored -- that's just two effects each carrying their own "chance" inside one group
    (or the plain flat "effects" list, a single implicit group) -- no effect_groups needed at all
    for independent per-effect rolls, only for mutually-exclusive alternatives."""
    if not effect_groups:
        raise ValueError(f"{context} has empty effect_groups")
    for i, group in enumerate(effect_groups):
        group_context = f"{context} effect_groups[{i}]"
        if not isinstance(group, dict):
            raise ValueError(f"{group_context} must be an object")
        if "chance" in group:
            chance = group["chance"]
            if not isinstance(chance, (int, float)) or chance < 0:
                raise ValueError(f"{group_context} chance must be a number >= 0")
        unknown = group.keys() - {"chance", "effects"}
        if unknown:
            raise ValueError(f"{group_context} has unknown key(s): {sorted(unknown)}")
        if "effects" not in group:
            raise ValueError(f"{group_context} has no effects")
        _validate_effects(group["effects"], group_context)


def _validate_effects_or_groups(entry: dict, context: str) -> None:
    """Every skill/consumable/monster-skill authors EXACTLY ONE of "effects" (the common case, a
    flat list -- see _validate_effects) or "effect_groups" (the mutually-exclusive-alternatives
    case -- see _validate_effect_groups), never both, never neither. Centralized here since all
    three loaders need the identical XOR check."""
    has_effects = "effects" in entry
    has_groups = "effect_groups" in entry
    if has_effects == has_groups:
        raise ValueError(f"{context} must have exactly one of 'effects' or 'effect_groups'")
    if has_effects:
        _validate_effects(entry["effects"], context)
    else:
        _validate_effect_groups(entry["effect_groups"], context)


def _effect_lists(entry: dict) -> list[list[dict]]:
    """Every flat effects list `entry` could possibly apply, regardless of which of the two shapes
    _validate_effects_or_groups accepted -- one list for plain "effects", one per group for
    "effect_groups". For code that needs to scan every effect an entry could ever produce without
    caring which shape authored it (e.g. _validate_monster_skill's player-only-effect-type check)."""
    if "effect_groups" in entry:
        return [g["effects"] for g in entry["effect_groups"]]
    return [entry.get("effects", [])]


DEFAULT_EFFECT_GROUP_CHANCE = 1.0


def resolve_cast_effects(entry: dict) -> list[dict]:
    """The actual effects list one cast of `entry` (a skill/consumable/monster-skill dict) applies
    THIS time -- two independent randomization layers, matching _validate_effect_groups/
    _validate_effects' own docstrings:
      1. If `entry` authored "effect_groups" (mutually-exclusive alternatives), pick exactly ONE
         group via a weighted random choice on each group's own "chance" (a relative weight,
         defaulting to DEFAULT_EFFECT_GROUP_CHANCE -- same convention pick_monster_group's own
         monster_groups already uses). A plain "effects" list is just the one implicit group,
         always "chosen" since there's nothing to pick between.
      2. Independently roll each effect *within* whichever list step 1 produced against its own
         optional "chance" (a true 0-1 probability, defaulting to 1 -- always fires) -- so a
         50%-stun + 75%-damage skill can land both, either, or neither this cast.
    Called once per actual cast, right where a skill/item's raw "effects" used to be read directly
    (dungeon_view.py's _resolve_combat_turn/_resolve_party_turn/_resolve_duel_turn/
    _resolve_monster_attack and their own _handle_*_action/_handle_*_use_item callers) --
    everything downstream of this point (aoe/target resolution, dodge, damage rolls, ...) stays
    completely unaware any of this happened; it just sees a shorter effects list than what was
    authored. Can return an empty list (every effect whiffed its own roll, or a chosen group had
    nothing left) -- callers already treat "no damage_multiplier/extra_attack present" as "this
    cast dealt no damage" for a genuine skill (dungeon_view._resolve_player_action's
    `is_plain_attack` param is what still lets a skill-less plain Attack always hit unconditionally,
    a case this function is never even called for)."""
    if "effect_groups" in entry:
        groups = entry["effect_groups"]
        weights = [g.get("chance", DEFAULT_EFFECT_GROUP_CHANCE) for g in groups]
        effects = random.choices(groups, weights=weights, k=1)[0]["effects"]
    else:
        effects = entry.get("effects", [])
    return [e for e in effects if random.random() < e.get("chance", 1.0)]


# A monster's own skill can use almost the exact same effect vocabulary a player skill can -- this
# used to be a narrower subset (monsters had no mutable combat stats to buff/debuff, and several
# handlers hardcoded "You"-phrased log text that would misread coming from a monster);
# MonsterInstance now carries real per-instance atk/def_/spatk/debuff fields and
# timed_effects (dungeon_view.py), and every handler's log line goes through an actor-aware helper,
# so there's nothing left that only works for a player actor -- except taunt/lower_threat
# (_MONSTER_SKILL_EXCLUDED_EFFECT_TYPES below), which are meaningless for a monster's own skill: a
# player already picks their own attack target directly, so there's no "who do I attack" choice for
# a monster to sway on a player's behalf the way taunt/lower_threat sway a monster's own choice.
_MONSTER_SKILL_EXCLUDED_EFFECT_TYPES = {
    "taunt", "lower_threat", "charge", "overload", "hex", "hype_spend",
    "grudge_spend", "counter", "workmans_comp", "blood_in_water", "intercept", "collect_tab",
    "corner", "pass_the_buck", "plate_spend", "hook",
    "tells_spend", "contract", "charm", "pot_add", "pot_cash",
}



def _validate_monster_skill(skill: dict, context: str) -> None:
    """One entry in a monster's own optional "skills" list -- {name, chance, effects|effect_groups,
    flavor?}. `chance` is a relative WEIGHT, not a strict probability -- see pick_monster_action,
    which weighs it against the monster's own attack_chance and every other skill's chance via
    random.choices (so weights never need to be balanced to sum to anything in particular, and a
    weight of exactly 0 is a legal "this skill is currently disabled" rather than an error).
    effects/effect_groups reuses the same vocabulary skills/consumables already validate via
    _validate_effects_or_groups -- full parity with a player skill's own effect vocabulary except
    _MONSTER_SKILL_EXCLUDED_EFFECT_TYPES, see the comment above this function. `flavor` is optional
    (unlike a player skill's own required `flavor`, most existing monster skills predate the field)
    -- a short line describing what using it looks like, shown in the combat log alongside the
    normal damage line when present (dungeon_view._resolve_monster_attack)."""
    name = skill.get("name")
    if not name:
        raise ValueError(f"{context} has a skill with no name")
    chance = skill.get("chance")
    if not isinstance(chance, (int, float)) or chance < 0:
        raise ValueError(f"{context} skill {name!r} chance must be a number >= 0")
    if "special" in skill and not isinstance(skill["special"], bool):
        raise ValueError(f"{context} skill {name!r} special must be a bool")
    if "requires_allies" in skill and not isinstance(skill["requires_allies"], bool):
        raise ValueError(f"{context} skill {name!r} requires_allies must be a bool")
    if "flavor" in skill and not isinstance(skill["flavor"], str):
        raise ValueError(f"{context} skill {name!r} flavor must be a string")
    skill_context = f"{context} skill {name!r}"
    _validate_effects_or_groups(skill, skill_context)
    for effects in _effect_lists(skill):
        for effect in effects:
            if effect["type"] in _MONSTER_SKILL_EXCLUDED_EFFECT_TYPES:
                raise ValueError(
                    f"{skill_context} effect {effect['type']!r} is player-only, not valid on a monster skill"
                )


def _load_skills(path: str = _SKILLS_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    skills: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_SKILL_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in skills:
            raise ValueError(f"dungeon_skills.json: duplicate skill id {entry_id!r}")
        if entry["main_class"] not in CLASSES:
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} has unknown main_class {entry['main_class']!r}")
        if entry["subclass"] not in SUBCLASSES and entry["subclass"] != NO_SUBCLASS:
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} has unknown subclass {entry['subclass']!r}")
        if entry["unlock_level"] < 1:
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} has invalid unlock_level")
        chip_cost = entry["chip_cost"]
        if not isinstance(chip_cost, int) or chip_cost < 0:
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} chip_cost must be a non-negative int")
        build_chips = compute_stats(entry["main_class"], entry["subclass"])["chips"]
        if chip_cost > build_chips:
            raise ValueError(
                f"dungeon_skills.json: skill {entry_id!r} costs {chip_cost} chips but "
                f"{entry['main_class']}/{entry['subclass']} only has {build_chips} max chips -- would be unusable"
            )
        if "special" in entry and not isinstance(entry["special"], bool):
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} special must be a bool")
        _validate_effects_or_groups(entry, f"dungeon_skills.json: skill {entry_id!r}")
        # Optional duel version (duel.duel_skill): duel_effects OR duel_effect_groups (same two
        # shapes as effects/effect_groups, at most one) and/or a Chip cost, replacing the skill's
        # own in a duel only.
        if "duel_effects" in entry and "duel_effect_groups" in entry:
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} can't have both duel_effects and duel_effect_groups")
        if "duel_effects" in entry:
            _validate_effects(entry["duel_effects"], f"dungeon_skills.json: skill {entry_id!r} duel_effects")
        if "duel_effect_groups" in entry:
            _validate_effect_groups(entry["duel_effect_groups"], f"dungeon_skills.json: skill {entry_id!r} duel_effect_groups")
        if "duel_chip_cost" in entry:
            duel_cost = entry["duel_chip_cost"]
            if not isinstance(duel_cost, int) or not 0 <= duel_cost <= build_chips:
                raise ValueError(
                    f"dungeon_skills.json: skill {entry_id!r} duel_chip_cost must be an int from 0 to "
                    f"{build_chips} ({entry['main_class']}/{entry['subclass']}'s max chips)"
                )
        skills[entry_id] = entry
    # Optional "replaces": a subclass skill that upgrades one of its class's base skills (see
    # unlocked_skills) -- checked once every skill is loaded, since the target can appear anywhere
    # in the file.
    replaced_by_build: dict[tuple[str, str], set[str]] = {}
    for entry_id, entry in skills.items():
        target_id = entry.get("replaces")
        if not target_id:
            continue
        if entry["subclass"] == NO_SUBCLASS:
            raise ValueError(f"dungeon_skills.json: skill {entry_id!r} is a base-class skill and can't replace anything")
        target = skills.get(target_id)
        if target is None or target["subclass"] != NO_SUBCLASS or target["main_class"] != entry["main_class"]:
            raise ValueError(
                f"dungeon_skills.json: skill {entry_id!r} replaces {target_id!r}, which isn't a "
                f"{entry['main_class']} base-class skill"
            )
        already = replaced_by_build.setdefault((entry["main_class"], entry["subclass"]), set())
        if target_id in already:
            raise ValueError(
                f"dungeon_skills.json: {entry['main_class']}/{entry['subclass']} replaces {target_id!r} more than once"
            )
        already.add(target_id)
    return skills


def _build_skills_by_combo(skills: dict[str, dict]) -> dict[tuple[str, str], list[dict]]:
    by_combo: dict[tuple[str, str], list[dict]] = {}
    for skill in skills.values():
        combo = (skill["main_class"], skill["subclass"])
        by_combo.setdefault(combo, []).append(skill)
    for combo, combo_skills in by_combo.items():
        combo_skills.sort(key=lambda s: s["unlock_level"])
    # Every base class must have exactly one level-1 skill -- otherwise a fresh character could get
    # an empty Ability button, which is a strictly worse UX regression than anything a content typo
    # elsewhere in this file would cause, so it's checked here rather than left to be noticed live.
    # (Subclass builds need no such check: their skills sit on top of the base line, see
    # unlocked_skills.) Zero is still a hard failure (no reasonable skill to synthesize, and it's a
    # much rarer mistake to make than the other direction) -- but MORE than one (e.g. leftover
    # template scaffolding from a Duplicate that never got re-leveled/re-subclassed before saving)
    # degrades gracefully instead of taking the entire bot down over one bad combo in one build:
    # keep the lowest-id skill deterministically, drop the rest from SKILLS_BY_COMBO (they're still
    # in SKILLS/the admin panel's own list for whoever owns content to find and fix), and log it
    # loudly so the mistake doesn't go unnoticed just because it stopped being fatal.
    for main_class in CLASSES:
        combo = (main_class, NO_SUBCLASS)
        level_ones = [s for s in by_combo.get(combo, []) if s["unlock_level"] == 1]
        if not level_ones:
            raise ValueError(f"dungeon_skills.json: {main_class}/{NO_SUBCLASS} has no unlock_level=1 skill")
        if len(level_ones) > 1:
            keep = min(level_ones, key=lambda s: s["id"])
            drop_ids = {s["id"] for s in level_ones if s is not keep}
            print(
                f"[dungeon] {main_class}/{NO_SUBCLASS} has {len(level_ones)} unlock_level=1 skills "
                f"({', '.join(sorted(s['id'] for s in level_ones))}) -- keeping {keep['id']!r}, "
                f"dropping the rest so startup doesn't fail entirely. Fix this in the admin panel.",
                flush=True,
            )
            by_combo[combo] = [s for s in by_combo[combo] if s["id"] not in drop_ids]
    for main_class in CLASSES:
        for subclass in list(SUBCLASSES) + [NO_SUBCLASS]:
            combo = (main_class, subclass)
            unreachable = [s["id"] for s in by_combo.get(combo, []) if s["unlock_level"] > max_level(subclass)]
            if unreachable:
                print(
                    f"[dungeon] {main_class}/{subclass} skill(s) {', '.join(sorted(unreachable))} unlock above "
                    f"that build's level cap ({max_level(subclass)}) and can never be reached.",
                    flush=True,
                )
    return by_combo


SKILLS = _load_skills()
SKILLS_BY_COMBO = _build_skills_by_combo(SKILLS)


def unlocked_skills(main_class: str, subclass: str, level: int) -> list[dict]:
    """All skills this build has unlocked by `level`. A base class's line is sorted by unlock_level
    ascending (index 0 is its level-1 skill). A subclass keeps that base line and builds on it:
    an unlocked subclass skill with "replaces" takes the replaced base skill's slot (an upgrade),
    and every other unlocked subclass skill is appended after, by unlock_level. So a subclassed
    character below every subclass skill's unlock_level just has the base line."""
    base = [s for s in SKILLS_BY_COMBO[(main_class, NO_SUBCLASS)] if s["unlock_level"] <= level]
    if subclass == NO_SUBCLASS:
        return base
    extra = [s for s in SKILLS_BY_COMBO.get((main_class, subclass), []) if s["unlock_level"] <= level]
    upgrades = {s["replaces"]: s for s in extra if s.get("replaces")}
    return [upgrades.get(s["id"], s) for s in base] + [s for s in extra if not s.get("replaces")]


def skill_upgrades(main_class: str, subclass: str, level: int) -> list[tuple[dict, dict]]:
    """(base skill, subclass skill replacing it) pairs unlocked by `level` -- for showing a player
    what a subclass upgrades, see dungeon_view.SubclassPickerView."""
    upgrades = {
        s["replaces"]: s for s in SKILLS_BY_COMBO.get((main_class, subclass), [])
        if s.get("replaces") and s["unlock_level"] <= level
    }
    # In base-line order, so upgrades list the way the player's own skills already do.
    return [(b, upgrades[b["id"]]) for b in SKILLS_BY_COMBO[(main_class, NO_SUBCLASS)] if b["id"] in upgrades]

def validate_class_chip_costs(classes: dict, subclasses: dict) -> None:
    """Re-checks every already-saved skill's chip_cost against its build's max Chips, using the
    CANDIDATE classes/subclasses about to be saved (compute_stats can't be reused here -- it reads
    the live CLASSES/SUBCLASSES globals, not a not-yet-committed candidate dict). Wired as an
    extra_validator on both the "classes" and "subclasses" admin_schemas.py content types, so
    lowering a class's or subclass's chips below what an existing skill costs is caught right at
    Save -- otherwise it'd only be noticed the next time dungeon_skills.json itself is saved, or
    worse, at the next bot restart, when _load_skills would refuse to boot at all."""
    for skill in SKILLS.values():
        base = classes.get(skill["main_class"])
        if base is None:
            continue  # an unknown main_class is validated elsewhere, not this check's job
        if skill["subclass"] == NO_SUBCLASS:
            mod = _NO_SUBCLASS_ENTRY
        else:
            mod = subclasses.get(skill["subclass"])
            if mod is None:
                continue
        max_chips = base["chips"] + mod["chips"]
        for field in ("chip_cost", "duel_chip_cost"):
            if skill.get(field, 0) > max_chips:
                raise ValueError(
                    f"{skill['main_class']}/{skill['subclass']} skill {skill['id']!r} {field} is "
                    f"{skill[field]} chips but would only have {max_chips} max chips with this "
                    f"change -- fix the skill's {field} first"
                )


# --- Equipment -----------------------------------------------------------------------------
# Same registry pattern as MONSTERS above -- content lives in dungeon_equipment.json so new gear
# is a JSON edit, not a code change. Found as dungeon loot (a monster's own `drops` list -- see
# roll_drops above), never bought. Loaded before MONSTERS since a monster's drops get
# cross-validated against this registry.
#
# An item's `effects` reuses the exact same {type, ...params} vocabulary skills/consumables
# already validate via _validate_effects, plus a `trigger` on every entry saying when it fires:
#   "constant": always active while equipped (what a flat stat_bonuses dict used to be) --
#     restricted to CONSTANT_EQUIPMENT_EFFECT_TYPES (the *_buff family, plus taunt/lower_threat).
#     The *_buff family is folded into a character's effective stats by constant_stat_bonuses
#     below, a pure data fold -- never runs through dungeon_view's EFFECT_HANDLERS (those log
#     "Your ATK rises..." lines meant for an in-fight cast, which have nowhere sensible to go for a
#     passive that's just always been on). taunt/lower_threat have no equivalent character stat to
#     fold into -- constant_threat_bonus below sums them instead, and
#     dungeon_view.PartyDelveSession._enter_room seeds each freshly-rolled monster's threat table
#     from it the moment the monster is created, so "constant" reads as "you start every fight in
#     this room already this far up/down the threat table" rather than a one-time application.
#   "on_use": a combat action the wearer can trigger once per fight (dungeon_view.py's
#     _handle_cast_item) -- mechanically identical to using a consumable, just not consumed and
#     gated by a per-fight-used flag instead of an inventory quantity. Unrestricted type-wise.
#   "on_hit": an independent chance (this entry's own `chance`, required, in (0, 1]) to fire when
#     the wearer lands any damage-dealing hit (dungeon_view.py's _roll_on_hit_procs). Restricted to
#     ON_HIT_EQUIPMENT_EFFECT_TYPES -- damage_multiplier/guard are excluded because their handlers
#     don't apply anything themselves, they only populate a `mods` dict a *calling* combat function
#     reads back at one fixed point in its own body (guard's reduction against that same action's
#     monster counter-attack a few lines later; damage_multiplier has nothing left to multiply once
#     the triggering hit's damage is already rolled) -- that window has already closed by the time
#     an on-hit proc could fire. lifesteal_fraction/extra_attack stay allowed despite having the
#     same "just sets a mods flag" shape everywhere else, because _roll_on_hit_procs special-cases
#     both: lifesteal applies directly against the triggering hit's own already-known damage
#     number, extra_attack rolls and deals a genuine second hit of its own right there instead of
#     relying on a `mods` dict nothing would ever read back for a proc.
# An item's top-level optional `special` (bool, default False) picks Magic instead of ATK for an
# on_use damage roll's OFFENSE stat -- mirrors a skill/consumable's own optional `special` field
# exactly; only meaningful if the item has a damage-shaped on_use effect.

# A fixed tier ladder -- "rarity" used to be flavor-only free text, unvalidated and never read by
# game logic (real content had already drifted to both "epic" and "Epic"). Now does two real
# things: RARITY_EMOJI gives every item a colored-dot prefix wherever it's displayed
# (inventory_view.py), and RARITY_STAT_MULTIPLIERS scales generate_item_constant_effects' budget,
# so a higher tier is authored to hit meaningfully better stats at the same level rather than
# rarity being purely cosmetic. The multiplier curve is a hand-picked, not-evenly-spaced pass (the
# epic->legendary jump is the biggest, so "legendary" reads as a rare standout rather than just one
# more even step) -- same "reasonable pass, not physics" spirit as every other generation constant
# in this section (_item_power_budget etc).
EQUIPMENT_RARITIES = ("common", "uncommon", "rare", "epic", "legendary")
RARITY_EMOJI = {"common": "⚪", "uncommon": "🟢", "rare": "🔵", "epic": "🟣", "legendary": "🟠"}
RARITY_STAT_MULTIPLIERS = {"common": 1.0, "uncommon": 1.25, "rare": 1.6, "epic": 2.1, "legendary": 3.0}

_EQUIPMENT_PATH = os.path.join(os.path.dirname(__file__), "dungeon_equipment.json")
_REQUIRED_EQUIPMENT_FIELDS = {"id", "name", "slot", "rarity", "effects", "flavor", "base_value"}
EQUIPMENT_SLOTS = ("weapon", "armor", "trinket")
EQUIPMENT_EFFECT_TRIGGERS = ("constant", "on_use", "on_hit")
CONSTANT_EQUIPMENT_EFFECT_TYPES = {
    "atk_buff", "def_buff", "spatk_buff", "hp_buff", "speed_buff", "taunt", "lower_threat",
}
# speed_buff is allowed here on purpose ("haste on hit") -- it's self-contained (only ever touches
# `actor`, same as the other *_buff types already allowed on_hit), no reason to special-case it out.
# taunt/lower_threat are allowed too -- _roll_on_hit_procs dispatches any type through
# EFFECT_HANDLERS with a real target already in hand, so their handlers just work unmodified.
ON_HIT_EQUIPMENT_EFFECT_TYPES = set(EFFECT_PARAM_SCHEMAS) - {
    "damage_multiplier", "guard", "charge", "overload", "hex", "hype_spend",
    "grudge_spend", "counter", "workmans_comp", "blood_in_water", "intercept", "collect_tab",
    "corner", "pass_the_buck", "plate_spend", "hook",
    "tells_spend", "contract", "charm", "pot_add", "pot_cash",
}
# type -> which stat constant_stat_bonuses folds it into -- the inverse of generate_item_constant_effects'
# own mapping below.
_CONSTANT_EFFECT_STAT = {
    "atk_buff": "atk", "def_buff": "def", "spatk_buff": "spatk",
    "hp_buff": "hp", "speed_buff": "speed",
}


def _validate_equipment_effects(effects, context: str) -> None:
    """Equipment's own effects-list validation -- checks the two fields no skill/consumable effect
    has (`trigger`, `chance`) and the trigger-dependent type restriction, then delegates the
    shared per-type param checks (value ranges, required/optional params, ...) to _validate_effects
    via a stripped copy of each effect (trigger/chance removed) -- reusing it unmodified on the raw
    dicts would reject every equipment effect as carrying unknown params."""
    if not effects:
        raise ValueError(f"{context} has empty effects")
    for i, effect in enumerate(effects):
        effect_context = f"{context} effect {i}"
        trigger = effect.get("trigger")
        if trigger not in EQUIPMENT_EFFECT_TRIGGERS:
            raise ValueError(f"{effect_context} has unknown trigger {trigger!r}")
        effect_type = effect.get("type")
        if trigger == "on_hit":
            if effect_type not in ON_HIT_EQUIPMENT_EFFECT_TYPES:
                raise ValueError(f"{effect_context} type {effect_type!r} can't be used with trigger 'on_hit'")
            chance = effect.get("chance")
            if not isinstance(chance, (int, float)) or not (0 < chance <= 1):
                raise ValueError(f"{effect_context} (trigger 'on_hit') needs a chance in (0, 1]")
        else:
            if "chance" in effect:
                raise ValueError(f"{effect_context} (trigger {trigger!r}) must not set chance")
            if trigger == "constant" and effect_type not in CONSTANT_EQUIPMENT_EFFECT_TYPES:
                raise ValueError(f"{effect_context} type {effect_type!r} can't be used with trigger 'constant'")
    _validate_effects(
        [{k: v for k, v in e.items() if k not in ("trigger", "chance")} for e in effects], context
    )


def constant_stat_bonuses(item: dict) -> dict[str, int]:
    """An item's `trigger == "constant"` effects collapsed into the old flat {hp, atk, def, spatk}
    shape -- the one place this mapping lives, reused by compute_effective_stats. Sums if
    the same stat is buffed by more than one constant entry. `item.get("effects", [])` rather than
    `item["effects"]` since this is also called against an in-progress admin-panel entry that may
    not have the key yet."""
    bonuses: dict[str, int] = {}
    for effect in item.get("effects", []):
        if effect.get("trigger") != "constant":
            continue
        stat = _CONSTANT_EFFECT_STAT.get(effect["type"])
        if stat:
            bonuses[stat] = bonuses.get(stat, 0) + effect["value"]
    return bonuses


def constant_threat_bonus(item: dict) -> float:
    """An item's `trigger == "constant"` taunt/lower_threat effects collapsed into one net delta
    (taunt adds, lower_threat subtracts) -- the threat-table analogue of constant_stat_bonuses
    above, just a single number instead of a per-stat dict since threat isn't a stat bundle.
    Summed across a player's equipped items by whoever seeds a fresh MonsterInstance's threat
    table (dungeon_view.PartyDelveSession._enter_room -- solo delves have no other party member to
    redirect a monster's attack onto, so a solo player's threat table is never actually read; see
    MonsterInstance's own docstring)."""
    bonus = 0.0
    for effect in item.get("effects", []):
        if effect.get("trigger") != "constant":
            continue
        if effect["type"] == "taunt":
            bonus += effect["value"]
        elif effect["type"] == "lower_threat":
            bonus -= effect["value"]
    return bonus


# Stats a vs_monster_debuff can subtract from a matching MonsterInstance -- the subset of its
# debuff accumulator fields (dungeon_view.MonsterInstance.__init__) that a flat "shave N off this
# stat, once, for the whole fight" number makes sense for. Deliberately its own tiny vocabulary
# rather than reusing EFFECT_PARAM_SCHEMAS/EFFECT_HANDLERS -- this never fires mid-combat off a
# cast/hit, it's applied once at room-entry directly onto the fresh instance's own fields (see
# vs_monster_debuffs below), so none of the trigger/chance/target/aoe machinery those effects carry
# applies here.
VS_MONSTER_DEBUFF_STATS = ("atk", "def", "spatk", "speed")


def _validate_vs_monster_debuff(vs: dict, context: str) -> None:
    monster_id = vs.get("monster_id")
    if not isinstance(monster_id, str) or not monster_id:
        raise ValueError(f"{context} vs_monster_debuff must have a non-empty string monster_id")
    # Can't check monster_id against MONSTERS here -- EQUIPMENT loads before MONSTERS (see load
    # order at the bottom of this module). Deferred to a same-module check run right after
    # MONSTERS exists (validate_vs_monster_debuffs below), same "structural now, cross-checked
    # once the other registry exists" story as validate_class_chip_costs.
    effects = vs.get("effects")
    if not isinstance(effects, dict) or not effects:
        raise ValueError(f"{context} vs_monster_debuff must have a non-empty 'effects' dict")
    for stat, value in effects.items():
        if stat not in VS_MONSTER_DEBUFF_STATS:
            raise ValueError(f"{context} vs_monster_debuff has unknown stat {stat!r}")
        if not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"{context} vs_monster_debuff stat {stat!r} must be a number > 0")


def validate_vs_monster_debuffs(equipment: dict, monsters: dict) -> None:
    """Cross-checks every equipped item's vs_monster_debuff.monster_id against `monsters` --
    deferred the same way validate_class_chip_costs is (dungeon.py:1270), since EQUIPMENT loads
    before MONSTERS (see the load order at the bottom of this module) and can't check this at
    equipment-load time. Called once at import time right after MONSTERS exists, and wired as an
    extra_validator for both the "equipment" and "monsters" admin content types (whichever one
    changed gets checked against the other's current live registry), mirroring how
    validate_class_chip_costs is wired for both "classes" and "subclasses"."""
    for item_id, item in equipment.items():
        vs = item.get("vs_monster_debuff")
        if vs and vs["monster_id"] not in monsters:
            raise ValueError(
                f"dungeon_equipment.json: item {item_id!r} vs_monster_debuff references unknown "
                f"monster {vs['monster_id']!r}"
            )


def vs_monster_debuffs(equipped_item_ids, monster_id: str) -> dict[str, int]:
    """Sums every equipped item's vs_monster_debuff (when its own monster_id matches) into one
    {"atk": N, "spatk": N, ...} dict -- the monster-conditional analogue of constant_threat_bonus,
    read by dungeon_view at the moment a fresh MonsterInstance matching monster_id is created (both
    _roll_monster_instances for solo and PartyDelveSession._enter_room for a party) and added
    directly onto that instance's own atk_debuff/def_debuff/spatk_debuff/speed_debuff fields, once,
    for the rest of the fight."""
    totals: dict[str, int] = {}
    for item_id in equipped_item_ids:
        item = EQUIPMENT.get(item_id)
        if not item:
            continue
        vs = item.get("vs_monster_debuff")
        if vs and vs["monster_id"] == monster_id:
            for stat, value in vs["effects"].items():
                totals[stat] = totals.get(stat, 0) + value
    return totals


class EquipmentRegistry(dict):
    """dungeon.EQUIPMENT's type: a plain {id: entry} dict of the authored items, which additionally
    resolves All In item ids (all_in.py -- `<base_id>@ai<tier>...`) on lookup without ever storing
    them. Indexing, .get() and `in` all see an All In id; iteration, len() and .items() only ever
    see authored items, so shops, admin lists, drop tables and validators are unaffected. That is
    what lets every existing `EQUIPMENT[item_id]` call site (inventory, sell, combat, character
    sheet) handle All In gear with no change. Derived items are cached per registry instance, and
    an admin-panel hot reload builds a fresh instance (via _load_equipment), so a base item edit is
    picked up immediately."""

    def _derived(self, key):
        if not isinstance(key, str) or "@" not in key:
            return None
        cache = self.__dict__.setdefault("_derived_cache", {})
        if key not in cache:
            import all_in  # deferred: all_in imports dungeon at module level
            cache[key] = all_in.derive_item(key, self)
        return cache[key]

    def __missing__(self, key):
        derived = self._derived(key)
        if derived is None:
            raise KeyError(key)
        return derived

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        return dict.__contains__(self, key) or self._derived(key) is not None


def _load_equipment(path: str = _EQUIPMENT_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    equipment: dict[str, dict] = EquipmentRegistry()
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_EQUIPMENT_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_equipment.json: item {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in equipment:
            raise ValueError(f"dungeon_equipment.json: duplicate item id {entry_id!r}")
        if "@" in entry_id:
            raise ValueError(f"dungeon_equipment.json: item id {entry_id!r} can't contain '@' (reserved for All In gear)")
        if entry["slot"] not in EQUIPMENT_SLOTS:
            raise ValueError(f"dungeon_equipment.json: item {entry_id!r} has unknown slot {entry['slot']!r}")
        if entry["rarity"] not in EQUIPMENT_RARITIES:
            raise ValueError(f"dungeon_equipment.json: item {entry_id!r} has unknown rarity {entry['rarity']!r}")
        if "special" in entry and not isinstance(entry["special"], bool):
            raise ValueError(f"dungeon_equipment.json: item {entry_id!r} special must be a bool")
        if entry["base_value"] < 0:
            raise ValueError(f"dungeon_equipment.json: item {entry_id!r} base_value must be >= 0")
        if "stat_multiplier" in entry:
            multiplier = entry["stat_multiplier"]
            if not isinstance(multiplier, (int, float)) or multiplier <= 0:
                raise ValueError(f"dungeon_equipment.json: item {entry_id!r} stat_multiplier must be > 0")
        _validate_equipment_effects(entry["effects"], f"dungeon_equipment.json: item {entry_id!r}")
        if "vs_monster_debuff" in entry:
            _validate_vs_monster_debuff(entry["vs_monster_debuff"], f"dungeon_equipment.json: item {entry_id!r}")
        equipment[entry_id] = entry
    return equipment


EQUIPMENT = _load_equipment()


# --- Materials -------------------------------------------------------------------------------
# Crafting inputs -- same registry pattern as MONSTERS/EQUIPMENT/SKILLS. Materials have no combat
# stats; they're only meaningful once dungeon_recipes.json exists to turn them into something.
# Held in the same generic `inventory` table as quest items (db.add_inventory_item etc) rather
# than a dedicated table. Loaded before MONSTERS for the same drops cross-validation reason as
# EQUIPMENT above.

_MATERIALS_PATH = os.path.join(os.path.dirname(__file__), "dungeon_materials.json")
_REQUIRED_MATERIAL_FIELDS = {"id", "name", "rarity", "flavor", "base_value"}


def _load_materials(path: str = _MATERIALS_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    materials: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_MATERIAL_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_materials.json: material {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in materials:
            raise ValueError(f"dungeon_materials.json: duplicate material id {entry_id!r}")
        if entry["base_value"] < 0:
            raise ValueError(f"dungeon_materials.json: material {entry_id!r} base_value must be >= 0")
        pizza_weight = entry.get("pizza_weight", 0)
        if not isinstance(pizza_weight, int) or isinstance(pizza_weight, bool) or pizza_weight < 0:
            raise ValueError(f"dungeon_materials.json: material {entry_id!r} pizza_weight must be an int >= 0")
        materials[entry_id] = entry
    return materials


MATERIALS = _load_materials()


def roll_pizza_leftovers(count: int) -> dict[str, int]:
    """`count` weighted picks among materials with a "pizza_weight" (the leftovers !pizza hands an
    oven owner -- see housing's "pizza_leftovers" effect). Which materials count as leftovers, and
    how common each is, is entirely that JSON field; nothing here names one. Reads MATERIALS at
    call time so an admin-panel edit applies immediately."""
    pool = [m for m in MATERIALS.values() if m.get("pizza_weight", 0) > 0]
    if not pool or count <= 0:
        return {}
    picks = random.choices(pool, weights=[m["pizza_weight"] for m in pool], k=count)
    rolled: dict[str, int] = {}
    for m in picks:
        rolled[m["id"]] = rolled.get(m["id"], 0) + 1
    return rolled


# --- Consumables -------------------------------------------------------------------------------
# One-time-use crafted items, usable mid-combat (dungeon_view.py). Their own registry rather than
# a flag on EQUIPMENT since they're not gear -- no slot, no character_equipment row, no stats of
# their own beyond an effects list, using the exact same _validate_effects as SKILLS above so
# there's one definition of what an effect is for every kind of content that carries one. Held in
# the same generic `inventory` table as quest items and materials. Loaded here (before MONSTERS,
# moved up from its previous spot after it) so a monster's drops list can reference a "consumable"
# kind drop the same way it already does equipment/material -- see DROP_KINDS' own comment.

_CONSUMABLES_PATH = os.path.join(os.path.dirname(__file__), "dungeon_consumables.json")
_REQUIRED_CONSUMABLE_FIELDS = {"id", "name", "kind", "flavor", "base_value"}


def _load_consumables(path: str = _CONSUMABLES_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    consumables: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_CONSUMABLE_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_consumables.json: item {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in consumables:
            raise ValueError(f"dungeon_consumables.json: duplicate item id {entry_id!r}")
        if entry["kind"] != "consumable":
            raise ValueError(f"dungeon_consumables.json: item {entry_id!r} has kind {entry['kind']!r}, expected 'consumable'")
        if entry["base_value"] < 0:
            raise ValueError(f"dungeon_consumables.json: item {entry_id!r} base_value must be >= 0")
        # energy_restore is an out-of-combat-only effect (inventory_view.py's UseConsumableButton,
        # via db.use_energy_item) -- a pure energy item has no reason to also carry a combat
        # effects/effect_groups list, so that XOR requirement only applies when energy_restore is
        # absent. A consumable with neither is still rejected -- it would do nothing at all.
        has_energy = "energy_restore" in entry
        if has_energy and entry["energy_restore"] <= 0:
            raise ValueError(f"dungeon_consumables.json: item {entry_id!r} energy_restore must be > 0")
        if "effects" in entry or "effect_groups" in entry:
            _validate_effects_or_groups(entry, f"dungeon_consumables.json: item {entry_id!r}")
        elif not has_energy:
            raise ValueError(
                f"dungeon_consumables.json: item {entry_id!r} must have energy_restore or exactly "
                "one of 'effects'/'effect_groups'"
            )
        consumables[entry_id] = entry
    return consumables


CONSUMABLES = _load_consumables()


def usable_outside_combat(item: dict) -> bool:
    """Whether a consumable can be used via inventory_view.py's UseConsumableButton (outside a
    delve) rather than only mid-combat -- true for an energy_restore item, or one whose plain
    `effects` list (not `effect_groups` -- an alternatives mechanic that doesn't map onto a single
    out-of-combat heal, and no existing consumable uses it for healing anyway) contains a
    heal_fraction entry. The one place this rule lives, so the button-building code never
    duplicates it."""
    if item.get("energy_restore"):
        return True
    return out_of_combat_heal_fraction(item) is not None


def usable_in_combat(item: dict) -> bool:
    """Whether a consumable belongs in a fight's use-item list -- only if it has combat effects.
    An energy_restore-only item (mystery powder, Hot Spring Salts) does nothing mid-fight."""
    return bool(item.get("effects") or item.get("effect_groups"))


def out_of_combat_heal_fraction(item: dict) -> float | None:
    """The flat fraction of max HP an out-of-combat use of `item` restores -- its first plain
    `effects` heal_fraction entry's value (see usable_outside_combat for why effect_groups don't
    count), or None if it has none. Shared by inventory_view.py's UseConsumableButton and a delve's
    between-fights healing (dungeon_view.py's DelveHealItemSelect/PartyHealItemButton), so both
    heal exactly the same amount for the same item."""
    return next((e["value"] for e in item.get("effects", []) if e["type"] == "heal_fraction"), None)

# Loaded here, after EQUIPMENT/MATERIALS/CONSUMABLES: a monster's drops list is cross-validated
# against them (except "housing_item" drops -- see DROP_KINDS' own comment for why that one's
# deferred to quests.validate_monster_drop_housing_items instead).
MONSTERS = _load_monsters()
# EQUIPMENT already loaded (above) with no way to check its own vs_monster_debuff.monster_id
# against MONSTERS yet -- see validate_vs_monster_debuffs' own docstring.
validate_vs_monster_debuffs(EQUIPMENT, MONSTERS)

# DELVES is instantiated down here, after MONSTERS/MATERIALS/CONSUMABLES all exist, even though
# _load_delves/_validate_action (the functions) are defined much earlier alongside the rest of the
# "Delve content" section -- a choice room's action costs can reference any of the three, so the
# call has to wait for whichever loads last.
DELVES = _load_delves()


# --- Recipes -------------------------------------------------------------------------------
# Crafting turns materials (+ optional currency) into an item of any output_kind in
# RECIPE_OUTPUT_KINDS -- see crafting.py for the orchestration and db.craft_item for the atomic
# consumption transaction. Loaded last among the registries above since a recipe's output_id is
# cross-validated against whichever registry its output_kind points into.
#
# "quest_item" is a valid output_kind (quest items and horse cosmetics are craftable the same as
# any equipment/consumable -- this is a general capability of the recipe system, not tied to any
# specific quest item or cosmetic actually having a recipe) but this module can't validate a
# quest_item output_id itself: quests.py imports dungeon.py, so the reverse would be circular.
# That check is deferred to quests.validate_recipe_quest_items, run right after both registries
# are loaded (see the bottom of quests.py) and wired as a save-time extra_validator for the
# "recipes" content type (admin_schemas.py). horse_clothes.py has no such problem -- it doesn't
# import dungeon.py -- so "horse_clothes" is validated directly below, same as equipment/consumable.
# "housing_item" has the exact same problem as "quest_item" (housing.py imports this module, so the
# reverse would be circular too) -- deferred to quests.validate_recipe_housing_items instead, called
# separately from bot.py once housing.py has actually loaded (see that function's own docstring for
# why it can't just be folded into validate_recipe_quest_items's single eager call here).
_RECIPES_PATH = os.path.join(os.path.dirname(__file__), "dungeon_recipes.json")
_REQUIRED_RECIPE_FIELDS = {"id", "name", "output_kind", "output_id", "materials"}
RECIPE_OUTPUT_KINDS = ("equipment", "consumable", "horse_clothes", "quest_item", "housing_item")
# A recipe with a "station" is only craftable at that station, never through !craft. Fixed
# vocabulary, since each station has its own command: "oven" is !bake (or the Bake button on the
# house screen), unlocked by owning a housing item with that same "station".
RECIPE_STATIONS = ("oven",)


def _load_recipes(path: str = _RECIPES_PATH) -> dict[str, dict]:
    # output_kind -> the registry its output_id is checked against here, or None if it has to be
    # checked elsewhere (see "quest_item"/"housing_item" note above).
    output_registries = {
        "equipment": EQUIPMENT, "consumable": CONSUMABLES, "horse_clothes": horse_clothes.HORSE_CLOTHES,
        "quest_item": None, "housing_item": None,
    }
    with open(path) as f:
        raw = json.load(f)
    recipes: dict[str, dict] = {}
    for entry in raw:
        entry_id = entry.get("id", "?")
        missing = _REQUIRED_RECIPE_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"dungeon_recipes.json: recipe {entry_id!r} missing field(s): {sorted(missing)}")
        if entry_id in recipes:
            raise ValueError(f"dungeon_recipes.json: duplicate recipe id {entry_id!r}")
        if entry["output_kind"] not in RECIPE_OUTPUT_KINDS:
            raise ValueError(f"dungeon_recipes.json: recipe {entry_id!r} has unknown output_kind {entry['output_kind']!r}")
        materials = entry["materials"]
        if not materials:
            raise ValueError(f"dungeon_recipes.json: recipe {entry_id!r} has empty materials")
        for material_id, qty in materials.items():
            if material_id not in MATERIALS:
                raise ValueError(f"dungeon_recipes.json: recipe {entry_id!r} references unknown material {material_id!r}")
            if qty <= 0:
                raise ValueError(f"dungeon_recipes.json: recipe {entry_id!r} has non-positive qty for {material_id!r}")
        station = entry.get("station")
        if station is not None and station not in RECIPE_STATIONS:
            raise ValueError(f"dungeon_recipes.json: recipe {entry_id!r} has unknown station {station!r}")
        currency_cost = entry.get("currency_cost", 0)
        if currency_cost < 0:
            raise ValueError(f"dungeon_recipes.json: recipe {entry_id!r} has negative currency_cost")
        registry = output_registries[entry["output_kind"]]
        if registry is not None and entry["output_id"] not in registry:
            raise ValueError(
                f"dungeon_recipes.json: recipe {entry_id!r} output_id {entry['output_id']!r} not found in "
                f"{entry['output_kind'].upper()} registry"
            )
        recipes[entry_id] = entry
    return recipes


RECIPES = _load_recipes()


def find_recipe_by_materials(materials: dict[str, int], station: str | None = None) -> dict | None:
    """The recipe whose `materials` exactly matches `materials` -- same material ids *and*
    quantities, nothing extra, nothing missing. Powers discovery-based crafting (crafting.combine):
    a player picks materials without knowing the recipe first, and this is what tells them
    whether their guess landed on something. Exact-match (not "materials is a superset of the
    recipe's") is what makes two recipes distinguishable purely by quantity, e.g. Smelly Bomb
    (used_thong: 1, droppings: 1) vs. Bulging Tights (used_thong: 1, droppings: 2).

    Only recipes at `station` count (None = plain !craft recipes, the ones with no station)."""
    for recipe in RECIPES.values():
        if recipe["materials"] == materials and recipe.get("station") == station:
            return recipe
    return None


def station_recipes(station: str | None) -> list[dict]:
    """Every recipe craftable at `station` (None = plain !craft recipes)."""
    return [r for r in RECIPES.values() if r.get("station") == station]



def compute_effective_stats(
    character: dict, equipped: dict[str, str], housing_stat_bonuses: dict[str, int] | None = None
) -> dict:
    """A character's stored hp/atk/def/spatk/speed (which already include all permanent level
    growth) plus whatever's currently equipped in each slot, plus (optionally) a {stat: value}
    dict of passive bonuses from placed housing items -- see
    housing.get_house_bonuses(...).get("stat_bonus", {}), the housing analogue of an equipped
    item's own constant_stat_bonuses. `equipped` is {slot: item_id}, e.g. from
    db.get_equipped_items. `housing_stat_bonuses` defaults to none (today's exact behavior) --
    callers that want housing items to count pass one in.

    An equipped item's optional `stat_multiplier` (no authored item currently sets one below 1 --
    every existing constant effect is a flat, always-positive add, with no way to express a
    percentage-of-current-stats reduction that way) is applied last, multiplicatively across all
    five stats, after every flat add above. Composes across multiple such items if more than one
    is ever equipped at once. Floored at 1 per stat rather than letting it reach 0 or go negative --
    roll_damage's DEF_MITIGATION_K/(DEF_MITIGATION_K + defense) divides by zero at defense == -25,
    and 0 damage would break the "a fight can never stall" floor everywhere else relies on."""
    hp, atk, def_ = character["hp"], character["atk"], character["def"]
    spatk, speed = character["spatk"], character["speed"]
    for item_id in equipped.values():
        item = EQUIPMENT.get(item_id)
        if item is None:
            continue  # defensive: an item removed from the JSON after being equipped
        bonuses = constant_stat_bonuses(item)
        hp += bonuses.get("hp", 0)
        atk += bonuses.get("atk", 0)
        def_ += bonuses.get("def", 0)
        spatk += bonuses.get("spatk", 0)
        speed += bonuses.get("speed", 0)
    if housing_stat_bonuses:
        hp += housing_stat_bonuses.get("hp", 0)
        atk += housing_stat_bonuses.get("atk", 0)
        def_ += housing_stat_bonuses.get("def", 0)
        spatk += housing_stat_bonuses.get("spatk", 0)
        speed += housing_stat_bonuses.get("speed", 0)
    for item_id in equipped.values():
        item = EQUIPMENT.get(item_id)
        multiplier = item.get("stat_multiplier") if item else None
        if multiplier is None:
            continue
        hp = max(1, round(hp * multiplier))
        atk = max(1, round(atk * multiplier))
        def_ = max(1, round(def_ * multiplier))
        spatk = max(1, round(spatk * multiplier))
        speed = max(1, round(speed * multiplier))
    return {"hp": hp, "atk": atk, "def": def_, "spatk": spatk, "speed": speed}


# --- Combat ------------------------------------------------------------------------------------
# Deliberately lightweight: one attacker at a time, no persistent status effects beyond what a
# skill's own effects apply for the rest of the fight (see dungeon_view.py's EFFECT_HANDLERS).

DAMAGE_VARIANCE_LOW, DAMAGE_VARIANCE_HIGH = 0.85, 1.15

# Percentage mitigation, not a flat subtraction -- same diminishing-returns shape dodge_chance
# already uses below (defense/(defense+K)). A flat (atk - def) subtraction hard-walls: once def
# reaches atk*multiplier, EVERY hit floors to 1 damage no matter how much further def grows, which
# was both "1 damage is too common" (every multi-hit skill's sub-1.0 multiplier trips this against
# completely ordinary DEF) and "DEF kills ATK" (no chip damage once def catches up) at once. K=25
# tuned against real monster DEF (2-34 across current content) and skill damage_multipliers
# (0.3-3.2) -- big enough that low DEF (early monsters) still barely mitigates, small enough that
# high DEF (bosses) meaningfully cuts damage without approaching a full wall.
DEF_MITIGATION_K = 25


def roll_damage(atk: int, defense: int, multiplier: float = 1.0) -> int:
    """Damage is attacker's ATK (times an optional ability multiplier) reduced by defender's DEF
    via DEF_MITIGATION_K's percentage curve, with +-15% variance, floored at 1 so a fight can never
    stall."""
    mitigation = DEF_MITIGATION_K / (DEF_MITIGATION_K + defense)
    raw = atk * multiplier * mitigation * random.uniform(DAMAGE_VARIANCE_LOW, DAMAGE_VARIANCE_HIGH)
    return max(1, round(raw))


def mirror_monster(monster: dict, players) -> dict:
    """A copy of `monster` scaled to `players` (objects with max_hp/atk/def_/spatk/speed), or
    `monster` itself when it doesn't mirror or there's nobody to mirror. Built against the party's
    best in each department: its HP is `mirror_hits_to_kill` plain hits from the hardest hitter
    (through the monster's own DEF), its ATK and Magic land a plain hit for 1/`mirror_hits_to_die`
    of the tankiest member's HP (through that member's DEF), its DEF is `mirror_def_ratio` x the
    hardest hitter's offense, and its speed is the fastest member's plus `mirror_speed_bonus`.
    Party HP scaling (party_hp_multiplier) still goes on top, at the caller."""
    players = list(players)
    if not monster.get("mirror_hits_to_kill") or not players:
        return monster
    knobs = {**MIRROR_DEFAULTS, **{k: monster[k] for k in MIRROR_DEFAULTS if k in monster}}
    offense = max(max(p.atk, p.spatk) for p in players)
    tank_hp = max(p.max_hp for p in players)
    tank_def = max(p.def_ for p in players)
    fastest = max(p.speed for p in players)

    defense = max(monster["def"], round(offense * knobs["mirror_def_ratio"]))
    hit_on_it = offense * DEF_MITIGATION_K / (DEF_MITIGATION_K + defense)
    hp = max(monster["hp"], round(monster["mirror_hits_to_kill"] * hit_on_it))
    hit_needed = tank_hp / knobs["mirror_hits_to_die"]
    attack = round(hit_needed * (DEF_MITIGATION_K + tank_def) / DEF_MITIGATION_K)
    return {
        **monster,
        "hp": hp,
        "atk": max(monster["atk"], attack),
        "spatk": max(monster["spatk"], attack),
        "def": defense,
        "spd": max(monster["spd"], fastest + knobs["mirror_speed_bonus"]),
    }


# Dodge (damage whiffing entirely against DEF) and Resist (a status effect/debuff failing to stick
# against Magic/spatk) aren't their own stats -- both are a diminishing-returns function of a stat that already exists
# everywhere DEF/spatk do (every class, every monster, every equipped item), so there's nothing new
# to add to CLASSES/SUBCLASSES/CONSTANT_EQUIPMENT_EFFECT_TYPES/the DB schema to get this working for
# players AND monsters at once. Which one applies is decided by what's landing (damage vs. anything
# else aimed at an enemy), not by the skill -- see dungeon_view._defended_dodge_chance ("special"/
# Magic only picks the OFFENSE stat, see roll_damage's own docstring). DODGE_K=250
# is deliberately gentle -- a fresh mage's DEF=2 dodges ~0.8%, a fresh fighter's DEF=6 dodges
# ~2.3%, and even the toughest current monster (z_goolok, DEF=38) only reaches ~13.2% (raised from
# 100 -- see the commit that changed this -- specifically to leave room for tougher monsters down
# the line without the ramp getting steep too early). DODGE_CAP is a hard safety net independent of
# K -- no amount of DEF/Magic stacking (leveling, gear, buffs) can ever push a target above a 50%
# chance to fully avoid an attack.
DODGE_K = 250
DODGE_CAP = 0.5

# Speed adds to dodge/resist too, on top of DEF/Magic -- capped separately (SPEED_DODGE_CAP) from
# the DEF/Magic stacking DODGE_CAP already bounds, so a very fast but only moderately tanky build
# (rogue: base DEF 3, Speed 16, clearly the fastest class) is meaningfully dodgier than its raw
# DEF/Magic alone would suggest, without an outlier-fast monster (z_goolok, Speed 37) also getting
# the full, uncapped benefit of a stat this game already gave it a lot of for turn-order reasons --
# +20 covers every player class's speed range (and most monsters) in full, while still reining in
# that one real outlier.
SPEED_DODGE_WEIGHT = 1.0
SPEED_DODGE_CAP = 20

# Monster-only scale on the dodge/resist curve above (players are unaffected). The shared curve
# made late-game monsters (DEF/Magic 50-60 plus capped Speed) whiff ~20-25% of player hits and
# debuffs, which read as too much; 0.6 brings the Pizza Palace's ~18-22% down to ~11-13% while
# early monsters barely move. Applies before any dodge_buff/resist_buff bonus, which stays flat.
MONSTER_AVOID_MULTIPLIER = 0.6

# A heal_fraction/hot effect's authored "value" is its base, which the caster's SpAtk MULTIPLIES
# (heal_multiplier), capped at HEAL_FRACTION_CAP (1.0 -- a literal full heal). Multiplying rather
# than adding keeps the authored size meaningful: it used to be value + SpAtk x 0.007, which at the
# level cap added +61% to every heal before gear, so a 12% gear proc and a 50% healer spell both
# landed near a full heal. With 0.003, a level-40 healer's 50% heal is ~63% ungeared (SpAtk 87),
# ~77% in the best normal gear (~181), ~90% in typical All In 5 SpAtk gear (~264), and only a
# perfect-roll All In set reaches the cap.
HEAL_SPATK_WEIGHT = 0.003
HEAL_FRACTION_CAP = 1.0


def heal_multiplier(spatk: int) -> float:
    """How much a caster with this (debuff-adjusted) SpAtk scales a heal's authored value."""
    return 1 + max(0, spatk) * HEAL_SPATK_WEIGHT


def dodge_chance(defense: int, speed: int = 0, *, monster: bool = False) -> float:
    """Chance to completely avoid an attack, given the defender's own DEF (Dodge) or Magic/spatk
    (Resist) -- same formula either way, just fed a different stat by the caller -- plus a smaller,
    separately-capped bonus from their Speed (see SPEED_DODGE_WEIGHT/SPEED_DODGE_CAP). `speed`
    defaults to 0 (no bonus) for a caller that only wants the pure DEF/Magic number. `monster`
    scales the result by MONSTER_AVOID_MULTIPLIER."""
    effective = defense + min(SPEED_DODGE_CAP, max(0, speed) * SPEED_DODGE_WEIGHT)
    chance = effective / (effective + DODGE_K)
    if monster:
        chance *= MONSTER_AVOID_MULTIPLIER
    return min(DODGE_CAP, chance)


def roll_loot(monster: dict, loot_mult: float = 1.0) -> int:
    return round(random.randint(monster["loot_min"], monster["loot_max"]) * loot_mult)


def party_hp_multiplier(living_count: int) -> float:
    """A party delve's monster HP scale, vs. living_count party members -- sqrt rather than
    linear so a full party doesn't face a monster with 4x HP just because there are 4 attackers
    (roughly 1.0/1.41/1.73/2.0 for party sizes 1-4). Recomputed fresh at every new monster off
    however many members are still standing at that moment, not the party's original size."""
    return math.sqrt(max(1, living_count))


# A monster group's own optional "party_extra_monster" (see this file's module docstring, the
# "combat" room shape section) only spawns once a party has at least this many LIVING members --
# below this, action economy already favors the party enough on its own (see party_hp_multiplier)
# that adding a whole extra attacker would just reintroduce the overtuned-trio problem the group's
# monster count was cut to fix in the first place.
PARTY_EXTRA_MONSTER_MIN_SIZE = 3


def roll_check(stat_value: int, dc: int) -> tuple[bool, int]:
    """A choice room's skill check -- rolls one of a character's own existing stats (see
    CHECK_STATS) against an author-set difficulty, same +-15% variance as roll_damage rather than
    a hand-set probability, so a check's odds naturally improve as a character's stats grow instead
    of needing to be re-tuned separately. `dc` is a plain number in the stat's own units (e.g. a
    DEF-based check calibrated against typical DEF values), not a 0-1 probability -- the same
    "hand-tune against real stat numbers" approach monster ATK/DEF already use. Returns (success,
    the actual rolled value) -- the roll is exposed so callers can show it in combat-log text."""
    rolled = round(stat_value * random.uniform(DAMAGE_VARIANCE_LOW, DAMAGE_VARIANCE_HIGH))
    return rolled >= dc, rolled


def roll_chance_check(chance: float) -> tuple[bool, float]:
    """A choice room's flat-probability check -- the alternative to roll_check for content where
    the outcome shouldn't depend on any character stat (e.g. buying into someone else's dice
    game). Returns (success, the actual rolled value in [0, 1)) -- same "expose the roll" contract
    as roll_check, for consistent log-line rendering."""
    rolled = random.random()
    return rolled < chance, rolled


DEFAULT_MONSTER_ATTACK_CHANCE = 1.0


def pick_monster_action(monster: dict, ally_count: int = 0) -> dict | None:
    """A monster's turn: weighted-random between its plain attack (weight = its own
    attack_chance, defaulting to DEFAULT_MONSTER_ATTACK_CHANCE) and each entry in its optional
    "skills" list (weight = that skill's own chance). Returns None for a plain attack, or the
    chosen skill dict. No mana/cooldown -- a monster can reuse the same skill as often as it
    randomly comes up (see admin_schemas.py's "skills" field hint on the monsters content type).

    `ally_count` is how many OTHER monsters are still alive alongside this one in the same fight
    (0 once it's the last one standing) -- any skill flagged "requires_allies" is dropped from the
    running entirely (not just weighted to 0) once ally_count hits 0, e.g. a boss whose rally cry
    only makes sense with a crew left to rally."""
    skills = [s for s in monster.get("skills", []) if ally_count > 0 or not s.get("requires_allies")]
    if not skills:
        return None
    weights = [monster.get("attack_chance", DEFAULT_MONSTER_ATTACK_CHANCE)] + [s["chance"] for s in skills]
    if sum(weights) <= 0:
        return None
    return random.choices([None, *skills], weights=weights, k=1)[0]


# --- Turn order (Speed) --------------------------------------------------------------------
# Final Fantasy X's actual Conditional Turn-Based (CTB) system, not a real-time ATB gauge --
# nothing fills while a player is deciding their move. Every combatant has a persistent "turn
# clock" (dungeon_view.py's MonsterInstance/DelveSession/PartyMember, reset to 0 at the same point
# Chips/used_item_effects already reset -- fight start); after acting, ONLY that combatant's own
# clock advances, by an amount inversely proportional to their own Speed (faster = smaller
# advance = comes back around sooner). "Whose turn is it" and "what are the next N turns" are the
# exact same computation (preview_next_turns with count=1 vs. count=8-10) -- there is deliberately
# only one function that decides turn order, not a separate "current turn" pointer that could
# drift out of sync with a "preview" list computed some other way.

BASE_TURN_INTERVAL = 1000  # arbitrary scale -- only relative intervals between combatants matter


def turn_interval(speed: int) -> float:
    """How much a combatant's own turn_clock advances after they act -- higher speed means a
    smaller interval, so their clock crosses back below everyone else's sooner and they're picked
    again more often. Always computed fresh from a combatant's CURRENT speed (never cached) --
    see preview_next_turns."""
    return BASE_TURN_INTERVAL / max(1, speed)


def preview_next_turns(combatants: list[dict], count: int) -> list[str]:
    """The next `count` combatant ids to act, in order -- pure and non-mutating (simulates forward
    on a local copy of each combatant's clock, never touches the real state a caller passed in).
    `combatants` is every currently-LIVING combatant as `{"id": ..., "speed": ..., "clock": ...}`
    (already-effective speed, i.e. base minus any speed_debuff -- this function has no opinion on
    where that number came from). Calling with count=1 answers "whose turn is it right now"; the
    same call with a larger count is the card-strip preview -- same function, so the two can never
    disagree with each other. A combatant can appear more than once in the result if they're fast
    enough to act again before someone else's clock catches up -- expected, not a bug (this is
    exactly what "a fast unit gets more turns" looks like). Ties break on higher speed, then stable
    input order -- every fight starts with every combatant's clock at 0 (see
    dungeon_view.py's reset points), so a naive "first in the list wins" tie-break would make the
    very first turn of every fight ignore speed entirely (whoever happened to be built into the
    combatants list first would always go first) -- exactly the "fast monster ambushes a slow
    player" case this system exists to produce, so ties can't be allowed to silently ignore speed."""
    clocks = {c["id"]: c["clock"] for c in combatants}
    speeds = {c["id"]: c["speed"] for c in combatants}
    intervals = {c["id"]: turn_interval(c["speed"]) for c in combatants}
    order = []
    for _ in range(count):
        next_id = min(clocks, key=lambda cid: (clocks[cid], -speeds[cid]))
        order.append(next_id)
        clocks[next_id] += intervals[next_id]
    return order


# --- Party threat (which member a monster attacks) -----------------------------------------
# Party-only: solo has one player, so a monster always attacks them directly, no selection needed.
# Each monster tracks its OWN threat per party member (dungeon_view.MonsterInstance.threat, a
# {user_id: threat} dict) rather than one shared pool, so an arbitrary number of monsters can each
# independently be most annoyed at a different member. Damage dealt to a monster raises the
# attacker's threat against THAT monster (THREAT_PER_DAMAGE, applied in dungeon_view.py right where
# damage lands) -- taunt/lower_threat (EFFECT_PARAM_SCHEMAS below) are how a player counteracts
# that pull, RPG-style.
THREAT_PER_DAMAGE = 1.0  # 1:1 baseline -- the one knob to retune the whole system's balance
THREAT_FLOOR = 0.01  # correctness floor for pick_target_by_threat's weights (random.choices needs
# a positive weight) -- NOT a balance lever, real damage/taunt values dwarf it at any level range.


def pick_target_by_threat(candidates: list[dict]) -> int:
    """Weighted-random pick among `candidates` (`[{"id": ..., "threat": ...}]`, one entry per
    living party member) by relative threat against ONE specific monster -- mirrors
    preview_next_turns' own "dungeon_view builds plain dicts, dungeon.py does the pure math" split.
    Read fresh every time a monster's turn comes up (never cached), so a taunt/lower_threat used
    mid-fight changes who that monster goes after starting on its very next turn."""
    weights = [max(THREAT_FLOOR, c["threat"]) for c in candidates]
    return random.choices(candidates, weights=weights, k=1)[0]["id"]


# --- Monster/equipment stat generation & level estimation ------------------------------------
# RECONSTRUCTION NOTE: this whole section (MONSTER_ARCHETYPES, generate_monster_stats,
# generate_item_constant_effects, estimate_monster_level, estimate_item_level, estimate_group_level)
# was rebuilt from scratch after this file was accidentally truncated -- the original formulas
# were not recovered, only their call sites/contracts (admin_server.py's "Generate stats for
# level" tooling and the delve room editor's level-range display). Confirmed with the author:
# tank/balanced/glass_cannon is the right archetype set but the exact weightings weren't
# remembered, and the item stat-bonus formula was always just "generated to be balanced" rather
# than tied to any specific original numbers -- so both are a fresh reasonable pass, not a
# recovery of prior tuning. Both estimate_* functions are the algebraic inverse of their
# matching generate_* function, so a freshly generated entry round-trips back to the same level.

# `speed` weights are multiplicative (against _monster_speed_budget, itself a plain scalar, not
# something split off a shared budget like spatk is) rather than the 0-1 fractional split the
# other stats use -- 1.0 is "the balanced archetype's own baseline," tank sits below it (heavy,
# slow) and glass_cannon above it (a striker archetype), same "roughly half above/below center"
# spread the other archetype columns already use.
MONSTER_ARCHETYPES = {
    "tank": {"hp": 0.55, "atk": 0.20, "def": 0.25, "spatk": 0.3, "speed": 0.7},
    "balanced": {"hp": 0.45, "atk": 0.30, "def": 0.25, "spatk": 0.5, "speed": 1.0},
    "glass_cannon": {"hp": 0.30, "atk": 0.55, "def": 0.15, "spatk": 0.7, "speed": 1.3},
}


def _monster_power_budget(level: int) -> float:
    """The single level-scaled "power" scalar generate_monster_stats/estimate_monster_level both
    key off, split into hp/atk/def by whichever of those two functions is using it (see their own
    docstrings for the current atk/def weighting -- DEF's weight is roughly half of ATK's now that
    roll_damage mitigates DEF as a percentage rather than a flat subtraction, an approximation
    that's no longer an exact 1:1 the way it was under the old flat-subtraction formula, so it's
    not restated here as a fixed "hp + Watk*atk + Wdef*def" identity)."""
    return 35 + 8 * level


def _monster_special_budget(level: int) -> float:
    """spatk's own scalar, deliberately independent of _monster_power_budget rather than folded
    into it -- every one of the 16 real monsters was backfilled with spatk=atk (see
    dungeon_monsters.json), so combining the budgets would silently double
    estimate_monster_level's "≈ balanced for level X" hint for every one of them the moment this
    shipped, even though their actual hp/atk/def/intended_level never changed. Kept at a similar
    scale to _monster_power_budget on purpose (no /2 split needed -- spatk isn't 2x-weighted the
    way atk/def are here, there's no existing convention this needs to match)."""
    return 15 + 4 * level


def _monster_speed_budget(level: int) -> float:
    """speed's own scalar, independent of the other two budgets for the same reason
    _monster_special_budget is -- keeps generate_monster_stats' speed output in roughly the same
    numeric range as a player build's own speed (CLASSES/SUBCLASSES, currently 6-16) rather than
    scaling off hp/atk/def's much larger numbers."""
    return 10 + 0.4 * level


def generate_monster_stats(level: int, archetype: dict | None = None) -> dict:
    """hp/atk/def/spatk/speed for a monster meant to feel "right" at `level`, split by
    `archetype`'s weights (defaults to balanced -- see MONSTER_ARCHETYPES). ATK stays 2 budget
    units per stat point (its marginal effect on roll_damage's output is still a clean linear
    scale-up); DEF costs only 1 (its marginal effect on damage TAKEN is now a diminishing curve
    that depends on the attacker's own ATK, so there's no longer a single "correct" ratio -- 1 is a
    reasonable approximation at this game's typical mid-tier matchups, not a precise inverse).
    Doesn't touch intended_level itself; callers (admin_server.py's _apply_generate_level) set that
    alongside this."""
    archetype = archetype or MONSTER_ARCHETYPES["balanced"]
    budget = _monster_power_budget(level)
    special_budget = _monster_special_budget(level)
    speed_budget = _monster_speed_budget(level)
    return {
        "hp": max(1, round(budget * archetype["hp"])),
        "atk": max(1, round(budget * archetype["atk"] / 2)),
        "def": max(1, round(budget * archetype["def"])),
        "spatk": max(1, round(special_budget * archetype["spatk"])),
        "spd": max(1, round(speed_budget * archetype["speed"])),
    }


def estimate_monster_level(monster: dict) -> float:
    """Inverse of generate_monster_stats/_monster_power_budget -- a monster's hp/atk/def read back
    as "the level this would have been generated for", regardless of archetype (the split cancels
    out since power_budget sums all three back into one scalar). DEF's weight matches
    generate_monster_stats' own 1x (vs ATK's 2x) -- see that function's docstring for why that's an
    approximation rather than an exact inverse. Deliberately excludes spatk AND speed from this
    formula, same reason _monster_special_budget's docstring already gives for spatk --
    every real monster has speed backfilled as a function of atk/def (see dungeon_monsters.json),
    so folding it in here would double-count and inflate this estimate for every one of them
    despite hp/atk/def/intended_level never having changed. Used as intended_level's fallback
    wherever a monster predates that field, or has it unset."""
    budget = monster["hp"] + 2 * monster["atk"] + monster["def"]
    return max(1.0, (budget - 35) / 8)


def estimate_group_level(monsters: list[dict]) -> float:
    """A combat room's overall difficulty across however many monsters spawn together in one
    group -- sums each monster's own power budget rather than averaging their levels (a group of
    three shouldn't read as "easy" just because each one is individually low-level) before
    converting back to a level-equivalent number. Returns 0 for an empty group -- callers (the
    delve flowchart editor's room summary) filter that out of a displayed range rather than
    treating it as a real level 0."""
    if not monsters:
        return 0.0
    total_budget = sum(m["hp"] + 2 * m["atk"] + m["def"] for m in monsters)
    return max(1.0, (total_budget - 35) / 8)


_EQUIPMENT_SLOT_WEIGHTS = {
    # weapon stays physical-only for spatk (no sword/staff sub-type to hang a magic lean off of),
    # but picks up a small speed share -- a "quick blade" trope -- shaved off atk to keep summing
    # to 1.0.
    "weapon": {"hp": 0.0, "atk": 0.7, "def": 0.2, "spatk": 0.0, "speed": 0.1},
    # armor's old spdef share was dropped along with the stat itself (not folded into def) -- this
    # now sums to 0.8, not 1.0, so armor generates slightly less total power per level than weapon/
    # trinket until/unless a separate rebalance pass reallocates the freed-up share.
    "armor": {"hp": 0.35, "atk": 0.0, "def": 0.35, "spatk": 0.0, "speed": 0.1},
    # trinkets are already omni-stat in real content -- even split across the remaining five stats.
    # Same "sums to <1.0 now, not rebalanced" story as armor above.
    "trinket": {"hp": 0.17, "atk": 0.17, "def": 0.17, "spatk": 0.17, "speed": 0.15},
}


def _item_power_budget(level: int) -> float:
    """The level-scaled power scalar for one piece of gear, split into hp/atk/def/spatk/speed by
    generate_item_constant_effects' own divisors (see that function's docstring for the current
    atk/def/spatk weighting) -- scaled way down from _monster_power_budget since a piece of gear
    is one small increment on top of a whole character's own stats, not a whole combatant's total.
    Unlike the monster case, spatk/speed fold into this SAME budget rather than getting an
    independent one -- necessary, not just simpler: no equipment gets backfilled with spatk/speed
    (existing gear just omits the keys, worth 0 here), so a stat total
    summed over whatever's in constant_stat_bonuses stays correct for old gear, and a fresh item at
    a given level isn't handed extra "free" power an old item of the same level never had a chance
    to also carry."""
    return 1.5 * level


# type -> stat this budget-weight key feeds into an effect for -- the inverse of dungeon.py's own
# _CONSTANT_EFFECT_STAT mapping near constant_stat_bonuses.
_STAT_TO_CONSTANT_EFFECT_TYPE = {
    "hp": "hp_buff", "atk": "atk_buff", "def": "def_buff", "spatk": "spatk_buff", "speed": "speed_buff",
}


def generate_item_constant_effects(level: int, slot: str, rarity: str = "common") -> list[dict]:
    """Constant-trigger effects for a piece of gear meant to feel "right" at `level` in `slot` and
    `rarity` -- weapon leans almost entirely ATK, armor splits HP/DEF, trinket is even across all
    five (see _EQUIPMENT_SLOT_WEIGHTS), then the whole budget is scaled by RARITY_STAT_MULTIPLIERS
    so a higher tier is authored to meaningfully outclass a lower one at the same level. ATK/Magic
    stay 2 budget units per point (roll_damage scales linearly with the attacker's own stat); DEF
    costs only 1 -- its marginal effect on damage TAKEN is now a diminishing curve depending on the
    attacker's ATK/Magic (see roll_damage/DEF_MITIGATION_K), so there's no single "correct" ratio
    anymore, and 1 is a reasonable approximation rather than a precise inverse. A weight of exactly
    0 omits that stat entirely rather than writing a 0-value effect, matching how real equipment
    entries only list the stats they actually touch. Renamed from the pre-effects-system
    generate_item_stat_bonuses now that the return shape is an effects list, not a flat
    stat_bonuses dict -- stays scoped to constant-only, on_use/on_hit effects are always
    hand-authored, never auto-rolled."""
    weights = _EQUIPMENT_SLOT_WEIGHTS.get(slot, _EQUIPMENT_SLOT_WEIGHTS["trinket"])
    budget = _item_power_budget(level) * RARITY_STAT_MULTIPLIERS.get(rarity, 1.0)
    divisors = {"hp": 1, "atk": 2, "def": 1, "spatk": 2, "speed": 2}
    effects = []
    for stat, weight in weights.items():
        if weight:
            value = max(1, round(budget * weight / divisors[stat]))
            effects.append({"type": _STAT_TO_CONSTANT_EFFECT_TYPE[stat], "trigger": "constant", "value": value})
    return effects


def estimate_item_level(item: dict) -> float:
    """Inverse of generate_item_constant_effects/_item_power_budget -- divides back out the same
    rarity multiplier generation scaled up by, so a legendary item's stats read as "balanced for
    level X" against the actual level it was generated for, not an inflated one just because
    rarity made its raw numbers bigger. DEF's 1x weight matches generate_item_constant_effects'
    own divisors (vs ATK/Magic/speed's 2x) -- see that function's docstring for why that's an
    approximation rather than an exact inverse."""
    bonuses = constant_stat_bonuses(item)
    budget = (
        bonuses.get("hp", 0) + 2 * bonuses.get("atk", 0) + bonuses.get("def", 0)
        + 2 * bonuses.get("spatk", 0) + 2 * bonuses.get("speed", 0)
    )
    rarity_mult = RARITY_STAT_MULTIPLIERS.get(item.get("rarity"), 1.0)
    return max(1.0, budget / 1.5 / rarity_mult)


# --- Delve drafts ----------------------------------------------------------------------------
# RECONSTRUCTION NOTE: rebuilt from scratch after this file was accidentally truncated, from
# admin_server.py's call sites/docstrings (delve_autosave_view, delve_publish_view, edit_view,
# list_view) -- those describe the contract in detail (a draft is a full delve-entry dict, keyed
# by id, autosaved with no validation gate; Publish is the only place a broken delve is ever
# rejected outright) even though the original implementation here wasn't recovered. The actual
# draft data (dungeon_delve_drafts.json) was never touched and is untouched by this rebuild.

_DELVE_DRAFTS_PATH = os.path.join(os.path.dirname(__file__), "dungeon_delve_drafts.json")


def load_delve_drafts() -> dict[str, dict]:
    if not os.path.exists(_DELVE_DRAFTS_PATH):
        return {}
    with open(_DELVE_DRAFTS_PATH) as f:
        return json.load(f)


def _write_delve_drafts(drafts: dict[str, dict]) -> None:
    with open(_DELVE_DRAFTS_PATH, "w") as f:
        json.dump(drafts, f, indent=2)


def save_delve_draft(entry: dict) -> None:
    drafts = load_delve_drafts()
    drafts[entry["id"]] = entry
    _write_delve_drafts(drafts)


def delete_delve_draft(item_id: str) -> None:
    """No-op if item_id isn't actually a draft -- callers (admin_server.py's delve_autosave_view/
    delve_publish_view) call this speculatively during id-rename/publish cleanup without checking
    existence first."""
    drafts = load_delve_drafts()
    if item_id in drafts:
        del drafts[item_id]
        _write_delve_drafts(drafts)


def check_delve_problems(entry: dict, other_ids: set[str]) -> list[dict]:
    """Non-raising sibling of _load_delves' per-entry validation -- same rules, but collects every
    problem found (instead of raising on the first) as {"room_id", "action_index", "message"}
    dicts so the flowchart editor can highlight every broken room/action at once rather than
    forcing one-fix-at-a-time. room_id/action_index are None for a delve-level problem (e.g. a
    duplicate id against `other_ids` -- the currently-published delves this entry isn't itself).
    Used for a draft that's allowed to be in an arbitrarily broken mid-edit state, so unlike
    _load_delves this never raises -- an empty return means "would pass Publish"."""
    problems: list[dict] = []

    def add(message: str, room_id: str | None = None, action_index: int | None = None):
        problems.append({"room_id": room_id, "action_index": action_index, "message": message})

    entry_id = entry.get("id", "")
    if entry_id and entry_id in other_ids:
        add(f"id {entry_id!r} is already used by another delve")
    missing = _REQUIRED_DELVE_FIELDS - entry.keys()
    if missing:
        add(f"missing field(s): {sorted(missing)}")

    rooms = entry.get("rooms") or []
    if not rooms:
        add("has no rooms")
        return problems

    room_ids: set[str] = set()
    for room in rooms:
        room_id = room.get("id")
        if not room_id:
            add("a room has no id")
            continue
        if room_id in room_ids:
            add(f"duplicate room id {room_id!r}", room_id=room_id)
        room_ids.add(room_id)
        room_type = room.get("type")
        if room_type not in ROOM_TYPES:
            add(f"unknown room type {room_type!r}", room_id=room_id)
            continue
        required = _REQUIRED_ROOM_FIELDS_BY_TYPE[room_type]
        missing_room = required - room.keys()
        if missing_room:
            add(f"missing field(s): {sorted(missing_room)}", room_id=room_id)
        if room_type == "combat":
            for group in room.get("monster_groups") or []:
                for monster_id in (group.get("monsters") or []) if isinstance(group, dict) else []:
                    if monster_id not in MONSTERS:
                        add(f"references unknown monster {monster_id!r}", room_id=room_id)
        else:
            if not room.get("prompt"):
                add("choice room has no prompt", room_id=room_id)
            actions = room.get("actions") or []
            if not actions:
                add("choice room has no actions", room_id=room_id)
            for i, action in enumerate(actions):
                try:
                    _validate_action(action, "action")
                except ValueError as e:
                    add(str(e), room_id=room_id, action_index=i)

    start_room = entry.get("start_room")
    if start_room and start_room not in room_ids:
        add(f"start_room {start_room!r} is not a room here")
    boss_room = entry.get("boss_room")
    if boss_room:
        boss = next((r for r in rooms if r.get("id") == boss_room), None)
        if boss is None or boss.get("type") != "combat":
            add(f"boss_room {boss_room!r} must be a combat room here")

    for room in rooms:
        room_id = room.get("id")
        if not room_id or room.get("type") != "combat":
            continue
        next_room = room.get("next")
        if next_room is not None and next_room not in room_ids:
            add(f"next {next_room!r} is not a room here", room_id=room_id)

    return problems
