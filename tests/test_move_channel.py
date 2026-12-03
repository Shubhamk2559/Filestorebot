"""Offline test of MOVE CHANNEL (suspended Autoposter channel -> new channel). stdlib only (fake Mongo).

Run:  python3 tests/test_move_channel.py
Checks: posts / queue / timings / settings / group / bot users / stats / links all follow, nothing is posted again,
the old channel is gone, a busy target is refused, and a re-run after an interruption finishes the job.
"""
import asyncio
import copy
import importlib
import importlib.abc
import importlib.machinery
import os
import sys
import time
from unittest.mock import MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for k, v in dict(BOT_TOKEN="1:x", API_ID="1", API_HASH="x", MONGO_URI="mongodb://x", OWNER_ID="1", BASE_URL="https://x.y").items():
    os.environ.setdefault(k, v)


class Btn:
    def __init__(self, text, callback_data=None, url=None, web_app=None, **kw):
        self.text, self.callback_data, self.url, self.web_app = text, callback_data, url, web_app


class Markup:
    def __init__(self, inline_keyboard):
        self.inline_keyboard = [list(r) for r in inline_keyboard]


class _Filter:
    class MessageFilter:
        pass


class _Err(Exception):
    pass


class DupKey(Exception):
    pass


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    ROOTS = ("telegram", "motor", "pymongo", "aiohttp", "pyrogram", "uvloop", "dns", "bson")

    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in self.ROOTS:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)

    def create_module(self, spec):
        m = MagicMock(name=spec.name)
        m.__path__, m.__name__, m.__spec__ = [], spec.name, spec
        if spec.name == "telegram":
            m.InlineKeyboardButton, m.InlineKeyboardMarkup = Btn, Markup
        if spec.name == "telegram.error":
            for n in ("BadRequest", "Forbidden", "RetryAfter", "TelegramError", "Conflict", "NetworkError"):
                setattr(m, n, type(n, (_Err,), {}))
        if spec.name == "pymongo.errors":
            m.DuplicateKeyError = DupKey
        if spec.name == "telegram.ext":
            m.filters = _Filter
            m.ExtBot = type("ExtBot", (), {})
        return m

    def exec_module(self, module):
        pass


sys.meta_path.insert(0, _Finder())



# ------------------------------------------------------------------ in-memory Mongo (enough for the share-group code)
def _get(doc, path):
    for part in path.split("."):
        if not isinstance(doc, dict) or part not in doc:
            return None
        doc = doc[part]
    return doc


def _set(doc, path, val):
    parts = path.split(".")
    for part in parts[:-1]:
        doc = doc.setdefault(part, {})
    doc[parts[-1]] = val


def _unset(doc, path):
    parts = path.split(".")
    for part in parts[:-1]:
        doc = doc.get(part, {})
    doc.pop(parts[-1], None)


def _match(doc, flt):
    for k, cond in flt.items():
        v = _get(doc, k)
        if isinstance(cond, dict):
            for op, x in cond.items():
                if op == "$in" and v not in x: return False
                if op == "$ne":
                    if (isinstance(v, list) and x in v) or v == x: return False
                if op == "$gte" and not (v is not None and v >= x): return False
                if op == "$lte" and not (v is not None and v <= x): return False
                if op == "$exists" and (v is not None) != x: return False
        elif v != cond:
            return False
    return True


def _apply(doc, upd):
    for k, v in upd.get("$set", {}).items(): _set(doc, k, copy.deepcopy(v))
    for k, v in upd.get("$unset", {}).items(): _unset(doc, k)
    for k, v in upd.get("$inc", {}).items(): _set(doc, k, (_get(doc, k) or 0) + v)
    for k, v in upd.get("$push", {}).items():
        cur = _get(doc, k)
        if cur is None: cur = []; _set(doc, k, cur)
        cur.extend(v["$each"] if isinstance(v, dict) else [v])
    for k, v in upd.get("$addToSet", {}).items():
        cur = _get(doc, k)
        if cur is None: cur = []; _set(doc, k, cur)
        if v not in cur: cur.append(v)
    for k, v in upd.get("$pull", {}).items():
        cur = _get(doc, k)
        if isinstance(cur, list):
            drop = v["$in"] if isinstance(v, dict) else [v]
            cur[:] = [x for x in cur if x not in drop]


