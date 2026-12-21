"""Meta Runs bot: hierarchical (destination -> ordered runs, notes and taken-over posts) in Discord."""
import asyncio
import datetime as dt
import io
import json
import logging
import os
import re
import time
from zoneinfo import ZoneInfo
from functools import partial

import aiohttp
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

from db import DB, name_key
import media
import season
import folders
import season_index as sx

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))
log = logging.getLogger("metabot")
logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_ID = int(os.environ["GUILD_ID"])
GUILD = discord.Object(GUILD_ID)
ADMIN_CHANNEL_ID = int(os.environ["ADMIN_CHANNEL_ID"])
ARCHIVE_CHANNEL_ID = int(os.environ["ARCHIVE_CHANNEL_ID"])

META_NOTICE = "Update meta runs in https://eyeofterror.win/meta-runs"
NOMENTION = discord.AllowedMentions.none()
VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
USER_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)
PANEL_TEXT_BUDGET = 3500  # characters of the destination list on the panel (Discord limit ~4000 per message)
CLEAR_PASSWORD = os.getenv("CLEAR_PASSWORD", "admin")
SEASON_PASSWORD = os.getenv("SEASON_PASSWORD", "admin1")
META_CATEGORY_ID = int(os.getenv("META_CATEGORY_ID", "1464592412344320186"))  # "GR Meta & Theory"
SEASON_SLOT_OFFSET = int(os.getenv("SEASON_SLOT_OFFSET", "9"))  # game season slot = our season number + 9
# The Theory Librarian's jobs (contents posts every 15 min, dividers at season end). Turn on with 1 only once
# the Librarian's own timers are stopped, or the two bots fight over the same messages.
LIBRARIAN_JOBS = os.getenv("LIBRARIAN_JOBS", "0") == "1"
SEASON_ANCHOR = os.getenv("SEASON_ANCHOR", "115:guild_boss_season_config_1")  # a known season = game layout
LIVE_POSITIONS = range(4, 9)          # L4..M3: the tiers on the index, with dividers
SEASON_INDEX_CHANNEL_ID = int(os.getenv("SEASON_INDEX_CHANNEL_ID", "1555161277418971136"))
ROLLOVER_DELAY_H = 2                  # dividers this long after a season ends
ACCENT = discord.Colour.from_rgb(124, 92, 255)
INFO_IMAGE = os.path.join(BASE_DIR, "assets", "info.png")
DB_PATH = os.getenv("DB_PATH") or os.path.join(BASE_DIR, "meta.db")

# Season: SEASON_START on SEASON_START_DATE, +1 every SEASON_DAYS days after that (dates in SEASON_TZ).
SEASON_START = int(os.getenv("SEASON_START", "115"))
SEASON_START_DATE = dt.date.fromisoformat(os.getenv("SEASON_START_DATE", "2026-12-01"))
SEASON_DAYS = int(os.getenv("SEASON_DAYS", "14"))
SEASON_TZ = ZoneInfo(os.getenv("SEASON_TZ", "Europe/Helsinki"))
SEASON_RE = re.compile(r"^S?(\d{1,3})$", re.I)
TIER_RE = re.compile(r"^([A-Za-z])\s*(\d+)$")


