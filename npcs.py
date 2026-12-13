"""Registry of NPCs -- id, display name, which room they're in, optional portrait sprite, static
greeting, and an optional achievement granted (idempotently) the first time they're talked to.
Mirrors quests.py's own loader shape (achievements.py's ACHIEVEMENTS, dungeon.py's EQUIPMENT
registry).

This module deliberately knows nothing about quests -- an NPC is just "someone with a face, a
room, and a default thing to say." Whatever quests.py quest is currently active with a given NPC
(if any) is what actually decides what dialogue shows on any given click (see
npc_view.TalkToNpcButton); greet_message is only ever the fallback for "no quest is active with
them right now."

"room" is what makes NPC placement data instead of a per-hub Python decision -- every hub's view
loops over quests.npcs_present_in_room(room_id) uniformly rather than hardcoding which NPC ids it
adds a button for. An NPC's optional "visible_trigger" (same condition vocabulary as a quest's own
triggers -- quests.TRIGGER_SCHEMAS) additionally gates whether they're currently present at all
(e.g. the Greasy Princess only after mondor_goblin_chieftain is complete) -- absent means always
present in their room. An optional "hidden_trigger" is the reverse: while it holds, the NPC is gone
even if visible_trigger holds. Together they express "A and not B" without a compound trigger
type (the admin panel's trigger rows are flat). This module can't validate visible_trigger's contents itself (that needs
quests.TRIGGER_SCHEMAS/_validate_trigger, and quests.py already imports this module -- the reverse
would be circular), so quests.py cross-validates every NPC's visible_trigger right after loading
both registries; see the bottom of quests.py.

An NPC's optional "shop" is a non-empty list of {kind, item_id, price} -- any item any registry
recognizes (dungeon.EQUIPMENT/MATERIALS/CONSUMABLES, horse_clothes.HORSE_CLOTHES, a
quests.QUEST_ITEMS one, or a housing.HOUSING_ITEMS one) can be sold, told
apart by "kind" rather than inferred from item_id the way inventory_view.py has to for a held
item, since a shop entry needs to be unambiguous before the item is ever owned. Presence of a
non-empty list is what makes npc_view.ShopButton show a store icon for this NPC -- there's no
separate on/off flag. This module can validate the dungeon-backed kinds itself (dungeon.py doesn't
import this module, so that direction isn't circular) but not "quest_item" or "housing_item" (same
circularity as visible_trigger above -- quests.py cross-validates "quest_item" entries right
alongside visible_trigger at the bottom of quests.py; "housing_item" entries are cross-validated
separately, by quests.validate_shop_housing_items, called once housing.py has actually loaded --
see that function's own docstring for why it can't just join the quest_item check).
"""

import json
import os

import achievements
import dungeon
import horse_clothes

_NPCS_PATH = os.path.join(os.path.dirname(__file__), "npcs.json")
_REQUIRED_NPC_FIELDS = {"id", "name", "room", "greet_message"}
_REQUIRED_SHOP_ENTRY_FIELDS = {"kind", "item_id", "price"}
# "quest_item"/"housing_item" map to None -- their item_ids can't be checked here (neither
# quests.py nor housing.py is importable from this module; see module docstring), so they're
# cross-validated elsewhere instead (see quests.validate_shop_housing_items for "housing_item").
#
# Values are zero-arg getters, not the registries themselves -- admin_server.py's hot-reload does
# `setattr(dungeon, "MATERIALS", new_registry)` on a content save, which *rebinds* the module
# attribute rather than mutating the existing dict in place. A plain `dungeon.MATERIALS` captured
# here at this module's own import time would keep pointing at that original object forever,
# silently going stale the moment a materials.json edit landed through the admin panel with no
# restart -- exactly the shape of bug that made a shop entry reject a real, just-added material.
# A lambda re-reads the live attribute on every call instead.
SHOP_KINDS = {
    "equipment": lambda: dungeon.EQUIPMENT,
    "material": lambda: dungeon.MATERIALS,
    "consumable": lambda: dungeon.CONSUMABLES,
    "quest_item": None,
    "horse_clothes": lambda: horse_clothes.HORSE_CLOTHES,
    "housing_item": None,
}


