"""Streams attachments to disk (not to memory) and shrinks videos that are over Discord's upload limit.

Nothing is held in RAM beyond small chunks: downloads go straight to a temporary directory, ffmpeg works on
disk files, and discord.File uploads from the file on disk. Temporary files are removed when done."""
import asyncio
import logging
import os
import shutil
import tempfile

import aiohttp
import discord

log = logging.getLogger("metabot.media")

# The limit is 97% of MAX_UPLOAD_MB from .env (default 99). The server's own limit is not consulted.
LIMIT = int(float(os.getenv("MAX_UPLOAD_MB", "99")) * 1_000_000 * 0.97)
AUDIO_KBPS = 96
SAFETY = 0.94  # aim a bit under the limit; container overhead and rate-control drift
_one_at_a_time = asyncio.Semaphore(1)  # one ffmpeg job at a time keeps CPU and disk use modest

# Work files go to a folder on disk next to the bot (not /tmp: on many Linux servers /tmp lives in RAM).
TEMP_ROOT = os.getenv("TEMP_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp")


def clean_leftovers():
    """Removes work folders left behind by a crash or a hard restart."""
    if os.path.isdir(TEMP_ROOT):
        for name in os.listdir(TEMP_ROOT):
            if name.startswith("metabot_"):
                shutil.rmtree(os.path.join(TEMP_ROOT, name), ignore_errors=True)


class TooLong(Exception):
    """The video is so long that it cannot be made small enough with an acceptable quality."""


class Stage:
    """Temporary working directory. Use as `async with Stage() as st:`; everything is deleted on exit."""

    def __init__(self):
        self.dir = None

    async def __aenter__(self):
        os.makedirs(TEMP_ROOT, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="metabot_", dir=TEMP_ROOT)
        return self

    async def __aexit__(self, *exc):
        self.cleanup()

    def cleanup(self):
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
            self.dir = None

    def path(self, name: str) -> str:
        base = os.path.basename(name) or "file"
        p, n = os.path.join(self.dir, base), 1
        while os.path.exists(p):  # same filename twice in one message
            root, ext = os.path.splitext(base)
            p, n = os.path.join(self.dir, f"{root}_{n}{ext}"), n + 1
        return p

    async def download(self, att: discord.Attachment) -> str:
        """Streams an attachment to disk in 1 MiB chunks."""
        dest = self.path(att.filename)
        timeout = aiohttp.ClientTimeout(total=None, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout) as s, s.get(att.url) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 20):
                    f.write(chunk)
        return dest

    async def files(self, attachments, video_check=None, progress=None) -> list[discord.File]:
        """Downloads attachments to disk and returns upload-ready files. Videos over LIMIT are compressed
        first (video_check(att) -> bool says which attachments are videos). progress(text) is awaited when
        a slow step starts."""
        out = []
        for a in attachments:
            path = await self.download(a)
            name = a.filename
            if video_check and video_check(a) and os.path.getsize(path) > LIMIT:
                if progress:
                    await progress(f"Compressing **{a.filename}** ({os.path.getsize(path) / 1e6:.0f} MB → "
                                   f"under {LIMIT / 1e6:.0f} MB). This can take several minutes…")
                path = await self.compress(path)
                name = os.path.splitext(a.filename)[0] + ".mp4"
            out.append(discord.File(path, filename=name, spoiler=a.is_spoiler()))
        return out

    async def compress(self, src: str) -> str:
        """Re-encodes a video (H.264 + AAC, mp4) to fit under LIMIT with a two-pass bitrate target."""
        async with _one_at_a_time:
            duration = await _duration(src)
            dst = self.path("compressed.mp4")
            target = LIMIT * SAFETY
            for attempt in range(3):  # if the result still ends up too big, try again with less
                total_kbps = target * 8 / duration / 1000
                video_kbps = int(total_kbps - AUDIO_KBPS)
                if video_kbps < 150:
                    raise TooLong(f"a {duration / 60:.0f} minute video cannot fit in {LIMIT / 1e6:.0f} MB "
                                  "at a watchable quality")
                scale = []
                if video_kbps < 900:
                    scale = ["-vf", "scale=-2:'min(480,ih)'"]
                elif video_kbps < 2500:
                    scale = ["-vf", "scale=-2:'min(720,ih)'"]
                log.info("Compressing %s: %.0fs, video %d kbps %s", os.path.basename(src), duration,
                         video_kbps, scale[1:] or "")
                log_prefix = os.path.join(self.dir, "pass")
                common = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src, *scale,
                          "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{video_kbps}k",
                          "-maxrate", f"{int(video_kbps * 1.5)}k", "-bufsize", f"{video_kbps * 2}k",
                          "-pix_fmt", "yuv420p", "-passlogfile", log_prefix]
                await _run(common + ["-pass", "1", "-an", "-f", "null", os.devnull])
                await _run(common + ["-pass", "2", "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ac", "2",
                                     "-movflags", "+faststart", dst])
                size = os.path.getsize(dst)
                if size <= LIMIT:
                    os.remove(src)  # free the disk space of the original
                    return dst
                target *= LIMIT / size * 0.97
            raise TooLong("could not get the video under the size limit")


async def _run(cmd: list[str]):
    cmd = [ffmpeg_path(), *cmd[1:]]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode:
        raise RuntimeError(f"ffmpeg failed: {err.decode(errors='replace')[-300:]}")


async def _duration(path: str) -> float:
    proc = await asyncio.create_subprocess_exec(
        ffprobe_path(), "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    try:
        d = float(out.decode().strip())
    except ValueError:
        raise RuntimeError(f"ffprobe could not read the video: {err.decode(errors='replace')[-200:]}")
    if d <= 0:
        raise RuntimeError("the video has no duration")
    return d


def _find(name: str) -> str | None:
    """Finds ffmpeg/ffprobe: FFMPEG_DIR or <NAME>_PATH from .env, then PATH (also the machine-wide PATH on
    Windows, which a long-running shell may not have picked up yet), then the usual winget locations."""
    env = os.getenv(f"{name.upper()}_PATH")
    if env and os.path.isfile(env):
        return env
    folder = os.getenv("FFMPEG_DIR")
    if folder:
        for ext in ("", ".exe"):
            p = os.path.join(folder, name + ext)
            if os.path.isfile(p):
                return p
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        import glob
        import winreg
        paths = []
        for root, sub in ((winreg.HKEY_CURRENT_USER, "Environment"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(root, sub) as k:
                    paths += os.path.expandvars(winreg.QueryValueEx(k, "Path")[0]).split(";")
            except OSError:
                pass
        for d in paths:
            p = os.path.join(d.strip('"'), name + ".exe")
            if os.path.isfile(p):
                return p
        local = os.environ.get("LOCALAPPDATA", "")
        for pat in (os.path.join(local, "Microsoft", "WinGet", "Links", name + ".exe"),
                    os.path.join(local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "**", "bin", name + ".exe"),
                    os.path.join(os.environ.get("ProgramFiles", ""), "ffmpeg", "bin", name + ".exe")):
            hit = glob.glob(pat, recursive=True)
            if hit:
                return hit[0]
    return None


def ffmpeg_path() -> str | None:
    return _find("ffmpeg")


def ffprobe_path() -> str | None:
    return _find("ffprobe")


def ffmpeg_available() -> bool:
    return bool(ffmpeg_path() and ffprobe_path())
