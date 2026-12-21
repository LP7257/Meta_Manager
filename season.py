"""Season folders: reads the next season's line-up from the game's own config and plans the meta folders.

Nothing here talks to Discord. bot.py turns the plan into forum posts (Season folders button on the panel).

Where the data comes from (no game install needed):
  1. APP_START to Snowprint's game API with a user id + install id (no login, no secret) -> config version
  2. https://cdn.loki.snowprintstudios.com/config/global/GlobalConfig.<version>.json -> every season layout,
     the order they rotate in and the season clock
  3. https://cdn.ezekiel.snowprintstudios.com/<boardId>_Visual.png -> the map image
Which layout runs NOW is found from the folders that are open in Discord (tier + map number of each), so no
database is needed. The next season is the next layout in the game's rotation. Only the current and the next
season can be read reliably (Snowprint rewrites later ones), so this is meant to run during the season before.
"""
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field

import aiohttp

log = logging.getLogger("metabot.season")

GAME_API = "https://api-live.loki.snowprintstudios.com/player/player2"
CONFIG_URL = "https://cdn.loki.snowprintstudios.com/config/global/GlobalConfig.{}.json"
MAP_URL = "https://cdn.ezekiel.snowprintstudios.com/{}_Visual.png"
TIER_LEGENDARY, TIER_MYTHIC, SETS_PER_TIER = 4, 5, 5
FOLDER_POSITIONS = range(1, 9)  # L1..L5, M1..M3: used to recognise the running season
SIDE_FROM = 4                   # L4 and up also get a folder per side boss
FIRST_TIER = os.getenv("SEASON_FIRST_TIER", "L4").upper()  # folders are made from this tier up
MIN_MATCH = 4                   # tiers that must match the open folders before a layout counts as "now"
FOLDER_TITLE = re.compile(r"^([LM][1-5])\s+(.+?)\s+(\d+)(?:\s*-\s*(.+))?$", re.I)

# Boss folder names. A boss is recognised by a keyword in its unit id (e.g. GuildBoss10Boss1AdmecBelisarius);
# its forum by a keyword in the forum's name. Anything not recognised stops the run and is listed, and can be
# added in season_names.json (see load_overrides) without touching the code.
BOSSES = [
    ("Cawl", ("belisarius", "cawl"), ("cawl", "belisarius")),
    ("Dorn", ("dorn",), ("dorn",)),
    ("Avatar", ("avatar",), ("avatar", "khaine")),
    ("Lion", ("lion", "jonson"), ("lion",)),
    ("Ghaz", ("ghaz",), ("ghaz",)),
    ("Mortarion", ("mortarion",), ("mortarion",)),
    ("Magnus", ("magnus",), ("magnus",)),
    ("Szarekh", ("szarekh",), ("szarekh",)),
    ("Riptide", ("riptide",), ("riptide",)),
    ("Screamer", ("screamer",), ("screamerkiller", "screamer")),
    ("Tervigon", ("tervigon",), ("tervigon",)),
    ("Hive Tyrant", ("hivetyrant", "tyrant"), ("hivetyrant", "tyrant")),
]