def current_season(today: dt.date | None = None) -> str:
    today = today or dt.datetime.now(SEASON_TZ).date()
    n = SEASON_START + max(0, (today - SEASON_START_DATE).days // SEASON_DAYS)
    return f"S{n:03d}"


def normalize_season(text: str) -> str | None:
    """'S115', 's115' or '115' -> 'S115'. None if it is not a season."""
    m = SEASON_RE.match(text.strip())
    return f"S{int(m.group(1)):03d}" if m else None


def normalize_tier(text: str) -> str | None:
    """'M3', 'm3' or 'M 3' -> 'M3' (one letter + a number). None if the format is wrong."""
    m = TIER_RE.match(text.strip())
    return f"{m.group(1).upper()}{m.group(2)}" if m else None


# ---------------------------------------------------------------- helpers
def format_run(r: dict) -> str:
    """Run:
        -# Tier - Damage - Season     (small text)
        **Variant**                   (bold, only if given)
        <empty line>
        Notes                         (exactly as typed, only if given)
    Note / taken-over post: its text."""
    if r.get("kind") in ("note", "post"):
        return r["notes"] or ""
    head = " - ".join(x for x in (r["tier"], r["damage"], r.get("season")) if x)
    parts = [f"-# {head}"]
    if r["version"]:
        parts.append(f"**{r['version']}**")
    if r["notes"]:
        parts += ["", r["notes"]]
    return "\n".join(parts)


def _first_line(text: str | None, limit: int) -> str:
    line = next((x.strip() for x in (text or "").split("\n") if x.strip()), "")
    return (line[:limit - 1] + "…") if len(line) > limit else line


def item_label(r: dict) -> str:
    """Short label for lists and menus. A run is 'variant - damage' (just the damage if it has no variant)."""
    if r.get("kind") == "note":
        return "📝 " + (_first_line(r["notes"], 60) or "(media)")
    if r.get("kind") == "post":
        who = f"{r['author']}: " if r.get("author") else ""
        return "📎 " + who + (_first_line(r["notes"], 50) or "attachment")
    return f"{r['version']} - {r['damage']}" if r.get("version") else (r["damage"] or "-")


def tier_from_name(name: str | None) -> str:
    """Tier preset from a folder name: its first letter and number, 'M3 Lion 1' -> 'M3'. '' if none."""
    m = re.match(r"\s*([A-Za-z])\s*(\d+)\b", name or "")
    return f"{m.group(1).upper()}{m.group(2)}" if m else ""


def dest_option(d: dict, **kw) -> discord.SelectOption:
    """A destination in a dropdown menu. WIP folders get a 🚧 marker and 'WIP' (never in the thread name)."""
    if d.get("wip"):
        return discord.SelectOption(label=d["name"][:100], value=str(d["id"]), emoji="🚧", description="WIP", **kw)
    return discord.SelectOption(label=d["name"][:100], value=str(d["id"]), **kw)


def is_librarian_text(text: str | None) -> bool:
    """The Theory Librarian's contents post ('Runs' heading) or its '[↑ Contents](…)' link."""
    t = (text or "").lstrip()
    return t.startswith("[↑ Contents]") or t.split("\n", 1)[0].strip() == "Runs"


def link_label(r: dict) -> str:
    """Shown after the ordinal in the confirmation: 'variant - damage' (variant only if it exists)."""
    if r.get("kind") == "note":
        return "📝 " + (_first_line(r["notes"], 40) or "media")
    if r.get("kind") == "post":
        return "📎 " + (_first_line(r["notes"], 40) or "post")
    return f"{r['version']} - {r['damage']}" if r["version"] else r["damage"]


def parse_run_text(text: str | None) -> dict:
    """Best-effort reverse of format_run, used when importing posts that already exist in a thread.
    Understands the current format (-# Tier - Damage - Season / **Variant** / notes) and the old one
    (Tier / Version - Damage / notes)."""
    lines = (text or "").split("\n")
    first = lines[0].strip() if lines else ""
    if first.startswith("-#"):
        head = [x.strip() for x in first[2:].split(" - ")]
        season = normalize_season(head[-1]) if len(head) >= 3 else None
        if season:
            head = head[:-1]
        tier = head[0] if head else ""
        damage = " - ".join(head[1:])
        rest = lines[1:]
        version = None
        if rest and rest[0].strip().startswith("**") and rest[0].strip().endswith("**") and len(rest[0].strip()) > 4:
            version, rest = rest[0].strip()[2:-2].strip(), rest[1:]
        while rest and not rest[0].strip():
            rest = rest[1:]
        notes = "\n".join(rest)
    else:
        tier = first
        second = lines[1].strip() if len(lines) > 1 else ""
        if " - " in second:
            version, damage = (x.strip() for x in second.split(" - ", 1))
        else:
            version, damage = None, second
        notes = "\n".join(lines[2:]) if len(lines) > 2 else ""
        season = None
    return {"tier": tier or "-", "damage": damage or "-", "version": version or None, "season": season or "",
            "notes": notes if notes.strip() else None}


def is_video(a: discord.Attachment) -> bool:
    return (a.content_type or "").startswith("video/") or a.filename.lower().endswith(VIDEO_EXT)


def is_image(a: discord.Attachment) -> bool:
    return (a.content_type or "").startswith("image/") or a.filename.lower().endswith(IMAGE_EXT)


def is_media(a: discord.Attachment) -> bool:
    return is_image(a) or is_video(a)


async def staff_only(interaction: discord.Interaction) -> bool:
    # Access is controlled by channel permissions; the bot only works in the admin channel.
    if interaction.channel_id != ADMIN_CHANNEL_ID:
        await interaction.response.send_message("This can only be used in the admin channel.", ephemeral=True)
        return False
    return True


def describe_forbidden(error: Exception) -> str:
    """For a 403: which request and which channel/thread the bot could not reach."""
    err = getattr(error, "original", error)
    if not isinstance(err, discord.Forbidden):
        return ""
    url = str(getattr(err.response, "url", "") or "")
    method = getattr(err.response, "method", "") or ""
    path = url.split("/api/v10", 1)[-1] if "/api/" in url else url
    names = []
    for cid in re.findall(r"/channels/(\d+)", path):
        ch = bot.get_channel(int(cid))
        kind = "thread" if isinstance(ch, discord.Thread) else "channel"
        names.append(f"{kind} **{ch.name}** (<#{cid}>)" if ch else f"channel id `{cid}` (the bot cannot see it)")
    where = ", ".join(names) or "the server"
    return (f"\nThe bot was denied access to {where}.\nRequest: `{method} {path}`\n"
            "Run `/check` to see which permissions are missing.")


async def report_error(interaction: discord.Interaction, error: Exception):
    log.error("Interaction error", exc_info=error)
    msg = (f"Error: `{type(error).__name__}: {error}`" + describe_forbidden(error))[:1900]
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


async def send_confirmation(interaction: discord.Interaction, items: list):
    """Ephemeral message: '<n>. <version - damage> <link>' for each just-sent post, in order, then the notice.
    items = [(item_dict, message), ...]"""
    lines = [f"{i}. {link_label(r)} {m.jump_url}" for i, (r, m) in enumerate(items, 1)] or ["(no new messages)"]
    lines += ["", META_NOTICE]
    buf = ""
    for line in lines:
        if len(buf) + len(line) + 1 > 1900:
            await interaction.followup.send(buf, ephemeral=True)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        await interaction.followup.send(buf, ephemeral=True)


async def ask_upload(interaction: discord.Interaction, accept, timeout=300):
    """Wait for the user to post a matching attachment in this channel. Returns (message, attachment) or None."""
    def check(m):
        return (m.author.id == interaction.user.id and m.channel.id == interaction.channel_id
                and m.attachments)
    try:
        msg = await bot.wait_for("message", check=check, timeout=timeout)
    except asyncio.TimeoutError:
        await interaction.followup.send("Timed out. Nothing was changed.", ephemeral=True)
        return None
    att = next((a for a in msg.attachments if accept(a)), None)
    if not att:
        await interaction.followup.send("That message had no supported file. Start again.", ephemeral=True)
        return None
    return msg, att


async def safe_delete(msg: discord.Message):
    try:
        await msg.delete()
    except discord.HTTPException:
        pass


async def stage_files(stage: media.Stage, attachments, progress=None) -> list[discord.File]:
    """Attachments -> upload-ready files on disk; videos over the size limit are compressed first."""
    if any(is_video(a) and a.size > media.LIMIT for a in attachments) and not media.ffmpeg_available():
        raise RuntimeError("the bot cannot find ffmpeg/ffprobe (looked in PATH and the usual install folders). "
                           "Install ffmpeg (Linux: sudo apt install ffmpeg) and restart the bot, or set "
                           "FFMPEG_DIR in .env to the folder that contains ffmpeg")
    return await stage.files(attachments, is_video, progress)


async def archive_image(att: discord.Attachment, label: str) -> tuple[int, int]:
    """Keeps an image in the archive channel (the bot's memory). Returns (channel_id, message_id)."""
    archive = await bot.channel(ARCHIVE_CHANNEL_ID)
    a = await archive.send(content=label, file=await att.to_file(), allowed_mentions=NOMENTION)
    return a.channel.id, a.id


# ---------------------------------------------------------------- bot
class MetaBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # needed to receive uploads, to import posts and to take over posts
        super().__init__(command_prefix="!", intents=intents)
        self.db = DB(DB_PATH)
        self._locks: dict[int, asyncio.Lock] = {}
        self._img_cache: dict[tuple[int, int], tuple[str, bytes]] = {}
        self._resumed = False

    def lock(self, dest_id: int) -> asyncio.Lock:
        return self._locks.setdefault(dest_id, asyncio.Lock())

    async def setup_hook(self):
        self.add_view(PanelLayout())  # keeps the panel buttons alive after restarts
        await self.tree.sync(guild=GUILD)

    async def on_ready(self):
        log.info("Logged in: %s | Meta bot v9 | admin=%s archive=%s", self.user, ADMIN_CHANNEL_ID,
                 ARCHIVE_CHANNEL_ID)
        if not os.path.exists(INFO_IMAGE):
            log.warning("assets/info.png not found: the /info message will have no image")
        log.info("Videos over %.1f MB are compressed (97%% of MAX_UPLOAD_MB)", media.LIMIT / 1e6)
        media.clean_leftovers()
        if not media.ffmpeg_available():
            log.warning("ffmpeg/ffprobe not found: videos over %d MB cannot be compressed", media.LIMIT // 10**6)
        else:
            log.info("ffmpeg: %s", media.ffmpeg_path())
        if self._resumed:
            return
        self._resumed = True
        for d in self.db.destinations():  # resume interrupted publishes
            try:
                await self.publish_pending(d["id"])
            except Exception:
                log.exception("Could not resume publishing (destination %s)", d["id"])
        # Catch up on what happened while the bot was offline: posts deleted by hand drop off the list,
        # new posts by people are taken in (this replaced the Sync posts and Republish buttons).
        for d in self.db.destinations():
            try:
                res = await reconcile(d["id"], adopt=True)
                if any(res.values()):
                    log.info("Startup check %s: %s", d["name"], res)
            except Exception:
                log.exception("Startup check failed (destination %s)", d["id"])
        await self.refresh_panel()
        import_librarian_state()
        if LIBRARIAN_JOBS:
            for loop in (contents_loop, season_loop):
                if not loop.is_running():
                    loop.start()
            log.info("Librarian jobs on: contents every 15 min, season check hourly")
        else:
            log.info("Librarian jobs off (LIBRARIAN_JOBS=1 turns them on)")

    async def on_message(self, message: discord.Message):
        """Posts that other people add to a managed thread (a forward, a screenshot, a comment) are taken
        over automatically, so they can be moved, reordered and deleted like every other item."""
        ch = message.channel
        if not isinstance(ch, discord.Thread) or message.author.bot:  # bots (this one, the Librarian, webhooks)
            return
        if message.id == ch.id or message.type not in USER_MESSAGE_TYPES:  # starter post / system messages
            return
        dest = self.db.destination_by_thread(ch.id)
        if not dest or not dest["auto_capture"]:
            return
        busy = self.lock(dest["id"]).locked()  # posted while the bot is re-posting: it must go after those
        try:
            item = await adopt_message(dest["id"], message, pending=busy)
            if item and busy:
                await self.publish_pending(dest["id"])
        except Exception:
            log.exception("Could not take over post %s", message.id)
            return
        if item:
            await self.refresh_panel()

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        await self.forget_deleted([payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        await self.forget_deleted(list(payload.message_ids))

    async def forget_deleted(self, message_ids):
        """A published item's message was deleted in Discord (by hand, not by the bot): the item drops off the
        list. Its archive copy stays until Clear all. Messages the bot deletes itself when re-posting are no
        longer tracked at that point, so they never match here."""
        changed = False
        for mid in message_ids:
            r = self.db.run_by_post(mid)
            if not r:
                continue
            async with self.lock(r["destination_id"]):
                r = self.db.run_by_post(mid)  # may have been re-posted or deleted while waiting
                if r:
                    self.db.forget_run(r["id"], item_label(r), "message deleted in Discord")
                    log.info("Item %s dropped: its message %s was deleted in Discord", r["id"], mid)
                    changed = True
        if changed:
            await self.refresh_panel()

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent):
        """A linked thread was deleted in Discord: the destination drops off the panel (archive copies stay)."""
        d = self.db.destination_by_thread(payload.thread_id)
        if d:
            self.db.deactivate(d["id"])
            log.info("Destination %s unlinked: its thread was deleted in Discord", d["name"])
            await self.refresh_panel()

    async def channel(self, channel_id: int):
        return self.get_channel(channel_id) or await self.fetch_channel(channel_id)

    # ---- images kept in the archive channel
    async def fetch_image(self, channel_id: int, message_id: int):
        key = (channel_id, message_id)
        if key in self._img_cache:
            return self._img_cache[key]
        try:
            ch = await self.channel(channel_id)
            msg = await ch.fetch_message(message_id)
            if not msg.attachments:
                return None
            att = msg.attachments[0]
            self._img_cache[key] = (att.filename, await att.read())
        except (discord.NotFound, discord.Forbidden):
            return None
        return self._img_cache[key]

    @staticmethod
    def make_file(prefix: str, fetched) -> discord.File:
        name, data = fetched
        ext = os.path.splitext(name)[1].lower() or ".png"
        return discord.File(io.BytesIO(data), filename=f"{prefix}{ext}")

    async def image_file(self, dest: dict):
        if not dest["image_message_id"]:
            return None
        got = await self.fetch_image(dest["image_channel_id"], dest["image_message_id"])
        return self.make_file("image", got) if got else None

    # ---- the panel and the info message (both live in the admin channel, info above panel)
    async def render_panel(self):
        """Builds the panel layout (a compact list of every destination; no image files needed)."""
        dests = self.db.destinations()
        files, thumbs = [], {}
        counts = {d["id"]: (self.db.count_runs(d["id"]), self.db.count_notes(d["id"]),
                            self.db.count_posts(d["id"])) for d in dests}
        return PanelLayout(dests, counts, thumbs), files

    async def refresh_panel(self):
        cid, mid = self.db.get_setting("panel_channel_id"), self.db.get_setting("panel_message_id")
        if not (cid and mid):
            return
        try:
            ch = await self.channel(int(cid))
            view, files = await self.render_panel()
            await ch.get_partial_message(int(mid)).edit(view=view, attachments=files)
        except discord.NotFound:
            self.db.del_setting("panel_message_id")
        except discord.HTTPException:
            log.exception("Could not refresh the panel")

    async def _replace_message(self, key: str, view, files):
        """Posts a new layout message in the admin channel, remembers it, deletes the previous one."""
        ch = await self.channel(ADMIN_CHANNEL_ID)
        old = (self.db.get_setting(f"{key}_channel_id"), self.db.get_setting(f"{key}_message_id"))
        msg = await ch.send(view=view, files=files)
        self.db.set_setting(f"{key}_channel_id", msg.channel.id)
        self.db.set_setting(f"{key}_message_id", msg.id)
        if all(old):
            try:
                await self.delete_msg(int(old[0]), int(old[1]))
            except discord.HTTPException:
                pass
        return msg

    async def post_panel(self):
        view, files = await self.render_panel()
        return await self._replace_message("panel", view, files)

    async def post_info(self):
        files = [discord.File(INFO_IMAGE, filename="info.png")] if os.path.exists(INFO_IMAGE) else []
        return await self._replace_message("info", InfoLayout(files[0] if files else None), files)

    # ---- threads and publishing
    async def ensure_thread(self, dest_id: int) -> discord.Thread:
        dest = self.db.destination(dest_id)
        if dest["thread_id"]:
            try:
                th = await self.channel(dest["thread_id"])
                if th.archived:
                    await th.edit(archived=False)
                return th
            except discord.NotFound:
                self.db.reset_thread(dest_id)  # thread was deleted: everything gets republished
        forum = await self.channel(dest["forum_channel_id"])
        wanted = {int(x) for x in dest["tag_ids"].split(",") if x}
        tags = [t for t in forum.available_tags if t.id in wanted]
        if not tags and getattr(forum.flags, "require_tag", False) and forum.available_tags:
            tags = [forum.available_tags[0]]
        kw = {"applied_tags": tags} if tags else {}
        file = await self.image_file(dest)
        if file:  # starter post = the image instead of text
            res = await forum.create_thread(name=dest["name"][:100], file=file,
                                            allowed_mentions=NOMENTION, **kw)
        else:
            res = await forum.create_thread(name=dest["name"][:100], content=f"**{dest['name']}**",
                                            allowed_mentions=NOMENTION, **kw)
        self.db.set_thread(dest_id, res.thread.id)
        return res.thread

    async def archive_payload(self, run: dict, stage: media.Stage):
        """Files (streamed to the stage's temp dir, not into memory) and, for taken-over posts, rich embeds
        stored in the archive message of an item."""
        ch = await self.channel(run["archive_channel_id"])
        msg = await ch.fetch_message(run["archive_message_id"])
        files = await stage.files(msg.attachments)
        embeds = [e for e in msg.embeds if e.type == "rich"] if run.get("kind") == "post" else []
        return files, embeds

    async def archive_has_files(self, run: dict) -> bool:
        ch = await self.channel(run["archive_channel_id"])
        return bool((await ch.fetch_message(run["archive_message_id"])).attachments)

    async def edit_text(self, channel_id, message_id, text):
        ch = await self.channel(channel_id)
        return await ch.get_partial_message(message_id).edit(content=text)

    async def edit_message(self, channel_id, message_id, text, files):
        """Edits text and replaces the attachments (empty list = remove them)."""
        ch = await self.channel(channel_id)
        return await ch.get_partial_message(message_id).edit(content=text, attachments=files)

    async def delete_msg(self, channel_id, message_id):
        try:
            ch = await self.channel(channel_id)
            if isinstance(ch, discord.Thread) and ch.archived:
                await ch.edit(archived=False)
            await ch.get_partial_message(message_id).delete()
        except discord.NotFound:
            pass

    async def flush_deletes(self):
        for ch, mid in self.db.pending_deletes():
            try:
                await self.delete_msg(ch, mid)
            except discord.HTTPException:
                log.exception("Could not delete old message (the bot needs Manage Messages for posts "
                              "made by other people)")
                continue
            self.db.clear_delete(ch, mid)

    async def publish_pending(self, dest_id: int) -> list[tuple[dict, discord.Message]]:
        """Re-sends all items flagged needs_publish in order, from the archive.
        New message IDs are saved before old messages are deleted; an interrupted job resumes later.
        Returns [(item, message), ...] in the order they were posted."""
        sent = []
        async with self.lock(dest_id):
            if self.db.pending_runs(dest_id):
                thread = await self.ensure_thread(dest_id)
                for run in self.db.pending_runs(dest_id):
                    async with media.Stage() as st:  # temp files live only while this item is being sent
                        files, embeds = await self.archive_payload(run, st)
                        kw = {"embeds": embeds} if embeds else {}
                        msg = await thread.send(content=format_run(run) or None, files=files,
                                                allowed_mentions=NOMENTION, **kw)
                    self.db.set_posted(run["id"], thread.id, msg.id)
                    sent.append((run, msg))
            await self.flush_deletes()
        return sent


bot = MetaBot()


@bot.tree.error
async def on_tree_error(interaction, error):
    await report_error(interaction, error)


@bot.tree.command(name="panel", description="Post the admin panel in the admin channel", guild=GUILD)
async def panel_cmd(interaction: discord.Interaction):
    if not await staff_only(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    await bot.post_panel()
    await interaction.followup.send("Panel posted.", ephemeral=True)


NEEDED = {
    "view_channel": "View Channel",
    "read_message_history": "Read Message History",
    "send_messages": "Send Messages",
    "send_messages_in_threads": "Send Messages in Threads/Posts",
    "create_public_threads": "Create Posts",
    "manage_threads": "Manage Threads/Posts",
    "manage_messages": "Manage Messages",
    "attach_files": "Attach Files",
    "embed_links": "Embed Links",
    "pin_messages": "Pin Messages",
}
NEEDED_BY_KIND = {
    "admin": ("view_channel", "read_message_history", "send_messages", "manage_messages", "attach_files",
              "embed_links"),
    "archive": ("view_channel", "read_message_history", "send_messages", "manage_messages", "attach_files",
                "embed_links"),
    "forum": tuple(NEEDED),
}


@bot.tree.command(name="check", description="Show which permissions the bot is missing", guild=GUILD)
async def check_cmd(interaction: discord.Interaction):
    if not await staff_only(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    guild, me = interaction.guild, interaction.guild.me
    targets = []
    for kind, cid in (("admin", ADMIN_CHANNEL_ID), ("archive", ARCHIVE_CHANNEL_ID)):
        ch = guild.get_channel(cid)
        targets.append((kind, ch, cid))
    for f in guild.forums:
        targets.append(("forum", f, f.id))
    lines, ok = [], 0
    for kind, ch, cid in targets:
        if ch is None:
            lines.append(f"❌ {kind} channel `{cid}`: the bot cannot see it at all (wrong id in .env, or no "
                         "View Channel)")
            continue
        perms = ch.permissions_for(me)
        missing = [NEEDED[p] for p in NEEDED_BY_KIND[kind] if not getattr(perms, p)]
        if missing:
            lines.append(f"❌ {kind} {ch.mention}: missing " + ", ".join(missing))
        else:
            ok += 1
    if not guild.forums:
        lines.append("⚠️ The bot cannot see any forum channels.")
    head = f"Checked {len(targets)} channels as **{me.display_name}**: {ok} OK."
    await interaction.followup.send((head + "\n" + "\n".join(lines) if lines else head + " Nothing missing.")
                                    [:1900], ephemeral=True)


@bot.tree.command(name="info", description="Post the usage guide above the admin panel", guild=GUILD)
async def info_cmd(interaction: discord.Interaction):
    if not await staff_only(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    await bot.post_info()
    await bot.post_panel()  # re-posted so it always sits below the info message
    await interaction.followup.send("Info posted. The panel was moved below it.", ephemeral=True)


async def run_publish(interaction: discord.Interaction, dest_id: int):
    try:
        sent = await bot.publish_pending(dest_id)
    except Exception as e:
        log.exception("Publish failed")
        await interaction.followup.send(
            f"Publishing was interrupted: {e}\nProgress is saved and will resume automatically on the "
            "next change or restart.", ephemeral=True)
        return
    await send_confirmation(interaction, sent)
    await bot.refresh_panel()


# ---------------------------------------------------------------- taking over posts made by other people
def message_payload(message: discord.Message):
    """Text, attachments and rich embeds of a message. For a forwarded message the content lives in its
    snapshot, so that is included too."""
    text = message.content or ""
    attachments = list(message.attachments)
    embeds = [e for e in message.embeds if e.type == "rich"]
    for snap in getattr(message, "message_snapshots", None) or []:
        if snap.content:
            text = f"{text}\n{snap.content}" if text else snap.content
        attachments += list(snap.attachments)
        embeds += [e for e in snap.embeds if e.type == "rich"]
    return text, attachments[:10], embeds[:10]


async def adopt_message(dest_id: int, message: discord.Message, *, index: int | None = None,
                        pending: bool = False) -> dict | None:
    """Takes over a post someone else made in the destination's thread.

    A copy (text, files, rich embeds) goes to the archive channel, the item is registered with the original
    message as its published post, and from then on it is moved, reordered and deleted like any other item.
    index = place in the order (None = last). pending = flag it (and everything after it) for re-posting.
    Returns the item, or None when there was nothing to take (empty message, a bot's post, or already known).
    Bots' posts (the Theory Librarian's contents post and its '↑ Contents' link, webhooks) are never taken."""
    if message.author.bot:
        return None
    text, attachments, embeds = message_payload(message)
    if not (text.strip() or attachments or embeds):
        return None
    if len(text) > 2000:
        log.warning("Post %s is longer than 2000 characters; the copy is cut", message.id)
        text = text[:2000]
    async with bot.lock(dest_id):
        if bot.db.run_by_post(message.id):
            return None
        archive = await bot.channel(ARCHIVE_CHANNEL_ID)
        async with media.Stage() as st:
            files = await stage_files(st, attachments)  # videos over the limit are compressed
            arch = await archive.send(content=text or None, files=files, embeds=embeds,
                                      allowed_mentions=NOMENTION)
        others_pending = bool(bot.db.pending_runs(dest_id))
        item = {"kind": "post", "damage": "", "tier": "", "version": None, "team": "",
                "notes": text or None, "author": message.author.display_name}
        rid = bot.db.insert_run(dest_id, item, arch.channel.id, arch.id)
        if index is not None:
            ids = bot.db.order(dest_id)
            ids.remove(rid)
            ids.insert(min(index, len(ids)), rid)
            bot.db.set_order(dest_id, ids)
        bot.db.set_posted(rid, message.channel.id, message.id)
        if pending or others_pending:  # it must end up after the items that are about to be re-posted
            ids = bot.db.order(dest_id)
            bot.db.mark_pending(ids[ids.index(rid):])
        return bot.db.run(rid)


async def sync_thread_posts(dest_id: int, thread: discord.Thread) -> int:
    """Takes over every message by a person in the thread the bot does not know yet. Each one is placed where
    it chronologically belongs, so nothing has to be re-posted. Messages from before the destination's
    capture point (a thread linked with 'Link only') are left alone. Returns the count."""
    await bot.publish_pending(dest_id)  # published message ids must match the stored order first
    after = bot.db.destination(dest_id).get("capture_from")
    taken = 0
    async for m in thread.history(limit=None, oldest_first=True,
                                  after=discord.Object(after) if after else None):
        if m.id == thread.id or m.type not in USER_MESSAGE_TYPES:
            continue
        if m.author.bot:
            continue
        if bot.db.run_by_post(m.id):
            continue
        idx = bot.db.count_posted_before(dest_id, m.id)
        if await adopt_message(dest_id, m, index=idx):
            taken += 1
    return taken


async def reconcile(dest_id: int, adopt: bool = False) -> dict:
    """Makes the list match the thread as it is right now.
    • An item whose message was deleted by hand drops off the list. Its archive copy stays until Clear all.
    • Items an older version took over from a bot (the Theory Librarian's contents post and '↑ Contents'
      link) are removed for good, archive copy included; a copy this bot re-posted of one is deleted too.
    • adopt=True (at startup): posts by people made while the bot was offline are taken in (was 'Sync posts').
    • The thread itself was deleted: the destination is unlinked.
    Returns counts: dropped, librarian, taken, unlinked."""
    res = {"dropped": 0, "librarian": 0, "taken": 0, "unlinked": 0}
    d = bot.db.destination(dest_id)
    if not d or not d["active"] or not d["thread_id"]:
        return res

    def unlink():
        bot.db.deactivate(dest_id)
        res["unlinked"] = 1
        log.info("Destination %s unlinked: its thread no longer exists", d["name"])
        return res

    try:
        thread = await bot.channel(d["thread_id"])
    except discord.NotFound:
        return unlink()
    except discord.Forbidden:
        return res  # cannot see it: leave everything as it is
    me = bot.user.id if bot.user else 0
    async with bot.lock(dest_id):
        try:
            present = {m.id: m async for m in thread.history(limit=None)}
        except discord.NotFound as e:
            if getattr(e, "code", None) == 10003:  # Unknown Channel
                return unlink()
            raise
        except discord.Forbidden:
            return res
        for r in bot.db.runs(dest_id):
            mid = r["post_message_id"]
            if not mid:
                continue  # waiting for its first publish
            m = present.get(mid)
            junk = r["kind"] == "post" and (
                (m is not None and m.author.bot and m.author.id != me)
                or (is_librarian_text(r["notes"]) and (m is None or m.author.bot)))
            if junk:
                if m is not None and m.author.id == me:
                    await bot.delete_msg(r["post_channel_id"], mid)  # our own re-posted copy of it
                try:
                    await bot.delete_msg(r["archive_channel_id"], r["archive_message_id"])
                except discord.HTTPException:
                    pass
                bot.db.delete_run(r["id"])
                res["librarian"] += 1
            elif m is None:
                bot.db.forget_run(r["id"], item_label(r), "message deleted in Discord (found by check)")
                res["dropped"] += 1
        bot.db.set_order(dest_id, bot.db.order(dest_id))
    if adopt and d["auto_capture"]:
        res["taken"] = await sync_thread_posts(dest_id, thread)
    return res


async def check_quietly(dest_id: int):
    """reconcile() without taking in new posts; errors are logged, never shown."""
    try:
        res = await reconcile(dest_id)
    except Exception:
        log.exception("Check failed (destination %s)", dest_id)
        return
    if any(res.values()):
        log.info("Check %s: %s", dest_id, res)
        await bot.refresh_panel()


# ---------------------------------------------------------------- info message (Components V2)
INFO_SECTIONS = [
    "## Threads/Destinations\n"
    "A destination is a forum thread that holds an ordered list of **runs**, **notes** and **posts by "
    "others**. The panel and every menu list them in reverse alphabetical order (M3 before M1 before L5).\n"
    "• **Create a thread** – pick a forum, name a thread, optionally set tags and an image for the first post.\n"
    "• **Edit a thread** – rename it, change its tags or image, switch **WIP** on or off. WIP shows as 🚧 on "
    "the panel and in the menus only; the thread's name is not changed.\n"
    "• **Copy a thread** – copies the items of one destination to the end of another (all, or picked "
    "ones). The copies are independent: editing or deleting one never touches the other.\n"
    "• **Link a thread** – adopt a thread someone made by hand / theory librarian, optionally importing its posts.\n"
    "• **Unlink a thread** – only stops routing; nothing is deleted.",

    "## Runs\n"
    "**Add run** → pick the destination → Damage, Tier, Season, Variant, Notes → upload the video in this channel "
    "within 5 minutes. Write a number as the upload's text to insert the run at that position (empty = "
    "last).\n"
    "Every run is posted as:\n"
    "```\n-# Tier - Damage - Season\n**Variant**\n\nNotes\n```"
    "Tier is filled in from the folder name (`M3 Lion 1` → `M3`) and can be changed. Season (`SXXX`) is filled "
    "in automatically and goes up by one every 14 days. Variant and notes are optional. Notes keep your line "
    "breaks exactly as typed.",

    "## Notes\n"
    "**Add note/pic** adds text, images, videos or any mix of them (up to 10 files, text optional). Notes "
    "live in the same ordered list as runs, so they can be placed, edited, moved and reordered just like "
    "runs. Big videos are compressed automatically.",

    "## Posts by others\n"
    "Whatever a person posts in a destination thread (a forwarded message, a screenshot, a comment) is "
    "taken into the list automatically, at the end, also when it was posted while the bot was offline. "
    "From then on it can be moved, reordered and deleted like any other item, and its text can be edited "
    "freely in **Manage**. Posts by bots (the Theory Librarian's contents post and its ↑ Contents link) are "
    "never taken. The automatic part can be switched off per destination in **Edit a thread → Auto-take "
    "posts**.\n"
    "The bot needs **Manage Messages** in the forum to delete the originals when it re-posts them. Forwards "
    "are re-posted as normal messages (text and files).",

    "## Order\n"
    "**Manage runs** lists the items that are in the thread right now, as `variant - damage`, and edits, moves "
    "or deletes a single item. **Reorder** rearranges the whole list; press **Apply** and the bot re-posts "
    "everything from the first changed position, then deletes the old posts. Re-posting creates new "
    "messages, so their links change.\n"
    "A post deleted by hand in Discord drops off the list by itself; its copy stays in the archive channel "
    "until **Clear all**.",

    "## After publishing\n"
    "You get a private message listing the new post links in order, as `# variant - damage link`, "
    "followed by the reminder to update the meta runs on the website.",

    "## Season folders\n"
    "**Season folders** (password) reads the next season from the game itself (no game install needed) and "
    "shows the folders it would make: L4–M3, the boss and both side bosses, each with its "
    "own map number (`M3 Lion 1`, `M3 Forcas 3`). Nothing happens until you press **Create folders**. New "
    "folders get the map image, the boss and tier tags and are locked; a closed folder with the same name "
    "is opened again instead. All of them are linked here. Run it in the last days of a season.",

    "## Contents posts, season index and dividers\n"
    "Every 15 min the bot keeps a pinned **contents post** in every open meta folder (`Runs` / `Other tiers`, "
    "each line `damage tier variant season` linking the video) and an `↑ Contents` link at the bottom, and "
    "locks the folder. Every hour it keeps this season's message in **#season-index** up to date (a card per "
    "L4–M3 tier with the theory posts and `↳ Meta` folder links) and opens again the season's theory posts "
    "and folders that Discord closed for inactivity. When a season ends it pins `# ↑ S115 M3 Map 1` in the "
    "theory posts of that season's bosses and posts the next season's index. These were the Theory "
    "Librarian's jobs; they run when `LIBRARIAN_JOBS=1`.",

    "## Good to know\n"
    "• **Clear all** (password) is for a new season: the bot forgets every thread and the archive and "
    "database are emptied. Threads and their posts stay in Discord and can be linked again later.\n"
    "• The archive channel is the bot's memory. Never delete messages there.\n"
    "• Videos over the size limit (`MAX_UPLOAD_MB`) are compressed automatically.\n"
    "• The bot only works in this channel; channel permissions decide who can use it.",
]


class InfoLayout(discord.ui.LayoutView):
    """Static usage guide shown above the panel. The banner is a transparent PNG (assets/info.png)."""

    def __init__(self, image: discord.File | None = None):
        super().__init__(timeout=None)
        kids = []
        if image:
            gallery = discord.ui.MediaGallery()
            gallery.add_item(media=image, description="Meta Runs")
            kids.append(gallery)
        kids.append(discord.ui.TextDisplay("# How Meta Manager works"))
        for text in INFO_SECTIONS:
            kids.append(discord.ui.Separator())
            kids.append(discord.ui.TextDisplay(text))
        self.add_item(discord.ui.Container(*kids, accent_colour=ACCENT))


# ---------------------------------------------------------------- panel layout (Components V2)
def _btn(label, style, cid, cb, emoji=None):
    b = discord.ui.Button(label=label, style=style, custom_id=cid, emoji=emoji)
    b.callback = cb
    return b


class PanelLayout(discord.ui.LayoutView):
    """Main admin panel: overview of the destinations (with small thumbnails) and all actions."""

    def __init__(self, dests=(), counts=None, thumbs=None):
        super().__init__(timeout=None)
        counts, thumbs = counts or {}, thumbs or {}

        def describe(runs, notes, posts):
            return f"{runs} runs" + (f" · {notes} notes" if notes else "") + (f" · {posts} posts" if posts else "")

        totals = [sum(c[i] for c in counts.values()) for i in range(3)]
        kids = [discord.ui.TextDisplay(f"# Meta Runs\n-# Season {current_season()} · {len(dests)} destinations"
                                       f" · {describe(*totals)}"),
                discord.ui.Separator()]
        if dests:
            # One compact line per destination, all of them. Discord allows ~4000 characters of text per
            # message, so a very long list is cut with "+N more" (about 50-60 destinations fit).
            lines, used, budget = [], 0, PANEL_TEXT_BUDGET
            for n, d in enumerate(dests):
                link = f"<#{d['thread_id']}>" if d["thread_id"] else "*no thread yet*"
                wip = " · 🚧 `WIP`" if d.get("wip") else ""
                line = (f"**{discord.utils.escape_markdown(d['name'])}**{wip} · "
                        f"{describe(*counts.get(d['id'], (0, 0, 0)))} · {link}")
                if used + len(line) + 1 > budget:
                    lines.append(f"-# +{len(dests) - n} more destinations")
                    break
                lines.append(line)
                used += len(line) + 1
            kids.append(discord.ui.TextDisplay("\n".join(lines)))
        else:
            kids.append(discord.ui.TextDisplay(
                "No destinations yet. Use **Create a thread** or **Link a thread**."))
        kids.append(discord.ui.Separator())
        S = discord.ButtonStyle
        kids.append(discord.ui.ActionRow(
            _btn("Add run", S.success, "meta:add", pn_add, "➕"),
            _btn("Add note/pic", S.success, "meta:note", pn_note, "📎")))
        kids.append(discord.ui.ActionRow(
            _btn("Manage runs", S.primary, "meta:manage", pn_manage, "📖"),
            _btn("Reorder", S.primary, "meta:reorder", pn_reorder, "↕️")))
        kids.append(discord.ui.ActionRow(
            _btn("Create a thread", S.secondary, "meta:set", pn_set, "📁"),
            _btn("Edit a thread", S.secondary, "meta:editdest", pn_edit, "✏️"),
            _btn("Copy a thread", S.secondary, "meta:copy", pn_copy, "📋")))
        kids.append(discord.ui.ActionRow(
            _btn("Link a thread", S.secondary, "meta:link", pn_link, "🔗"),
            _btn("Unlink a thread", S.secondary, "meta:remove", pn_remove, "⛓️‍💥")))
        kids.append(discord.ui.ActionRow(
            _btn("Season folders", S.danger, "meta:season", pn_season, "🗓️"),
            _btn("Clear all", S.danger, "meta:clearall", pn_clear, "🧹")))
        self.add_item(discord.ui.Container(*kids, accent_colour=ACCENT))

    async def interaction_check(self, interaction):
        return await staff_only(interaction)

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)


async def pn_add(i): await open_picker(i, start_add)
async def pn_note(i): await open_picker(i, start_note)
async def pn_manage(i): await open_picker(i, show_runs)
async def pn_reorder(i): await open_picker(i, show_reorder)
async def pn_edit(i): await open_picker(i, show_dest_edit)
async def pn_remove(i): await open_picker(i, do_remove)


async def pn_copy(i):
    if len(bot.db.destinations()) < 2:
        await i.response.send_message("You need at least two destinations to copy between. "
                                      "Create or link the target thread first.", ephemeral=True)
        return
    await open_picker(i, show_copy_target, "Copy **from** which destination?")


async def pn_clear(i):
    await i.response.send_modal(ClearModal())


async def pn_season(i):
    await i.response.send_modal(SeasonModal())


async def pn_set(i):
    await i.response.send_message("Pick the forum channel:", view=ForumPicker(), ephemeral=True)


async def pn_link(i):
    await i.response.send_message("Pick the forum channel that contains the thread:",
                                  view=LinkForumPicker(), ephemeral=True)


# ---------------------------------------------------------------- base views
class StaffView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=600)

    async def interaction_check(self, interaction):
        return await staff_only(interaction)

    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)


async def open_picker(interaction, callback, prompt="Pick a destination:"):
    if not bot.db.destinations():
        await interaction.response.send_message(
            "No active destinations. Use 'Create a thread' or 'Link a thread' first.", ephemeral=True)
        return
    await interaction.response.send_message(prompt, view=DestPicker(callback), ephemeral=True)


class DestPicker(StaffView):
    """Destination menu. Discord menus hold 25 options, so longer lists get ◀ ▶ page buttons."""

    def __init__(self, callback, exclude=(), page=0):
        super().__init__()
        self.callback, self.exclude, self.page = callback, exclude, page
        dests = [d for d in bot.db.destinations() if d["id"] not in exclude]
        last = max(0, (len(dests) - 1) // 25)
        self.page = page = min(page, last)
        opts = [dest_option(d) for d in dests[page * 25:(page + 1) * 25]]
        sel = discord.ui.Select(placeholder=f"Destination (page {page + 1}/{last + 1})" if last else
                                "Destination", options=opts)
        sel.callback = self.picked
        self.sel = sel
        self.add_item(sel)
        if last:
            for label, delta, off in (("◀", -1, page == 0), ("▶", 1, page == last)):
                b = discord.ui.Button(label=label, disabled=off)
                b.callback = partial(self.turn, delta)
                self.add_item(b)

    async def turn(self, delta, interaction):
        await interaction.response.edit_message(view=DestPicker(self.callback, self.exclude, self.page + delta))

    async def picked(self, interaction):
        await self.callback(interaction, int(self.sel.values[0]))


# ---------------------------------------------------------------- add destination
class ForumPicker(StaffView):
    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.forum],
                       placeholder="Forum channel")
    async def pick(self, interaction, select):
        await interaction.response.send_modal(NameModal(select.values[0].id))


class NameModal(discord.ui.Modal, title="New destination"):
    name = discord.ui.TextInput(label="Destination / thread name", max_length=100)

    def __init__(self, forum_id):
        super().__init__()
        self.forum_id = forum_id

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction):
        forum = await bot.channel(self.forum_id)
        await interaction.response.send_message(
            f"**{self.name.value.strip()}**\nOptionally pick tags, then choose how to create it. "
            "An image replaces the text in the thread's first post.",
            view=SetupView(self.name.value.strip(), forum), ephemeral=True)


def tag_options(forum, current=()):
    return [discord.SelectOption(label=t.name[:100], value=str(t.id), emoji=t.emoji, default=t.id in current)
            for t in forum.available_tags[:25]]


class SetupView(StaffView):
    def __init__(self, name, forum):
        super().__init__()
        self.name, self.forum_id, self.tag_ids = name, forum.id, []
        self.required = bool(getattr(forum.flags, "require_tag", False))
        if forum.available_tags:
            sel = discord.ui.Select(
                placeholder="Tags (required, max 5)" if self.required else "Tags (optional, max 5)",
                min_values=1 if self.required else 0,
                max_values=min(5, len(forum.available_tags[:25])),
                options=tag_options(forum), row=0)
            sel.callback = partial(self.tags_chosen, sel)
            self.add_item(sel)

    async def tags_chosen(self, sel, interaction):
        self.tag_ids = [int(v) for v in sel.values]
        await interaction.response.defer()

    async def _ok(self, interaction):
        if self.required and not self.tag_ids:
            await interaction.response.send_message("Pick at least one tag first.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Create with image", style=discord.ButtonStyle.success, row=1)
    async def with_image(self, interaction, button):
        if not await self._ok(interaction):
            return
        await interaction.response.edit_message(
            content="Upload the image in this channel within 5 minutes.", view=None)
        got = await ask_upload(interaction, is_image)
        if got:
            await create_destination(interaction, self.name, self.forum_id, self.tag_ids, got)

    @discord.ui.button(label="Create without image", style=discord.ButtonStyle.secondary, row=1)
    async def without_image(self, interaction, button):
        if not await self._ok(interaction):
            return
        await interaction.response.edit_message(content="Creating…", view=None)
        await create_destination(interaction, self.name, self.forum_id, self.tag_ids, None)


async def create_destination(interaction, name, forum_id, tag_ids, upload):
    img_ch = img_msg = None
    if upload:
        _, att = upload
        try:  # keep the image in the archive channel so the thread can be recreated later
            img_ch, img_msg = await archive_image(att, f"Destination image: {name}")
        except discord.HTTPException as e:
            await interaction.followup.send(f"Could not archive the image: {e}", ephemeral=True)
            return
    dest_id = bot.db.add_destination(name, forum_id, ",".join(map(str, tag_ids)), img_ch, img_msg)
    try:
        async with bot.lock(dest_id):
            thread = await bot.ensure_thread(dest_id)
    except discord.HTTPException as e:
        bot.db.deactivate(dest_id)
        await interaction.followup.send(f"Could not create the thread: {e}", ephemeral=True)
        return
    if upload:
        await safe_delete(upload[0])
    await interaction.followup.send(f"Destination **{name}** created: {thread.jump_url}", ephemeral=True)
    await bot.refresh_panel()


# ---------------------------------------------------------------- link an existing thread
class LinkForumPicker(StaffView):
    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.forum],
                       placeholder="Forum channel")
    async def pick(self, interaction, select):
        await interaction.response.edit_message(content="Loading threads…", view=None)
        forum = await bot.channel(select.values[0].id)
        linked = {d["thread_id"] for d in bot.db.destinations()}
        threads = {t.id: t for t in await interaction.guild.active_threads() if t.parent_id == forum.id}
        archived_note = ""
        try:
            async for t in forum.archived_threads(limit=50):
                threads.setdefault(t.id, t)
        except discord.Forbidden:
            archived_note = ("\n-# Archived posts are not listed: the bot lacks Read Message History in "
                             f"{forum.mention}.")
        free = sorted((t for t in threads.values() if t.id not in linked), key=lambda t: name_key(t.name),
                      reverse=True)
        if not free:
            await interaction.edit_original_response(
                content="No unlinked threads found in that forum." + archived_note, view=None)
            return
        await interaction.edit_original_response(
            content="Pick the thread to link:" + archived_note, view=ThreadPicker(free))


