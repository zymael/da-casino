"""Covenants -- pure rules, no Discord. Two sides of the horse war, each joined on purpose, one at a
time (Dark Souls-style):

  - GLUE: the Greener Pastures Memorial Society, run by the caretaker out of the Back Rooms
    (necromancy.ROOM_ID). Kidnapping and murder: only members can !glue or !cast, members steal
    horses better, and the caretaker takes a stolen horse after GLUE_LEDGER_SECONDS instead of
    making you wait out the victim's whole rescue window.
  - FRONT: the Goo's Mare Independence Liberation Front, out of the Goo's store. Rescuing horses,
    anyone's: Liberate frees a stolen horse and sends it home to its owner. See "The Front" below.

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


# --- The Front ------------------------------------------------------------------------------------
# Joining (!enlist, in the Goo's store -- itself locked at Curse 20+, so a Glue member has to pray
# their way back to the door first) needs:
#   - Grace FRONT_JOIN_GRACE, plus BETRAYAL_GRACE for every time they've walked out on the Front
#     before (BETRAYALS_FLAG);
#   - and, only if they've ever glued a horse or betrayed the Front, a redemption: once the Goo starts it
#     (REDEMPTION_FLAG = when), a prayer at each grave they dug marks it atoned (atoned_flag), and
#     they do one trial Liberate (DEED_FLAG), which is also how a repeat betrayer earns Grace past
#     prayer's cap. The deed is waived while nobody in the guild is holding a stolen horse, since
#     there'd be nothing to free.
# Leaving Glue for the Front costs the Slimy Bathrobe (the Back Rooms lock behind you). Going the
# other way, signing the caretaker's ledger as a Front member, is a betrayal: you're out, it's
# announced, BETRAYALS_FLAG goes up, and any redemption in progress starts over.
GOO_ROOM_ID = "goo_store"
BATHROBE_ITEM = "slimy_bathrobe"
FRONT_JOIN_GRACE = 5
BETRAYAL_GRACE = 10
REDEMPTION_FLAG = "front:redemption_started"
DEED_FLAG = "front:deed_done"
BETRAYALS_FLAG = "front:betrayals"
# Liberate (war.OPERATIONS["liberate"]): Front members, or someone mid-redemption who still owes
# the deed, free any horse stolen this week and send it home to its owner. A landed one is worth
# LIBERATE_GRACE (a deed, so it isn't stopped by necromancy.PRAY_GRACE_FLOOR).
LIBERATE_GRACE = 3


def atoned_flag(horse_index: int) -> str:
    """On the redeeming player's row: 1 once they've prayed at this grave (one they dug) after the
    Goo started their redemption."""
    return f"front:atoned:{horse_index}"


def required_grace(betrayals: int) -> int:
    return FRONT_JOIN_GRACE + BETRAYAL_GRACE * betrayals


def can_liberate(covenant: int, redemption_started: int, deed_done: int) -> bool:
    return covenant == FRONT or (redemption_started > 0 and not deed_done)


class Checklist:
    """Where one player stands on joining the Front. own_graves are the horse_indexes they glued;
    atoned is the subset they've prayed at since the redemption started."""

    def __init__(self, curse: int, betrayals: int, own_graves: list[int], atoned: set[int],
                 redemption_started: int, deed_done: bool, deed_possible: bool):
        self.grace = -curse
        self.grace_needed = required_grace(betrayals)
        self.own_graves = own_graves
        self.unatoned = [i for i in own_graves if i not in atoned]
        self.needs_redemption = bool(own_graves) or betrayals > 0
        self.redemption_started = redemption_started > 0
        self.deed_done = deed_done or not deed_possible

    @property
    def grace_ok(self) -> bool:
        return self.grace >= self.grace_needed

    @property
    def ready(self) -> bool:
        if not self.grace_ok:
            return False
        if not self.needs_redemption:
            return True
        return self.redemption_started and not self.unatoned and self.deed_done


def name(covenant: int) -> str:
    return f"{EMOJI[covenant]} {NAMES[covenant]}" if covenant in NAMES else "None"


def thief_bonus(covenant: int) -> float:
    return GLUE_THIEF_BONUS if covenant == GLUE else 0.0
