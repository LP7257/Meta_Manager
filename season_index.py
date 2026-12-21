"""The #season-index message: the Theory Librarian's rules (design H), moved into this bot.

One message per season, content 'S116', one card per live slot (M3 at the top, L4 at the bottom):
    title  'M3 Lion 1' (boss as the guild writes it = its theory post's title, + map), padded so cards line up
    rows   Boss :emoji: [Lion Theory](link)
           ↳ Meta: [Lav](folder) · [Suits](folder)
           Left :emoji: [Baraqiel Theory](link)
           ...
    blue for Legendary, red for Mythic, the map as the thumbnail.
Nothing here talks to Discord; bot.py builds and sends it.
"""
import difflib
import re

IMAGE_CDN = "https://cdn.ezekiel.snowprintstudios.com/"
LEGENDARY_BLUE, MYTHIC_RED = 0x3498DB, 0xD9532B
CARD_TITLE_WIDTH = 34
L_TIER_TAG = re.compile(r"(mythic|legendary)", re.I)
INDEX_CONTENT = re.compile(r"S(\d+)(\n.*)?", re.S)

# Theory post emoji overrides (a server emoji by name), from the Librarian's config.json
POST_EMOJIS = {
    "Hapthara Theory": "GR_N_2_Menhir",
    "Mortarion Theory": "GR_DG_1_Mortarion",
    "Rotbone Theory": "C_DG_NauseousRotbone",
    "Corrodius Theory": "C_DG_Corrodius",
    "Gibba Theory": "C_O_Gibbascrapz",
}

# Team clues in a run: words in the caption first, else the unit emojis of the line-up
TEAM_WORDS = [("Lav", r"\blav(iscus)?\b"), ("Suits", r"\b(battle ?suits?|suits|bs)\b"),
              ("Zkar", r"\bz'?kar\b"), ("Mechs", r"\b(ad)?mechs?\b"), ("Neuro", r"\b(neuro|nt)\b")]
ADMECH = ("rho", "tangida", "actus", "vitruvius")
TAU = ("revas", "farsight", "darkstrider", "shadowsun")
TEAM_SHORT = {"battlesuits": "Suits", "battlesuit": "Suits", "bs": "Suits", "admech": "Mechs", "mech": "Mechs"}


def norm(s: str) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower())


def theory_name(title: str) -> str:
    """'Lion Theory' -> 'Lion'."""
    t = title.strip()
    return t[:-len("theory")].strip() if t.lower().endswith("theory") else t


def side_post(posts, names):
    """The side boss's theory post from its names (e.g. ['Winged Prime', 'WP']): exact, a short form
    ('Sibyll Theory' for Sibyll Devine) or the closest spelling ('Baraqiel' for Baraquiel). posts: objects
    with .name."""
    keys = {norm(theory_name(t.name)): t for t in posts}
    for name in map(norm, names):
        if name in keys:
            return keys[name]
        short = [k for k in keys if len(k) >= 3 and name.startswith(k)]
        if len(short) == 1:
            return keys[short[0]]
    for name in map(norm, names):
        hit = difflib.get_close_matches(name, list(keys), n=1, cutoff=0.7)
        if hit:
            return keys[hit[0]]
    return None


def row_for_folder(name: str, row_keys) -> str:
    """Which row ('Boss' / 'Left' / 'Right') a folder named e.g. 'Tank' belongs to. Side bosses first."""
    n = norm(name)
    return next((side for side, ks in reversed(row_keys)
                 if any(n == k or (min(len(n), len(k)) >= 3 and (n.startswith(k) or k.startswith(n))) for k in ks)),
                "Boss")


def run_team(text: str) -> str:
    """'Lav', 'Suits', 'Zkar', 'Mechs', 'Neuro' or '' for one run's caption."""
    plain = re.sub(r"<a?:\w+:\d+>", " ", text or "").lower()
    for team, pat in TEAM_WORDS:
        if re.search(pat, plain):
            return team
    emojis = [e.lower() for e in re.findall(r"<a?:(\w+):\d+>", text or "")]
    has = lambda *names: sum(any(n in e for e in emojis) for n in names)
    if has("laviscus"):
        return "Lav"
    if has("zkar"):
        return "Zkar"
    if has(*ADMECH) >= 2:
        return "Mechs"
    if has(*TAU) >= 2:
        return "Suits"
    if has("neurothrope"):
        return "Neuro"
    return ""


def damage_value(dmg: str) -> float:
    v = float(re.sub(r"[^\d.]", "", dmg or "") or 0)
    return v * (1000 if (dmg or "").upper().endswith("M") else 1)


def meta_line(gid: int, folders) -> str:
    """'↳ [Meta](link)' for one folder without a team, else '↳ Meta: [Lav](..) · [Suits](..)'.
    folders: [(team or '', 'thread id' or 'thread id/message id')]."""
    url = lambda tid: f"https://discord.com/channels/{gid}/{tid}"
    if len(folders) == 1 and not folders[0][0]:
        return f"↳ [Meta]({url(folders[0][1])})"
    short = lambda team: TEAM_SHORT.get(team.lower(), team)
    return "↳ Meta: " + " · ".join(f"[{short(team) or 'All'}]({url(tid)})" for team, tid in folders)


def card_title(label: str, short: str, map_no) -> str:
    """'M3 Lion 1' + invisible padding (blank Braille after a space) so every card is equally wide."""
    title = f"{label} {short} {map_no if map_no else '?'}"
    return title + " " + "⠀" * max(0, CARD_TITLE_WIDTH - len(title))


def card_key(title, description, color, thumb, footer=None):
    return (title, description, color, thumb, footer)