# Side bosses by unit id (from the Librarian's config.json), named the way the guild's folders are named.
SIDES = {
    "GuildBoss10MiniBoss1AdmecMarshall": "Tan Gida",
    "GuildBoss10MiniBoss2AdmecManipulus": "Actus",
    "GuildBoss11MiniBoss1TauMarksman": "Sho'Syl",
    "GuildBoss11MiniBoss2TauCrisis": "Re'Vas",
    "GuildBoss12MiniBoss1DarkaTerminator": "Baraqiel",
    "GuildBoss12MiniBoss2DarkaCompanion": "Forcas",
    "GuildBoss4MiniBoss1OrksBigMek": "Gibba",
    "GuildBoss4MiniBoss2OrksNob": "Tank",
    "GuildBoss5MiniBoss1DeathRotbone": "Rotbone",
    "GuildBoss5MiniBoss2DeathBlightbringer": "Corrodius",
    "GuildBoss6MiniBoss1TyranNeurothrope": "Neurothrope",
    "GuildBoss6MiniBoss2TyranWingedPrime": "Winged Prime",
    "GuildBoss7MiniBoss1AstraPrimarisPsy": "Sibyll",
    "GuildBoss7MiniBoss2AstraOrdnance": "Thad",
    "GuildBoss8MiniBoss1EldarAutarch": "Aethana",
    "GuildBoss8MiniBoss2EldarFarseer": "Eldryon",
    "GuildBoss9MiniBoss1ThousSorcerer": "Thaumachus",
    "GuildBoss9MiniBoss2ThousInfernalMaster": "Abraxas",
    "GuildBoss3Minion1NecroMesophet": "Mesophet",
    "GuildBoss3Minion2NecroHapthatra": "Hapthara",
    "GuildBoss1MiniBoss1TyranWarriorLeviathan": "Prime",
}
SIDE_KEYWORDS = [("tyranwarrior", "Prime")]  # same unit under other bosses' numbers
# Other names a side boss goes by (ahriman.app names + the guild's short forms), for finding its theory post
SIDE_ALIASES = {
    "GuildBoss10MiniBoss1AdmecMarshall": ["Tan'Gida"],
    "GuildBoss12MiniBoss1DarkaTerminator": ["Baraquiel"],
    "GuildBoss4MiniBoss1OrksBigMek": ["Gibbascrapz", "Big Mek", "Mek"],
    "GuildBoss4MiniBoss2OrksNob": ["Tanksmasha", "Nob"],
    "GuildBoss6MiniBoss1TyranNeurothrope": ["Neuro"],
    "GuildBoss6MiniBoss2TyranWingedPrime": ["WP"],
    "GuildBoss7MiniBoss1AstraPrimarisPsy": ["Sibyll Devine"],
    "GuildBoss7MiniBoss2AstraOrdnance": ["Thaddeus Noble"],
    "GuildBoss3Minion3NecroMenhir": ["Triarchal Menhir", "Menhir"],
    "GuildBoss1MiniBoss1TyranWarriorLeviathan": ["Tyranid Prime"],
    "GuildBoss3Minion2NecroHapthatra": ["Hapthatra"],
}


def side_names(unit: str, ov: dict) -> list:
    """Every name of a side boss: its folder name first, then the other names."""
    first = side_name(unit, ov)
    return [n for n in [first] + SIDE_ALIASES.get(unit, []) if n]


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").casefold())


def tier_label(position: int) -> str:
    return f"L{position}" if position <= 5 else f"M{position - 5}"


def map_number(board: str | None) -> int | None:
    m = re.search(r"_(\d+)(?:_\d+)?$", board or "")
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------- reading the game config
def layouts_from_config(gb: dict) -> dict:
    """{config id: {position: slot}}; position 1-5 = L1-L5, 6-10 = M1-M5.
    slot = {type, boss_unit, board, map, sides: [{unit, board, map} left, right]}.
    Side bosses are the MiniBoss1 (left) / MiniBoss2 (right) encounters. Szarekh: both side fights are
    Menhirs, named after the Overlord guarding each (first encounter = left)."""
    layouts = {}
    for config_id, cfg in gb["guildBossSeasonDataConfigsGDTO"].items():
        slots = {}
        for tier in cfg["tiers"]:
            if tier["tier"] not in (TIER_LEGENDARY, TIER_MYTHIC):
                continue
            for s in tier["sets"]:
                if s["set"] >= SETS_PER_TIER:
                    continue
                slot, left, right, other = {"sides": []}, None, None, []
                for e in s["encounters"]:
                    unit = e["unitId"].split(":")[0]
                    board = e.get("boardId")
                    if e.get("guildBossEncounterType") == "Boss":
                        slot.update(type=e.get("bossType"), boss_unit=unit, board=board, map=map_number(board))
                    elif "MiniBoss1" in unit:
                        left = {"unit": unit, "board": board, "map": map_number(board)}
                    elif "MiniBoss2" in unit:
                        right = {"unit": unit, "board": board, "map": map_number(board)}
                    else:
                        guard = next((x.split(":")[0] for x in e.get("enemies") or []
                                      if re.search(r"Minion[12]", x)), unit)
                        other.append({"unit": guard, "board": board, "map": map_number(board)})
                if left or right:
                    slot["sides"] = [x for x in (left, right) if x]
                else:
                    slot["sides"] = other[:2]
                offset = 1 if tier["tier"] == TIER_LEGENDARY else 1 + SETS_PER_TIER
                slots[s["set"] + offset] = slot
        layouts[config_id] = slots
    return layouts