class ThreadPicker(StaffView):
    """Unlinked threads in reverse alphabetical order; 25 per page."""

    def __init__(self, threads, page=0):
        super().__init__()
        self.all, last = threads, max(0, (len(threads) - 1) // 25)
        self.page = page = min(page, last)
        shown = threads[page * 25:(page + 1) * 25]
        self.threads = {t.id: t for t in shown}
        sel = discord.ui.Select(placeholder=f"Thread (page {page + 1}/{last + 1})" if last else "Thread", options=[
            discord.SelectOption(label=t.name[:100], value=str(t.id),
                                 description="archived" if t.archived else "active") for t in shown])
        sel.callback = self.picked
        self.sel = sel
        self.add_item(sel)
        if last:
            for label, delta, off in (("◀", -1, page == 0), ("▶", 1, page == last)):
                b = discord.ui.Button(label=label, disabled=off)
                b.callback = partial(self.turn, delta)
                self.add_item(b)

    async def turn(self, delta, interaction):
        await interaction.response.edit_message(view=ThreadPicker(self.all, self.page + delta))

    async def picked(self, interaction):
        thread = self.threads[int(self.sel.values[0])]
        await interaction.response.edit_message(
            content=f"**{thread.name}**\n{thread.jump_url}\n\n"
                    "**Link and import posts** copies the thread's existing posts into the bot's archive, so "
                    "you can reorder them and the bot can recreate them. Video posts become runs (text split "
                    "from the run format; check them afterwards in *Manage*); every "
                    "other post is kept as it is.\n"
                    "**Link only** keeps the existing posts untouched and out of the list; new items and "
                    "new posts are added after them.",
            view=LinkConfirm(thread))


class LinkConfirm(StaffView):
    def __init__(self, thread):
        super().__init__()
        self.thread = thread

    @discord.ui.button(label="Link and import posts", style=discord.ButtonStyle.success)
    async def with_import(self, interaction, button):
        await do_link(interaction, self.thread, True)

    @discord.ui.button(label="Link only", style=discord.ButtonStyle.secondary)
    async def link_only(self, interaction, button):
        await do_link(interaction, self.thread, False)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Cancelled.", view=None)


async def import_thread_posts(dest_id: int, thread: discord.Thread, progress=None) -> tuple[int, int]:
    """Copies the thread's existing posts into the archive channel and registers them as already published
    items, in chronological order. Video posts become runs, every other post is taken over as it is.
    Returns (runs, other_posts)."""
    archive = await bot.channel(ARCHIVE_CHANNEL_ID)
    runs = others = 0
    folder_tier = tier_from_name(thread.name)
    async for m in thread.history(limit=None, oldest_first=True):
        if m.id == thread.id or m.type not in USER_MESSAGE_TYPES:  # starter post / system messages
            continue
        if m.author.bot or bot.db.run_by_post(m.id):  # bots' posts (e.g. the Librarian's) are left alone
            continue
        if any(is_video(a) for a in m.attachments):
            d = parse_run_text(m.content)
            if d["tier"] == "-" and folder_tier:
                d["tier"] = folder_tier
            async with bot.lock(dest_id):
                async with media.Stage() as st:
                    files = await stage_files(st, m.attachments)
                    arch = await archive.send(content=format_run(d), files=files,
                                              allowed_mentions=NOMENTION)
                rid = bot.db.insert_run(dest_id, d, arch.channel.id, arch.id)
                bot.db.set_posted(rid, thread.id, m.id)
            runs += 1
        elif await adopt_message(dest_id, m):
            others += 1
        else:
            continue
        if progress and (runs + others) % 5 == 0:
            await progress(runs + others)
    return runs, others


async def do_link(interaction, thread, import_posts):
    await interaction.response.edit_message(content="Linking…", view=None)
    if bot.db.destination_by_thread(thread.id):
        await interaction.edit_original_response(content="That thread is already linked.")
        return
    dest_id = bot.db.add_destination(thread.name, thread.parent_id,
                                     ",".join(str(t.id) for t in thread.applied_tags), None, None)
    bot.db.set_thread(dest_id, thread.id)
    if not import_posts:  # the existing posts stay out of the list; only new ones are taken in
        bot.db.update_destination(dest_id, capture_from=discord.utils.time_snowflake(discord.utils.utcnow()))
    text = f"Linked **{thread.name}**: {thread.jump_url}"
    if import_posts:
        async def progress(n):
            await interaction.edit_original_response(content=f"Importing… {n} posts so far")
        try:
            runs, others = await import_thread_posts(dest_id, thread, progress)
            text += f"\nImported {runs} video posts as runs and {others} other posts."
        except Exception as e:
            log.exception("Import failed")
            text += (f"\nImport stopped early: {e}\nPosts imported so far are kept "
                     f"({len(bot.db.runs(dest_id))} items).")
        text += ("\nTo reorder posts made by other people, the bot needs **Manage Messages** in the forum "
                 "(it deletes the old copy after re-posting).")
    await interaction.edit_original_response(content=text)
    await bot.refresh_panel()


# ---------------------------------------------------------------- edit destination
async def show_dest_edit(interaction, dest_id):
    d = bot.db.destination(dest_id)
    link = f"\n<#{d['thread_id']}>" if d["thread_id"] else ""
    await interaction.response.edit_message(content=f"**{d['name']}**{link}\nWhat do you want to change?",
                                            view=DestActions(dest_id))


class DestActions(StaffView):
    def __init__(self, dest_id):
        super().__init__()
        self.dest_id = dest_id
        d = bot.db.destination(dest_id)
        on = bool(d["auto_capture"])
        toggle = discord.ui.Button(label=f"Auto-take posts: {'ON' if on else 'OFF'}", row=1,
                                   style=discord.ButtonStyle.success if on else discord.ButtonStyle.secondary)
        toggle.callback = self.toggle
        self.add_item(toggle)
        wip = bool(d.get("wip"))
        wip_btn = discord.ui.Button(label=f"WIP: {'ON' if wip else 'OFF'}", emoji="🚧", row=1,
                                    style=discord.ButtonStyle.success if wip else discord.ButtonStyle.secondary)
        wip_btn.callback = self.toggle_wip
        self.add_item(wip_btn)

    async def toggle(self, interaction):
        d = bot.db.destination(self.dest_id)
        bot.db.update_destination(self.dest_id, auto_capture=0 if d["auto_capture"] else 1)
        await interaction.response.edit_message(view=DestActions(self.dest_id))

    async def toggle_wip(self, interaction):
        """WIP is only a marker on the panel and in the menus; the thread's name is not touched."""
        d = bot.db.destination(self.dest_id)
        bot.db.update_destination(self.dest_id, wip=0 if d.get("wip") else 1)
        await interaction.response.edit_message(view=DestActions(self.dest_id))
        await bot.refresh_panel()

    @discord.ui.button(label="Rename", style=discord.ButtonStyle.primary, row=0)
    async def rename(self, interaction, button):
        await interaction.response.send_modal(RenameModal(self.dest_id))

    @discord.ui.button(label="Tags", style=discord.ButtonStyle.primary, row=0)
    async def tags(self, interaction, button):
        d = bot.db.destination(self.dest_id)
        forum = await bot.channel(d["forum_channel_id"])
        if not forum.available_tags:
            await interaction.response.send_message("This forum has no tags. Create them in the forum's settings first.",
                                                    ephemeral=True)
            return
        current = {int(x) for x in d["tag_ids"].split(",") if x}
        await interaction.response.edit_message(content="Pick the tags (replaces the current ones):",
                                                view=TagEditView(self.dest_id, forum, current))

    @discord.ui.button(label="Image", style=discord.ButtonStyle.primary, row=0)
    async def image(self, interaction, button):
        await interaction.response.edit_message(
            content="Upload the new image in this channel within 5 minutes.", view=None)
        got = await ask_upload(interaction, is_image)
        if not got:
            return
        msg, att = got
        data = await att.read()
        mk = lambda: discord.File(io.BytesIO(data), filename=att.filename)
        d = bot.db.destination(self.dest_id)
        try:
            archive = await bot.channel(ARCHIVE_CHANNEL_ID)
            a = await archive.send(content=f"Destination image: {d['name']}", file=mk(), allowed_mentions=NOMENTION)
            async with bot.lock(self.dest_id):
                thread = await bot.ensure_thread(self.dest_id)
                await thread.get_partial_message(thread.id).edit(content=None, attachments=[mk()])
        except discord.HTTPException as e:
            await interaction.followup.send(f"Could not update the image: {e}", ephemeral=True)
            return
        if d["image_message_id"]:
            await bot.delete_msg(d["image_channel_id"], d["image_message_id"])
        bot.db.update_destination(self.dest_id, image_channel_id=a.channel.id, image_message_id=a.id)
        await safe_delete(msg)
        await interaction.followup.send(f"Image updated: {thread.jump_url}", ephemeral=True)
        await bot.refresh_panel()


class RenameModal(discord.ui.Modal, title="Rename destination"):
    name = discord.ui.TextInput(label="New name", max_length=100)

    def __init__(self, dest_id):
        super().__init__()
        self.dest_id = dest_id
        self.name.default = bot.db.destination(dest_id)["name"]

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        new = self.name.value.strip()
        async with bot.lock(self.dest_id):
            thread = await bot.ensure_thread(self.dest_id)
            await thread.edit(name=new[:100])
        bot.db.update_destination(self.dest_id, name=new)
        await interaction.followup.send(f"Renamed to **{new}**: {thread.jump_url}", ephemeral=True)
        await bot.refresh_panel()


class TagEditView(StaffView):
    def __init__(self, dest_id, forum, current):
        super().__init__()
        self.dest_id, self.forum = dest_id, forum
        required = bool(getattr(forum.flags, "require_tag", False))
        sel = discord.ui.Select(placeholder="Tags", min_values=1 if required else 0,
                                max_values=min(5, len(forum.available_tags[:25])),
                                options=tag_options(forum, current))
        sel.callback = partial(self.chosen, sel)
        self.add_item(sel)

    async def chosen(self, sel, interaction):
        await interaction.response.edit_message(content="Updating tags…", view=None)
        ids = [int(v) for v in sel.values]
        try:
            async with bot.lock(self.dest_id):
                thread = await bot.ensure_thread(self.dest_id)
                await thread.edit(applied_tags=[t for t in self.forum.available_tags if t.id in ids])
        except discord.HTTPException as e:
            await interaction.edit_original_response(content=f"Could not update the tags: {e}")
            return
        bot.db.update_destination(self.dest_id, tag_ids=",".join(map(str, ids)))
        await interaction.edit_original_response(content=f"Tags updated: {thread.jump_url}")


async def do_remove(interaction, dest_id):
    bot.db.deactivate(dest_id)  # does not destroy videos or old posts
    await interaction.response.edit_message(
        content="Destination removed from routing. Videos and existing posts are kept.", view=None)
    await bot.refresh_panel()


# ---------------------------------------------------------------- clear all (new season)
class ClearModal(discord.ui.Modal, title="Clear all"):
    password = discord.ui.TextInput(label="Password", max_length=100)

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction):
        if self.password.value.strip() != CLEAR_PASSWORD:
            await interaction.response.send_message("Wrong password. Nothing was changed.", ephemeral=True)
            return
        await interaction.response.send_message(
            "This makes the bot forget **all** threads and empties the archive channel and the database. "
            "The threads and their posts stay in Discord untouched.\nAre you sure?",
            view=ClearConfirm(), ephemeral=True)


