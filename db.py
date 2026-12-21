"""Kevyt SQLite-kerros. Tallentaa VAIN metatiedot ja Discord-viestien ID:t, ei videoita."""
import re
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS destinations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  forum_channel_id INTEGER NOT NULL,
  thread_id INTEGER,
  active INTEGER NOT NULL DEFAULT 1,
  tag_ids TEXT NOT NULL DEFAULT '',
  image_channel_id INTEGER,
  image_message_id INTEGER,
  auto_capture INTEGER NOT NULL DEFAULT 1,
  wip INTEGER NOT NULL DEFAULT 0,
  capture_from INTEGER);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  destination_id INTEGER NOT NULL REFERENCES destinations(id),
  position INTEGER NOT NULL,
  damage TEXT NOT NULL, team TEXT NOT NULL, tier TEXT NOT NULL,
  version TEXT, notes TEXT,
  archive_channel_id INTEGER NOT NULL, archive_message_id INTEGER NOT NULL,
  post_channel_id INTEGER, post_message_id INTEGER,
  needs_publish INTEGER NOT NULL DEFAULT 1,
  kind TEXT NOT NULL DEFAULT 'run',
  author TEXT NOT NULL DEFAULT '',
  season TEXT NOT NULL DEFAULT '');
CREATE UNIQUE INDEX IF NOT EXISTS ux_run_pos ON runs(destination_id, position);
CREATE TABLE IF NOT EXISTS pending_delete(
  channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS folders(
  thread_id INTEGER PRIMARY KEY, title TEXT NOT NULL, tier TEXT NOT NULL,
  sections INTEGER NOT NULL DEFAULT 0, contents_id INTEGER, bottom_id INTEGER, updated_at INTEGER);
CREATE TABLE IF NOT EXISTS folder_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id INTEGER NOT NULL, ord INTEGER NOT NULL,
  damage TEXT NOT NULL DEFAULT '', tier TEXT NOT NULL DEFAULT '', team TEXT NOT NULL DEFAULT '',
  label TEXT NOT NULL DEFAULT '', season TEXT NOT NULL DEFAULT '',
  thread_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, src_id INTEGER,
  backup INTEGER NOT NULL DEFAULT 0, auto INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS ix_folder_runs ON folder_runs(folder_id, ord);
CREATE TABLE IF NOT EXISTS seasons(
  season INTEGER PRIMARY KEY, config_id TEXT NOT NULL, dividers_done INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS removed_runs(
  run_id INTEGER, destination_id INTEGER, kind TEXT, label TEXT,
  archive_channel_id INTEGER, archive_message_id INTEGER, reason TEXT, removed_at INTEGER);
"""


def now_snowflake() -> int:
    """A Discord id for 'now': messages with a bigger id were posted later."""
    return (int(time.time() * 1000) - 1420070400000) << 22


def name_key(name: str):
    """Natural sort key: 'M1 Cawl 10' comes after 'M1 Cawl 9', case is ignored."""
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", (name or "").casefold())]


class DB:
    def __init__(self, path="meta.db"):
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        cols = {r["name"] for r in self.c.execute("PRAGMA table_info(destinations)")}
        for col, ddl in (("tag_ids", "TEXT NOT NULL DEFAULT ''"), ("image_channel_id", "INTEGER"),
                         ("image_message_id", "INTEGER"), ("auto_capture", "INTEGER NOT NULL DEFAULT 1"),
                         ("wip", "INTEGER NOT NULL DEFAULT 0"), ("capture_from", "INTEGER")):
            if col not in cols:  # migrate older databases
                self.c.execute(f"ALTER TABLE destinations ADD COLUMN {col} {ddl}")
                if col == "capture_from":  # existing destinations: take in new posts from now on only
                    self.c.execute("UPDATE destinations SET capture_from=?", (now_snowflake(),))
        run_cols = {r["name"] for r in self.c.execute("PRAGMA table_info(runs)")}
        # kind: 'run' (video), 'note' (text / text + image) or 'post' (taken over from another person)
        for col, ddl in (("kind", "TEXT NOT NULL DEFAULT 'run'"), ("author", "TEXT NOT NULL DEFAULT ''"),
                         ("season", "TEXT NOT NULL DEFAULT ''")):
            if col not in run_cols:
                self.c.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
        self.c.commit()

    def _all(self, q, *a):
        return [dict(r) for r in self.c.execute(q, a)]

    def _one(self, q, *a):
        r = self.c.execute(q, a).fetchone()
        return dict(r) if r else None

    def _do(self, q, *a):
        with self.c:
            return self.c.execute(q, a)

    # --- destinations ---
    def add_destination(self, name, forum_channel_id, tag_ids="", image_channel_id=None,
                        image_message_id=None):
        return self._do(
            "INSERT INTO destinations(name, forum_channel_id, tag_ids, image_channel_id, "
            "image_message_id) VALUES(?,?,?,?,?)",
            name, forum_channel_id, tag_ids, image_channel_id, image_message_id).lastrowid

    def update_destination(self, dest_id, **fields):
        allowed = {"name", "tag_ids", "image_channel_id", "image_message_id", "auto_capture", "wip",
                   "capture_from"}
        assert set(fields) <= allowed
        sets = ", ".join(f"{k}=?" for k in fields)
        self._do(f"UPDATE destinations SET {sets} WHERE id=?", *fields.values(), dest_id)

    def destination_by_thread(self, thread_id):
        return self._one("SELECT * FROM destinations WHERE thread_id=? AND active=1", thread_id)

    def count_runs(self, dest_id):
        return self._one("SELECT COUNT(*) n FROM runs WHERE destination_id=? AND kind='run'", dest_id)["n"]

    def count_notes(self, dest_id):
        return self._one("SELECT COUNT(*) n FROM runs WHERE destination_id=? AND kind='note'", dest_id)["n"]

    def count_posts(self, dest_id):
        return self._one("SELECT COUNT(*) n FROM runs WHERE destination_id=? AND kind='post'", dest_id)["n"]

    def clear_all(self):
        """Season reset: forget every destination and item (settings = panel/info messages are kept)."""
        with self.c:
            self.c.execute("DELETE FROM runs")
            self.c.execute("DELETE FROM destinations")
            self.c.execute("DELETE FROM pending_delete")
            self.c.execute("DELETE FROM removed_runs")

    # --- settings (panel message, panel images) ---
    def get_setting(self, key, default=None):
        r = self._one("SELECT value FROM settings WHERE key=?", key)
        return r["value"] if r else default

    def set_setting(self, key, value):
        self._do("INSERT INTO settings(key, value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, str(value))

    def del_setting(self, key):
        self._do("DELETE FROM settings WHERE key=?", key)

    def destinations(self):
        """Active destinations in reverse alphabetical order (M3 before M1 before L5 ...)."""
        return sorted(self._all("SELECT * FROM destinations WHERE active=1"),
                      key=lambda d: name_key(d["name"]), reverse=True)

    def destination(self, dest_id):
        return self._one("SELECT * FROM destinations WHERE id=?", dest_id)

    def deactivate(self, dest_id):
        self._do("UPDATE destinations SET active=0 WHERE id=?", dest_id)

    def set_thread(self, dest_id, thread_id):
        self._do("UPDATE destinations SET thread_id=? WHERE id=?", thread_id, dest_id)

    def reset_thread(self, dest_id):
        """Thread katosi: kaikki runit julkaistaan uudelleen."""
        with self.c:
            self.c.execute("UPDATE destinations SET thread_id=NULL WHERE id=?", (dest_id,))
            self.c.execute("UPDATE runs SET post_channel_id=NULL, post_message_id=NULL, "
                           "needs_publish=1 WHERE destination_id=?", (dest_id,))

    # --- runs ---
    def run(self, run_id):
        return self._one("SELECT * FROM runs WHERE id=?", run_id)

    def run_by_post(self, message_id):
        """The item whose currently published message is this one (None if the message is not tracked)."""
        return self._one("SELECT * FROM runs WHERE post_message_id=?", message_id)

    def count_posted_before(self, dest_id, message_id):
        """How many published items sit above this message id. Published ids rise with position, so this
        is the index where a message with that id belongs in the order."""
        return self._one("SELECT COUNT(*) n FROM runs WHERE destination_id=? AND post_message_id<?",
                         dest_id, message_id)["n"]

    def runs(self, dest_id):
        return self._all("SELECT * FROM runs WHERE destination_id=? ORDER BY position", dest_id)

    def order(self, dest_id):
        return [r["id"] for r in self.runs(dest_id)]

    def insert_run(self, dest_id, d, arch_ch, arch_msg):
        n = self._one("SELECT COUNT(*) n FROM runs WHERE destination_id=?", dest_id)["n"]
        mx = self._one("SELECT COALESCE(MAX(position),0) m FROM runs WHERE destination_id=?", dest_id)["m"]
        return self._do(
            "INSERT INTO runs(destination_id, position, damage, team, tier, version, notes, "
            "archive_channel_id, archive_message_id, kind, author, season) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            dest_id, max(n, mx) + 1, d["damage"], d.get("team", ""), d["tier"], d["version"], d["notes"],
            arch_ch, arch_msg, d.get("kind", "run"), d.get("author", ""), d.get("season", "")).lastrowid

    def update_notes(self, run_id, text):
        self._do("UPDATE runs SET notes=? WHERE id=?", text, run_id)

    def update_run(self, run_id, d):
        self._do("UPDATE runs SET damage=?, tier=?, version=?, notes=?, season=? WHERE id=?",
                 d["damage"], d["tier"], d["version"], d["notes"], d.get("season", ""), run_id)

    def set_order(self, dest_id, ids):
        """Renumeroi 1..n kahdessa vaiheessa (negatiivinen välivaihe, ei yksilöllisyysristiriitoja)."""
        with self.c:
            for i, rid in enumerate(ids, 1):
                self.c.execute("UPDATE runs SET position=? WHERE id=?", (-i, rid))
            self.c.execute("UPDATE runs SET position=-position WHERE destination_id=? AND position<0",
                           (dest_id,))

    def delete_run(self, run_id):
        self._do("DELETE FROM runs WHERE id=?", run_id)

    def forget_run(self, run_id, label, reason):
        """Drops an item from the list after its message was deleted by hand in Discord. Its archive copy is
        NOT deleted (it stays until Clear all); the removal is recorded in removed_runs. The remaining items
        are renumbered 1..n."""
        r = self.run(run_id)
        if not r:
            return
        with self.c:
            self.c.execute("INSERT INTO removed_runs VALUES(?,?,?,?,?,?,?,?)",
                           (run_id, r["destination_id"], r["kind"], label, r["archive_channel_id"],
                            r["archive_message_id"], reason, int(time.time())))
            self.c.execute("DELETE FROM runs WHERE id=?", (run_id,))
        self.set_order(r["destination_id"], self.order(r["destination_id"]))

    # --- julkaisun tila ---
    def mark_pending(self, ids):
        with self.c:
            for rid in ids:
                self.c.execute("UPDATE runs SET needs_publish=1 WHERE id=?", (rid,))

    def pending_runs(self, dest_id):
        return self._all("SELECT * FROM runs WHERE destination_id=? AND needs_publish=1 "
                         "ORDER BY position", dest_id)

    def set_posted(self, run_id, channel_id, message_id):
        """Tallentaa uuden viestin ID:n ENNEN vanhan poistoa; vanha jonoon poistettavaksi."""
        with self.c:
            old = self.c.execute("SELECT post_channel_id, post_message_id FROM runs WHERE id=?",
                                 (run_id,)).fetchone()
            if old and old["post_message_id"]:
                self.c.execute("INSERT INTO pending_delete VALUES(?,?)",
                               (old["post_channel_id"], old["post_message_id"]))
            self.c.execute("UPDATE runs SET post_channel_id=?, post_message_id=?, needs_publish=0 "
                           "WHERE id=?", (channel_id, message_id, run_id))

    def pending_deletes(self):
        return [(r["channel_id"], r["message_id"]) for r in self.c.execute("SELECT * FROM pending_delete")]

    def clear_delete(self, ch, mid):
        self._do("DELETE FROM pending_delete WHERE channel_id=? AND message_id=?", ch, mid)

    # ------------------------------------------------------------ meta folder contents (folders.py)
    def folder(self, thread_id):
        """The Librarian-style state of a folder: {folder, tier, sections, contents, bottom, runs[]}, or None.
        Each run: {damage, tier, team, label, season, thread, msg, src, backup, auto}."""
        f = self._one("SELECT * FROM folders WHERE thread_id=?", thread_id)
        if not f:
            return None
        runs = [{"damage": r["damage"], "tier": r["tier"], "team": r["team"], "label": r["label"],
                 "season": r["season"], "thread": r["thread_id"], "msg": r["msg_id"], "src": r["src_id"],
                 "backup": bool(r["backup"]), "auto": bool(r["auto"])}
                for r in self._all("SELECT * FROM folder_runs WHERE folder_id=? ORDER BY ord", thread_id)]
        return {"folder": f["title"], "tier": f["tier"], "sections": bool(f["sections"]),
                "contents": f["contents_id"], "bottom": f["bottom_id"], "runs": runs}

    def save_folder(self, thread_id, f):
        with self.c:
            self.c.execute(
                "INSERT INTO folders(thread_id,title,tier,sections,contents_id,bottom_id,updated_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(thread_id) DO UPDATE SET title=excluded.title, "
                "tier=excluded.tier, sections=excluded.sections, contents_id=excluded.contents_id, "
                "bottom_id=excluded.bottom_id, updated_at=excluded.updated_at",
                (thread_id, f["folder"], f["tier"], int(bool(f.get("sections"))), f.get("contents"),
                 f.get("bottom"), int(time.time())))
            self.c.execute("DELETE FROM folder_runs WHERE folder_id=?", (thread_id,))
            self.c.executemany(
                "INSERT INTO folder_runs(folder_id,ord,damage,tier,team,label,season,thread_id,msg_id,src_id,"
                "backup,auto) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                [(thread_id, i, r.get("damage") or "", r.get("tier") or "", r.get("team") or "",
                  r.get("label") or "", r.get("season") or "", int(r["thread"]), int(r["msg"]),
                  int(r["src"]) if r.get("src") else None, int(bool(r.get("backup"))), int(bool(r.get("auto"))))
                 for i, r in enumerate(f["runs"])])

    def forget_folder(self, thread_id):
        with self.c:
            self.c.execute("DELETE FROM folder_runs WHERE folder_id=?", (thread_id,))
            self.c.execute("DELETE FROM folders WHERE thread_id=?", (thread_id,))

    def folder_ids(self):
        return [r["thread_id"] for r in self._all("SELECT thread_id FROM folders")]

    def import_folders_json(self, data: dict) -> int:
        """Seeds the folder state from the Theory Librarian's folders.json ({thread id: {...}})."""
        n = 0
        for th, f in data.items():
            if not f.get("folder") or not f.get("tier"):
                continue
            self.save_folder(int(th), {"folder": f["folder"], "tier": f["tier"], "sections": f.get("sections"),
                                       "contents": int(f["contents"]) if f.get("contents") else None,
                                       "bottom": int(f["bottom"]) if f.get("bottom") else None,
                                       "runs": f.get("runs", [])})
            n += 1
        return n

    # ------------------------------------------------------------ seasons (line-up record for dividers)
    def season_config(self, season):
        r = self._one("SELECT config_id FROM seasons WHERE season=?", season)
        return r["config_id"] if r else None

    def latest_season_row(self):
        return self._one("SELECT * FROM seasons ORDER BY season DESC LIMIT 1")

    def set_season(self, season, config_id):
        self._do("INSERT INTO seasons(season,config_id) VALUES(?,?) "
                 "ON CONFLICT(season) DO UPDATE SET config_id=excluded.config_id", season, config_id)

    def dividers_done(self, season):
        r = self._one("SELECT dividers_done FROM seasons WHERE season=?", season)
        return bool(r and r["dividers_done"])

    def mark_dividers_done(self, season):
        self._do("UPDATE seasons SET dividers_done=1 WHERE season=?", season)

