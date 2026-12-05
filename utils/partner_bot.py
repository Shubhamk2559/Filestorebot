"""
utils/partner_bot.py - what a PARTNER does inside HIS OWN bot (the owner of that bot only; everybody else gets the normal
user flow of utils/chanbots.py).

  send a video      -> downloaded -> uploaded to the owner's SaveFiles account -> stream link
  📦 Batch          -> many videos, ONE link
  🔗 My Links       -> open / post to channel / delete
  📢 Channel        -> the channel his posts go to (his bot must be admin there)
  🔔 Force-Sub      -> up to 3 channels users must join first (his bot must be admin there)
  📊 Stats          -> links, files, views, users

Files up to 20 MB are fetched through the Bot API; bigger files need API_ID + API_HASH (a Pyrogram session with
the partner's bot token, started on demand and closed again when idle).
"""
import asyncio
import logging
import os
import re
import shutil
import tempfile
import time

from telegram import InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError

import config
from database import db
from utils import chanbots
from utils import partners as P
from utils import savefiles as SF
from utils.helpers import call
from utils.keyboards import grid, kb, link as url_btn, nm, pager, ub
from utils.links import share_link
from utils.ui import esc, head, hl

log = logging.getLogger(__name__)

BOT_API_LIMIT = 20 * 1024 * 1024
VIDEO_EXT = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".flv", ".wmv", ".3gp")
MAX_BATCH = 30
MAX_FSUB = 3
PAGE = 6
SEM = asyncio.Semaphore(int(os.getenv("PARTNER_UPLOADS", "2") or 2))       # uploads running at the same time (all partners)
_locks: dict = {}                                                          # partner id -> lock (his files are handled one by one)


# ------------------------------------------------------------------ MTProto (big files), one client per partner bot, closed when idle
class _MT:
    IDLE = 300

    def __init__(self):
        self.clients: dict = {}
        self.used: dict = {}
        self._mk = asyncio.Lock()

    async def get(self, cid: int):
        if not config.API_ID or not config.API_HASH:
            return None
        async with self._mk:
            c = self.clients.get(cid)
            if c is None:
                token = chanbots.runtime.token_of(cid)
                if not token:
                    return None
                from pyrogram import Client                                     # imported here: optional dependency
                c = Client(f"pt{cid}", api_id=config.API_ID, api_hash=config.API_HASH, bot_token=token, in_memory=True,
                           no_updates=True, sleep_threshold=60, max_concurrent_transmissions=4)
                await c.start()
                self.clients[cid] = c
            self.used[cid] = time.time()
            return c

    async def close(self, cid: int):
        c = self.clients.pop(cid, None)
        self.used.pop(cid, None)
        if c:
            try:
                await c.stop()
            except Exception:
                pass

    async def janitor(self):
        while True:
            await asyncio.sleep(60)
            for cid, t in list(self.used.items()):
                if time.time() - t > self.IDLE and not _locks.get(cid, asyncio.Lock()).locked():
                    await self.close(cid)

    async def close_all(self):
        for cid in list(self.clients):
            await self.close(cid)


mt = _MT()


# ------------------------------------------------------------------ screens
def _panel_kb():
    return kb(grid([("📦 Batch", "pt:batch"), ("🔗 My Links", "pt:links:0"), ("📢 Channel", "pt:chan"),
                    ("🔔 Force-Sub", "pt:fs"), ("📊 Stats", "pt:stats")]))


def _panel_text(p=None) -> str:
    return head("🎬", "Partner Panel", "SEND A VIDEO TO GET A STREAM LINK.\nSEND MANY AT ONCE: TAP <b>BATCH</b>.")


async def send_panel(update, context, edit=False):
    cid = chanbots.runtime.chan_of(context.bot)
    context.user_data.pop("pt_state", None)
    if not await P.is_active(cid):
        await update.effective_message.reply_text(head("⏸", "Account Paused", "YOUR PARTNER ACCOUNT IS NOT ACTIVE."))
        return
    q = update.callback_query
    if edit and q:
        try:
            await q.edit_message_text(_panel_text(), reply_markup=_panel_kb())
            return
        except BadRequest:
            pass
    await update.effective_chat.send_message(_panel_text(), reply_markup=_panel_kb())


def _back(to="pt:home"):
    return kb([], ub("🔙 Back", to))


