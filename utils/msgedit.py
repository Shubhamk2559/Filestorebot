"""
utils/msgedit.py - runtime of the Message Editor (Panel -> ✏️ Messages).

  install()   patches ExtBot once (like utils/padding.py): every text the bot sends / edits, every caption and every
              callback popup passes through process(). An edited message is swapped there, so ALL screens are covered
              without touching the call sites. Buttons are never touched.
  load()      reads the source with utils/msgcatalog.py (every message text gets a stable id).
  settings    msg_on (master switch) and msg_overrides {id: {"t": new text, "o": original, "ts", "by"}} in MongoDB.

Safety net: if Telegram refuses an edited text (bad HTML / too long) the ORIGINAL text is sent instead, so a bad
edit can never break a screen.
"""
import contextvars
import json
import logging
import os
import sys
import time
from collections import Counter, OrderedDict

from telegram.error import BadRequest
from telegram.ext import ExtBot

from database.db import settings as S
from utils import msgcatalog as C

log = logging.getLogger(__name__)

BYPASS = contextvars.ContextVar("msgedit_bypass", default=False)   # editor screens show the ORIGINAL text
ENTRIES: dict = {}
RECENT: "OrderedDict[str, float]" = OrderedDict()                   # entries seen in outgoing texts (newest last)
HITS: Counter = Counter()
CAPTURE = {"until": 0.0}                                            # capture mode: also track texts sent to users
LAST_ERROR = {"id": "", "why": "", "ts": 0}
_ROOT = C.ROOT + os.sep
_installed = False


# ------------------------------------------------------------ catalog + settings
def load():
    global ENTRIES
    ENTRIES = C.build()
    log.info("Message editor: %d message texts found, %d edited", len(ENTRIES), len(records()))
    return ENTRIES


def records() -> dict:
    raw = S.get("msg_overrides") or {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and isinstance(v.get("t"), str)}


def active() -> dict:
    """{id: new text} that is applied right now."""
    if not S.get("msg_on"):
        return {}
    return {k: v["t"] for k, v in records().items() if k in ENTRIES}


def stale() -> list:
    return [k for k in records() if k not in ENTRIES]


async def set_override(eid: str, text: str, uid: int):
    e = ENTRIES[eid]
    rec = dict(records())
    old = rec.get(eid) or {}
    rec[eid] = {"t": text, "o": e.skeleton, "f": e.file, "ts": int(time.time()), "by": uid, "ts0": old.get("ts0") or int(time.time())}
    await S.set("msg_overrides", rec)


async def clear_override(*ids):
    rec = dict(records())
    for i in ids:
        rec.pop(i, None)
    await S.set("msg_overrides", rec)


async def clear_all():
    await S.set("msg_overrides", {})


def capture_left() -> int:
    return max(0, int(CAPTURE["until"] - time.time()))


def start_capture(minutes: int = 10):
    CAPTURE["until"] = time.time() + minutes * 60


# ------------------------------------------------------------ runtime
def _stack() -> set:
    files, f, n = set(), sys._getframe(2), 0
    while f is not None and n < 80:
        fn = f.f_code.co_filename
        if fn.startswith(_ROOT):
            files.add(os.path.relpath(fn, C.ROOT).replace(os.sep, "/"))
        f, n = f.f_back, n + 1
    return files


def _tracking(chat_id) -> bool:
    if time.time() < CAPTURE["until"]:
        return True
    if isinstance(chat_id, int) and chat_id > 0:
        from utils.helpers import is_admin
        return is_admin(chat_id)
    return False


def process(text, chat_id=None, plain: bool = False):
    """Outgoing text -> text with the owner's edits. Never raises."""
    if BYPASS.get() or not isinstance(text, str) or not text or not ENTRIES:
        return text
    try:
        ov = active()
        track = _tracking(chat_id)
        if not ov and not track:
            return text
        stack = _stack()
        if track:
            now = time.time()
            for i in C.find(text, ENTRIES, stack):
                RECENT[i] = now
                RECENT.move_to_end(i)
                HITS[i] += 1
            while len(RECENT) > 80:
                RECENT.popitem(last=False)
        return C.rewrite(text, ov, ENTRIES, plain, stack) if ov else text
    except Exception:
        log.exception("Message editor: could not process a text (sent unchanged)")
        return text


def _refused(e: BadRequest) -> bool:
    s = str(e).lower()
    return "can't parse entities" in s or "too long" in s or "entities" in s and "parse" in s


