# da-casino — architecture notes for Claude

This file captures conventions and hard-won design decisions that aren't obvious from reading the
code cold. Read this before making structural changes to the dungeon/quest/NPC/room systems or the
admin content editor — several of these were arrived at after getting it wrong once.

## Core philosophy: content is data, not code

Every piece of *content* (monsters, equipment, materials, consumables, recipes, skills, delves,
quest items, quests, NPCs) lives in a JSON file and is editable through the admin panel
(`admin_server.py`, password-gated, port 8787) without touching Python. Adding a new monster, a
new quest, a new NPC should never require a code change or a bot restart to author (a restart is
only needed to deploy *code* changes, not content edits — the admin panel hot-reloads JSON saves
into the live process immediately).

**The generic CRUD pattern** (`admin_schemas.py` + `admin_server.py`): one `CONTENT_TYPES` entry
per content type describes its JSON file, which module owns its in-memory registry, its real
loader function (reused as the save-time validator — write to a temp file, try loading it for
real, only replace the live file and hot-reload if that succeeds), and its field list. The
list/edit/save routes are entirely generic over this — a new content type is a schema entry, not
new routes or templates. Repeatable list fields (`effects`, `materials`, `tier_list`,
`quest_stages`) all use the same add/remove-row primitive (`_render_repeatable` + a `<template>`
with a `ROWIDX` placeholder the page script substitutes) and the same server-side "discover
whatever indices actually got submitted" parsing (regex over form keys, not a contiguous-from-0
assumption) — rows can be added/removed client-side in any order.

**One place each rule lives.** Cross-file references get validated at load time wherever the
validating module can safely import the thing being referenced without a circular import; where it
can't (e.g. `quests.py` importing `npcs.py` means `npcs.py` can't import `quests.py` back to
validate its own `visible_trigger`), the validation happens in the module that *can* see both,
immediately after both are loaded — see the bottom of `quests.py`. This is a recurring shape:
check whether the "obvious" direction would be circular before writing a validator.

## The trigger/flag system

`quests.TRIGGER_SCHEMAS` is a generic condition language — `turn_in_item`, `achievement`,
`kill_monster`, `craft_item`, `quest_complete`, `flag_at_least`, `flag_below` (e.g. the Goo's store
only opens while your necromancy Curse is under 20; Curse is a *signed* axis, negative = Grace, so
"Grace 10+" is `flag_below necro:curse -9`) — each a `{type, ...params}` dict
with `quests.trigger_satisfied()` as the one function that evaluates any of them. This is shared by
quest stage/start conditions *and* NPC presence conditions (`npcs.json`'s optional
`visible_trigger`, checked via `quests.npcs_present_in_room`). Adding a new trigger *type* is the
whole cost of a new condition kind (a `TRIGGER_SCHEMAS` entry + a case in `trigger_satisfied`); the
admin panel's trigger row UI is generic over whatever's in `TRIGGER_PARAM_NAMES`, so it needs no
changes for a new type.

State backing all of this is `db.py`'s generic `flags` table (`(guild_id, user_id, key) -> int`),
not a bespoke table per feature. A quest's stage lives at flag key `quest:<id>` (stored as
stage+1, since 0 must mean "not started" — see `quests._quest_flag_key`); a counted trigger's
progress lives at `quest:<id>:stage<N>:count`. Before inventing a new table for some new kind of
per-player state, check whether it's actually just a new flag key.

## Rooms/NPCs: the ethos that matters most

