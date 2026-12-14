"""The generic room renderer -- replaces explorer_view.py (Town Square was the only hand-written
"hub of hubs"; now it's just another rooms.json entry with no commands) and the build_X_display/
XView pair each of casino_view/ranch_view/dungeon_view used to own. One `build_room_display` and
one `RoomView` work for every room in rooms.json, because by this point everything a room needs is
either generic data (background, exits, commands -- rooms.py) or already-generic per-NPC presence
(npcs.json + quests.npcs_present_in_room, unchanged since Phase B) -- what each present NPC
actually has to say lives entirely behind npc_view.TalkToNpcButton's own nested conversation flow
(npc_view.py), not here.

The one documented exception is `_SPECIALIZATIONS`: a small, fixed, hardcoded dict (never dynamic)
from a room's optional "specialization" key to whichever of casino_view/ranch_view/dungeon_view
knows how to contribute two optional things a generic room embed/view can't derive on its own --
`extra_items(commands) -> list[discord.ui.Item]` (Casino's GameSelect -- one Select standing in for
7 different commands, a shape rooms.json's commands[] schema can't express) and
`async extra_embed_fields(guild_id, user_id) -> list[(name, value, inline)]` (Ranch's facility/
horse-roster fields, Dungeon's energy field -- live per-player DB reads a generic room has no way
to know about). Both are genuinely optional; a room with no specialization gets neither, and each
existing specialization only ever defines the one of the two it actually needs. Neither hook ever
builds a bespoke argument-collection UI -- see CLAUDE.md's "Rooms/NPCs: the ethos that matters
most" before adding a third.
"""

import asyncio
import os
import random
import time

import discord

import casino_view
import db
import dungeon_view
import hub_ui
import manhattan
import necromancy
import npc_render
import npc_view
import npcs
import quests
import ranch_view
import room_commands
import rooms
import wall_posters

_SPECIALIZATIONS = {
    "casino": casino_view,
    "ranch": ranch_view,
    "dungeon": dungeon_view,
}
rooms.validate_specializations(_SPECIALIZATIONS.keys())

_MAX_ROW_ITEMS = 5


async def build_room_display(
    guild_id: int, user_id: int, room_id: str, session: hub_ui.HubSession,
) -> tuple[discord.Embed, "RoomView", discord.File]:
    """Builds the (embed, view, file) triple for any room -- reused by /play's initial navigation
    and every button/exit click afterward, so it always reflects fresh DB state (same idea every
    build_X_display used to follow individually)."""
    room = rooms.ROOMS[room_id]
    present_npcs = await quests.npcs_present_in_room(guild_id, user_id, room_id)
    # An exit shows only if its own visible_trigger holds *and* the room it leads into is unlocked
    # (rooms.py's "unlock_trigger") -- unless that room has a "locked_message", in which case the
    # exit shows anyway and clicking it while locked just shows the message (RoomExitButton).
    visible_exits = [
        exit_entry for exit_entry in room["exits"]
        if (
            exit_entry.get("visible_trigger") is None
            or await quests.trigger_satisfied(guild_id, user_id, exit_entry["visible_trigger"])
        )
        and (
            rooms.ROOMS[exit_entry["room_id"]].get("locked_message")
            or await quests.room_unlocked(guild_id, user_id, exit_entry["room_id"])
        )
    ]

    alt_trigger = room.get("alt_trigger")
    background_path, description = rooms.look(
        room, alt_trigger is not None and await quests.trigger_satisfied(guild_id, user_id, alt_trigger),
    )
    filename = os.path.basename(background_path)
    sprite_paths = [
        npcs.NPCS[npc_id]["sprite_path"] for npc_id in present_npcs if npcs.NPCS[npc_id].get("sprite_path")
    ]
    irradiated = await asyncio.to_thread(manhattan.fallout_active, guild_id)
    # A haunting (necromancy.py): now and then, one of the horses this player glued turns up in the
    # photo. Rolled before the DB read so an unhaunted room view costs nothing extra.
    haunted_by = None
    if random.random() < necromancy.HAUNT_ROOM_CHANCE:
        ghosts = await asyncio.to_thread(
            db.get_haunting_horses, guild_id, user_id, int(time.time()), necromancy.peace_flag(""),
        )
        haunted_by = random.choice(ghosts) if ghosts else None
    buf = await asyncio.to_thread(
        npc_render.render_room_banner, background_path, sprite_paths, irradiated,
        necromancy.HAUNT_OVERLAY_PATH if haunted_by else None, wall_posters.pick(room_id),
    )
    file = discord.File(buf, filename=filename)

    embed = discord.Embed(title=room["name"], color=discord.Color.blurple())
    if description:
        embed.description = description
    embed.set_image(url=f"attachment://{filename}")
    if haunted_by:
        embed.set_footer(text=necromancy.HAUNT_ROOM_LINE.format(name=haunted_by))

    specialization = _SPECIALIZATIONS.get(room.get("specialization"))
    if specialization is not None and hasattr(specialization, "extra_embed_fields"):
        for name, value, inline in await specialization.extra_embed_fields(guild_id, user_id):
            embed.add_field(name=name, value=value, inline=inline)

    view = RoomView(guild_id, user_id, room_id, present_npcs, session, visible_exits, background_path)
    return embed, view, file