class ClearConfirm(StaffView):
    @discord.ui.button(label="Yes, clear everything", style=discord.ButtonStyle.danger)
    async def yes(self, interaction, button):
        await interaction.response.edit_message(content="Clearing… this can take a while.", view=None)
        await clear_all(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction, button):
        await interaction.response.edit_message(content="Cancelled. Nothing was changed.", view=None)


async def clear_all(interaction):
    """Season reset: forgets every destination/item and empties the archive channel. Threads are NOT touched,
    so they can be linked again later (Link a thread -> import posts)."""
    dest_ids = [d["id"] for d in bot.db.destinations()]
    locks = [bot.lock(i) for i in dest_ids]
    for l in locks:  # wait for running publishes to finish
        await l.acquire()
    try:
        bot.db.clear_all()  # database first: the bot forgets even if the purge below is interrupted
        bot._img_cache.clear()
        deleted = 0
        archive = await bot.channel(ARCHIVE_CHANNEL_ID)
        try:
            deleted = len(await archive.purge(limit=None, bulk=True))
        except discord.HTTPException as e:
            log.exception("Archive purge failed")
            await interaction.edit_original_response(
                content=f"Database cleared, but emptying the archive failed: {e}\n"
                        "Delete the rest of the archive channel's messages by hand.")
            await bot.refresh_panel()
            return
    finally:
        for l in locks:
            l.release()
    await interaction.edit_original_response(
        content=f"Done. Forgot {len(dest_ids)} threads and deleted {deleted} archive messages. "
                "The old threads were left as they are; add them back with **Link a thread**.")
    await bot.refresh_panel()


