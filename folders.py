"""Meta folder contents posts and season dividers: the Theory Librarian's rules, moved into this bot.

Nothing here talks to Discord; bot.py does that (every 15 min for contents, hourly for dividers).
State lives in the bot's SQLite database (tables folders + folder_runs, see db.py), seeded once from the
Librarian's folders.json.

A folder = a forum post in a boss forum titled like 'M2 Avatar 4 - Lav' or 'L5 Forcas 3'.
A run   = a message with a video attachment or a YouTube/Streamable link, also a forward (the forwarded
          original's caption is used). A video with no damage is a backup (↳) of the run before it.
Contents post (pinned, edited in place):
    Runs
    [1.9M M1 Lav Dante T1 Beam S104](link)
    ↳ [M1 Recovery if Kariyan dies](link)

    Other tiers
    [1.6M M2 Lav Psalm S107](link)
"""
import re

FOLDER_TITLE = re.compile(r"^([LM][1-5])\s+(.+?)\s+(\d+)(?:\s*-\s*(.+))?$")
DAMAGE = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)\s*([mk])\b", re.I)
TIER = re.compile(r"\b([LM][1-5])\b")
SEASON = re.compile(r"\bS\s?(\d{2,3})\b")
VIDEO_LINK = re.compile(r"https?://\S*(youtube\.com|youtu\.be|streamable\.com)\S*", re.I)
CONTENTS_HEAD = "Runs"
BOTTOM_PREFIX = "[↑ Contents]"
DIVIDER_PREFIX = "# ↑ S"
MAX_LEN = 2000


def is_folder_title(name: str):
    """The title's match for a meta folder, None for anything else (theory posts included)."""
    name = (name or "").strip()
    if name.lower().endswith("theory"):
        return None
    return FOLDER_TITLE.match(name)


def is_contents_text(text: str) -> bool:
    return (text or "").split("\n", 1)[0] == CONTENTS_HEAD


def parse_caption(text):
    """(damage, tier, season, label) from a run's caption, e.g. '1.08m jump back beam <@..>'
    -> ('1.08M', '', '', 'Jump back beam'). Missing parts come back as ''. Same rules as the Librarian."""
    text = text or ""
    m = DAMAGE.search(text)
    damage = f"{m.group(1).replace(',', '.')}{m.group(2).upper()}" if m else ""
    bare = None if m else re.match(r"\s*(\d\.\d{1,3})(?![\d.])", text)   # "1.89" alone = 1.89M
    if bare:
        damage = f"{bare.group(1)}M"
        text = text[bare.end():]
    t = TIER.search(text)
    s = SEASON.search(text)
    label = ""
    for raw in text.splitlines():
        line = re.sub(r"<a?:\w+:\d+>|<@[!&]?\d+>|https?://\S+|\*\*|__", " ", raw)
        line = DAMAGE.sub(" ", line)
        line = TIER.sub(" ", line)
        line = SEASON.sub(" ", line)
        line = re.sub(r"-+>|>", " ", line)
        line = re.sub(r"\s+", " ", line).strip(" -–:,.|+&#")
        if re.search(r"\w", line):
            label = line[0].upper() + line[1:]
            break
    return damage, t.group(1) if t else "", f"S{s.group(1)}" if s else "", label


def message_run(m):
    """{'text', 'src'} for a message holding a run (its own video, or the forwarded original's), else None.
    Works on discord.py Message objects."""
    ref = getattr(m, "reference", None)
    snaps = getattr(m, "message_snapshots", None) or []
    forward = bool(snaps) and ref is not None and str(getattr(ref, "type", "")).endswith("forward")
    src = snaps[0] if forward else m
    content = getattr(src, "content", "") or ""
    has_video = any((getattr(a, "content_type", None) or "").startswith("video") for a in src.attachments)
    if not has_video and not VIDEO_LINK.search(content):
        return None
    return {"text": content, "src": ref.message_id if forward else None}


def contents_body(gid, thread, f) -> str:
    """'Runs' = posted or forwarded into this folder, or at its tier; 'Other tiers' = the rest. Each line
    [DAMAGE TIER TEAM LABEL SEASON](video); backups (↳) stay under their run; folders with sections get one
    heading per variant, other folders show the team inline. Kept under Discord's 2000 characters."""
    base = f"https://discord.com/channels/{gid}"
    sections = f.get("sections", False)

    def line(r):
        text = " ".join(x for x in (r["damage"], r["tier"], "" if sections else r["team"],
                                    r["label"], r["season"]) if x)
        return ("↳ " if r.get("backup") else "") + f"[{text}]({base}/{r['thread']}/{r['msg']})"

    groups = []
    for r in f["runs"]:
        if r.get("backup") and groups:
            groups[-1].append(r)
        else:
            groups.append([r])

    def block(gs):
        if sections:
            order = [""]
            for g in gs:
                if g[0]["team"] not in order:
                    order.append(g[0]["team"])
            gs = [g for team in order for g in gs if g[0]["team"] == team]
        out, last = [], None
        for g in gs:
            if sections and g[0]["team"] and g[0]["team"] != last:
                out.append(g[0]["team"])
            last = g[0]["team"]
            out += [line(r) for r in g]
        return out

    here = [g for g in groups if str(g[0]["thread"]) == str(thread) or g[0]["tier"] == f["tier"]]
    other = [g for g in groups if g not in here]
    lines = [CONTENTS_HEAD] + (block(here) or [f"None at {f['tier']} yet"])
    if other:
        lines += ["", "Other tiers"] + block(other)
    out, dropped = [], 0
    for i, ln in enumerate(lines):  # too long: keep the top, say how many lines are left out
        if len("\n".join(out + [ln])) > MAX_LEN - 40:
            dropped = sum(1 for x in lines[i:] if x.startswith(("[", "↳")))
            break
        out.append(ln)
    if dropped:
        out.append(f"-# …and {dropped} more")
    return "\n".join(out)


def divider_text(season: int, slots: list[str]) -> str:
    """'# ↑ S115 M3 Map 1' (a boss live at two tiers lists both)."""
    return f"{DIVIDER_PREFIX}{season} " + " ".join(slots)