class RoomExitButton(discord.ui.Button):
    """Navigates to another room in place -- replaces both hub_ui.TownSquareButton and every hub's
    bespoke _go_X method with one generic class, since any room can now reach any other room the
    same way. No more go_home-closure-threading through every view's constructor."""

    def __init__(self, guild_id: int, user_id: int, target_room_id: str, label: str, session: hub_ui.HubSession, *, row: int):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=row)
        self.guild_id = guild_id
        self.user_id = user_id
        self.target_room_id = target_room_id
        self.session = session

    async def callback(self, interaction: discord.Interaction):
        # Checked at click time, not just when the button was built: a locked room with a
        # "locked_message" shows its exit anyway, and a stale view shouldn't get anyone past a lock.
        if not await quests.room_unlocked(self.guild_id, self.user_id, self.target_room_id):
            await interaction.response.send_message(rooms.locked_message(self.target_room_id), ephemeral=True)
            return
        embed, view, file = await build_room_display(self.guild_id, self.user_id, self.target_room_id, self.session)
        await interaction.response.edit_message(embed=embed, attachments=[file], view=view)


class RoomView(discord.ui.View):
    """Launcher for whatever a room actually contains: the specialization's extra_items (if any),
    one NoArgButton/AmountButton per rooms.json commands[] entry, one TalkToNpcButton per NPC
    currently present (npcs.json data -- see quests.npcs_present_in_room; its own nested
    conversation flow, not this view, is what shows any quest dialogue/turn-in with them -- see
    npc_view.py) plus one ShopButton/SellButton per NPC with a non-empty "shop"/"buys_items"
    checked, the shared Inventory/Equipment buttons, and one RoomExitButton per exit. No manual row
    numbers anywhere -- `_add` auto-flows every item into groups of 5, Discord's per-row limit, so
    authoring a room's command order never has to think about Discord UI row math."""

    def __init__(
        self, guild_id: int, user_id: int, room_id: str, present_npcs: list[str],
        session: hub_ui.HubSession, visible_exits: list[dict], background_path: str | None = None,
    ):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.user_id = user_id
        self.room_id = room_id
        self.session = session
        self._row = 0
        self._row_count = 0

        room = rooms.ROOMS[room_id]
        specialization = _SPECIALIZATIONS.get(room.get("specialization"))
        if specialization is not None and hasattr(specialization, "extra_items"):
            for item in specialization.extra_items(room_commands.COMMANDS):
                self._add(item)

        for command in room["commands"]:
            command_callback = room_commands.COMMANDS[command["key"]]
            const_args = tuple(command.get("const_args", ()))
            closes_hub = command.get("closes_hub", False)
            private = command.get("private", False)
            if command["kind"] == "amount":
                button = hub_ui.AmountButton(
                    command["label"], discord.ButtonStyle.primary, 0, command_callback,
                    command["modal_title"], command["input_label"],
                    closes_hub=closes_hub, const_args=const_args, private=private,
                )
            else:
                button = hub_ui.NoArgButton(
                    command["label"], discord.ButtonStyle.primary, 0, command_callback,
                    closes_hub=closes_hub, const_args=const_args, private=private,
                )
            self._add(button)

        for npc_id in present_npcs:
            self._add(npc_view.TalkToNpcButton(
                npc_id, background_path or room["background_path"], self._back_to_room, row=0,
                label=npcs.NPCS[npc_id].get("talk_label"),
            ))
            if npcs.NPCS[npc_id].get("shop"):
                self._add(npc_view.ShopButton(npc_id, row=0))
            if npcs.NPCS[npc_id].get("buys_items"):
                self._add(npc_view.SellButton(npc_id, row=0))

        self._add(hub_ui.InventoryButton(row=0))
        self._add(hub_ui.EquipmentButton(row=0))

        for exit_entry in visible_exits:
            self._add(RoomExitButton(guild_id, user_id, exit_entry["room_id"], exit_entry["label"], session, row=0))

    def _add(self, item: discord.ui.Item):
        """A Select consumes an entire row (width 5) in Discord's layout, unlike a Button (width
        1) -- if one doesn't fit what's left of the current row, it starts a fresh one rather than
        packing alongside other items."""
        width = 5 if isinstance(item, discord.ui.Select) else 1
        if self._row_count + width > _MAX_ROW_ITEMS:
            self._row_count = 0
            self._row += 1
        item.row = self._row
        self.add_item(item)
        self._row_count += width
        if self._row_count >= _MAX_ROW_ITEMS:
            self._row_count = 0
            self._row += 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        self.session.touch(interaction)
        return True

    async def _back_to_room(self, interaction: discord.Interaction):
        """The `back_to_room` callable threaded into npc_view.TalkToNpcButton -- the one transition
        out of a conversation that needs a full, fresh room rebuild (every other conversation
        screen-to-screen transition is handled entirely inside npc_view.py via _edit_dialogue,
        without ever coming back through here)."""
        embed, view, file = await build_room_display(self.guild_id, self.user_id, self.room_id, self.session)
        await interaction.response.edit_message(embed=embed, attachments=[file], view=view)