def _load_npcs(path: str = _NPCS_PATH) -> dict[str, dict]:
    with open(path) as f:
        raw = json.load(f)
    npcs_by_id: dict[str, dict] = {}
    achievement_kinds = {a["kind"] for a in achievements.ACHIEVEMENTS}
    for entry in raw:
        npc_id = entry.get("id", "?")
        missing = _REQUIRED_NPC_FIELDS - entry.keys()
        if missing:
            raise ValueError(f"npcs.json: npc {npc_id!r} missing field(s): {sorted(missing)}")
        if npc_id in npcs_by_id:
            raise ValueError(f"npcs.json: duplicate npc id {npc_id!r}")
        greet_achievement = entry.get("greet_achievement")
        if greet_achievement and greet_achievement not in achievement_kinds:
            raise ValueError(f"npcs.json: npc {npc_id!r} has unknown greet_achievement {greet_achievement!r}")
        for trigger_field in ("visible_trigger", "hidden_trigger"):
            trigger = entry.get(trigger_field)
            if trigger is not None and not (isinstance(trigger, dict) and "type" in trigger):
                raise ValueError(f"npcs.json: npc {npc_id!r} has a malformed {trigger_field}")
        shop = entry.get("shop")
        if shop is not None:
            if not isinstance(shop, list) or not shop:
                raise ValueError(f"npcs.json: npc {npc_id!r} has an empty or malformed shop")
            for i, shop_entry in enumerate(shop):
                if not isinstance(shop_entry, dict) or _REQUIRED_SHOP_ENTRY_FIELDS - shop_entry.keys():
                    raise ValueError(f"npcs.json: npc {npc_id!r} shop entry {i} missing field(s)")
                kind = shop_entry["kind"]
                if kind not in SHOP_KINDS:
                    raise ValueError(f"npcs.json: npc {npc_id!r} shop entry {i} has unknown kind {kind!r}")
                if not isinstance(shop_entry["price"], int) or shop_entry["price"] <= 0:
                    raise ValueError(f"npcs.json: npc {npc_id!r} shop entry {i} price must be a positive integer")
                registry_getter = SHOP_KINDS[kind]
                if registry_getter is not None and shop_entry["item_id"] not in registry_getter():
                    raise ValueError(
                        f"npcs.json: npc {npc_id!r} shop entry {i} item_id {shop_entry['item_id']!r} "
                        f"not in dungeon's {kind!r} registry"
                    )
        _validate_poker_fields(npc_id, entry)
        npcs_by_id[npc_id] = entry
    return npcs_by_id


# Hold'em bot personality (holdem_view.py picks random bots from NPCs with poker_bot true; poker_ai.py reads the
# numbers). Every field is optional -- poker_ai.Personality supplies defaults. poker_trigger is
# cross-validated in quests.py, same circularity as visible_trigger.
POKER_TRAITS = ("poker_tightness", "poker_aggression", "poker_bluff", "poker_allin_rate", "poker_chatter")
# Each is a text block, one line per line; a bot says a random one when it does that thing.
POKER_LINE_KINDS = ("sit", "fold", "check", "call", "raise", "allin", "win", "lose")


def _validate_poker_fields(npc_id: str, entry: dict):
    for trait in POKER_TRAITS:
        value = entry.get(trait)
        if value is not None and not (isinstance(value, (int, float)) and 0 <= value <= 1):
            raise ValueError(f"npcs.json: npc {npc_id!r} {trait} must be a number from 0 to 1")
    for kind in POKER_LINE_KINDS:
        value = entry.get(f"poker_lines_{kind}")
        if value is not None and not isinstance(value, str):
            raise ValueError(f"npcs.json: npc {npc_id!r} poker_lines_{kind} must be text")
    scale = entry.get("poker_sprite_scale")
    if scale is not None and not (isinstance(scale, (int, float)) and 0 < scale <= 2):
        raise ValueError(f"npcs.json: npc {npc_id!r} poker_sprite_scale must be a number above 0, up to 2")
    trigger = entry.get("poker_trigger")
    if trigger is not None and not (isinstance(trigger, dict) and "type" in trigger):
        raise ValueError(f"npcs.json: npc {npc_id!r} has a malformed poker_trigger")


def poker_lines(npc: dict, kind: str) -> list[str]:
    return [line.strip() for line in npc.get(f"poker_lines_{kind}", "").splitlines() if line.strip()]


def poker_bots() -> list[dict]:
    """Every NPC that can sit at a Hold'em table, in npcs.json order."""
    return [npc for npc in NPCS.values() if npc.get("poker_bot")]


NPCS = _load_npcs()
