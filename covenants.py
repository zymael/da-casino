"""Covenants -- pure rules, no Discord. Two sides of the horse war, each joined on purpose, one at a
time (Dark Souls-style):

  - GLUE: the Greener Pastures Memorial Society, run by the caretaker out of the Back Rooms
    (necromancy.ROOM_ID). Kidnapping and murder: only members can !glue or !cast, members steal
    horses better, and the caretaker takes a stolen horse after GLUE_LEDGER_SECONDS instead of
    making you wait out the victim's whole rescue window.
  - FRONT: the Goo's Mare Independence Liberation Front (phase 3). Rescuing horses, anyone's.

Membership is one flag, COVENANT_FLAG, holding NONE / GLUE / FRONT, so being in both is impossible
by construction. Content can gate on it with flag_at_least / flag_below (GLUE is 1, FRONT is 2:
"is Glue" is flag_at_least 1 + flag_below 2).

Joining Glue is free for anyone who's made it past the rope (holding a Slimy Bathrobe). Everyone who
had glued a horse or cast a spell before covenants existed was enrolled automatically, once
(db.backfill_glue_covenant, guarded per guild by BACKFILL_MARKER so someone who later leaves is never
re-enrolled by a restart).
"""

import war

COVENANT_FLAG = "covenant"
NONE, GLUE, FRONT = 0, 1, 2
# At db.GUILD_FLAG_USER: set once a guild's pre-covenant necromancers were enrolled in Glue.
BACKFILL_MARKER = "covenant:glue_backfilled"
# On the member's row: unix time they joined their current covenant.
JOINED_FLAG = "covenant:joined_at"

NAMES = {
    GLUE: "Greener Pastures Memorial Society",
    FRONT: "Mare Independence Liberation Front",
}
EMOJI = {GLUE: "🕯️", FRONT: "🐴"}

# Glue perks.
# Horse Thief: a member's odds get GLUE_THIEF_BONUS, and the op's ceiling rises by the same amount
# (otherwise a strong operative already at the cap would get nothing).
GLUE_THIEF_BONUS = 0.10
# How long a stolen horse sits on the caretaker's ledger before he'll take it (was the victim's
# whole war.RESCUE_WINDOW_SECONDS). The victim's own rescue window doesn't shrink; their horse can
# just be gone before it closes.
GLUE_LEDGER_SECONDS = 3 * 24 * 3600
if GLUE_LEDGER_SECONDS > war.RESCUE_WINDOW_SECONDS:
    raise ValueError("covenants.GLUE_LEDGER_SECONDS can't be longer than the rescue window it shortens")


def name(covenant: int) -> str:
    return f"{EMOJI[covenant]} {NAMES[covenant]}" if covenant in NAMES else "None"


def thief_bonus(covenant: int) -> float:
    return GLUE_THIEF_BONUS if covenant == GLUE else 0.0
