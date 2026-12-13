"""Wall posters: art that now and then turns up stuck to a room's wall (wall_posters.json).

One entry is one spot on one room's wall: which image, where its top-left corner lands on the
640x480 banner, how tall it is there, a slight tilt (plus a random wobble and skew each view),
and the chance it's up on any given view. Every spot rolls on its own, so a room with two spots can show neither, one, or both. Event
art (the MILF's "Join MILF" flyers) is switched off by unticking `enabled`, not by deleting
the spots, so the next run of the event is one checkbox away.

room_view.py asks `pick(room_id)` which posters are up this time; npc_render.py draws them under
the room's NPCs, so a character standing in front of a wall stands in front of its poster too.
"""
import json
import os
import random

import rooms

_POSTERS_PATH = os.path.join(os.path.dirname(__file__), "wall_posters.json")

# Banners are 640x480; a spot has to sit at least partly on it.
BANNER_SIZE = (640, 480)
MAX_ANGLE = 30
# Every view re-rolls a little tilt and skew on top of the spot's own angle, so a poster never hangs
# quite the same way twice. A spot can set its own `wobble` (degrees either way) and `skew`
# (shear either way, 0.1 = leans 1 pixel per 10); 0 turns either off.
DEFAULT_WOBBLE = 4
DEFAULT_SKEW = 0.08
MAX_SKEW = 0.4


def _load(path: str = _POSTERS_PATH) -> dict[str, dict]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    posters: dict[str, dict] = {}
    for entry in raw:
        poster_id = entry.get("id")
        if not poster_id:
            raise ValueError("wall_posters.json: every entry needs an id")
        if poster_id in posters:
            raise ValueError(f"wall_posters.json: duplicate id {poster_id!r}")
        missing = {"room_id", "image_path", "x", "y", "height", "chance"} - entry.keys()
        if missing:
            raise ValueError(f"wall_posters.json: {poster_id!r} missing field(s): {sorted(missing)}")
        if entry["room_id"] not in rooms.ROOMS:
            raise ValueError(f"wall_posters.json: {poster_id!r} names unknown room {entry['room_id']!r}")
        if not os.path.exists(entry["image_path"]):
            raise ValueError(f"wall_posters.json: {poster_id!r} image {entry['image_path']!r} not found")
        for field in ("x", "y", "height"):
            if not isinstance(entry[field], int) or isinstance(entry[field], bool):
                raise ValueError(f"wall_posters.json: {poster_id!r} {field} must be a whole number")
        if not 0 <= entry["x"] < BANNER_SIZE[0] or not 0 <= entry["y"] < BANNER_SIZE[1]:
            raise ValueError(f"wall_posters.json: {poster_id!r} x/y must land on the 640x480 banner")
        if not 8 <= entry["height"] <= BANNER_SIZE[1]:
            raise ValueError(f"wall_posters.json: {poster_id!r} height must be 8-480")
        if not isinstance(entry["chance"], (int, float)) or not 0 <= entry["chance"] <= 1:
            raise ValueError(f"wall_posters.json: {poster_id!r} chance must be a number from 0 to 1")
        angle = entry.get("angle", 0)
        if not isinstance(angle, (int, float)) or abs(angle) > MAX_ANGLE:
            raise ValueError(f"wall_posters.json: {poster_id!r} angle must be -{MAX_ANGLE} to {MAX_ANGLE}")
        wobble = entry.get("wobble", DEFAULT_WOBBLE)
        if not isinstance(wobble, (int, float)) or not 0 <= wobble <= MAX_ANGLE:
            raise ValueError(f"wall_posters.json: {poster_id!r} wobble must be 0 to {MAX_ANGLE}")
        skew = entry.get("skew", DEFAULT_SKEW)
        if not isinstance(skew, (int, float)) or not 0 <= skew <= MAX_SKEW:
            raise ValueError(f"wall_posters.json: {poster_id!r} skew must be 0 to {MAX_SKEW}")
        if not isinstance(entry.get("enabled", True), bool):
            raise ValueError(f"wall_posters.json: {poster_id!r} enabled must be true/false")
        posters[poster_id] = entry
    return posters


WALL_POSTERS = _load()


def pick(room_id: str, rng: random.Random = random) -> list[dict]:
    """The posters up on this room's walls for one view: each enabled spot rolls its own chance."""
    return [
        poster for poster in WALL_POSTERS.values()
        if poster["room_id"] == room_id and poster.get("enabled", True) and rng.random() < poster["chance"]
    ]