class _Cursor:
    def __init__(self, docs): self.docs = docs
    def sort(self, key, d=1): self.docs.sort(key=lambda x: x.get(key) or 0, reverse=d < 0); return self
    def skip(self, n): self.docs = self.docs[n:]; return self
    def limit(self, n): self.docs = self.docs[:n]; return self
    async def to_list(self, *a, **k): return self.docs


class Col:
    def __init__(self): self.d = {}
    async def insert_one(self, doc):
        if doc["_id"] in self.d: raise DupKey()
        self.d[doc["_id"]] = copy.deepcopy(doc)
    async def find_one(self, flt=None, proj=None, **kw):
        for doc in self.d.values():
            if _match(doc, flt or {}): return copy.deepcopy(doc)
    def find(self, flt=None, proj=None, **kw):
        return _Cursor([copy.deepcopy(x) for x in self.d.values() if _match(x, flt or {})])
    async def count_documents(self, flt, **kw):
        return sum(1 for x in self.d.values() if _match(x, flt))
    async def update_one(self, flt, upd, upsert=False):
        for doc in self.d.values():
            if _match(doc, flt):
                _apply(doc, upd); return MagicMock(modified_count=1)
        if upsert and "_id" in flt:
            doc = {"_id": flt["_id"]}; _apply(doc, upd); self.d[doc["_id"]] = doc
        return MagicMock(modified_count=0)
    async def update_many(self, flt, upd):
        for doc in list(self.d.values()):
            if _match(doc, flt): _apply(doc, upd)
    async def find_one_and_update(self, flt, upd, **kw):
        for doc in self.d.values():
            if _match(doc, flt):
                _apply(doc, upd); return copy.deepcopy(doc)
    async def delete_one(self, flt):
        for k, doc in list(self.d.items()):
            if _match(doc, flt): del self.d[k]; return
    async def delete_many(self, flt):
        for k, doc in list(self.d.items()):
            if _match(doc, flt): del self.d[k]




class _AIter(_Cursor):
    def __aiter__(self):
        self._it = iter(self.docs)
        return self
    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class Col2(Col):
    def find(self, flt=None, proj=None, **kw):
        return _AIter([copy.deepcopy(x) for x in self.d.values() if _match(x, flt or {})])
    async def update_many(self, flt, upd):
        n = 0
        for doc in list(self.d.values()):
            if _match(doc, flt):
                _apply(doc, upd); n += 1
        return MagicMock(modified_count=n)
    async def update_one(self, flt, upd, upsert=False):
        for doc in self.d.values():
            if _match(doc, flt):
                _apply(doc, upd); return MagicMock(modified_count=1)
        if upsert and "_id" in flt:
            doc = {"_id": flt["_id"]}
            for k, v in upd.get("$setOnInsert", {}).items(): doc[k] = v
            _apply(doc, upd); self.d[doc["_id"]] = doc
        return MagicMock(modified_count=0)
    async def replace_one(self, flt, doc, upsert=False):
        for k, x in list(self.d.items()):
            if _match(x, flt):
                self.d[k] = copy.deepcopy(doc); return
        if upsert: self.d[doc["_id"]] = copy.deepcopy(doc)


import config  # noqa: E402
from database import db  # noqa: E402

for name in ("ap_channels_col", "ap_posts_col", "ap_groups_col", "ap_batches_col", "links_col", "bot_users_col", "bot_stats_col"):
    setattr(db, name, Col2())

fails = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)


OLD, NEW, OTHER = -1001, -1002, -1003