# ---------------------------------------------------------------- season folders
DATA_DIR = os.path.dirname(os.path.abspath(DB_PATH))
STATUS_ICON = {"new": "🆕", "reopen": "♻️", "exists": "✅", "skip": "⏭️", "error": "⚠️"}


class SeasonModal(discord.ui.Modal, title="Season folders"):
    password = discord.ui.TextInput(label="Password", max_length=100)

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction):
        if self.password.value.strip() != SEASON_PASSWORD:
            await interaction.response.send_message("Wrong password. Nothing was changed.", ephemeral=True)
            return
        await interaction.response.send_message("Reading the next season from the game…", ephemeral=True)
        try:
            plan = await season_plan(interaction.guild)
        except season.GameError as e:
            await interaction.edit_original_response(content=f"Stopped: {e}")
            return
        await interaction.edit_original_response(content=plan.render()[:1990],
                                                 view=SeasonConfirm(plan) if plan.can_run else None)


class SeasonPlan:
    def __init__(self):
        self.lines, self.folders, self.problems = [], [], []
        self.target_season = self.target_config = None

    @property
    def can_run(self):
        return not self.problems and any(f.action in ("new", "reopen") for f in self.folders)

    def render(self):
        out = list(self.lines)
        for f in self.folders:
            where = f" · in {f.forum.mention}" if f.forum else ""
            if f.tags:
                where += " · " + ", ".join(t.name for t in f.tags)
            note = f" · {f.problem}" if f.problem else ""
            out.append(f"{STATUS_ICON.get(f.action, '•')} **{f.title}**{where}{note}")
        if self.problems:
            out += ["", "**Nothing can be created until these are fixed:**"] + [f"⚠️ {p}" for p in self.problems]
        elif not any(f.action in ("new", "reopen") for f in self.folders):
            out += ["", "All folders already exist. Nothing to do."]
        else:
            out += ["", "-# 🆕 new · ♻️ closed folder opened again · ✅ already open · ⏭️ skipped (season_names.json)",
                    "Check the list against the game (e.g. ahriman.app), then press **Create folders**."]
        return "\n".join(out)


def find_forum(forums, boss: str, ov: dict):
    if boss in ov["forums"]:
        return next((f for f in forums if f.id == ov["forums"][boss]), None)
    for k in season.forum_keywords(boss):  # first keyword that matches; the closest name wins
        hits = [f for f in forums if k in season.norm(f.name)]
        if hits:
            exact = [f for f in hits if season.norm(f.name) == k]
            return (exact or sorted(hits, key=lambda f: len(f.name)))[0]
    return None


def pick_tags(forum, f: "season.Folder") -> tuple[list, list]:
    """(tags, missing): the folder's boss tag (side-boss folders: the side boss's own tag, else the main boss's)
    plus Mythic for M folders / Legendary for L folders, when the forum has them."""
    tags = forum.available_tags

    def find(name):
        n = season.norm(name)
        return ([t for t in tags if season.norm(t.name) == n] or
                [t for t in tags if n and (n in season.norm(t.name) or season.norm(t.name) in n)])[:1]
    chosen, missing = find(f.name) or find(f.boss), []
    if not chosen:
        missing.append(f"{f.name} tag")
    tier_word = "Mythic" if f.tier.startswith("M") else "Legendary"
    tier_tag = [t for t in tags if tier_word.lower() in season.norm(t.name)][:1]
    if not tier_tag:
        missing.append(f"{tier_word} tag")
    return (chosen + tier_tag)[:5], missing


async def season_plan(guild: discord.Guild) -> SeasonPlan:
    """Reads the game config, finds which layout runs now from the open folders, and plans next season's."""
    plan = SeasonPlan()
    ov = season.load_overrides(os.path.join(DATA_DIR, "season_names.json"))
    async with aiohttp.ClientSession() as http:
        version = await season.config_version(http)
        gb = (await season.game_config(http, version, os.path.join(DATA_DIR, "cache")))["guildBoss"]
    layouts = season.layouts_from_config(gb)
    rotation = gb["guildBossSeasonConfigRotation"]

    forums = [f for f in guild.forums if f.category_id == META_CATEGORY_ID] or list(guild.forums)
    if not forums:
        raise season.GameError("the bot can't see any forum channels")
    forum_ids = {f.id for f in forums}
    open_threads = [t for t in await guild.active_threads() if t.parent_id in forum_ids]
    current, target, scores = season.find_current(layouts, rotation,
                                                  season.open_folder_keys(t.name for t in open_threads), ov)
    now_no, next_start = season.season_clock(gb.get("misc", {}), SEASON_SLOT_OFFSET)
    known = ensure_seasons(rotation, now_no)
    if known:  # the season record (kept by the hourly check) wins over guessing from the open folders
        current, target = known, season.next_config(rotation, known)
        scores.setdefault(current, 0)
    if not current:
        best = sorted(scores.items(), key=lambda x: -x[1])[:3]
        raise season.GameError("can't tell which season layout runs now from the open folders "
                               f"(best matches: {', '.join(f'{c} {n}/8' for c, n in best)}). "
                               "Are this season's folders open?")
    plan.target_season = now_no + 1 if now_no else None
    plan.target_config = target
    when = f", starts <t:{int(next_start)}:F>" if next_start else ""
    plan.lines = [f"**Next season{f' S{plan.target_season}' if plan.target_season else ''}**{when}",
                  f"-# Now: `{current}` ({scores[current]}/8 tiers match the open folders) → next: `{target}`",
                  ""]

    plan.folders = season.plan_folders(layouts[target], ov)
    closed_cache: dict[int, dict] = {}
    for f in plan.folders:
        if f.action == "skip":
            continue
        if f.problem:
            f.action = "error"
            plan.problems.append(f"{f.title}: {f.problem}")
            continue
        f.forum = find_forum(forums, f.boss, ov)
        if not f.forum:
            f.action = "error"
            f.problem = "forum not found"
            plan.problems.append(f"{f.title}: no single forum matches **{f.boss}** "
                                 "(set it under \"forums\" in season_names.json)")
            continue
        want = season.base_title(f.title)
        same = [t for t in open_threads if t.parent_id == f.forum.id and season.base_title(t.name) == want]
        if same:
            f.action, f.thread = "exists", same[0]
            continue
        if f.forum.id not in closed_cache:  # every page of closed posts, so an old folder is never duplicated
            closed = {}
            try:
                async for t in f.forum.archived_threads(limit=None):
                    closed.setdefault(season.base_title(t.name), t)
            except discord.Forbidden:
                plan.problems.append(f"can't read the closed posts in {f.forum.mention} (Read Message History)")
            closed_cache[f.forum.id] = closed
        old = closed_cache[f.forum.id].get(want)
        f.action, f.thread = ("reopen", old) if old else ("new", None)
        f.tags, missing = pick_tags(f.forum, f)
        if missing:
            f.problem = "no " + " / ".join(missing) + " in the forum (made without it)"
    return plan


async def run_season(plan: SeasonPlan, say) -> list[str]:
    """Creates / reopens the planned folders (map image first, tags, locked) and links them to this bot."""
    done = []
    async with aiohttp.ClientSession() as http:
        for f in plan.folders:
            try:
                if f.action == "new":
                    img = await season.map_image(http, f.board)
                    kw = {"applied_tags": f.tags} if f.tags else {}
                    if img:
                        res = await f.forum.create_thread(
                            name=f.title, file=discord.File(io.BytesIO(img), filename=f"{f.board}_Visual.png"),
                            allowed_mentions=NOMENTION, **kw)
                    else:
                        res = await f.forum.create_thread(name=f.title, content=f"**{f.title}**",
                                                          allowed_mentions=NOMENTION, **kw)
                        f.problem = "map image not found, made with text"
                    f.thread = res.thread
                    await f.thread.edit(locked=True)
                elif f.action == "reopen":
                    await f.thread.edit(archived=False, locked=True)
                elif f.action != "exists":
                    continue
            except discord.HTTPException as e:
                f.action, f.problem = "error", f"{type(e).__name__}: {e}"
                done.append(f"⚠️ **{f.title}**: {f.problem}")
                continue
            if not bot.db.destination_by_thread(f.thread.id):  # into this bot's panel
                did = bot.db.add_destination(f.thread.name, f.thread.parent_id,
                                             ",".join(str(t.id) for t in f.thread.applied_tags), None, None)
                bot.db.set_thread(did, f.thread.id)
                if f.action != "new":  # old posts in a reopened/existing folder stay out of the list
                    bot.db.update_destination(did, capture_from=discord.utils.time_snowflake(discord.utils.utcnow()))
            done.append(f"{STATUS_ICON[f.action]} {f.thread.jump_url}" + (f" · {f.problem}" if f.problem else ""))
            if f.action in ("new", "reopen"):
                await say(len(done))
            if f.action == "new" and LIBRARIAN_JOBS:  # contents post right under the map image
                try:
                    await update_folder(f.thread, folders.is_folder_title(f.thread.name))
                except Exception:
                    log.exception("Contents post for %s failed", f.thread.name)
    if plan.target_season and plan.target_config:
        bot.db.set_season(plan.target_season, plan.target_config)
    return done