def season_clock(misc: dict, slot_offset: int, now: float | None = None):
    """(running season number, next season's start as epoch seconds). Seasons sit in fixed slots counted from
    firstSeasonStart and start bufferAfterSeasonEnd into their slot; slot_offset ties our numbers to the slots
    (S110 = slot 119, so 9). In the break between two seasons the one that just ended still counts as running,
    so 'next' is the one about to start. None if unknown."""
    try:
        first, dur = misc["firstSeasonStart"] / 1000, misc["seasonDuration"]
        buf = misc.get("bufferAfterSeasonEnd", 0)
        now = now or time.time()
        k = int((now - first) // dur)
        if now < first + k * dur + buf:  # slot k has begun but its season hasn't started yet
            k -= 1
        return k - slot_offset, first + (k + 1) * dur + buf
    except (KeyError, TypeError, ZeroDivisionError):
        return None, None


def season_times(misc: dict, season: int, slot_offset: int):
    """(start, end) of a season in epoch seconds: it starts bufferAfterSeasonEnd into its slot and ends
    bufferBeforeSeasonEnd before the slot is over (the Librarian's season_times)."""
    slot = misc["firstSeasonStart"] / 1000 + (season + slot_offset) * misc["seasonDuration"]
    return (slot + misc.get("bufferAfterSeasonEnd", 0),
            slot + misc["seasonDuration"] - misc.get("bufferBeforeSeasonEnd", 0))


def next_config(rotation: list, config_id: str):
    """The layout after config_id in the game's rotation (None if it isn't in the rotation any more)."""
    return rotation[(rotation.index(config_id) + 1) % len(rotation)] if config_id in rotation else None


def slot_keys(slot: dict, ov: dict) -> set:
    """{(name, map)} of a slot's boss and side bosses, names normalised."""
    keys = {(norm(boss_name(slot.get("boss_unit", ""), ov) or ""), slot.get("map"))}
    keys |= {(norm(side_name(s["unit"], ov) or ""), s["map"]) for s in slot.get("sides", [])}
    return {k for k in keys if k[0] and k[1]}


def find_current(layouts: dict, rotation: list, open_folders: set, ov: dict):
    """Which layout runs now, from the open folders {(tier, name, map)}: a tier counts when a folder with the
    same tier, boss (or side boss) and map number is open. Returns (current id, next id, scores).
    If two layouts in a row both match (next season's folders already exist), the earlier one is 'now'."""
    scores = {}
    for cid in rotation:
        slots = layouts.get(cid, {})
        scores[cid] = sum(1 for p in FOLDER_POSITIONS if p in slots and any(
            (tier_label(p), n, m) in open_folders for n, m in slot_keys(slots[p], ov)))
    good = [cid for cid in rotation if scores[cid] >= MIN_MATCH]
    if not good:
        return None, None, scores
    best = max(good, key=lambda c: scores[c])
    i = rotation.index(best)
    prev = rotation[i - 1]
    if prev in good and len(rotation) > 1:  # best = next season (already made); prev = now
        i -= 1
    elif len([c for c in good if scores[c] == scores[best]]) > 1:
        nxt = rotation[(i + 1) % len(rotation)]
        if nxt not in good:
            return None, None, scores  # two unrelated layouts match equally well: can't tell
    return rotation[i], rotation[(i + 1) % len(rotation)], scores


# ---------------------------------------------------------------- names
def load_overrides(path: str) -> dict:
    """season_names.json next to the database (optional):
        {"units":  {"<unit id>": "<folder name>"},   e.g. a boss or side boss the code doesn't know
         "forums": {"<folder name of the boss>": <forum channel id>},
         "skip":   ["L4 Thad", ...]}                 folders never to make (tier + name, map left out)"""
    if not os.path.exists(path):
        return {"units": {}, "forums": {}, "skip": []}
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    return {"units": d.get("units", {}), "forums": {k: int(v) for k, v in d.get("forums", {}).items()},
            "skip": [norm(x) for x in d.get("skip", [])]}


def boss_name(unit: str, ov: dict):
    if unit in ov["units"]:
        return ov["units"][unit]
    u = norm(unit)
    return next((name for name, keys, _ in BOSSES if any(k in u for k in keys)), None)


def side_name(unit: str, ov: dict):
    if unit in ov["units"]:
        return ov["units"][unit]
    if unit in SIDES:
        return SIDES[unit]
    u = norm(unit)
    return next((name for k, name in SIDE_KEYWORDS if k in u), None)


def forum_keywords(boss: str):
    return next((f for name, _, f in BOSSES if name == boss), (norm(boss),))


@dataclass
class Folder:
    title: str
    tier: str
    boss: str            # the main boss: whose forum it goes in
    name: str            # boss or side-boss name (for the tag)
    board: str | None
    problem: str = ""
    # filled in by bot.py
    forum: object = None
    tags: list = field(default_factory=list)
    action: str = ""     # new / reopen / exists / skip / error
    thread: object = None


def tier_position(tier: str) -> int:
    return int(tier[1:]) + (5 if tier[0] == "M" else 0)


def plan_folders(slots: dict, ov: dict) -> list[Folder]:
    """Folders for a season from FIRST_TIER up (default L4): the boss plus each side boss (its own map number);
    L1-L3, if included, get the boss only."""
    out = []
    for p in FOLDER_POSITIONS:
        if p < tier_position(FIRST_TIER):
            continue
        slot = slots.get(p)
        tier = tier_label(p)
        if not slot:
            out.append(Folder(f"{tier} ?", tier, "?", "?", None, f"{tier} is missing from the game config"))
            continue
        boss = boss_name(slot.get("boss_unit", ""), ov)
        if not boss:
            out.append(Folder(f"{tier} ? {slot.get('map') or '?'}", tier, "?", "?", slot.get("board"),
                              f"unknown boss `{slot.get('boss_unit')}`: add it to season_names.json"))
            continue
        out.append(Folder(f"{tier} {boss} {slot.get('map') or '?'}", tier, boss, boss, slot.get("board"),
                          "" if slot.get("map") else "no map number in the config"))
        if p < SIDE_FROM:
            continue
        for side in slot.get("sides", []):
            name = side_name(side["unit"], ov)
            f = Folder(f"{tier} {name or '?'} {side['map'] or '?'}", tier, boss, name or "?", side["board"])
            if not name:
                f.problem = f"unknown side boss `{side['unit']}`: add it to season_names.json"
            elif not side["map"]:
                f.problem = "no map number in the config"
            out.append(f)
    for f in out:
        if norm(f"{f.tier} {f.name}") in ov["skip"]:
            f.action = "skip"
    return out


def open_folder_keys(titles) -> set:
    """{(tier, name, map)} from thread titles like 'M1 Cawl 3' or 'M2 Avatar 4 - Lav' (theory posts left out)."""
    out = set()
    for t in titles:
        t = t.strip()
        m = FOLDER_TITLE.match(t)
        if m and not t.lower().endswith("theory"):
            out.add((m.group(1).upper(), norm(m.group(2)), int(m.group(3))))
    return out


def base_title(title: str) -> str:
    """'M1 Cawl 3 - Lav' -> 'm1 cawl 3' (team left out), for finding an existing folder."""
    m = FOLDER_TITLE.match(title.strip())
    return f"{m.group(1)} {m.group(2)} {m.group(3)}".casefold() if m else title.strip().casefold()


# ---------------------------------------------------------------- talking to Snowprint
class GameError(Exception):
    pass


async def config_version(session: aiohttp.ClientSession) -> str:
    uid, iid = os.getenv("TACTICUS_USER_ID"), os.getenv("TACTICUS_INSTALL_ID")
    if not (uid and iid):
        raise GameError("TACTICUS_USER_ID and TACTICUS_INSTALL_ID are missing from .env")
    payload = {"playerEvent": {"playerEventType": "APP_START", "playerEventData": {
        "appId": "loki", "apiVersion": "0.1", "os": "Windows 11  (10.0.26100) 64bit",
        "deviceType": "Desktop", "deviceName": "", "deviceId": iid, "locale": "en-US",
        "userId": uid, "appVersion": os.getenv("TACTICUS_APP_VERSION", "1.35.128.1782"),
        "universeVersion": "universe_not_needed", "installId": iid, "platform": "Windows",
        "store": "WebStore", "distribution": "Desktop"}}}
    async with session.post(f"{GAME_API}/userId/{uid}", json=payload,
                            timeout=aiohttp.ClientTimeout(total=30)) as r:
        data = await r.json(content_type=None)
    version = ((data or {}).get("eventResult", {}).get("eventResponseData") or {}).get("latestGlobalGameConfigVersion")
    if not version:
        raise GameError(f"the game didn't say which config version is current (HTTP {r.status})")
    return version


async def game_config(session: aiohttp.ClientSession, version: str, cache_dir: str) -> dict:
    """The game config for a version, downloaded once and kept in cache_dir (only the latest)."""
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"GlobalConfig.{version}.json")
    if not os.path.exists(path):
        async with session.get(CONFIG_URL.format(version), timeout=aiohttp.ClientTimeout(total=300)) as r:
            if r.status != 200:
                raise GameError(f"could not download the game config (HTTP {r.status})")
            data = await r.read()
        for old in os.listdir(cache_dir):
            if old.startswith("GlobalConfig."):
                os.remove(os.path.join(cache_dir, old))
        with open(path, "wb") as f:
            f.write(data)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


async def map_image(session: aiohttp.ClientSession, board: str | None) -> bytes | None:
    if not board:
        return None
    try:
        async with session.get(MAP_URL.format(board), timeout=aiohttp.ClientTimeout(total=60)) as r:
            return await r.read() if r.status == 200 else None
    except aiohttp.ClientError:
        return None