# ------------------------------------------------------------------ media
def _media(msg):
    """(file_id, name, size) of a video-like message, else None."""
    obj = msg.video or msg.animation
    if obj:
        name = getattr(obj, "file_name", None) or f"video_{msg.message_id}.mp4"
        return obj.file_id, name, int(obj.file_size or 0)
    d = msg.document
    if d:
        name = d.file_name or ""
        if (d.mime_type or "").startswith("video/") or name.lower().endswith(VIDEO_EXT):
            return d.file_id, name or f"video_{msg.message_id}.mp4", int(d.file_size or 0)
    return None


def _title(msg, name: str) -> str:
    cap = re.sub(r"\s+", " ", (msg.caption or "")).strip()
    return (cap or os.path.splitext(name)[0])[:100]


async def on_media(update, context):
    """The partner sent a file."""
    msg, user = update.effective_message, update.effective_user
    cid = chanbots.runtime.chan_of(context.bot)
    if cid is None or user.id != cid:
        return
    if context.user_data.get("pt_state") in ("chan", "fsub"):      # a forwarded channel post answers the prompt, it is not an upload
        await on_text(update, context)
        return
    if not await P.is_active(cid):
        await msg.reply_text(head("⏸", "Account Paused", "YOUR PARTNER ACCOUNT IS NOT ACTIVE."))
        return
    if not SF.ready():
        await msg.reply_text(head("⚠️", "Storage Not Ready", "THE STORAGE IS NOT SET UP YET. TRY AGAIN LATER."))
        return
    m = _media(msg)
    if not m:
        await msg.reply_text("🎬 SEND A <b>VIDEO</b> FILE.")
        return
    async with _locks.setdefault(cid, asyncio.Lock()):
        await _process(context, msg, cid, *m)


async def _process(context, msg, cid: int, file_id: str, name: str, size: int):
    batch = context.user_data.get("pt_state") == "batch"
    if batch and len(context.user_data.get("pt_files", [])) >= MAX_BATCH:
        await msg.reply_text(f"⚠️ MAX <b>{MAX_BATCH}</b> FILES IN ONE BATCH. TAP <b>DONE</b>.", reply_markup=_batch_kb())
        return
    st = await msg.reply_text("⬇️ <b>DOWNLOADING…</b>")
    tmp = tempfile.mkdtemp(prefix=f"pt{cid}-")
    path = os.path.join(tmp, re.sub(r"[^\w.\- ]", "_", name)[:120] or "video.mp4")
    try:
        async with SEM:
            if shutil.disk_usage(tmp).free < max(size, 1) * 1.15:
                await st.edit_text("⚠️ <b>SERVER IS FULL.</b> TRY AGAIN LATER.")
                return
            if size and size > BOT_API_LIMIT:
                client = await mt.get(cid)
                if client is None:
                    await st.edit_text("⚠️ FILES ABOVE <b>20 MB</b> ARE NOT ENABLED YET. ASK THE OWNER.")
                    return
                out = await client.download_media(file_id, file_name=path)
                if isinstance(out, str) and os.path.isfile(out):
                    path = out
            else:
                f = await context.bot.get_file(file_id)
                await f.download_to_drive(path)
            if not os.path.isfile(path):
                raise RuntimeError("download failed")
            real = os.path.getsize(path)
            await _edit(st, "⬆️ <b>UPLOADING…</b>")
            fld = await P.ensure_folder(cid)
            title = _title(msg, name)
            up = await SF.upload_file(path, title, fld_id=fld)
    except SF.SFError as e:
        await _edit(st, f"⚠️ <b>UPLOAD FAILED</b>\n<code>{esc(e)}</code>")
        return
    except Exception as e:
        log.warning("Partner %s upload failed: %s: %s", cid, type(e).__name__, e)
        await _edit(st, "⚠️ <b>UPLOAD FAILED.</b> PLEASE TRY AGAIN.")
        return
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    length = 0
    try:
        length = (await SF.file_info(up["code"])).get("length", 0)
    except SF.SFError:
        pass
    item = {"code": up["code"], "name": title, "kind": "video", "size": real, "len": length}

    if batch:
        files = context.user_data.setdefault("pt_files", [])
        files.append(item)
        await _edit(st, head("📦", "Batch Mode", f"📁 FILES ▸ <b>{len(files)}</b>\n\nSEND MORE, OR TAP <b>DONE</b>."),
                    _batch_kb())
        return
    await _finish(context, st, cid, [item])