class SeasonConfirm(StaffView):
    def __init__(self, plan: SeasonPlan):
        super().__init__()
        self.plan = plan

    @discord.ui.button(label="Create folders", style=discord.ButtonStyle.success)
    async def go(self, interaction, button):
        await interaction.response.edit_message(content="Creating folders…", view=None)

        async def say(n):
            try:
                await interaction.edit_original_response(content=f"Creating folders… {n}/{len(self.plan.folders)}")
            except discord.HTTPException:
                pass
        done = await run_season(self.plan, say)
        await bot.refresh_panel()
        head = f"**Season folders{f' S{self.plan.target_season}' if self.plan.target_season else ''} done**"
        lines = [head] + done + ["", "The Theory Librarian adds each folder's contents post within 15 min. "
                                     "Old season: close its folders at the switch."]
        buf = ""
        for line in lines:
            if len(buf) + len(line) + 1 > 1900:
                await interaction.followup.send(buf, ephemeral=True)
                buf = ""
            buf += line + "\n"
        if buf.strip():
            await interaction.followup.send(buf, ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Cancelled. Nothing was changed.", view=None)


# ---------------------------------------------------------------- Librarian jobs: contents posts, dividers
class LibrarianActive(Exception):
    """The Theory Librarian is still posting in the folders: stop, or the two bots fight."""


_warned = {"librarian": 0.0}


def meta_forums(guild):
    return [f for f in guild.forums if f.category_id == META_CATEGORY_ID]


def import_librarian_state():
    """data/folders.json (the Librarian's state) is read once into the database, then renamed."""
    path = os.path.join(DATA_DIR, "folders.json")
    if not os.path.exists(path):
        return
    if bot.db.folder_ids():
        log.warning("folders.json not imported: the database already has folder state")
        return
    with open(path, encoding="utf-8") as fh:
        n = bot.db.import_folders_json(json.load(fh))
    os.replace(path, path + ".imported")
    log.info("Imported %d folders from the Librarian's folders.json", n)


async def admin_note(text: str):
    try:
        await (await bot.channel(ADMIN_CHANNEL_ID)).send(text, allowed_mentions=NOMENTION)
    except discord.HTTPException:
        log.exception("Could not post to the admin channel")


async def message_alive(thread_id: int, msg_id: int) -> bool:
    """Only a 404 counts as deleted: a message the bot can't read is kept."""
    try:
        await bot.get_partial_messageable(int(thread_id)).fetch_message(int(msg_id))
        return True
    except discord.NotFound:
        return False
    except discord.HTTPException:
        return True


async def update_folder(t: discord.Thread, title) -> list[str]:
    """One folder: lock it, list its runs, keep the pinned contents post and the bottom '↑ Contents' link up to
    date (the Librarian's folders job). Runs this bot published itself take damage / tier / season / variant
    straight from its database. Returns what changed."""
    me, changes = bot.user.id, []
    now = discord.utils.utcnow()
    msgs = [m async for m in t.history(limit=None, oldest_first=True)]
    for m in msgs:  # the Librarian is still running here: let it be until its timers are stopped
        if (m.author.bot and m.author.id != me and (now - m.created_at).total_seconds() < 40 * 60
                and ((m.content or "").startswith(folders.BOTTOM_PREFIX) or folders.is_contents_text(m.content))):
            raise LibrarianActive(t.name)
    if not t.locked:  # meta folders are officers only
        await t.edit(locked=True)
        changes.append("locked")
    f = bot.db.folder(t.id) or {"folder": t.name, "tier": title.group(1), "sections": False,
                                "contents": None, "bottom": None, "runs": []}
    f["folder"], f["tier"] = t.name, title.group(1)
    present = {m.id: m for m in msgs}

    # the Librarian's contents posts and links go; this bot posts its own (a bot can only edit its own)
    for m in msgs:
        if m.author.bot and m.author.id != me and (
                folders.is_contents_text(m.content) or (m.content or "").startswith(folders.BOTTOM_PREFIX)):
            try:
                await m.delete()
                changes.append("removed the Librarian's " + ("link" if m.content.startswith("[") else "contents post"))
            except discord.HTTPException:
                pass
            present.pop(m.id, None)
            if m.id == f.get("contents"):
                f["contents"] = None
            if m.id == f.get("bottom"):
                f["bottom"] = None

    def from_db(r, m_id):
        mm = bot.db.run_by_post(m_id)
        if mm and mm["kind"] == "run":
            r.update(damage=mm["damage"], tier=mm["tier"] or f["tier"], season=mm["season"] or "",
                     label=mm["version"] or "")
        return r

    # deleted runs drop off; a deleted run's first backup becomes the run
    kept, orphaned = [], False
    for r in f["runs"]:
        alive = (int(r["msg"]) in present) if int(r["thread"]) == t.id else await message_alive(r["thread"], r["msg"])
        if not alive:
            changes.append(f"removed deleted {'backup' if r.get('backup') else 'run'}: {r.get('damage')} {r.get('label')}".strip())
            orphaned = orphaned or not r.get("backup")
            continue
        if r.get("backup") and orphaned:
            r = {**r, "backup": False}
        orphaned = False if not r.get("backup") else orphaned
        if int(r["thread"]) == t.id:
            r = from_db(r, int(r["msg"]))  # edits made in Manage show up
        kept.append(r)
    f["runs"] = kept

    ids = {int(r["msg"]) for r in f["runs"]}
    by_src = {int(r["src"]): r for r in f["runs"] if r.get("src")}
    for m in present.values():
        if m.id == t.id or m.type not in USER_MESSAGE_TYPES or m.id in ids:
            continue
        if m.id in (f.get("contents"), f.get("bottom")) or (
                m.author.id == me and (folders.is_contents_text(m.content) or m.content.startswith(folders.BOTTOM_PREFIX))):
            continue
        run = folders.message_run(m)
        if not run:
            continue
        if run["src"] and run["src"] in by_src:  # a forward of a listed run: its line now points here
            r = by_src[run["src"]]
            if int(r["thread"]) != t.id:
                r["thread"], r["msg"] = t.id, m.id
                changes.append(f"moved into folder: {r['damage']} {r['label']}".strip())
            continue
        damage, tier, season_, label = folders.parse_caption(run["text"])
        r = from_db({"damage": damage, "tier": tier or f["tier"], "team": "", "label": label, "season": season_,
                     "thread": t.id, "msg": m.id, "src": run["src"], "auto": True, "backup": False}, m.id)
        if not r["damage"] and f["runs"]:
            r["backup"] = True
        f["runs"].append(r)
        ids.add(m.id)
        changes.append(f"new {'backup' if r['backup'] else 'run'}: {r['damage']} {r['label']}".strip())

    # the contents post: adopt our own if the record is missing, else post one and pin it
    body = folders.contents_body(t.guild.id, t.id, f)
    current = present.get(f["contents"]) if f.get("contents") else None
    if not current:
        current = next((m for m in present.values() if m.author.id == me and folders.is_contents_text(m.content)), None)
    fresh = False
    if not current:
        msg = await t.send(body, allowed_mentions=NOMENTION)
        try:
            await msg.pin()
        except discord.HTTPException as e:
            changes.append(f"contents post not pinned ({e.status})")
        f["contents"], fresh = msg.id, True
        changes.append("contents post created")
    else:
        f["contents"] = current.id
        if current.content != body:
            await current.edit(content=body, allowed_mentions=NOMENTION)
            changes.append("contents post updated")

    # the bottom link: posted again whenever anything newer has arrived
    bottom = present.get(f["bottom"]) if f.get("bottom") else None
    newest = max([m.id for m in present.values() if m.id != f.get("bottom")] + [0])
    if fresh or not bottom or bottom.id < newest:
        if bottom:
            try:
                await bottom.delete()
            except discord.HTTPException:
                pass
        link = f"https://discord.com/channels/{t.guild.id}/{t.id}/{f['contents']}"
        f["bottom"] = (await t.send(f"{folders.BOTTOM_PREFIX}({link})", allowed_mentions=NOMENTION)).id
        changes.append("bottom link moved to the end")
    bot.db.save_folder(t.id, f)
    return changes


@tasks.loop(minutes=15)
async def contents_loop():
    """Every 15 min: every open meta folder in the boss forums. Closed folders are left alone (posting would
    reopen them)."""
    guild = bot.get_guild(GUILD_ID)
    if not guild:
        return
    forum_ids = {f.id for f in meta_forums(guild)}
    threads = sorted((t for t in await guild.active_threads() if t.parent_id in forum_ids), key=lambda t: t.id)
    for t in threads:
        title = folders.is_folder_title(t.name)
        if not title:
            continue
        try:
            changes = await update_folder(t, title)
            if changes:
                log.info("Contents %s: %s", t.name, "; ".join(changes))
        except LibrarianActive:
            if time.time() - _warned["librarian"] > 6 * 3600:
                _warned["librarian"] = time.time()
                await admin_note("⚠️ The Theory Librarian is still updating the meta folders, so this bot leaves "
                                 "the contents posts alone. Ask Tani to stop its timers; this bot takes over "
                                 "about 40 min after the Librarian's last post.")
            log.warning("Librarian still active (%s): contents cycle skipped", t.name)
            return
        except discord.HTTPException as e:
            log.warning("Contents %s failed: %s", t.name, e)
        except Exception:
            log.exception("Contents %s failed", t.name)


@contents_loop.before_loop
async def _contents_wait():
    await bot.wait_until_ready()
    await asyncio.sleep(60)


def ensure_seasons(rotation: list, running: int | None) -> str | None:
    """Keeps the record of which game layout each season used, from SEASON_ANCHOR onwards: season N+1 is the
    layout after season N's in the game's rotation (only the next one is reliable, so one step at a time as
    seasons pass). Returns the running season's layout, or None if unknown."""
    if running is None:
        return None
    if not bot.db.latest_season_row():
        try:
            n, cid = SEASON_ANCHOR.split(":", 1)
            bot.db.set_season(int(n), cid.strip())
            for old in range(int(n) - 3, int(n)):  # dividers before the anchor were the Librarian's
                bot.db.set_season(old, "?")
                bot.db.mark_dividers_done(old)
        except ValueError:
            log.warning("SEASON_ANCHOR should look like 115:guild_boss_season_config_1")
            return None
    last = bot.db.latest_season_row()
    while last["season"] < running:
        nxt = season.next_config(rotation, last["config_id"])
        if not nxt:
            log.warning("S%s's layout %s is not in the game's rotation: can't follow on", last["season"],
                        last["config_id"])
            break
        bot.db.set_season(last["season"] + 1, nxt)
        last = bot.db.latest_season_row()
    cid = bot.db.season_config(running)
    return cid if cid in rotation else None


async def theory_posts(forum) -> list:
    """A boss forum's theory posts (titles ending in 'Theory'): the open ones plus the latest 100 closed."""
    guild = forum.guild
    threads = [t for t in await guild.active_threads() if t.parent_id == forum.id]
    try:
        threads += [t async for t in forum.archived_threads(limit=100)]
    except discord.HTTPException:
        pass
    return [t for t in threads if t.name.strip().lower().endswith("theory")]


async def list_pins(ch) -> list:
    res = ch.pins()
    if hasattr(res, "__aiter__"):
        return [m async for m in res]
    return await res


async def post_dividers(n: int, layouts: dict) -> list[str]:
    """'# ↑ S115 M3 Map 1' pinned in every theory post of each boss that was live (L4–M3) in season n. A post
    is skipped if it already has this divider or nobody has written in it since the last one."""
    cid = bot.db.season_config(n)
    if cid not in layouts:
        log.warning("Dividers S%s: its layout (%s) isn't known", n, cid)
        return []
    guild = bot.get_guild(GUILD_ID)
    ov = season.load_overrides(os.path.join(DATA_DIR, "season_names.json"))
    by_boss: dict[str, list[str]] = {}
    for p in LIVE_POSITIONS:
        slot = layouts[cid].get(p)
        if slot:
            boss = season.boss_name(slot.get("boss_unit", ""), ov) or "?"
            by_boss.setdefault(boss, []).append(f"{season.tier_label(p)} Map {slot.get('map') or '?'}")
    done, forums = [], meta_forums(guild)
    for boss, slots in by_boss.items():
        forum = find_forum(forums, boss, ov)
        if not forum:
            done.append(f"⚠️ {boss}: forum not found")
            continue
        text = folders.divider_text(n, slots)
        for t in await theory_posts(forum):
            pins = await list_pins(t)
            dividers = [m for m in pins if m.author.bot and (m.content or "").startswith(folders.DIVIDER_PREFIX)]
            if any(m.content == text for m in dividers):
                continue
            since = max([m.id for m in dividers] + [t.id])
            chat = [m async for m in t.history(after=discord.Object(since), limit=100) if not m.author.bot]
            if not chat:
                continue
            msg = await t.send(text, allowed_mentions=NOMENTION)
            try:
                await msg.pin()
                done.append(f"📌 {t.jump_url} `{text[2:]}`")
            except discord.HTTPException:
                done.append(f"⚠️ {t.jump_url}: posted but not pinned")
    return done


async def forget_gone_folders():
    """A folder is forgotten only when Discord says its thread is deleted."""
    for th in bot.db.folder_ids():
        try:
            await bot.fetch_channel(th)
        except discord.NotFound:
            bot.db.forget_folder(th)
            log.info("Folder %s deleted in Discord: forgotten", th)
        except discord.HTTPException:
            pass


class Forums:
    """The boss forums and their posts, read once per hourly check."""

    def __init__(self, guild, active):
        self.guild, self.active = guild, active
        self.forums = meta_forums(guild)
        self.ov = season.load_overrides(os.path.join(DATA_DIR, "season_names.json"))
        self._threads = {}

    async def threads(self, forum):
        """Open posts of a forum plus the latest 100 closed ones."""
        if forum.id not in self._threads:
            ts = [t for t in self.active if t.parent_id == forum.id]
            try:
                ts += [t async for t in forum.archived_threads(limit=100)]
            except discord.HTTPException:
                pass
            self._threads[forum.id] = ts
        return self._threads[forum.id]

    async def theory_posts(self, forum):
        """Titles ending in 'Theory': the pinned boss post first, then by name."""
        posts = [t for t in await self.threads(forum) if t.name.strip().lower().endswith("theory")]
        return sorted(posts, key=lambda t: (not t.flags.pinned, t.name.lower()))


def post_link(guild, t, forum) -> str:
    """':emoji: [Avatar Theory](link)': the emoji of the post's first non-tier tag (custom emoji only), or
    the server emoji named in POST_EMOJIS for that post."""
    applied = sorted(t.applied_tags, key=lambda x: sx.L_TIER_TAG.search(x.name) is not None)
    tag = next((x for x in applied if x.emoji and x.emoji.id), None)
    emoji = f"{tag.emoji} " if tag else ""
    wanted = sx.POST_EMOJIS.get(t.name.strip())
    if wanted:
        e = discord.utils.get(guild.emojis, name=wanted)
        if e:
            emoji = f"{e} "
    return f"{emoji}[{t.name.strip()}](https://discord.com/channels/{guild.id}/{t.id})"


async def folder_teams(thread) -> list:
    """[(team, 'thread/message')] for a folder without a team in its title: each team found in its runs,
    linked to that team's best run (best first)."""
    best = {}
    me = bot.user.id
    async for m in thread.history(limit=100):
        if m.author.id == me and (folders.is_contents_text(m.content) or m.content.startswith(folders.BOTTOM_PREFIX)):
            continue
        run = folders.message_run(m)
        team = run and sx.run_team(run["text"])
        if not team:
            continue
        v = sx.damage_value(folders.parse_caption(run["text"])[0])
        if team not in best or v > best[team][0]:
            best[team] = (v, m.id)
    return [(tm, f"{thread.id}/{msg}") for tm, (v, msg) in sorted(best.items(), key=lambda x: -x[1][0])]


async def index_card(fx: Forums, pos: int, slot: dict, problems: list) -> discord.Embed:
    label = season.tier_label(pos)
    boss = season.boss_name(slot.get("boss_unit", ""), fx.ov) or "?"
    forum = find_forum(fx.forums, boss, fx.ov)
    posts = await fx.theory_posts(forum) if forum else []
    boss_post = next((t for t in posts if t.flags.pinned), None)
    sides = slot.get("sides", [])
    side_units = [sides[0]["unit"] if len(sides) > 0 else None, sides[1]["unit"] if len(sides) > 1 else None]
    rows = [("Boss", boss_post)] + [
        (side, sx.side_post(posts, season.side_names(u, fx.ov)) if u else None)
        for side, u in zip(("Left", "Right"), side_units)]
    # this slot's open meta folders, each on the row whose boss it names
    row_keys = []
    for side, t in rows:
        ks = {sx.norm(sx.theory_name(t.name))} if t else set()
        if side == "Boss":
            ks.add(sx.norm(boss))
        else:
            u = side_units[0 if side == "Left" else 1]
            ks.update(sx.norm(n) for n in season.side_names(u, fx.ov) if u)
        row_keys.append((side, {k for k in ks if k}))
    found = {side: [] for side, _ in rows}
    for t in sorted((t for t in await fx.threads(forum) if not t.archived), key=lambda t: t.id) if forum else []:
        m = folders.FOLDER_TITLE.match(t.name.strip())
        if not m or m.group(1) != label:
            continue
        side = sx.row_for_folder(m.group(2), row_keys)
        team = (m.group(4) or "").strip()
        if team:
            found[side].append((team, t.id))
        else:
            found[side] += await folder_teams(t) or [("", t.id)]
    lines = []
    for side, t in rows:
        if t:
            lines.append(f"{side} {post_link(fx.guild, t, forum)}")
        else:
            problems.append(f"{label} {boss}: no {side.lower()} theory post found")
        if found[side]:
            lines.append(sx.meta_line(fx.guild.id, found[side]))
    short = sx.theory_name(boss_post.name) if boss_post else boss
    e = discord.Embed(title=sx.card_title(label, short, slot.get("map")), description="\n".join(lines) or boss,
                      color=sx.LEGENDARY_BLUE if pos <= 5 else sx.MYTHIC_RED)
    if slot.get("board"):
        e.set_thumbnail(url=f"{sx.IMAGE_CDN}{slot['board']}_Visual.png")
    return e


def _key(e: discord.Embed):
    return sx.card_key(e.title, e.description, e.color.value if e.color else None,
                       e.thumbnail.url if e.thumbnail else None, e.footer.text if e.footer else None)


async def update_index(n: int, slots: dict, fx: Forums) -> str:
    """Keeps season n's message in #season-index up to date: edits it when anything changed, else posts it
    (and removes the Librarian's message for the same season). Old seasons' messages stay. Like the
    Librarian, it only sends a clean index: problems (e.g. a missing theory post) are reported instead."""
    problems = []
    cards = [await index_card(fx, p, slots[p], problems) for p in reversed(LIVE_POSITIONS) if p in slots]
    content = f"S{n}"
    ch = await bot.channel(SEASON_INDEX_CHANNEL_ID)
    me = bot.user.id
    recent = [m async for m in ch.history(limit=50)]
    indexes = [m for m in recent if m.author.bot and sx.INDEX_CONTENT.fullmatch(m.content or "")]
    season_of = lambda m: int(sx.INDEX_CONTENT.fullmatch(m.content).group(1))
    mine = next((m for m in indexes if m.author.id == me and season_of(m) == n), None)
    theirs = [m for m in indexes if m.author.id != me and season_of(m) == n]
    shown = max((season_of(m) for m in indexes), default=None)
    same = mine is not None and mine.content == content and [_key(e) for e in mine.embeds] == [_key(e) for e in cards]
    if same:
        return "up to date"
    if not mine and shown and shown > n:
        return f"not sent: the channel already shows S{shown}"
    if problems:
        key = "|".join(problems)
        if _warned.get("index") != key:
            _warned["index"] = key
            await admin_note(f"⚠️ **#season-index S{n} not updated** until these are fixed:\n" +
                             "\n".join(f"• {p}" for p in problems))
        return "not sent: " + "; ".join(problems)
    if mine:
        await mine.edit(content=content, embeds=cards, allowed_mentions=NOMENTION)
        return "edited"
    await ch.send(content, embeds=cards, allowed_mentions=NOMENTION)
    for m in theirs:  # the Librarian's message for this season: this one replaces it
        try:
            await m.delete()
        except discord.HTTPException:
            pass
    return "posted"


async def reopen_live_posts(slots: dict, fx: Forums) -> list[str]:
    """Discord closes a forum post after a week without messages. The index season's theory posts and its
    meta folders (tier + boss + map, with or without a team) are opened again, so the index links and the
    contents posts keep working. Other closed posts are left alone."""
    out = []
    for p in LIVE_POSITIONS:
        slot = slots.get(p)
        if not slot:
            continue
        label = season.tier_label(p)
        forum = find_forum(fx.forums, season.boss_name(slot.get("boss_unit", ""), fx.ov) or "?", fx.ov)
        if not forum:
            continue
        keys = {(label, n, m) for n, m in season.slot_keys(slot, fx.ov)}
        for t in await fx.threads(forum):
            if not t.archived:
                continue
            title = folders.is_folder_title(t.name)
            theory = t.name.strip().lower().endswith("theory")
            folder = title and (title.group(1), season.norm(title.group(2)), int(title.group(3))) in keys
            if theory or folder:
                try:
                    await t.edit(archived=False)
                    out.append(t.name)
                except discord.HTTPException as e:
                    log.warning("Could not reopen %s: %s", t.name, e)
    return out


@tasks.loop(hours=1)
async def season_loop():
    """Hourly, like the Librarian's 'auto':
      season running          → keep its #season-index message in sync; in its first 2 days also catch up
                                last season's dividers if they were missed
      2 h after a season ends → dividers for it, and the index for the next season
    Every step is safe to repeat. Also: reopen the index season's theory posts and folders that Discord
    closed, and forget deleted folders."""
    try:
        async with aiohttp.ClientSession() as http:
            version = await season.config_version(http)
            gb = (await season.game_config(http, version, os.path.join(DATA_DIR, "cache")))["guildBoss"]
    except (season.GameError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        log.warning("Season check: %s", e)
        return
    misc, rotation = gb["misc"], gb["guildBossSeasonConfigRotation"]
    layouts = season.layouts_from_config(gb)
    running, _ = season.season_clock(misc, SEASON_SLOT_OFFSET)
    ensure_seasons(rotation, running)
    start, end = season.season_times(misc, running, SEASON_SLOT_OFFSET)
    now = time.time()
    guild = bot.get_guild(GUILD_ID)
    fx = Forums(guild, await guild.active_threads())

    async def dividers(n):
        if bot.db.season_config(n) and not bot.db.dividers_done(n):
            done = await post_dividers(n, layouts)
            bot.db.mark_dividers_done(n)
            log.info("Dividers S%s: %d posted", n, len(done))
            if done:
                await admin_note(f"**S{n} ended: dividers pinned in the theory posts**\n" + "\n".join(done)[:1800])

    if now >= end + ROLLOVER_DELAY_H * 3600:
        await dividers(running)
        shown = running + 1
        if not bot.db.season_config(shown):
            nxt = season.next_config(rotation, bot.db.season_config(running) or "")
            if nxt:
                bot.db.set_season(shown, nxt)
    elif now >= end:
        shown = None  # just ended: wait for the delay
    else:
        if now < start + 2 * 86400:
            await dividers(running - 1)
        shown = running
    cid = bot.db.season_config(shown) if shown else None
    if cid in layouts:
        reopened = await reopen_live_posts(layouts[cid], fx)
        if reopened:
            log.info("Reopened: %s", ", ".join(reopened))
            fx = Forums(guild, await guild.active_threads())  # see them as open
        res = await update_index(shown, layouts[cid], fx)
        log.info("Season index S%s: %s", shown, res)
    elif shown:
        log.warning("Season index S%s: its layout isn't known", shown)
    await forget_gone_folders()


@season_loop.before_loop
async def _season_wait():
    await bot.wait_until_ready()


# ---------------------------------------------------------------- copy a destination's items to another
async def show_copy_target(interaction, src_id):
    if not bot.db.runs(src_id):
        await interaction.response.edit_message(content="That destination has no items to copy.", view=None)
        return
    src = bot.db.destination(src_id)
    await interaction.response.edit_message(
        content=f"Copy from **{src['name']}** – now pick the destination to copy **to**:",
        view=DestPicker(partial(show_copy_confirm, src_id), exclude=(src_id,)))


def _count_kinds(items):
    n = {k: sum(1 for r in items if r["kind"] == k) for k in ("run", "note", "post")}
    parts = [f"{n['run']} runs"] + ([f"{n['note']} notes"] if n["note"] else []) + \
            ([f"{n['post']} posts"] if n["post"] else [])
    return " · ".join(parts)


async def show_copy_confirm(src_id, interaction, dst_id):
    items = bot.db.runs(src_id)
    src, dst = bot.db.destination(src_id), bot.db.destination(dst_id)
    text = (f"Copy from **{src['name']}** to **{dst['name']}**\n"
            f"{len(items)} items ({_count_kinds(items)}). They are added to the **end** of "
            f"{dst['name']} in the same order; the source stays as it is.")
    if len(items) > 25:
        text += "\n-# Picking single items works for the first 25 only; use Copy all for the rest."
    await interaction.response.edit_message(content=text, view=CopyConfirm(src_id, dst_id, items))


class CopyConfirm(StaffView):
    def __init__(self, src_id, dst_id, items):
        super().__init__()
        self.src_id, self.dst_id, self.chosen = src_id, dst_id, None
        sel = discord.ui.Select(placeholder="Or pick single items to copy (optional)", min_values=0,
                                max_values=min(25, len(items)), row=0, options=[
            discord.SelectOption(label=f"#{r['position']} {item_label(r)}"[:100], value=str(r["id"]))
            for r in items[:25]])
        sel.callback = partial(self.picked, sel)
        self.add_item(sel)

    async def picked(self, sel, interaction):
        self.chosen = [int(v) for v in sel.values] or None
        self.copy_all.label = f"Copy {len(self.chosen)} selected" if self.chosen else "Copy all"
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Copy all", style=discord.ButtonStyle.success, row=1)
    async def copy_all(self, interaction, button):
        await interaction.response.edit_message(content="Copying…", view=None)
        await copy_items(interaction, self.src_id, self.dst_id, self.chosen)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Cancelled.", view=None)


async def copy_items(interaction, src_id, dst_id, only_ids=None):
    """Duplicates items (their archive messages too, so the copies are fully independent: deleting or editing
    one never touches the other) to the end of another destination, then publishes them there."""
    wanted = set(only_ids) if only_ids else None
    items = [r for r in bot.db.runs(src_id) if wanted is None or r["id"] in wanted]
    archive = await bot.channel(ARCHIVE_CHANNEL_ID)
    done, missing = 0, 0
    for r in items:
        try:
            ch = await bot.channel(r["archive_channel_id"])
            old = await ch.fetch_message(r["archive_message_id"])
        except discord.NotFound:
            missing += 1  # its archive message was deleted by hand; nothing to copy
            continue
        embeds = [e for e in old.embeds if e.type == "rich"]
        async with media.Stage() as st:  # streamed through disk, not memory
            files = await stage_files(st, old.attachments)
            arch = await archive.send(content=old.content or None, files=files, embeds=embeds,
                                      allowed_mentions=NOMENTION)
        data = {k: r[k] for k in ("kind", "damage", "tier", "version", "season", "notes", "author")}
        await insert_item(dst_id, data, arch, None)
        done += 1
        if done % 3 == 0:
            try:
                await interaction.edit_original_response(content=f"Copying… {done}/{len(items)}")
            except discord.HTTPException:
                pass
    msg = f"Copied {done} items." + (f" {missing} skipped (their archive copy was missing)." if missing else "")
    try:
        await interaction.edit_original_response(content=msg + " Publishing…")
    except discord.HTTPException:
        pass
    await run_publish(interaction, dst_id)


# ---------------------------------------------------------------- inserting items into the order
async def insert_item(dest_id: int, data: dict, arch, pos: int | None) -> int:
    """Registers a new item (run or note) at the given 1-based position (None = last). The new item and
    everything after it is flagged for re-posting so the thread keeps the stored order."""
    async with bot.lock(dest_id):
        ids = bot.db.order(dest_id)
        idx = len(ids) if pos is None else max(0, min(pos - 1, len(ids)))
        rid = bot.db.insert_run(dest_id, data, arch.channel.id, arch.id)
        ids.insert(idx, rid)
        bot.db.set_order(dest_id, ids)
        bot.db.mark_pending(ids[idx:])
    return rid


# ---------------------------------------------------------------- add run
class RunModal(discord.ui.Modal, title="Run details"):
    def __init__(self, callback, run: dict | None = None, preset_tier: str = ""):
        super().__init__()
        self._cb = callback
        g = lambda k: (run.get(k) or "") if run else ""
        TI = discord.ui.TextInput
        self.damage = TI(label="Damage", default=g("damage"), max_length=50)
        self.tier = TI(label="Tier (letter + number, e.g. M3)", default=g("tier") or preset_tier or None,
                       max_length=10)
        self.season = TI(label="Season (SXXX, e.g. S115)", default=g("season") or current_season(),
                         max_length=4)
        self.version = TI(label="Variant (optional)", default=g("version"), required=False, max_length=50)
        self.notes = TI(label="Notes (optional)", default=g("notes"), required=False,
                        style=discord.TextStyle.paragraph, max_length=1500)
        for i in (self.damage, self.tier, self.season, self.version, self.notes):
            self.add_item(i)

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction: discord.Interaction):
        tier, season = normalize_tier(self.tier.value), normalize_season(self.season.value)
        problems = []
        if not tier:
            problems.append(f"Tier `{self.tier.value}` must be one letter and a number, e.g. `M3`.")
        if not season:
            problems.append(f"Season `{self.season.value}` must look like `S115`.")
        if problems:
            await interaction.response.send_message(
                "\n".join(problems) + "\nNothing was saved. Open the form again; your values were:\n"
                f"```\nDamage: {self.damage.value}\nVariant: {self.version.value}\n"
                f"Notes:\n{self.notes.value}\n```"[:1900], ephemeral=True)
            return
        await self._cb(interaction, {
            "damage": self.damage.value.strip(),
            "tier": tier,
            "season": season,
            "version": self.version.value.strip() or None,
            "notes": self.notes.value if self.notes.value.strip() else None,  # line breaks preserved
        })


async def start_add(interaction, dest_id):
    tier = tier_from_name(bot.db.destination(dest_id)["name"])  # 'M3 Lion 1' -> M3
    await interaction.response.send_modal(RunModal(partial(add_flow, dest_id), preset_tier=tier))


async def add_flow(dest_id, interaction, data):
    await interaction.response.send_message(
        "Upload the video in this channel within 5 minutes. You can write a position number "
        "(e.g. `3`) as the message text; empty = last.", ephemeral=True)
    got = await ask_upload(interaction, is_video)
    if not got:
        return
    msg, att = got
    txt = msg.content.strip()
    pos = int(txt) if txt.isdigit() else None
    async def say(text):
        await interaction.followup.send(text, ephemeral=True)

    try:
        archive = await bot.channel(ARCHIVE_CHANNEL_ID)
        async with media.Stage() as st:
            files = await stage_files(st, [att], say)  # compresses when over the limit
            arch = await archive.send(content=format_run(data), files=files, allowed_mentions=NOMENTION)
    except (media.TooLong, RuntimeError) as e:
        await interaction.followup.send(f"Could not shrink the video: {e}", ephemeral=True)
        return
    except discord.HTTPException as e:
        await interaction.followup.send(f"Could not archive the video: {e}", ephemeral=True)
        return
    await insert_item(dest_id, data, arch, pos)
    await safe_delete(msg)  # the original is gone; the copy lives in the archive
    await run_publish(interaction, dest_id)


# ---------------------------------------------------------------- notes (text, media, or both)
MAX_NOTE_FILES = 10  # Discord's per-message attachment limit


def media_of(msg: discord.Message) -> list[discord.Attachment]:
    return [a for a in msg.attachments if is_media(a)][:MAX_NOTE_FILES]


class NoteModal(discord.ui.Modal, title="Note"):
    def __init__(self, callback, note: dict | None = None, with_position=False):
        super().__init__()
        self._cb = callback
        self.text = discord.ui.TextInput(label="Text (optional if you add an image or video)",
                                         style=discord.TextStyle.paragraph, required=False,
                                         default=(note["notes"] if note else None), max_length=1900)
        self.add_item(self.text)
        self.position = None
        if with_position:
            self.position = discord.ui.TextInput(label="Position (optional, empty = last)",
                                                 required=False, max_length=5)
            self.add_item(self.position)

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction):
        pos = None
        if self.position and self.position.value.strip():
            if not self.position.value.strip().isdigit():
                await interaction.response.send_message("The position must be a whole number.", ephemeral=True)
                return
            pos = int(self.position.value.strip())
        text = self.text.value if self.text.value.strip() else ""  # text kept exactly as typed
        await self._cb(interaction, {"text": text, "position": pos})


