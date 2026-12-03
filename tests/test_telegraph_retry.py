"""Offline test of the Telegraph retry helper (utils/preview.telegraph_api): connection resets are retried on a fresh
connection, FLOOD_WAIT is waited out, a logical error is returned (not retried), all tries failing raises.

Run:  python3 tests/test_telegraph_retry.py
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





import config  # noqa: E402
from utils import preview as PV  # noqa: E402


class ClientError(Exception):
    pass


PV.aiohttp.ClientError = ClientError
PV.aiohttp.TCPConnector = lambda **kw: kw
calls, script = [], []


class Resp:
    def __init__(self, js): self.js = js
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def json(self, content_type=None): return self.js


class Sess:
    def __init__(self, **kw): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    def post(self, url, data=None, proxy=None):
        calls.append(url)
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return Resp(step)


PV.aiohttp.ClientSession = Sess


async def fast_sleep(s): sleeps.append(s)

sleeps = []
PV.asyncio.sleep = fast_sleep
fails = []


def check(c, m):
    print(("  ok   " if c else "  FAIL ") + m)
    if not c: fails.append(m)


async def main():
    script[:] = [ClientError("reset"), ClientError("reset"), {"ok": True, "result": {"url": "u"}}]
    js = await PV.telegraph_api("createPage", {})
    check(js["ok"] and len(calls) == 3 and len(sleeps) == 2, "2 resets then success -> 3 calls")
    calls.clear(); sleeps.clear()
    script[:] = [{"ok": False, "error": "FLOOD_WAIT_7"}, {"ok": True, "result": {}}]
    js = await PV.telegraph_api("createPage", {})
    check(js["ok"] and sleeps == [7], "FLOOD_WAIT_7 waited 7 s then retried")
    calls.clear(); sleeps.clear()
    script[:] = [{"ok": False, "error": "ACCESS_TOKEN_INVALID"}]
    js = await PV.telegraph_api("createPage", {})
    check(js["error"] == "ACCESS_TOKEN_INVALID" and len(calls) == 1, "logical error returned at once, not retried")
    calls.clear(); sleeps.clear()
    script[:] = [ClientError("reset")] * 6
    try:
        await PV.telegraph_api("createPage", {})
        check(False, "should raise")
    except ClientError:
        check(len(calls) == 6, "all 6 tries failing -> raises (batch pauses 10 min as before)")


asyncio.run(main())
print("\nFAILED: " + ", ".join(fails) if fails else "\nALL OK")
sys.exit(1 if fails else 0)