**NPCs are data** (`npcs.json` — id, name, room, sprite, greet message/achievement, optional
`visible_trigger`). Every hub's view loops over `quests.npcs_present_in_room(guild_id, user_id,
room_id)` uniformly — **no hub's Python may ever hardcode which NPC ids appear in it.** If you
catch yourself writing `TalkToNpcButton("kel", ...)` or similar with a literal npc id anywhere
outside `npcs.json` itself, that's the bug this section is warning about.

**Rooms are thin command wrappers — this is the rule that got violated once already, be careful
here.** A room's button for a command invokes that command with at most the arguments a *generic*
collector can gather:
- zero args (`hub_ui.NoArgButton`, optionally with `const_args` — a *fixed* value baked in at
  button-construction time, e.g. Ranch's Upgrade Facility button always passing `"buy"`)
- one player-typed integer via a modal (`hub_ui.AmountButton`/`AmountModal`, also `const_args`-capable)

That's it. **A room must never construct a bespoke picker (a `discord.ui.Select` sourced from
per-player DB data, or any other custom collection UI) as part of its own view.** If a command
needs a richer argument than "zero" or "one typed number" — e.g. `!train` picking from a dynamic
list of the player's own horses — the **command itself** (in `bot.py`) is what presents that UI,
by sending its own response with a view attached (`ctx.send(..., view=some_view)`), when called
with the argument missing. The room's button stays a plain `NoArgButton` regardless; it has no idea
`!train`'s response might contain a dropdown. See `ranch_view.build_train_horse_picker` +
`bot.py`'s `train_cmd`/`_train_horse` for the reference shape: the picker-building UI lives in the
`*_view.py` module (bot.py never constructs `discord.ui` components directly, ever — that
boundary is absolute), but it's *requested by* the command, not pre-built into the room.

Why this matters: a room's full button list (NPCs *and* commands) **is** JSON data —
`{"key": "train", "kind": "none"}` sitting in `rooms.json` next to Casino's game list (see below).
That only works because every room command is uniformly "invoke with 0 or 1 generically-collected
args." A bespoke per-room Select breaks that uniformity and can't be expressed as data without
inventing a whole second "kind" of room-command just for it — so it doesn't happen, full stop; the
command grows the smarts instead.

## Rooms are data too (`rooms.py`/`rooms.json`)

Every room — id, name, optional flavor `description`, `background_path`, `exits` (`[{room_id,
label}]`), `commands` (`[{key, kind, label, const_args?, modal_title?, input_label?,
closes_hub?, private?}]`; `private` makes that button's replies ephemeral, only
the clicker sees them, via `hub_ui.InteractionContext`), optional `specialization` — is a `rooms.json` entry, editable through the admin
panel exactly like every other content type. `room_view.py`'s `RoomView`/`build_room_display` are
the *only* room-rendering code left — one generic implementation for every room, not one class per
hub. `RoomExitButton` handles all navigation uniformly (any room can reach any other room it has an
exit to); there's no more per-hub `_go_X`/`go_home`-closure threading anywhere.

**Locking a feature behind a room.** A room's optional `unlock_trigger` (any non-counted trigger)
hides every exit into it until the trigger holds. The room's feature commands check
`quests.room_unlocked(guild_id, user_id, room_id)` themselves, so typing the command can't bypass the
lock. This is the one place a feature's "unlocked yet?" state lives, and it's data: the Horse
Sanctuary's Guest Area is open to all, but its Back Rooms (`necromancy.ROOM_ID` — gluing and
spells) unlock via `turn_in_item slimy_bathrobe`, i.e. while you're holding the disguise the
Bathhouse's cloaked goo cultists drop. Changing who gets in means changing only that trigger. Don't
add a separate code-side enabled flag next to it. A locked room can also set `locked_message`: its
exits then stay visible, and clicking one (or typing a gated command, via `rooms.locked_message`)
shows that hint instead of moving the player. `RoomExitButton` re-checks the lock at click time.

**Wall posters** (`wall_posters.py`/`wall_posters.json`, admin "Wall Posters"): one entry is one
spot on one room's wall (image, x/y/height/angle, `chance`, `enabled`). Each enabled spot rolls on
every room view and is drawn under the NPCs. Event art is switched off with `enabled`, not deleted.
MILF flyers never go in Greener Pastures rooms (enemy territory).

**A room can look different per player**: `alt_trigger` plus `alt_background_path` and/or
`alt_description` replace the room's own while the trigger holds for the viewer (`rooms.look`), e.g.
the Pizza Palace shows the rubble once you have `old_god_slain`. NPC dialogue uses the same background.

**Monster drops can be quest items** (`"kind": "quest_item"`) that drop for anyone, quest or not —
distinct from a quest's `turn_in_item` + `drop_monster`, which only drops while that stage is
waiting on it (`quests.roll_item_drop`) and gets consumed on turn-in.

`room_commands.py` holds `COMMANDS: dict = {}`, populated once by `bot.py` right after every
`@bot.command` is defined — `rooms.json`'s `commands[].key` references into this dict. It starts
out *empty* at `rooms.py`/`admin_schemas.py` import time (bot.py populates it much later in
execution order), which is why `rooms.py`'s own loader can't validate a command key itself —
`rooms.validate_command_keys()` is a deferred check bot.py runs once `COMMANDS` is real, and
`admin_server.py`'s save flow runs the same check (via `admin_schemas.py`'s `"rooms"` entry's
`extra_validators`) against every edit before committing it, so a typo'd key is rejected right there
instead of surfacing as a `KeyError` the moment a player clicks the resulting broken button. Same
two-step story for `specialization` against `room_view._SPECIALIZATIONS`.

**The `specialization` hook is the one documented exception** to "every room is 100% generic data."
A room's `specialization` (currently `casino`/`ranch`/`dungeon`) names a module in
`room_view._SPECIALIZATIONS` — a small, fixed, hardcoded dict, never dynamic — that may define
`extra_items(commands) -> list[discord.ui.Item]` and/or `async extra_embed_fields(guild_id,
user_id) -> list[(name, value, inline)]`, both optional. This exists because exactly one real case
(`casino_view.GameSelect`) can't be expressed as a `rooms.json` commands[] entry — it's one
`Select` standing in for 7 different commands, not "one button, zero-or-one collected args" — and
because some rooms need live per-player embed content (Ranch's horse roster, Dungeon's energy) a
generic room embed has no way to derive on its own. Neither hook ever builds bespoke
argument-collection UI; `GameSelect` still only ever invokes an existing command per option, same
as every plain room button. Don't add a third use of this hook without a similarly hard reason —
it's meant to stay rare.

## Covenants (`covenants.py`)

Two mutually exclusive horse-war sides, one flag (`covenant`: 0 none, 1 Glue, 2 MILF). Glue (the
caretaker's Greener Pastures Memorial Society, `!initiate` in the Back Rooms) is required to
`!glue`/`!cast`. MILF (the Goo's Mare Independence Liberation Front, `!enlist` in the Goo's
store) frees stolen horses with `!raid`'s Liberate, which always sends the horse back to its
*original owner*, never to the liberator. Joining MILF needs Grace (see Curse above), plus a
redemption for anyone who ever glued or betrayed: pray at each grave you dug, then one trial
Liberate. Signing the Glue ledger as a MILF member is the betrayal; there's no hard lock. Grace from
deeds (Liberate) ignores prayer's Grace cap (`necromancy.PRAY_GRACE_FLOOR`). MILF members spend
Sugar Cubes on blessings (`blessings.py`/`milf_blessings.json`), applied alongside spells in a war.

**The Meadow** (`meadow.py`, room `the_meadow`): `!retire` is the alive alternative to `!glue`.
A retired horse keeps its row with `retired_at` set and `owner_id` NULL, exactly like a glued one
does with `glued_at`. Any query that treats an ownerless horse as a guild roster horse (racing,
buying) must also skip `retired_at IS NOT NULL`, the way it already skips glued ones.

## All In mode (`all_in.py`/`dungeon_all_in.json`)

Any delve can be replayed at an "All In" tier: monsters scaled to the level cap and harder per
tier, more gold, and gear stamped with an item level plus random bonus rolls. Nothing is baked into
delve/monster/equipment JSON. Everything derives live from the base content, the tier, and the cap
(`all_in.all_in_level()` = Leveling's `subclass_max_level`), so raising the cap needs no code change.

- **Gear is encoded in its item id**, not a new table: `<base>@ai<tier>.L<level>.<stat><n>-...`.
  `dungeon.EQUIPMENT` is a `dungeon.EquipmentRegistry` (a dict subclass) that resolves those ids on
  `[]`/`.get()`/`in` but never stores them, so iteration still only sees authored items. Keep using
  `dungeon.EQUIPMENT[item_id]` everywhere and never assume an equipped/stored id is a key in
  `dungeon_equipment.json`. Authored ids may not contain `@`.
- **Progress** is the flag `allin:<delve_id>` = highest tier cleared + 1 (normal clear = tier 0).
  A "clear" is winning the delve's optional `boss_room` fight (so alternate endings that skip the
  real boss don't count), or reaching any ending if the delve has no `boss_room`
  (`dungeon_view._counts_as_clear`).
  Entering needs the level cap. You can only join a party at a tier you've unlocked, and every
  member who clears it unlocks the next one. The high tiers are tuned around parties: All In
  party monsters get +`party_monster_power_per_member` HP and ATK/Magic per extra living member
  (on top of the usual party HP scaling), and All In parties get a per-member drop-chance bonus (and every party, All In or not, pays every member a
  full share -- `dungeon_view._party_share_mults`).
- **Every delve is evened out**: `all_in.delve_factor` scales each delve so its boss fight is as
  tough as the benchmark delve's (`benchmark_delve`, Pizza), measured by toughness x offense x
  speed, times the delve's own optional `all_in_difficulty` (hand-tuned via the party sim:
  Disco 1.15, Bathhouse 0.95). From `extra_monster_start_tier` every fight gets extra monsters
  (`all_in.extra_monsters`): bosses get the delve's trash, never a second boss.
- **Speed is never scaled**: player speed doesn't grow with level, so All In monsters keep their
  authored speed (only ceilinged by `monster_speed_max`), base gear speed
  isn't scaled, and gear rolls at most one small speed bonus.

## Class resources (`dungeon_view.py`, "Class resources" / "Healer resources" / "Rogue resources")

Each class has a signature resource, each suit a twist on it, all built from effect types in
`dungeon.EFFECT_PARAM_SCHEMAS` (so skills stay JSON): mage Charge (`charge`/`overload`, Spades
`hex`, Hearts `hype_spend`), fighter Grudge (`grudge_spend`, `counter`, `blood_in_water`,
`intercept`, `collect_tab`), healer Comps (`overheal_barrier` on heals/HoTs, `corner`,
`pass_the_buck`, `plate_spend`, `hook`), rogue Tells (`tells_spend`, `contract`, `charm`,
`pot_add`/`pot_cash`). All of it is player-only and resets every fight in `_reset_fight_stats`.

- **Damage landing anywhere goes through `_on_damage_taken`** (sap break + hex feed) and a monster
  hit on a player also through `_after_monster_hit` (Grudge, Tab, Counter, intercept barrier). A new
  damage source must call these, not just subtract HP.
- **Barrier** is eaten inside `_consume_guard_charge`, so anything that skips that (DoT ticks) skips it.
- **Timed effects count down on the holder's own turns**, except a window the *party* cashes in on
  (Hex, Hook): those carry an `owner` and count the caster's turns (`_tick_timed_effects`'
  `owned_on`), else a fast boss burns through them before anyone swings. Stun/Sap/Charm/DoT stay
  on the target's clock on purpose ("skip N of its turns"). A tick on a player's turn can now kill
  a monster, so those call sites settle deaths.
- **Kills always go through `_solo_award`/`_party_award`.** A monster can now die on a MONSTER's
  turn (Counter, a charmed ally); `_settle_monster_turn_deaths` rewards those.
- Meters (Hype, Grudge) only exist for a combatant whose unlocked skills spend them (`_meter_max`).
- The battle screen's status line (`_status_text`) names everything via Stat Labels, whose fixed
  roster now includes the status/resource ids. A new resource needs a label row there.

## Duels (`duel.py`/`dungeon_duel.json`, `dungeon_view.py`'s Dueling section)

PvP runs on the PvE combat engine but is tuned on its own, so a class keeps its flavor while
playing differently against a player. Never retune PvE numbers to fix a duel problem.

- **Duel numbers** (crit chance, damage multiplier, per-stat `stat_pull_*` toward the field
  average) live in `dungeon_duel.json`, admin-editable. **Duel skills** live on the skill itself:
  optional `duel_effects` *or* `duel_effect_groups`, and `duel_chip_cost` (`duel.duel_skill`).
  `_apply_duel_rules` is the one place both get applied to a duelist. Gear and housing never apply.
- **A hit from the other duelist is a player-was-hit event**: `_resolve_player_action(pvp=True)`
  fires `_after_monster_hit` (Grudge, Counter, Workman's Comp...) and dodge Hype, and the duel loop
  runs `_try_corner`. A new duel damage path must do the same.
- **Taunt Goads in a duel** (no threat table): the opponent's next turn is Attack only, never two
  of their turns in a row (`_goad`/`_begin_duel_turn`). Buttons and handlers both enforce it.
- **Nobody loses two duel turns in a row.** Stun, sap and charm (a Smitten duelist has no allies
  to turn on, so it just loses the turn, like a lone monster) all go through
  `_duel_turn_skip_line`; right after a lost turn, new ones fail (`_steadying`). Without this a
  faster duelist stun-locks a slower one.
- **Tune with `duel_sim.py`** (round-robin of every build through the real duel code; `--set` tries
  a settings value without editing the file). It mirrors the duel turn flow: keep them in step.

## Operational

- The bot runs under systemd as `da-casino-bot.service`. Restart via `sudo systemctl restart
  da-casino-bot` to deploy *code* changes (content/JSON edits through the admin panel hot-reload
  without a restart). **Always ask before restarting, even mid-session** — a restart can interrupt
  a live game in progress, and this holds regardless of how the conversation has been going.
- Back up `casino.db` before any migration that touches its schema, and verify the migration
  against a copy before ever running it against the live file.