async def start_note(interaction, dest_id):
    await interaction.response.send_modal(NoteModal(partial(note_add_flow, dest_id), with_position=True))


async def note_add_flow(dest_id, interaction, data):
    await interaction.response.send_message("Add images or videos to this note?",
                                            view=NoteMediaChoice(dest_id, data), ephemeral=True)


UPLOAD_MEDIA_HINT = ("Upload the images and/or videos in this channel within 5 minutes "
                     f"(one message, up to {MAX_NOTE_FILES} files).")


class NoteMediaChoice(StaffView):
    def __init__(self, dest_id, data):
        super().__init__()
        self.dest_id, self.data = dest_id, data
        if not data["text"]:
            self.text_only.disabled = True  # nothing to post without media

    @discord.ui.button(label="Add image / video", style=discord.ButtonStyle.primary)
    async def add_media(self, interaction, button):
        await interaction.response.edit_message(content=UPLOAD_MEDIA_HINT, view=None)
        got = await ask_upload(interaction, is_media)
        if got:
            await create_note(interaction, self.dest_id, self.data, got[0])

    @discord.ui.button(label="Text only", style=discord.ButtonStyle.success)
    async def text_only(self, interaction, button):
        await interaction.response.edit_message(content="Posting…", view=None)
        await create_note(interaction, self.dest_id, self.data, None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Cancelled.", view=None)


async def create_note(interaction, dest_id, data, upload_msg):
    """Archives the note (text and/or media; big videos are compressed) and publishes it."""
    text = data["text"]

    async def say(t):
        await interaction.followup.send(t, ephemeral=True)

    try:
        archive = await bot.channel(ARCHIVE_CHANNEL_ID)
        async with media.Stage() as st:
            files = await stage_files(st, media_of(upload_msg), say) if upload_msg else []
            arch = await archive.send(content=text or None, files=files, allowed_mentions=NOMENTION)
    except (media.TooLong, RuntimeError) as e:
        await interaction.followup.send(f"Could not shrink the video: {e}", ephemeral=True)
        return
    except discord.HTTPException as e:
        await interaction.followup.send(f"Could not archive the note: {e}", ephemeral=True)
        return
    item = {"kind": "note", "damage": "", "team": "", "tier": "", "version": None, "notes": text or None}
    await insert_item(dest_id, item, arch, data["position"])
    if upload_msg:
        await safe_delete(upload_msg)
    await run_publish(interaction, dest_id)


class NoteActions(StaffView):
    def __init__(self, run_id):
        super().__init__()
        self.run_id = run_id

    @discord.ui.button(label="Edit text", style=discord.ButtonStyle.primary)
    async def edit(self, interaction, button):
        note = bot.db.run(self.run_id)
        await interaction.response.send_modal(NoteModal(partial(note_edit_flow, self.run_id), note))

    @discord.ui.button(label="Set media", style=discord.ButtonStyle.secondary)
    async def set_media(self, interaction, button):
        await interaction.response.edit_message(content=UPLOAD_MEDIA_HINT + " They replace the current ones.",
                                                view=None)
        got = await ask_upload(interaction, is_media)
        if got:
            await note_media_flow(self.run_id, interaction, got[0])

    @discord.ui.button(label="Remove media", style=discord.ButtonStyle.secondary)
    async def remove_media(self, interaction, button):
        if not (bot.db.run(self.run_id)["notes"] or "").strip():
            await interaction.response.send_message("This note has no text, so its media cannot be removed. "
                                                    "Add text first, or delete the note.", ephemeral=True)
            return
        await interaction.response.edit_message(content="Removing the media…", view=None)
        await note_media_flow(self.run_id, interaction, None)

    @discord.ui.button(label="Move", style=discord.ButtonStyle.secondary)
    async def move(self, interaction, button):
        await interaction.response.send_modal(MoveModal(self.run_id))

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def delete(self, interaction, button):
        await interaction.response.edit_message(content="Delete this note for good?",
                                                view=ConfirmDelete(self.run_id))


async def note_edit_flow(run_id, interaction, data):
    await interaction.response.defer(ephemeral=True)
    run = bot.db.run(run_id)
    if not data["text"] and not await bot.archive_has_files(run):
        await interaction.followup.send("A note without images or videos needs some text.", ephemeral=True)
        return
    bot.db.update_notes(run_id, data["text"] or None)
    await refresh_run(interaction, run_id)


async def note_media_flow(run_id, interaction, upload_msg):
    """Replaces (upload_msg given) or removes (None) the media of a note, in the archive and in the
    published post. Files are staged on disk; big videos are compressed."""
    run = bot.db.run(run_id)
    if not run:
        await interaction.followup.send("Item not found.", ephemeral=True)
        return

    async def say(t):
        await interaction.followup.send(t, ephemeral=True)

    text = format_run(run) or None
    try:
        async with media.Stage() as st:
            files = await stage_files(st, media_of(upload_msg), say) if upload_msg else []
            paths = [(f.fp.name, f.filename) for f in files]
            again = lambda: [discord.File(p, filename=n) for p, n in paths]  # a File can be sent only once
            async with bot.lock(run["destination_id"]):
                await bot.edit_message(run["archive_channel_id"], run["archive_message_id"], text, files)
                posted = None
                if run["post_message_id"]:
                    await bot.ensure_thread(run["destination_id"])
                    try:
                        posted = await bot.edit_message(run["post_channel_id"], run["post_message_id"], text,
                                                        again())
                    except discord.Forbidden:  # still someone else's original: re-post from here on
                        ids = bot.db.order(run["destination_id"])
                        bot.db.mark_pending(ids[ids.index(run_id):])
    except (media.TooLong, RuntimeError) as e:
        await interaction.followup.send(f"Could not shrink the video: {e}", ephemeral=True)
        return
    except discord.HTTPException as e:
        await interaction.followup.send(f"Could not update the media: {e}", ephemeral=True)
        return
    if upload_msg:
        await safe_delete(upload_msg)
    if posted:
        await send_confirmation(interaction, [(run, posted)])
    elif bot.db.pending_runs(run["destination_id"]):
        await run_publish(interaction, run["destination_id"])
    else:
        await interaction.followup.send("Media updated (not published yet).", ephemeral=True)


# ---------------------------------------------------------------- reorder (batch)
async def show_reorder(interaction, dest_id):
    await interaction.response.edit_message(content="Checking the thread…", view=None)
    await check_quietly(dest_id)
    if len(bot.db.runs(dest_id)) < 2:
        await interaction.edit_original_response(content="Need at least two items to reorder.")
        return
    view = ReorderView(dest_id)
    await interaction.edit_original_response(content=view.render(), view=view)


class ReorderView(StaffView):
    """Rearrange the whole list (runs, notes and taken-over posts) locally, then publish once with Apply."""
    PAGE = 12

    def __init__(self, dest_id):
        super().__init__()
        self.dest_id = dest_id
        rows = bot.db.runs(dest_id)
        self.runs = {r["id"]: r for r in rows}
        self.original = [r["id"] for r in rows]
        self.ids = list(self.original)
        self.selected, self.page = None, 0
        self.rebuild()

    @property
    def last_page(self):
        return (len(self.ids) - 1) // self.PAGE

    def render(self):
        lo = self.page * self.PAGE
        lines = []
        for idx in range(lo, min(lo + self.PAGE, len(self.ids))):
            rid = self.ids[idx]
            was = self.original.index(rid)
            moved = f"  (was #{was + 1})" if was != idx else ""
            mark = "▶ " if rid == self.selected else ""
            lines.append(f"{mark}**#{idx + 1}** {item_label(self.runs[rid])}{moved}"[:130])
        head = ("**Reorder** – pick an item, then move it. Nothing is published until you press **Apply**.\n"
                f"Page {self.page + 1}/{self.last_page + 1}\n")
        return (head + "\n".join(lines))[:1990]

    def rebuild(self):
        self.clear_items()
        lo = self.page * self.PAGE
        opts = [discord.SelectOption(label=f"#{i + 1} {item_label(self.runs[rid])}"[:100],
                                     value=str(rid), default=rid == self.selected)
                for i, rid in enumerate(self.ids) if lo <= i < lo + self.PAGE]
        self.sel = discord.ui.Select(placeholder="Pick an item to move", options=opts, row=0)
        self.sel.callback = self.pick
        self.add_item(self.sel)
        idx = self.ids.index(self.selected) if self.selected else None
        none = idx is None
        S = discord.ButtonStyle

        def add(label, cb, row, disabled=False, style=S.secondary):
            b = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
            b.callback = cb
            self.add_item(b)

        add("▲ Up", partial(self.move, "up"), 1, none or idx == 0)
        add("▼ Down", partial(self.move, "down"), 1, none or idx == len(self.ids) - 1)
        add("⤒ Top", partial(self.move, "top"), 1, none or idx == 0)
        add("⤓ Bottom", partial(self.move, "bottom"), 1, none or idx == len(self.ids) - 1)
        add("◀ Page", partial(self.turn, -1), 2, self.page == 0)
        add("Page ▶", partial(self.turn, 1), 2, self.page == self.last_page)
        add("Apply", self.apply, 2, self.ids == self.original, S.success)
        add("Cancel", self.cancel, 2, False, S.danger)

    async def refresh(self, interaction):
        self.rebuild()
        await interaction.response.edit_message(content=self.render(), view=self)

    async def pick(self, interaction):
        self.selected = int(self.sel.values[0])
        await self.refresh(interaction)

    async def move(self, mode, interaction):
        i = self.ids.index(self.selected)
        j = {"up": i - 1, "down": i + 1, "top": 0, "bottom": len(self.ids) - 1}[mode]
        j = max(0, min(j, len(self.ids) - 1))
        self.ids.insert(j, self.ids.pop(i))
        self.page = j // self.PAGE
        await self.refresh(interaction)

    async def turn(self, delta, interaction):
        self.page += delta
        await self.refresh(interaction)

    async def cancel(self, interaction):
        await interaction.response.edit_message(content="Cancelled. Nothing was changed.", view=None)

    async def apply(self, interaction):
        await interaction.response.edit_message(content="Applying…", view=None)
        async with bot.lock(self.dest_id):
            if set(bot.db.order(self.dest_id)) != set(self.original):
                await interaction.followup.send(
                    "The list changed while you were editing. Open Reorder again.", ephemeral=True)
                return
            first = next(i for i, (a, b) in enumerate(zip(self.original, self.ids)) if a != b)
            bot.db.set_order(self.dest_id, self.ids)
            bot.db.mark_pending(self.ids[first:])  # unchanged leading items are left alone
        await run_publish(interaction, self.dest_id)


# ---------------------------------------------------------------- manage items
async def show_runs(interaction, dest_id, page=0, check=True):
    """The destination's items as they are in the thread right now: items whose message was deleted by hand
    are dropped first (their archive copies stay until Clear all)."""
    if check:
        await interaction.response.edit_message(content="Checking the thread…", view=None)
        await check_quietly(dest_id)
        reply = interaction.edit_original_response
    else:
        reply = partial(interaction.response.edit_message)
    if not bot.db.runs(dest_id):
        await reply(content="This destination has no items.", view=None)
        return
    await reply(content="Pick an item:", view=RunPicker(dest_id, page))


class RunPicker(StaffView):
    def __init__(self, dest_id, page=0):
        super().__init__()
        self.dest_id, self.page = dest_id, page
        runs = bot.db.runs(dest_id)
        self.last = (len(runs) - 1) // 25
        opts = [discord.SelectOption(label=item_label(r)[:100], value=str(r["id"]))
                for r in runs[page * 25:(page + 1) * 25]]
        sel = discord.ui.Select(placeholder=f"Item (page {page + 1}/{self.last + 1})", options=opts)
        sel.callback = self.picked
        self.sel = sel
        self.add_item(sel)
        if self.last:
            for label, delta, off in (("◀", -1, page == 0), ("▶", 1, page == self.last)):
                b = discord.ui.Button(label=label, disabled=off)
                b.callback = partial(self.turn, delta)
                self.add_item(b)

    async def turn(self, delta, interaction):
        await show_runs(interaction, self.dest_id, self.page + delta, check=False)

    async def picked(self, interaction):
        rid = int(self.sel.values[0])
        r = bot.db.run(rid)
        if r["kind"] == "note":
            view, head, body = NoteActions(rid), f"**Position {r['position']}**", format_run(r)
        elif r["kind"] == "post":
            who = f" · 📎 {r['author']}" if r["author"] else " · 📎"
            view, head, body = PostActions(rid), f"**Position {r['position']}**{who}", \
                format_run(r) or "(attachment)"
        else:
            view, head, body = RunActions(rid), f"**Position {r['position']}**", format_run(r)
        await interaction.response.edit_message(content=f"{head}\n{body}"[:1990], view=view)


class RunActions(StaffView):
    def __init__(self, run_id):
        super().__init__()
        self.run_id = run_id

    @discord.ui.button(label="Edit details", style=discord.ButtonStyle.primary)
    async def edit(self, interaction, button):
        run = bot.db.run(self.run_id)
        await interaction.response.send_modal(RunModal(partial(edit_flow, self.run_id), run))

    @discord.ui.button(label="Move", style=discord.ButtonStyle.secondary)
    async def move(self, interaction, button):
        await interaction.response.send_modal(MoveModal(self.run_id))

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def delete(self, interaction, button):
        await interaction.response.edit_message(content="Delete this run for good?",
                                                view=ConfirmDelete(self.run_id))


class PostEditModal(discord.ui.Modal, title="Edit post"):
    """One free text field for a taken-over post."""

    def __init__(self, run_id, current: str | None):
        super().__init__()
        self.run_id = run_id
        self.text = discord.ui.TextInput(label="Text", style=discord.TextStyle.paragraph, required=False,
                                         default=current or None, max_length=2000)
        self.add_item(self.text)

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        await post_edit_flow(self.run_id, interaction, self.text.value)


async def post_edit_flow(run_id, interaction, text: str):
    """Changes the text of a taken-over post (attachments stay). If the published message is the bot's own
    it is edited in place; if it is still the other person's original, the bot cannot edit it, so the item
    and everything after it is re-posted (the original is deleted)."""
    run = bot.db.run(run_id)
    if not run:
        await interaction.followup.send("Item not found.", ephemeral=True)
        return
    if not text.strip() and not await bot.archive_has_files(run):
        await interaction.followup.send("A post without attachments needs some text.", ephemeral=True)
        return
    dest_id = run["destination_id"]
    bot.db.update_notes(run_id, text if text.strip() else None)
    try:
        async with bot.lock(dest_id):
            await bot.edit_text(run["archive_channel_id"], run["archive_message_id"], text or None)
            own = False
            if run["post_message_id"]:
                await bot.ensure_thread(dest_id)
                ch = await bot.channel(run["post_channel_id"])
                try:
                    cur = await ch.fetch_message(run["post_message_id"])
                    own = bool(bot.user and cur.author.id == bot.user.id)
                except discord.NotFound:
                    pass
            if own:
                msg = await bot.edit_text(run["post_channel_id"], run["post_message_id"], text or None)
                await send_confirmation(interaction, [(bot.db.run(run_id), msg)])
                return
            ids = bot.db.order(dest_id)
            bot.db.mark_pending(ids[ids.index(run_id):])
    except discord.HTTPException as e:
        await interaction.followup.send(f"Could not update the post: {e}", ephemeral=True)
        return
    await run_publish(interaction, dest_id)


class PostActions(StaffView):
    """A post taken over from someone else: its text can be edited freely, and it can be moved or deleted."""

    def __init__(self, run_id):
        super().__init__()
        self.run_id = run_id

    @discord.ui.button(label="Edit text", style=discord.ButtonStyle.primary)
    async def edit(self, interaction, button):
        await interaction.response.send_modal(PostEditModal(self.run_id, bot.db.run(self.run_id)["notes"]))

    @discord.ui.button(label="Move", style=discord.ButtonStyle.secondary)
    async def move(self, interaction, button):
        await interaction.response.send_modal(MoveModal(self.run_id))

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def delete(self, interaction, button):
        await interaction.response.edit_message(content="Delete this post for good?",
                                                view=ConfirmDelete(self.run_id))


class ConfirmDelete(StaffView):
    def __init__(self, run_id):
        super().__init__()
        self.run_id = run_id

    @discord.ui.button(label="Confirm delete", style=discord.ButtonStyle.danger)
    async def yes(self, interaction, button):
        await interaction.response.edit_message(content="Deleting…", view=None)
        run = bot.db.run(self.run_id)
        if not run:
            await interaction.edit_original_response(content="Item not found.")
            return
        dest_id = run["destination_id"]
        original_kept = False
        async with bot.lock(dest_id):
            if run["post_message_id"]:
                await bot.ensure_thread(dest_id)
                try:
                    await bot.delete_msg(run["post_channel_id"], run["post_message_id"])
                except discord.Forbidden:
                    original_kept = True  # a post by someone else, and the bot lacks Manage Messages
            await bot.delete_msg(run["archive_channel_id"], run["archive_message_id"])
            bot.db.delete_run(self.run_id)
            bot.db.set_order(dest_id, bot.db.order(dest_id))
        # Deleting does not break the order of the remaining posts, so no republish is needed.
        await interaction.edit_original_response(
            content="Deleted." + (" The original message could not be deleted: the bot needs **Manage Messages** "
                                  "in the forum." if original_kept else ""))
        await bot.refresh_panel()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction, button):
        await interaction.response.edit_message(content="Cancelled.", view=None)