async def _edit(st, text, markup=None):
    try:
        await st.edit_text(text, reply_markup=markup)
    except TelegramError:
        pass


def _batch_kb():
    return kb([[ub("✅ Done", "pt:done")]], ub("❌ Cancel", "pt:home"))


async def _finish(context, st, cid: int, files: list):
    label = files[0]["name"] if len(files) == 1 else f"{files[0]['name']} +{len(files) - 1}"
    token = await db.create_link([], cid, label, chan=cid, sf=files, partner=cid)
    url = share_link(context.bot.username, token, chan=cid)
    text = head("✅", "Link Created", f"📎 {esc(label)} ▸ <b>{len(files)}</b> FILE{'S' if len(files) != 1 else ''}\n\n"
                                      f"🔗 <code>{url}</code>")
    rows = [[ub("📢 Post To Channel", f"pt:post:{token}"), ub("🗑 Delete", f"pt:del:{token}")]]
    await _edit(st, text, kb(rows, ub("🔙 Panel", "pt:home")))


# ------------------------------------------------------------------ callbacks
async def on_cb(update, context):
    q = update.callback_query
    cid = chanbots.runtime.chan_of(context.bot)
    if cid is None or q.from_user.id != cid:
        await q.answer()
        return
    parts = q.data.split(":")
    act, args = parts[1], parts[2:]
    fn = ACTIONS.get(act)
    if not fn:
        await q.answer()
        return
    try:
        await q.answer()
    except TelegramError:
        pass
    if act not in ("done", "batch"):
        context.user_data.pop("pt_state", None)          # leaving a prompt / batch screen
    try:
        await fn(update, context, cid, args)
    except TelegramError as e:
        log.warning("Partner action %s failed: %s", act, e)


async def a_home(update, context, cid, args):
    context.user_data.pop("pt_files", None)
    await send_panel(update, context, edit=True)


async def a_batch(update, context, cid, args):
    context.user_data["pt_state"] = "batch"
    context.user_data["pt_files"] = []
    await update.callback_query.edit_message_text(
        head("📦", "Batch Mode", "SEND YOUR VIDEOS ONE BY ONE, THEN TAP <b>DONE</b>.\nTHEY BECOME ONE LINK."), reply_markup=_batch_kb())


async def a_done(update, context, cid, args):
    files = context.user_data.pop("pt_files", [])
    context.user_data.pop("pt_state", None)
    if not files:
        await update.callback_query.edit_message_text(head("⚠️", "Batch Empty", "SEND AT LEAST ONE VIDEO FIRST."),
                                                      reply_markup=_batch_kb())
        context.user_data["pt_state"], context.user_data["pt_files"] = "batch", []
        return
    await _finish(context, update.callback_query.message, cid, files)


