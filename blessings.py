"""The Front's war kit -- pure rules, no Discord (bot.py's !bless is the command). The mirror of
necromancy's spells: content is front_blessings.json (admin panel: "Front Blessings"), Front members
(covenants.FRONT) spend Sugar Cubes on one, and the next war they fight, attacking or defending,
spends every prepared blessing. Where spells lean on offense and sacrifice, blessings lean on
holding the line: HP, Spirit, blunting the enemy's charge, sparing your horses their injuries, and
warding your stable against raids.

Each entry: {id, name, emoji, description, cost, cooldown_hours} plus optional
  grace           -- added to the caster's Grace every cast (a deed, so prayer's cap doesn't apply)
  grace_required  -- the caster needs at least this much Grace to cast it
  war effects     -- WAR_FIELDS, a subset of war.SPELL_EFFECTS, summed with any spells and capped there
  spare_injuries  -- 1: your horses knocked out in that war aren't injured
  raid_ward_pct + ward_hours -- a ward instead of a war blessing: takes effect the moment it's cast,
                    every !raid job against you (but Rescue and Liberate, which only ever take back a
                    stolen horse) loses this many % for ward_hours. Doesn't use a prepared slot.

Sugar Cubes (SUGAR_ITEM, a quest item) come from Front members' prayers (SUGAR_PER_PRAYER) and from
Liberating (SUGAR_PER_LIBERATE). All state is flags on the caster, no new table.
"""

import json
import os

import necromancy
import quests
import war

_PATH = os.path.join(os.path.dirname(__file__), "front_blessings.json")
_REQUIRED = {"id", "name", "emoji", "description", "cost", "cooldown_hours"}

SUGAR_ITEM = "sugar_cube"
SUGAR_PER_PRAYER = 1
SUGAR_PER_LIBERATE = 3

# Defensive, by design: the Dark Arts fields (rot, feast, harvest) stay necromancy's.
WAR_FIELDS = ("charge_pct", "hp_pct", "spirit", "enemy_charge_pct", "enemy_spirit")
SPARE_FIELD = "spare_injuries"
WARD_FIELD = "raid_ward_pct"
WARD_HOURS_FIELD = "ward_hours"
RAID_WARD_CAP = 25
_UNSIGNED = ("cooldown_hours", "grace", "grace_required", SPARE_FIELD, WARD_FIELD, WARD_HOURS_FIELD)

PREPARED_SECONDS = necromancy.PREPARED_SECONDS
MAX_PREPARED = necromancy.MAX_PREPARED
WARD_UNTIL_FLAG = "front:ward_until"  # on the warded player's row: unix time the ward ends
WARD_PCT_FLAG = "front:ward_pct"
# Ops a ward can't touch: getting back a horse that was stolen is never made harder.
UNWARDED_OPS = frozenset({"rescue", "liberate"})


def prepared_flag(blessing_id: str) -> str:
    """On the caster's row: unix time this prepared blessing fades at (0 = not prepared)."""
    return f"front:prepared:{blessing_id}"


def cast_last_flag(blessing_id: str) -> str:
    return f"front:cast:{blessing_id}:last"


def is_ward(blessing: dict) -> bool:
    return bool(blessing.get(WARD_FIELD))


def _load(path: str = _PATH) -> dict[str, dict]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    out: dict[str, dict] = {}
    for entry in raw:
        bid = entry.get("id", "?")
        context = f"front_blessings.json: blessing {bid!r}"
        missing = _REQUIRED - entry.keys()
        if missing:
            raise ValueError(f"{context} missing field(s): {sorted(missing)}")
        if bid in out:
            raise ValueError(f"front_blessings.json: duplicate blessing id {bid!r}")
        if not isinstance(entry["cost"], int) or entry["cost"] < 1:
            raise ValueError(f"{context} cost must be an integer >= 1")
        for key in _UNSIGNED:
            value = entry.get(key)
            if value is not None and (not isinstance(value, int) or value < 0):
                raise ValueError(f"{context} {key} must be an integer >= 0")
        for key in WAR_FIELDS:
            value = entry.get(key)
            if value is not None and not isinstance(value, int):
                raise ValueError(f"{context} {key} must be an integer")
        war_boons = [entry.get(k) for k in WAR_FIELDS] + [entry.get(SPARE_FIELD)]
        if is_ward(entry):
            if not entry.get(WARD_HOURS_FIELD):
                raise ValueError(f"{context} has a raid ward but no ward_hours")
            if entry[WARD_FIELD] > RAID_WARD_CAP:
                raise ValueError(f"{context} raid_ward_pct can't be over {RAID_WARD_CAP}")
            if any(war_boons):
                raise ValueError(f"{context} is a ward, which takes effect right away: it can't also have war effects")
        elif not any(v and v > 0 for v in war_boons):
            raise ValueError(f"{context} does nothing for its caster: give it a positive war effect or a raid ward")
        out[bid] = entry
    return out


BLESSINGS = _load()


def validate_sugar_item(quest_items: dict[str, dict] | None = None):
    """The Sugar Cube quest item must exist -- prayers and Liberate grant it by id. Run at import
    and on every admin-panel quest-item save."""
    registry = quests.QUEST_ITEMS if quest_items is None else quest_items
    if SUGAR_ITEM not in registry:
        raise ValueError(f"quest_items.json: the Front needs quest item {SUGAR_ITEM!r}")


validate_sugar_item()


def prepared_keys() -> list[str]:
    return [prepared_flag(bid) for bid in BLESSINGS]


def prepared_blessings(flags: dict[str, int], now: int) -> list[dict]:
    """Every war blessing still prepared in `flags` (db.get_flags over prepared_keys())."""
    return [b for bid, b in BLESSINGS.items() if not is_ward(b) and flags.get(prepared_flag(bid), 0) > now]


def combined_effects(prepared: list[dict]) -> dict[str, float]:
    total: dict[str, float] = {}
    for b in prepared:
        for key in WAR_FIELDS:
            if b.get(key):
                total[key] = total.get(key, 0.0) + b[key]
    return total


def merge_effects(*effects: dict[str, float]) -> dict[str, float]:
    """Spells' and blessings' effects for one side, summed -- war.apply_spell_effects caps the total."""
    total: dict[str, float] = {}
    for e in effects:
        for key, value in e.items():
            total[key] = total.get(key, 0.0) + value
    return total


def spares_injuries(prepared: list[dict]) -> bool:
    return any(b.get(SPARE_FIELD) for b in prepared)


def ward_penalty(op_id: str, flags: dict[str, int], now: int) -> float:
    """How much a target's ward takes off a job's odds (a fraction), from their WARD_* flags."""
    if op_id in UNWARDED_OPS or flags.get(WARD_UNTIL_FLAG, 0) <= now:
        return 0.0
    return min(RAID_WARD_CAP, flags.get(WARD_PCT_FLAG, 0)) / 100


def describe(blessing: dict) -> str:
    """One-line summary of what a blessing does."""
    if is_ward(blessing):
        return f"raid jobs against you are {blessing[WARD_FIELD]}% harder for {blessing[WARD_HOURS_FIELD]} hours"
    parts = [necromancy._effect_text(k, blessing[k]) for k in WAR_FIELDS if blessing.get(k)]
    if blessing.get(SPARE_FIELD):
        parts.append("your knocked-out horses aren't injured")
    return ", ".join(parts)