class MoveModal(discord.ui.Modal, title="Move item"):
    pos = discord.ui.TextInput(label="New position number", max_length=5)

    def __init__(self, run_id):
        super().__init__()
        self.run_id = run_id

    async def on_error(self, interaction, error):
        await report_error(interaction, error)

    async def on_submit(self, interaction):
        if not self.pos.value.strip().isdigit():
            await interaction.response.send_message("Enter the position as a whole number.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        run = bot.db.run(self.run_id)
        if not run:
            await interaction.followup.send("Item not found.", ephemeral=True)
            return
        dest_id = run["destination_id"]
        async with bot.lock(dest_id):
            ids = bot.db.order(dest_id)
            old = ids.index(self.run_id)
            ids.pop(old)
            new = max(0, min(int(self.pos.value) - 1, len(ids)))
            ids.insert(new, self.run_id)
            if new == old:
                await interaction.followup.send("The item is already at that position.", ephemeral=True)
                return
            bot.db.set_order(dest_id, ids)
            bot.db.mark_pending(ids[min(old, new):])
        await run_publish(interaction, dest_id)


async def refresh_run(interaction, run_id):
    """Edits the existing archive + published messages in place (order is unchanged)."""
    run = bot.db.run(run_id)
    text = format_run(run)
    try:
        async with bot.lock(run["destination_id"]):
            await bot.edit_text(run["archive_channel_id"], run["archive_message_id"], text)
            if run["post_message_id"]:
                await bot.ensure_thread(run["destination_id"])
                msg = await bot.edit_text(run["post_channel_id"], run["post_message_id"], text)
                await send_confirmation(interaction, [(run, msg)])
                return
    except discord.HTTPException as e:
        await interaction.followup.send(f"Could not update the message: {e}", ephemeral=True)
        return
    await interaction.followup.send("Updated (not published yet).", ephemeral=True)


async def edit_flow(run_id, interaction, data):
    await interaction.response.defer(ephemeral=True)
    bot.db.update_run(run_id, data)
    await refresh_run(interaction, run_id)


if __name__ == "__main__":
    bot.run(TOKEN, log_handler=None)