async def _send(call, old, new):
    """call(text) -> awaitable. Edited text first; original text when Telegram refuses it."""
    if new == old:
        return await call(old)
    try:
        return await call(new)
    except BadRequest as e:
        if not _refused(e):
            raise
        LAST_ERROR.update(why=str(e), ts=int(time.time()))
        log.warning("Message editor: Telegram refused an edited text (%s) - sent the original", e)
        return await call(old)


def install():
    """Patch ExtBot once. Call AFTER padding.install() so the padding sees the edited text."""
    global _installed
    if _installed:
        return
    _installed = True

    o_send, o_edit, o_cap, o_ans = (ExtBot.send_message, ExtBot.edit_message_text,
                                    ExtBot.edit_message_caption, ExtBot.answer_callback_query)

    async def send_message(self, chat_id, text, *a, **kw):
        return await _send(lambda t: o_send(self, chat_id, t, *a, **kw), text, process(text, chat_id))

    async def edit_message_text(self, text, *a, **kw):
        return await _send(lambda t: o_edit(self, t, *a, **kw), text, process(text, kw.get("chat_id")))

    async def edit_message_caption(self, *a, **kw):
        old = kw.get("caption")
        return await _send(lambda t: o_cap(self, *a, **{**kw, "caption": t}), old, process(old, kw.get("chat_id")))

    async def answer_callback_query(self, callback_query_id, text=None, *a, **kw):
        new = process(text, None, plain=True) if text else text
        return await o_ans(self, callback_query_id, new, *a, **kw)

    ExtBot.send_message, ExtBot.edit_message_text = send_message, edit_message_text
    ExtBot.edit_message_caption, ExtBot.answer_callback_query = edit_message_caption, answer_callback_query

    for name in ("send_photo", "send_video", "send_document", "send_animation", "send_audio", "send_voice"):
        orig = getattr(ExtBot, name, None)
        if orig is None:
            continue

        def make(orig):
            async def sender(self, chat_id, *a, **kw):
                old = kw.get("caption")
                return await _send(lambda t: orig(self, chat_id, *a, **{**kw, "caption": t}), old, process(old, chat_id))
            return sender
        setattr(ExtBot, name, make(orig))
    log.info("Message editor ON (%d texts, %d edited)", len(ENTRIES), len(records()))


# ------------------------------------------------------------ report
def _entry_row(eid: str, rec: dict) -> dict:
    e = ENTRIES.get(eid)
    return {
        "id": eid,
        "group": e.group if e else "(code changed since this edit)",
        "file": e.file if e else rec.get("f", ""),
        "lines": sorted(set(e.lines)) if e else [],
        "stale": e is None,
        "before": e.skeleton if e else rec.get("o", ""),
        "after": rec["t"],
        "placeholders": {str(k): v for k, v in (e.legend.items() if e else [])},
        "edited": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(rec.get("ts", 0))),
    }


def build_report():
    """-> (readable text, json text). Both list every edited message: where it lives, before, after."""
    rows = [_entry_row(k, v) for k, v in records().items()]
    rows.sort(key=lambda r: (C.GROUP_ORDER.index(r["group"]) if r["group"] in C.GROUP_ORDER else 99, r["file"], r["lines"]))
    now = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    lines = ["FILESTOREBOT - MESSAGE EDIT REPORT", f"Generated : {now}", f"Edited    : {len(rows)} message(s)",
             f"Editor    : {'ON' if S.get('msg_on') else 'OFF'}", "",
             "{1} {2} ... = the live values the bot fills in (names, numbers, links). Buttons are not part of this report.",
             "=" * 60]
    for n, r in enumerate(rows, 1):
        where = r["file"] + (":" + ",".join(map(str, r["lines"][:4])) if r["lines"] else "")
        lines += ["", f"[{n}] {r['group']}  |  {where}  |  id {r['id']}" + ("  |  STALE" if r["stale"] else ""),
                  f"edited {r['edited']}", "", "BEFORE:", r["before"], "", "AFTER:", r["after"]]
        if r["placeholders"]:
            lines += ["", "PLACEHOLDERS: " + "  ".join(f"{{{k}}}={v}" for k, v in r["placeholders"].items())]
        lines.append("-" * 60)
    js = {"report": "filestorebot-message-edits", "version": 1, "generated": now, "count": len(rows), "changes": rows}
    return "\n".join(lines) + "\n", json.dumps(js, ensure_ascii=False, indent=2)