async def main():
    await db.ap_add_channel(OLD, "Dead Channel")
    await db.ap_set(OLD, slots=["09:00", "18:00"], cap_tpl="CAP", btn="BTN", ads_n=2, cost=0, loop=False, enabled=True,
                    fsub=[{"id": -5, "title": "F", "link": "l", "req": True}], bot={"token": "1:abc", "username": "b", "secret": "SEC"})
    await db.ap_channels_col.update_one({"_id": OLD}, {"$push": {"done": "2026-12-04 09:00"}})
    for i, t in enumerate(["t1", "t2", "t3"]):
        await db.ap_add_post(OLD, t, None, i + 1, "T" + t, "c", "classic", 1, 7)
        await db.links_col.insert_one({"_id": t, "chan": OLD})
    await db.ap_mark_posted("t1")
    await db.ap_channels_col.update_one({"_id": OLD}, {"$set": {"queue_state": {"cycle": 1, "cursor": 1, "queue": ["t1", "t2", "t3"]}}})
    await db.bot_users_col.insert_one({"_id": f"{OLD}:9", "chan": OLD, "uid": 9, "joined": 1.0})
    await db.bot_stats_col.insert_one({"_id": f"{OLD}:2026-12-01", "key": str(OLD), "day": "2026-12-01", "rev": 1.5, "views": 4})

    st, why = await db.ap_move_channel(OLD, NEW, "New Channel")
    check(why is None and st["posts"] == 3 and st["links"] == 3 and st["users"] == 1, "move ok, counts right")
    check(await db.ap_get_channel(OLD) is None, "old channel removed")
    n = await db.ap_get_channel(NEW)
    check(n["title"] == "New Channel" and n["moved_from"] == OLD, "new channel has its own title + moved_from")
    check(n["slots"] == ["09:00", "18:00"] and n["done"] == ["2026-12-04 09:00"], "timings + today's run slots kept (no double post)")
    check(n["cap_tpl"] == "CAP" and n["btn"] == "BTN" and n["ads_n"] == 2 and n["cost"] == 0 and n["loop"] is False, "caption / button / ads / limit / mode kept")
    check(n["fsub"][0]["id"] == -5 and n["bot"]["secret"] == "SEC" and n["bot"]["token"] == "1:abc", "force-sub + own bot (same postback secret) kept")
    check(n["queue_state"]["cursor"] == 1 and n["queue_state"]["queue"] == ["t1", "t2", "t3"], "queue + cursor kept")
    check(await db.ap_counts(NEW) == (3, 1) and await db.ap_counts(OLD) == (0, 0), "posts moved, posted flag kept (1 of 3)")
    check(all(l["chan"] == NEW for l in db.links_col.d.values()), "share links follow (ads / limit stay live)")
    check(f"{NEW}:9" in db.bot_users_col.d and f"{OLD}:9" not in db.bot_users_col.d, "bot users moved")
    s = db.bot_stats_col.d.get(f"{NEW}:2026-12-01")
    check(s and s["rev"] == 1.5 and s["key"] == str(NEW) and f"{OLD}:2026-12-01" not in db.bot_stats_col.d, "stats moved")

    # busy target is refused
    await db.ap_add_channel(OTHER, "Other")
    await db.ap_add_post(OTHER, "x1", None, 1, "X", "c", "classic", 1, 7)
    await db.ap_add_channel(-1010, "Src")
    _, why = await db.ap_move_channel(-1010, OTHER, "Other")
    check(why == "busy", "target with its own posts refused")
    _, why = await db.ap_move_channel(-1010, -1010, "x")
    check(why == "same", "same channel refused")
    _, why = await db.ap_move_channel(-7777, NEW, "x")
    check(why == "missing", "unknown source refused")

    # share group: new channel takes the old one's place
    await db.ap_add_channel(-2001, "G1"); await db.ap_add_channel(-2002, "G2")
    await db.ap_add_post(-2001, "g1", None, 1, "G", "c", "classic", 1, 7)
    gid, _ = await db.ap_group_share(-2001, -2002)
    st, why = await db.ap_move_channel(-2001, -2003, "G3")
    g = await db.ap_groups_col.find_one({"_id": gid})
    check(why is None and set(g["members"]) == {-2002, -2003}, "share group: new channel replaces the old member")
    check((await db.ap_get_channel(-2003)).get("group") == gid and (await db.ap_get_post("g1"))["chan"] == -2003, "group id + post follow")

    # re-run after interruption: old doc still there, target already created
    await db.ap_add_channel(-3001, "Half")
    await db.ap_add_post(-3001, "h1", None, 1, "H", "c", "classic", 1, 7)
    await db.ap_move_channel(-3001, -3002, "Half2")
    await db.ap_channels_col.replace_one({"_id": -3001}, {"_id": -3001, "title": "Half", "moved_from": None}, upsert=True)   # simulate crash before delete
    await db.ap_posts_col.update_one({"_id": "h1"}, {"$set": {"chan": -3001}})
    _, why = await db.ap_move_channel(-3001, -3002, "Half2")
    check(why is None and (await db.ap_get_post("h1"))["chan"] == -3002, "re-run onto its own earlier target finishes the job")


asyncio.run(main())
print("\nFAILED: " + ", ".join(fails) if fails else "\nALL OK")
sys.exit(1 if fails else 0)
