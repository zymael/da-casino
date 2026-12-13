"""The Pasture -- pure rules, no Discord (bot.py's !retire / !pasture / !treat are the commands,
pasture_render.py draws it). The Front's alive alternative to the glue factory: instead of
rendering an old horse into Ectoglue, !retire sends it to live out its days in a meadow behind the
Goo's store (ROOM_ID). It's out of your stable for good and never races again, but it's alive, it
keeps its clothes, it can never be raised by necromancy (it was never glued), and anyone can visit.

Retiring is open to anyone who can get into the Goo's store (Curse under 20), not just the Front.
It's a deed: RETIRE_GRACE Grace, and RETIRE_SUGAR Sugar Cubes for Front members. Once a day a player
can bring any retiree a treat (!treat): TREAT_GRACE Grace, but only up to Grace TREAT_GRACE_CAP, so
visiting is a nice extra, not a way around praying. A retiree's treats (treats_flag, guild-wide)
are what slowly makes it a character: MOODS unlock as it gets spoiled, and past FRIEND_TREATS it
picks a best friend among the other retirees.

State: the horses row's retired_at column + flags (db.retired_by_flag, treats_flag, TREAT_LAST_FLAG).
"""

import random

ROOM_ID = "the_pasture"
BG_PATH = "assets/pasture/pasture.png"

RETIRE_GRACE = 2
RETIRE_SUGAR = 2
TREAT_COOLDOWN_SECONDS = 24 * 3600
TREAT_GRACE = 1
TREAT_GRACE_CAP = 10
TREAT_LAST_FLAG = "pasture:treat:last"  # on the visiting player's row
FRIEND_TREATS = 30

# (treats needed, line) -- the highest one reached is the retiree's mood. {name}/{friend} filled in.
MOODS = (
    (0, "is still getting used to all this grass."),
    (1, "sniffs your pockets whenever you come by."),
    (5, "trots over the second anyone opens the gate."),
    (15, "has a favorite spot in the flowers and will not be moved from it."),
    (FRIEND_TREATS, "is best friends with **{friend}**. They graze side by side every afternoon."),
    (60, "has gotten noticeably round. Everyone agrees this is a good thing."),
)

TREAT_REACTIONS = (
    "**{name}** eats it right out of your hand, then checks your other hand, just in case.",
    "**{name}** crunches it very loudly while staring you dead in the eye.",
    "**{name}** lets you scratch behind its ears. Its tail goes all swishy.",
    "**{name}** takes the treat, then flops down in the flowers like it's had a very long day.",
    "**{name}** nickers at you. You're pretty sure that was a thank you.",
    "**{name}** follows you all the way back to the gate, hoping there's a second one.",
)


def treats_flag(horse_index: int) -> str:
    """At GUILD_FLAG_USER: how many treats this retiree has ever been given, by anyone."""
    return f"pasture:treats:{horse_index}"


def best_friend(horse_index: int, retirees: list[dict]) -> dict | None:
    """The retiree this one hangs out with: the same pick every time (seeded by its index), from
    whoever else is in the pasture, or None if it's alone out there."""
    others = sorted((r for r in retirees if r["horse_index"] != horse_index), key=lambda r: r["horse_index"])
    if not others:
        return None
    return random.Random(horse_index).choice(others)


def mood(horse: dict, treats: int, retirees: list[dict]) -> str:
    friend = best_friend(horse["horse_index"], retirees)
    line = MOODS[0][1]
    for needed, text in MOODS:
        if treats >= needed and ("{friend}" not in text or friend is not None):
            line = text
    return line.format(name=horse["name"], friend=friend["name"] if friend else "")


def treat_reaction(name: str) -> str:
    return random.choice(TREAT_REACTIONS).format(name=name)