async def a_links(update, context, cid, args):
    page = int(args[0]) if args and args[0].isdigit() else 0
    total = await db.links_col.count_documents({"partner": cid})
    docs = await db.links_col.find({"partner": cid}).sort("created", -1).skip(page * PAGE).limit(PAGE).to_list(PAGE)
    pages = max(1, -(-total // PAGE))
    rows = [[nm(f"{d.get('label', '')[:30]} · {d.get('views', 0)} 👁", f"pt:v:{d['_id']}")] for d in docs]
    if pager(page, pages, "pt:links"):
        rows.append(pager(page, pages, "pt:links"))
    text = head("🔗", "My Links", f"TOTAL ▸ <b>{total}</b>" if total else "NO LINKS YET. SEND A VIDEO.")
    await update.callback_query.edit_message_text(text, reply_markup=kb(rows, ub("🔙 Back", "pt:home")))


async def a_view(update, context, cid, args):
    link = await db.get_link(args[0]) if args else None
    if not link or link.get("partner") != cid:
        await a_links(update, context, cid, ["0"])
        return
    url = share_link(context.bot.username, link["_id"], chan=cid)
    text = head("🎬", "Link", f"📎 {esc(link.get('label'))} ▸ <b>{len(link.get('sf') or [])}</b> FILES\n"
                               f"👁 VIEWS ▸ <b>{link.get('views', 0)}</b>\n\n🔗 <code>{url}</code>")
    rows = [[ub("📢 Post To Channel", f"pt:post:{link['_id']}"), ub("🗑 Delete", f"pt:del:{link['_id']}")]]
    await update.callback_query.edit_message_text(text, reply_markup=kb(rows, ub("🔙 Back", "pt:links:0")))


async def a_del(update, context, cid, args):
    token = args[0] if args else ""
    link = await db.get_link(token)
    if not link or link.get("partner") != cid:
        await a_links(update, context, cid, ["0"])
        return
    if len(args) > 1 and args[1] == "y":
        for f in link.get("sf") or []:
            await SF.delete(f["code"])
        await db.purge_link(token)
        await update.callback_query.edit_message_text(head("🗑", "Deleted", "LINK AND FILES ARE REMOVED."),
                                                      reply_markup=_back("pt:links:0"))
        return
    await update.callback_query.edit_message_text(
        head("🗑", "Delete Link", hl("THE LINK AND ITS FILES ARE REMOVED FOR EVER.")),
        reply_markup=kb([[ub("✅ Delete", f"pt:del:{token}:y"), ub("❌ No", f"pt:v:{token}")]]))


async def a_stats(update, context, cid, args):
    s = await P.stats(cid)
    text = head("📊", "Stats", f"🔗 LINKS ▸ <b>{s['links']}</b>\n🎬 FILES ▸ <b>{s['files']}</b>\n"
                              f"👁 VIEWS ▸ <b>{s['views']}</b> (7 DAYS ▸ <b>{s['views7']}</b>)\n👥 USERS ▸ <b>{s['users']}</b>")
    await update.callback_query.edit_message_text(text, reply_markup=_back())


# ------------------------------------------------------------------ channel (posts) + force-sub
async def _channel_of(msg, bot):
    """Chat from a forwarded post / @username / numeric id. Returns the Chat or None."""
    ref = None
    fo = getattr(msg, "forward_origin", None)
    if fo is not None and getattr(fo, "chat", None) is not None:
        ref = fo.chat.id
    else:
        t = (msg.text or "").strip()
        if re.fullmatch(r"-?\d{6,20}", t):
            ref = int(t)
        elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", t):
            ref = "@" + t.lstrip("@")
        else:
            m = re.fullmatch(r"https?://t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?", t)
            ref = "@" + m.group(1) if m else None
    if ref is None:
        return None
    try:
        chat = await bot.get_chat(ref)
        me = await bot.get_chat_member(chat.id, bot.id)
    except TelegramError:
        return None
    if chat.type != "channel" or me.status not in ("administrator", "creator"):
        return None
    return chat


async def a_chan(update, context, cid, args):
    ch = await db.ap_get_channel(cid) or {}
    cur = (ch.get("post_chan") or {}).get("title")
    context.user_data["pt_state"] = "chan"
    await update.callback_query.edit_message_text(
        head("📢", "Channel", (f"CURRENT ▸ <b>{esc(cur)}</b>\n\n" if cur else "") +
             "FORWARD A POST OF YOUR CHANNEL, OR SEND ITS @USERNAME / ID.\n" + hl("YOUR BOT MUST BE ADMIN THERE (POST MESSAGES).")),
        reply_markup=_back())


async def a_fs(update, context, cid, args):
    fsub, _ = await db.ap_fsub(cid)
    if args and args[0] == "rm" and len(args) > 1:
        fsub = [f for f in fsub if str(f["id"]) != args[1]]
        await db.ap_set(cid, fsub=fsub)
    if args and args[0] == "add":
        if len(fsub) >= MAX_FSUB:
            await update.callback_query.answer(f"MAX {MAX_FSUB}", show_alert=True)
        else:
            context.user_data["pt_state"] = "fsub"
            await update.callback_query.edit_message_text(
                head("🔔", "Add Force-Sub", "FORWARD A POST OF THE CHANNEL, OR SEND ITS @USERNAME / ID.\n"
                     + hl("YOUR BOT MUST BE ADMIN THERE (INVITE USERS).")), reply_markup=_back("pt:fs"))
            return
    rows = [[nm(f"❌ {f['title'][:30]}", f"pt:fs:rm:{f['id']}")] for f in fsub]
    if len(fsub) < MAX_FSUB:
        rows.append([ub("➕ Add Channel", "pt:fs:add")])
    text = head("🔔", "Force-Sub", ("USERS MUST JOIN THESE CHANNELS FIRST:\n" + "\n".join(f"• {esc(f['title'])}" for f in fsub))
                if fsub else "NO CHANNEL ADDED. USERS GET FILES WITHOUT JOINING.")
    await update.callback_query.edit_message_text(text, reply_markup=kb(rows, ub("🔙 Back", "pt:home")))


async def on_text(update, context):
    """Text of the partner: the answer to a prompt (channel / force-sub), else the panel."""
    msg, cid = update.effective_message, chanbots.runtime.chan_of(context.bot)
    st = context.user_data.get("pt_state")
    if st not in ("chan", "fsub"):
        await send_panel(update, context)
        return
    chat = await _channel_of(msg, context.bot)
    if not chat:
        await msg.reply_text("⚠️ I CANNOT USE THAT CHANNEL. MAKE SURE YOUR BOT IS <b>ADMIN</b> THERE, THEN SEND IT AGAIN.",
                             reply_markup=_back("pt:fs" if st == "fsub" else "pt:home"))
        return
    context.user_data.pop("pt_state", None)
    if st == "chan":
        await db.ap_set(cid, post_chan={"id": chat.id, "title": chat.title or str(chat.id)})
        await msg.reply_text(head("✅", "Channel Saved", f"POSTS GO TO <b>{esc(chat.title)}</b>."), reply_markup=_back())
        return
    try:
        invite = f"https://t.me/{chat.username}" if chat.username else (await context.bot.create_chat_invite_link(chat.id)).invite_link
    except TelegramError:
        await msg.reply_text("⚠️ GIVE YOUR BOT THE <b>INVITE USERS</b> RIGHT THERE, THEN TRY AGAIN.", reply_markup=_back("pt:fs"))
        return
    fsub, _ = await db.ap_fsub(cid)
    fsub = [f for f in fsub if f["id"] != chat.id] + [{"id": chat.id, "title": chat.title or str(chat.id), "link": invite, "req": False}]
    await db.ap_set(cid, fsub=fsub[:MAX_FSUB], fsub_on=True)
    await msg.reply_text(head("✅", "Force-Sub Added", f"<b>{esc(chat.title)}</b> IS NOW REQUIRED."), reply_markup=_back("pt:fs"))


async def a_post(update, context, cid, args):
    token = args[0] if args else ""
    link = await db.get_link(token)
    ch = await db.ap_get_channel(cid) or {}
    dest = ch.get("post_chan")
    q = update.callback_query
    if not link or link.get("partner") != cid:
        return
    if not dest:
        await q.edit_message_text(head("📢", "No Channel", "SET YOUR CHANNEL FIRST."),
                                  reply_markup=kb([[ub("📢 Channel", "pt:chan")]], ub("🔙 Back", f"pt:v:{token}")))
        return
    url = share_link(context.bot.username, token, chan=cid)
    cap = f"🎬 <b>{esc(link.get('label'))}</b>"
    markup = InlineKeyboardMarkup([[url_btn("▶️ WATCH NOW", url, raw=True)]])
    try:
        thumb = ""
        try:
            thumb = (await SF.file_info(link["sf"][0]["code"])).get("thumb") or ""
        except SF.SFError:
            pass
        if thumb.startswith("https://"):
            try:
                await call(context.bot.send_photo, dest["id"], thumb, caption=cap, reply_markup=markup, parse_mode=ParseMode.HTML)
            except TelegramError:
                thumb = ""
        if not thumb.startswith("https://"):
            await call(context.bot.send_message, dest["id"], cap, reply_markup=markup)
    except TelegramError as e:
        await q.edit_message_text(f"⚠️ <b>POST FAILED</b>\n<code>{esc(e)}</code>", reply_markup=_back(f"pt:v:{token}"))
        return
    await q.edit_message_text(head("✅", "Posted", f"SENT TO <b>{esc(dest['title'])}</b>."), reply_markup=_back(f"pt:v:{token}"))


ACTIONS = {"home": a_home, "batch": a_batch, "done": a_done, "links": a_links, "v": a_view, "del": a_del, "stats": a_stats,
           "chan": a_chan, "fs": a_fs, "post": a_post}
