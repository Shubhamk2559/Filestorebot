"""
handlers/autoposter.py
Autoposter screens of the admin panel (registered into handlers.admin's ACTIONS / STATES).

  Panel -> 📅 Autoposter -> channel list -> pick a channel:
      ⏰ TIMINGS      times of the day + posts per time
      📚 ALL POSTS    every post (✅ posted / ⏳ pending), open one -> Post now / Delete
      ➕ CREATE POST  range (first + last message) or send / forward files
      🎨 CAPTION      fixed caption, buttons, thumbnail, imgbb keys, spacing ...
      🎭 POST TYPE    🔥 SOLO DROP / 💎 DUO REEL / 👑 VAULT PACK
      🗂 QUEUE        order of the posts          🔀 RESHUFFLE   new random order
      🔁 MODE         loop / one pass             ⏸ / ▶️         turn the channel OFF / ON
      🔗 SHARE WITH   channels share ONE pool of posts (own timings; caption / button / thumbnail / ads / limit / mode are common)
      🔔 FORCE-SUB    this channel's OWN force-sub channels (bot = admin there, join-request invite links, no direct join).
                      No own list = no force-sub for this channel.
      🤖 OWN BOT      (owner) the channel's OWN bot: token, Monetag zone id, SDK url, Postback URL, ad stats. Every post of the
                      channel opens that bot. No token = the channel uses the main bot.

Style: same as the Admin Control Panel - CAPS bold header, one short line, CAPS buttons in a 2-column grid.
Details (timings, counts, order) live only on the screen that owns them.
"""
import html
import logging
import re
import time

from telegram import InlineKeyboardMarkup as M
from telegram.constants import ParseMode
from telegram.error import TelegramError

import config
from database import db
from database.db import settings as S
from handlers.admin import PAGE, action, ask, ask_chat, bot_admin_status, resolve_channel, show, state
from handlers.upload import media_info
from utils import ads
from utils import autoposter as AP
from utils import batch as BT
from utils import chanbots as CB
from utils import chats as CH
from utils import zipvault as ZV
from utils import keyboards as K
from utils.keyboards import grid, kb, nm, pager, ub as U
from utils.ui import ago, esc, head, hl, note as _note, onoff, styled
from utils.helpers import drop_channel_msgs, is_owner, owner_only
from utils.links import share_link
from utils.mtproto import mtproto

log = logging.getLogger(__name__)
MAX_RANGE = 10000

# the three post types (stored values: classic / pair / batch)
TYPES = {"classic": "🔥 SOLO DROP", "pair": "💎 DUO REEL", "batch": "👑 VAULT PACK"}
NEXT_TYPE = {"classic": "pair", "pair": "batch", "batch": "classic"}


def _type(ch: dict) -> str:
    return TYPES.get(ch.get("ptype") or "classic", TYPES["classic"])


def _gone(update):
    return show(update, "⚠️ CHANNEL NOT FOUND.", K.back("ap"))


async def _job(coro, bot, chat_id):
    try:
        await coro
    except Exception as e:  # never let a background job die silently
        log.exception("Autoposter job failed")
        try:
            await bot.send_message(chat_id, f"⚠️ CREATE POST FAILED: <code>{html.escape(str(e))}</code>")
        except Exception:
            pass


# ===================================================================== channel list
@action("ap")
async def a_ap(update, context, args):
    chans = await db.ap_list_channels()
    rows = [[nm(f"📺 {c['title'][:30]}", f"adm:apc:{c['_id']}")] for c in chans]   # channel names keep their own font
    rows.append([U("➕ Add Channel", "adm:apadd"), U("🤖 Channel Bots", "adm:apbots")])
    rows.append([U("🔙 Back", "adm:home")])
    await show(update,
               "📅 <b>AUTOPOSTER</b>\n\n"
               + ("SELECT A CHANNEL OR ADD A NEW ONE." if chans else "NO CHANNEL ADDED YET."),
               M(rows))


@action("apadd")
async def a_apadd(update, context, args):
    await ask_chat(update, context, "ap_add",
                   "➕ <b>ADD CHANNEL</b>\n\nCHOOSE WHERE THE BOT SHOULD POST.",
                   channel=True, group=True)


@state("ap_add")
async def st_ap_add(update, context):
    chat = await resolve_channel(update, context, need_post=True)
    if not chat:
        return
    await db.ap_add_channel(chat.id, chat.title or str(chat.id))
    context.user_data.pop("state", None)
    await update.effective_message.reply_text(
        f"✅ ADDED <b>{html.escape(chat.title or '')}</b>.",
        reply_markup=M([[U("📺 Open", f"adm:apc:{chat.id}"), U("🔙 Back", "adm:ap")]]))


# ===================================================================== one channel
async def show_channel(update, cid: int, note: str = ""):
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return
    on = ch.get("enabled", True)
    ads_n, cost = db.chan_opts(ch)
    grp = ""
    if ch.get("group"):
        names = [html.escape(m["title"][:20]) for m in await db.ap_group_members(ch["group"])]
        grp = f"🔗 SHARED POOL WITH ▸ <b>{', '.join(n for n in names if n != html.escape(ch['title'][:20])) or '—'}</b>\n"
    cb = db.chan_bot(ch)
    botline = (f"🤖 BOT ▸ <b>@{html.escape(cb['username'])}</b>{'' if CB.runtime.running(cid) else ' (NOT RUNNING)'}\n"
               if cb.get("token") and cb.get("username") else "🤖 BOT ▸ <b>MAIN BOT</b>\n")
    fs_own, fs_on = await db.ap_fsub(cid)
    fsline = (f"🔔 FORCE-SUB ▸ <b>OWN · {len(fs_own)} CHANNEL(S) · {onoff(fs_on)}</b>\n" if fs_own
              else "🔔 FORCE-SUB ▸ <b>NONE</b>\n")
    await show(update,
               f"{note}📺 <b>{html.escape(ch['title'])}</b>\n\n{grp}{botline}{fsline}"
               f"📺 ADS BEFORE FILE ▸ <b>{ads_n}</b>{' (NO AD)' if ads_n == 0 else ''}\n"
               f"👤 USER LIMIT USED ▸ <b>{cost}</b>{' (FREE)' if cost == 0 else ''} / {db.limit_value()} PER DAY\n"
               "APPLIES LIVE TO ALL POSTS OF THIS CHANNEL.\n\nSELECT AN OPTION TO MANAGE THIS CHANNEL.",
               M([
                   [U("➖", f"adm:apchopt:{cid}:ads:-1"), U(f"📺 Ads: {ads_n}", f"adm:apchopt:{cid}:ads:0"),
                    U("➕", f"adm:apchopt:{cid}:ads:1")],
                   [U("➖", f"adm:apchopt:{cid}:cost:-1"), U(f"👤 Limit: {cost}", f"adm:apchopt:{cid}:cost:0"),
                    U("➕", f"adm:apchopt:{cid}:cost:1")],
                   [U("🤖 Own Bot" if not cb.get("token") else "🤖 Bot / Zone", f"adm:apbot:{cid}"),
                    U("🔔 Force-Sub", f"adm:apfs:{cid}")],
                   [U("⏰ Timings", f"adm:aptm:{cid}"), U("📚 All Posts", f"adm:apall:{cid}:0")],
                   [U("➕ Create Post", f"adm:apnew:{cid}"), U("🎨 Caption", f"adm:apcb:{cid}")],
                   [U("🎭 Post Type", f"adm:aptype:{cid}"),
                    U("🔗 Group" if ch.get("group") else "🔗 Share With", f"adm:apgrp:{cid}" if ch.get("group") else f"adm:apshare:{cid}")],
                   [U("🗂 Queue", f"adm:apq:{cid}"), U("🔀 Reshuffle", f"adm:apresh:{cid}")],
                   [U("🔁 Mode", f"adm:apmode:{cid}"), U("⏸ Turn OFF" if on else "▶️ Turn ON", f"adm:apon:{cid}")],
                   [U("🧹 Wipe", f"adm:apwipe:{cid}"), U("🗑 Remove", f"adm:aprm:{cid}")],
                   [U("🚚 Move To New Channel", f"adm:apmove:{cid}")],
                   [U("🔙 Back", "adm:ap")],
               ]))


@action("apc")
async def a_apc(update, context, args):
    await show_channel(update, int(args[0]))


@action("apchopt")
async def a_apchopt(update, context, args):
    """apchopt:<cid>:<ads|cost>:<-1|0|1> - channel-wise Ads / Limit (0..10, applies live to every post; 0 = just refresh)."""
    cid, field, step = int(args[0]), args[1], int(args[2])
    ch = await db.ap_get_channel(cid)
    if not ch or field not in ("ads", "cost"):
        await _gone(update)
        return
    if step:
        key = "ads_n" if field == "ads" else "cost"
        cur = db.chan_opts(ch)[0 if field == "ads" else 1]
        await db.ap_set(cid, **{key: db._opt(cur + step)})
    await show_channel(update, cid)


@action("apon")
async def a_apon(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid)
    on = not (ch or {}).get("enabled", True)
    if ch:
        await db.ap_set(cid, enabled=on)
    await show_channel(update, cid, f"{'✅ AUTOPOSTER ON' if on else '⏸ AUTOPOSTER OFF'}.\n\n")


@action("aptype")
async def a_aptype(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid)
    note = ""
    if ch:
        nxt = NEXT_TYPE.get(ch.get("ptype") or "classic", "classic")
        if ch.get("group") and nxt == "batch":           # Vault Pack has its own timing rules: not in a share group
            nxt, note = "classic", "👑 VAULT PACK CANNOT BE USED IN A SHARED GROUP.\n"
        await db.ap_set(cid, ptype=nxt)
    await show_channel(update, cid, f"{note}✅ POST TYPE: <b>{_type(await db.ap_get_channel(cid) or {})}</b>\n\n")


# ===================================================================== force-sub of THIS channel
# Every Autoposter channel has its OWN force-sub channels, added by sending the channel's INVITE LINK (no picker). The bot
# must be ADMIN in each of them (to check membership). A private (+) link is stored as a join-request link: the user sends a
# request, the bot only REMEMBERS it (it never approves anything - the channel admin does). No own list = no force-sub.
FS_MAX = 10
_TG_LINK = re.compile(r"^https://t\.me/(\+|joinchat/)?[A-Za-z0-9_\-]{4,}$")


def _fs_find(chans: list, fid: int):
    return next((i for i, c in enumerate(chans) if c["id"] == fid), None)


async def _fs_link(bot, chat_id: int, request: bool):
    """(link, why): a NEW invite link made by the bot. request=True = join-request link (no direct join)."""
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
        if getattr(me, "can_invite_users", None) is False:
            return None, "GIVE THE BOT THE “INVITE USERS” PERMISSION THERE, THEN TRY AGAIN."
    except TelegramError:
        pass
    try:
        inv = await bot.create_chat_invite_link(chat_id, name="Force-Sub", creates_join_request=request)
        return inv.invite_link, ""
    except TelegramError as e:
        return None, f"COULD NOT CREATE THE INVITE LINK ▸ <code>{esc(str(e)[:80])}</code>"


async def _fs_revoke(bot, chat_id: int, link: str):
    """Kill an old bot-made link (best effort - a pasted link of another admin simply fails and is ignored)."""
    try:
        await bot.revoke_chat_invite_link(chat_id, link)
    except TelegramError:
        pass


async def show_fsub(update, cid: int, msg: str = ""):
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return
    chans, on = await db.ap_fsub(cid)
    rows = [[nm(f"{'🔒' if c.get('req', True) else '🔓'} {c['title'][:28]}", f"adm:apfsch:{cid}:{c['id']}")] for c in chans]
    btns = [U("➕ Add Channel", f"adm:apfsadd:{cid}")]
    if chans:
        btns.append(U("🔕 Turn OFF" if on else "🔔 Turn ON", f"adm:apfston:{cid}"))
    rows.append(btns)
    rows.append([U("🔙 Back", f"adm:apc:{cid}")])
    if chans:
        info = (f"STATUS ▸ <b>{onoff(on)}</b> · CHANNELS ▸ <b>{len(chans)}</b>\n"
                "🔒 = REQUEST LINK (NO DIRECT JOIN) · 🔓 = DIRECT LINK\n\nTAP A CHANNEL TO MANAGE IT.")
    else:
        info = ("NO CHANNEL ADDED YET ▸ THIS CHANNEL HAS <b>NO</b> FORCE-SUB.\n\n"
                "ADD A CHANNEL BY SENDING ITS <b>INVITE LINK</b>. THE BOT MUST BE <b>ADMIN</b> THERE.")
    await show(update, f"{msg}🔔 <b>FORCE-SUB</b> — {html.escape(ch['title'])}\n\n{info}", M(rows))


async def show_fsub_chan(update, cid: int, fid: int, msg: str = ""):
    chans, _ = await db.ap_fsub(cid)
    idx = _fs_find(chans, fid)
    if idx is None:
        await show_fsub(update, cid)
        return
    c = chans[idx]
    req = c.get("req", True)
    await show(update,
               f"{msg}📢 <b>{html.escape(c['title'])}</b>\n\nPOSITION ▸ <b>{idx + 1}/{len(chans)}</b>\n"
               f"LINK TYPE ▸ <b>{'🔒 REQUEST (NO DIRECT JOIN)' if req else '🔓 DIRECT'}</b>\n"
               f"LINK ▸ {html.escape(c.get('link') or '—')}",
               M([[U("🔓 Make Direct" if req else "🔒 Make Request", f"adm:apfsmode:{cid}:{fid}")],
                  [U("🔗 New Link", f"adm:apfsnew:{cid}:{fid}"), U("✏️ Paste Link", f"adm:apfslink:{cid}:{fid}")],
                  [U("⬆️ Up", f"adm:apfsup:{cid}:{fid}"), U("⬇️ Down", f"adm:apfsdown:{cid}:{fid}"),
                   U("🗑 Remove", f"adm:apfsrm:{cid}:{fid}")],
                  [U("🔙 Back", f"adm:apfs:{cid}")]]))


@action("apfs")
async def a_apfs(update, context, args):
    await show_fsub(update, int(args[0]))


@action("apfsch")
async def a_apfsch(update, context, args):
    await show_fsub_chan(update, int(args[0]), int(args[1]))


@action("apfston")
async def a_apfston(update, context, args):
    cid = int(args[0])
    _, on = await db.ap_fsub(cid)
    await db.ap_set(cid, fsub_on=not on)
    await show_fsub(update, cid, "✅ UPDATED.\n\n")


@action("apfsadd")
async def a_apfsadd(update, context, args):
    cid = int(args[0])
    chans, _ = await db.ap_fsub(cid)
    if len(chans) >= FS_MAX:
        await show_fsub(update, cid, f"⚠️ MAX {FS_MAX} CHANNELS.\n\n")
        return
    context.user_data["ap_cid"] = cid
    context.user_data.pop("ap_fs_link", None)
    await ask(update, context, "ap_fsadd",
              "➕ <b>ADD FORCE-SUB CHANNEL</b>\n\nSEND THE <b>INVITE LINK</b> OF THE CHANNEL THIS CHANNEL'S USERS MUST JOIN.\n"
              "<code>https://t.me/+xxxx</code> OR <code>https://t.me/username</code>\n\n"
              "THE BOT MUST BE <b>ADMIN</b> IN THAT CHANNEL (TO CHECK WHO JOINED).")


def _fs_norm_link(text: str):
    """(link, username) from a pasted t.me link. username is set only for a PUBLIC link (https://t.me/name)."""
    t = (text or "").strip()
    t = re.sub(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/", "https://t.me/", t, flags=re.I)
    t = t.split("?")[0].rstrip("/")
    if not _TG_LINK.match(t):
        return None, None
    tail = t[len("https://t.me/"):]
    if tail.startswith("+") or tail.lower().startswith("joinchat/"):
        return t, None
    return t, tail


async def _fs_save(update, context, cid: int, chat, link: str, req: bool):
    chans, _ = await db.ap_fsub(cid)
    msg = update.effective_message
    if _fs_find(chans, chat.id) is not None:
        context.user_data.pop("state", None)
        await msg.reply_text("ℹ️ ALREADY IN THE LIST.", reply_markup=M([[U("🔔 Force-Sub", f"adm:apfs:{cid}")]]))
        return
    chans.append({"id": chat.id, "title": chat.title or str(chat.id), "link": link, "req": req})
    await db.ap_set(cid, fsub=chans)
    for k in ("state", "ap_fs_link"):
        context.user_data.pop(k, None)
    await msg.reply_text(
        f"✅ ADDED <b>{html.escape(chat.title or '')}</b> ▸ {'🔒 REQUEST LINK' if req else '🔓 DIRECT LINK'}.",
        reply_markup=M([[U("🔔 Force-Sub", f"adm:apfs:{cid}"), U("📺 Channel", f"adm:apc:{cid}")]]))


@state("ap_fsadd")
async def st_ap_fsadd(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    if cid is None:
        return
    link, username = _fs_norm_link(msg.text or "")
    if not link:
        await msg.reply_text("⚠️ SEND THE INVITE LINK, LIKE <code>https://t.me/+xxxx</code>.", reply_markup=K.cancel())
        return
    if username:                                   # public link: the channel can be found from its username
        try:
            chat = await context.bot.get_chat("@" + username)
            ok, why = await bot_admin_status(context.bot, chat.id, False)
        except TelegramError as e:
            await msg.reply_text(f"⚠️ CANNOT ACCESS THIS CHANNEL ▸ <code>{esc(str(e)[:80])}</code>\nADD THE BOT AS ADMIN AND SEND THE LINK AGAIN.",
                                 reply_markup=K.cancel())
            return
        if not ok:
            await msg.reply_text(f"⚠️ {why}", reply_markup=K.cancel())
            return
        await CH.remember(chat)
        await _fs_save(update, context, cid, chat, link, req=False)
        return
    # private invite link: Telegram does not tell the bot which channel it belongs to -> ask for the channel once
    context.user_data["ap_fs_link"] = link
    context.user_data["state"] = "ap_fsid"
    await msg.reply_text("✅ LINK RECEIVED.\n\nNOW <b>FORWARD ANY POST</b> OF THAT CHANNEL HERE, OR SEND ITS <b>ID</b> "
                         "(<code>-100…</code>). THE BOT MUST BE ADMIN THERE.", reply_markup=K.cancel())


@state("ap_fsid")
async def st_ap_fsid(update, context):
    cid, link = context.user_data.get("ap_cid"), context.user_data.get("ap_fs_link")
    if cid is None or not link:
        context.user_data.pop("state", None)
        await update.effective_message.reply_text("⚠️ SESSION EXPIRED. START AGAIN.", reply_markup=K.back(f"apfs:{cid}" if cid else "ap"))
        return
    chat = await resolve_channel(update, context, need_post=False)      # also checks: the bot is ADMIN there
    if not chat:
        return
    await _fs_save(update, context, cid, chat, link, req=True)


@action("apfsmode")
async def a_apfsmode(update, context, args):
    cid, fid = int(args[0]), int(args[1])
    chans, _ = await db.ap_fsub(cid)
    idx = _fs_find(chans, fid)
    if idx is None:
        await show_fsub(update, cid)
        return
    c = chans[idx]
    want_req = not c.get("req", True)
    link, why = await _fs_link(context.bot, fid, request=want_req)
    if not link:
        await show_fsub_chan(update, cid, fid, f"⚠️ {why}\n\n")
        return
    if c.get("link"):
        await _fs_revoke(context.bot, fid, c["link"])
    chans[idx] = {**c, "link": link, "req": want_req}
    await db.ap_set(cid, fsub=chans)
    await show_fsub_chan(update, cid, fid, "✅ " + ("🔒 REQUEST LINK (NO DIRECT JOIN)." if want_req else "🔓 DIRECT LINK.") + "\n\n")


@action("apfsnew")
async def a_apfsnew(update, context, args):
    cid, fid = int(args[0]), int(args[1])
    chans, _ = await db.ap_fsub(cid)
    idx = _fs_find(chans, fid)
    if idx is None:
        await show_fsub(update, cid)
        return
    c = chans[idx]
    link, why = await _fs_link(context.bot, fid, request=c.get("req", True))
    if not link:
        await show_fsub_chan(update, cid, fid, f"⚠️ {why}\n\n")
        return
    if c.get("link"):
        await _fs_revoke(context.bot, fid, c["link"])
    chans[idx] = {**c, "link": link}
    await db.ap_set(cid, fsub=chans)
    await show_fsub_chan(update, cid, fid, "✅ NEW LINK MADE, THE OLD ONE IS REVOKED.\n\n")


@action("apfslink")
async def a_apfslink(update, context, args):
    cid, fid = int(args[0]), int(args[1])
    chans, _ = await db.ap_fsub(cid)
    idx = _fs_find(chans, fid)
    if idx is None:
        await show_fsub(update, cid)
        return
    context.user_data["ap_cid"], context.user_data["ap_fid"] = cid, fid
    await ask(update, context, "ap_fslink",
              f"✏️ <b>PASTE LINK</b> — {html.escape(chans[idx]['title'])}\n\n"
              "SEND THE INVITE LINK YOU MADE IN THAT CHANNEL ▸ <code>https://t.me/+xxxx</code>\n"
              f"LINK TYPE STAYS <b>{'🔒 REQUEST' if chans[idx].get('req', True) else '🔓 DIRECT'}</b> — "
              "CREATE IT WITH “REQUEST ADMIN APPROVAL” ON, IF IT SHOULD BE A REQUEST LINK.")


@state("ap_fslink")
async def st_ap_fslink(update, context):
    msg = update.effective_message
    cid, fid = context.user_data.get("ap_cid"), context.user_data.get("ap_fid")
    link = (msg.text or "").strip()
    if cid is None or fid is None or not _TG_LINK.match(link):
        await msg.reply_text("⚠️ SEND A LINK LIKE <code>https://t.me/+xxxx</code>.", reply_markup=K.cancel())
        return
    chans, _ = await db.ap_fsub(cid)
    idx = _fs_find(chans, fid)
    if idx is None:
        context.user_data.pop("state", None)
        await msg.reply_text("⚠️ CHANNEL NOT FOUND.", reply_markup=M([[U("🔔 Force-Sub", f"adm:apfs:{cid}")]]))
        return
    chans[idx] = {**chans[idx], "link": link}
    await db.ap_set(cid, fsub=chans)
    context.user_data.pop("state", None)
    await msg.reply_text("✅ LINK SAVED.", reply_markup=M([[U("🔙 Back", f"adm:apfsch:{cid}:{fid}")]]))


async def _fs_move(cid: int, fid: int, delta: int):
    chans, _ = await db.ap_fsub(cid)
    idx = _fs_find(chans, fid)
    new = None if idx is None else idx + delta
    if new is not None and 0 <= new < len(chans):
        chans[idx], chans[new] = chans[new], chans[idx]
        await db.ap_set(cid, fsub=chans)


@action("apfsup")
async def a_apfsup(update, context, args):
    await _fs_move(int(args[0]), int(args[1]), -1)
    await show_fsub_chan(update, int(args[0]), int(args[1]))


@action("apfsdown")
async def a_apfsdown(update, context, args):
    await _fs_move(int(args[0]), int(args[1]), 1)
    await show_fsub_chan(update, int(args[0]), int(args[1]))


@action("apfsrm")
async def a_apfsrm(update, context, args):
    cid, fid = int(args[0]), int(args[1])
    chans, _ = await db.ap_fsub(cid)
    await db.ap_set(cid, fsub=[c for c in chans if c["id"] != fid])
    await show_fsub(update, cid, "🗑 CHANNEL REMOVED.\n\n")


# ---------------------------------------------------------------------- queue
async def show_queue(update, cid: int, note: str = ""):
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return
    total, posted = await db.ap_counts(cid)
    qs = ch.get("queue_state") or {}
    head = f"{note}🗂 <b>QUEUE</b> — {html.escape(ch['title'])}\n\n"
    if ch.get("group"):
        await show_group_queue(update, ch, head)
        return
    if ch.get("ptype") == "batch":
        now = time.time()
        pend = await db.ap_posts_col.find({"chan": cid, "posted": False, "ptype": "batch"}).sort("not_before", 1).to_list(None)
        ready = [p for p in pend if float(p.get("not_before") or 0) <= now]
        wait = [p for p in pend if float(p.get("not_before") or 0) > now]
        todo, _ = await BT.counts(cid)
        thumb_wait = await ZV.waiting_count(cid)
        todo = max(0, todo - thumb_wait)
        gap, min_h = BT.settings_of(ch)
        lines = [f"• #{p['seq']} {html.escape(p['title'][:26])} — IN {max(1, int((p['not_before'] - now) // 86400))} D"
                 for p in wait[:8]]
        await show(update,
                   head
                   + f"✅ POSTED: <b>{posted}</b> · READY: <b>{len(ready)}</b> · WAITING: <b>{len(wait)}</b>\n"
                   f"⚙️ PREPARING: <b>{todo}</b> FOLDERS\n"
                   + (f"🖼 WAITING FOR THUMBNAIL: <b>{thumb_wait}</b> FOLDERS\n" if thumb_wait else "")
                   + f"📆 GAP: <b>{gap}</b> D · <b>{min_h:g}</b> H\n"
                   f"🕓 LAST POSTED: <b>{ago(qs.get('last_posted_at'))}</b>\n\n"
                   "<b>WAITING</b>\n" + ("\n".join(lines) if lines else "<i>NONE</i>"),
                   M([[U("🔄 Refresh", f"adm:apq:{cid}")], [U("🔙 Back", f"adm:apc:{cid}")]]))
        return
    nxt = AP.next_slot(ch.get("slots", []))
    n = int(nxt[1]["n"]) if nxt else 1
    up = await db.ap_upcoming(cid, 10)
    lines = [f"{'▶️' if i < n else '•'} #{p['seq']} {html.escape(p['title'][:30])}" for i, p in enumerate(up)]
    when = f"{nxt[0].strftime('%H:%M')} IST ×{nxt[1]['n']}" if nxt else "NO TIMING SET"
    await show(update,
               head
               + f"⏳ PENDING: <b>{total - posted}</b> · ✅ POSTED: <b>{posted}</b>\n"
               f"🔁 CYCLE: <b>{qs.get('cycle', 0)}</b> · {'LOOP' if ch.get('loop', True) else 'ONE PASS'}\n"
               f"🕘 NEXT: <b>{when}</b>\n"
               f"🕓 LAST POSTED: <b>{ago(qs.get('last_posted_at'))}</b>\n\n"
               "<b>UP NEXT</b>\n" + ("\n".join(lines) if lines else "<i>EMPTY</i>"),
               M([[U("🔀 Reshuffle", f"adm:apresh:{cid}"), U("🔄 Refresh", f"adm:apq:{cid}")],
                  [U("🔙 Back", f"adm:apc:{cid}")]]))


async def show_group_queue(update, ch: dict, head: str):
    cid, gid = ch["_id"], ch["group"]
    g = await db.ap_group_get(gid) or {}
    qs = g.get("queue_state") or {}
    total, posted = await db.ap_pool_counts(cid)
    left = max(0, len(qs.get("queue") or []) - int(qs.get("cursor", 0)))
    nxt = AP.next_slot(ch.get("slots", []))
    when = f"{nxt[0].strftime('%H:%M')} IST ×{nxt[1]['n']}" if nxt else "NO TIMING SET"
    up = await db.ap_group_upcoming(gid, 8)
    lines = [f"• #{p['seq']} {html.escape(p['title'][:30])}" for p in up]
    await show(update,
               head + "🔗 <b>SHARED POOL</b> (ALL CHANNELS OF THE GROUP)\n"
               f"📚 POSTS: <b>{total}</b> · ⏳ LEFT IN CYCLE: <b>{left}</b>\n"
               f"🔁 CYCLE: <b>{qs.get('cycle', 0)}</b> · {'LOOP' if ch.get('loop', True) else 'ONE PASS'}\n"
               f"🕘 NEXT (THIS CHANNEL): <b>{when}</b>\n"
               f"🕓 LAST POSTED HERE: <b>{ago((ch.get('queue_state') or {}).get('last_posted_at'))}</b>\n\n"
               "<b>UP NEXT (POOL)</b>\n" + ("\n".join(lines) if lines else "<i>EMPTY</i>"),
               M([[U("🔀 Reshuffle", f"adm:apresh:{cid}"), U("🔄 Refresh", f"adm:apq:{cid}")],
                  [U("🔙 Back", f"adm:apc:{cid}")]]))


@action("apq")
async def a_apq(update, context, args):
    await show_queue(update, int(args[0]))


@action("apresh")
async def a_apresh(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    if ch.get("group"):
        await db.ap_group_rebuild(ch["group"])           # whole pool, every post pending again
    else:
        await db.ap_rebuild_cycle(cid)
    await show_queue(update, cid, "🔀 QUEUE RESHUFFLED.\n\n")


@action("apmode")
async def a_apmode(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid)
    if ch:
        await db.ap_set(cid, loop=not ch.get("loop", True))
    loop = (await db.ap_get_channel(cid) or {}).get("loop", True)
    await show_channel(update, cid,
                       "🔁 <b>MODE: LOOP</b>\nRESHUFFLES AND STARTS AGAIN AFTER THE LAST POST.\n\n" if loop else
                       "➡️ <b>MODE: ONE PASS</b>\nTURNS OFF AFTER EVERY POST IS POSTED ONCE.\n\n")


@action("aprm")
async def a_aprm(update, context, args):
    cid = int(args[0])
    await show(update,
               "🗑 <b>REMOVE THIS CHANNEL?</b>\n\nSHARE LINKS AND FILES STAY SAFE. ITS OWN BOT (IF ANY) IS DISCONNECTED.",
               M([[U("✅ Yes, Remove", f"adm:aprmyes:{cid}"), U("❌ No", f"adm:apc:{cid}")]]))


@action("aprmyes")
async def a_aprmyes(update, context, args):
    await CB.runtime.stop(int(args[0]))               # its own bot stops (the token stays unused)
    await db.ap_remove_channel(int(args[0]))
    await show(update, "🗑 CHANNEL REMOVED.", K.back("ap"))


# ===================================================================== share group
@action("apshare")
async def a_apshare(update, context, args):
    """Pick the channel to share the posts with."""
    cid = int(args[0])
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return
    if ch.get("ptype") == "batch":
        await show(update, "👑 VAULT PACK CHANNELS CANNOT SHARE POSTS.", K.back(f"apc:{cid}"))
        return
    mine = ch.get("group")
    rows = []
    for c in await db.ap_list_channels():
        if c["_id"] == cid or c.get("ptype") == "batch" or (c.get("group") and c.get("group") != mine) \
                or (mine and c.get("group") == mine):
            continue
        rows.append([nm(f"📺 {c['title'][:30]}", f"adm:apshareyes:{cid}:{c['_id']}")])
    rows.append([U("🔙 Back", f"adm:apgrp:{cid}" if mine else f"adm:apc:{cid}")])
    await show(update,
               f"🔗 <b>SHARE WITH</b> — {html.escape(ch['title'])}\n\n"
               "ALL POSTS OF BOTH CHANNELS GO INTO ONE POOL. NO POST IS REPEATED, EVEN IN ANOTHER CHANNEL "
               f"({db.GROUP_GAP_DAYS} DAYS GAP). TIMINGS STAY SEPARATE.\n"
               + ("" if mine else "CAPTION / BUTTON / THUMBNAIL / ADS / LIMIT / MODE OF THIS CHANNEL ARE COPIED TO THE OTHER ONE.\n")
               + ("\nTAP THE CHANNEL TO ADD." if len(rows) > 1 else "\n<i>NO OTHER CHANNEL TO ADD.</i>"),
               M(rows))


@action("apshareyes")
async def a_apshareyes(update, context, args):
    cid, other = int(args[0]), int(args[1])
    gid, why = await db.ap_group_share(cid, other)
    if why in (None, "same"):
        await show_group(update, cid, "✅ <b>SHARED.</b> BOTH CHANNELS NOW POST FROM ONE POOL.\n\n")
        return
    msg = {"batch": "👑 VAULT PACK CHANNELS CANNOT SHARE POSTS.",
           "two_groups": "⚠️ THE OTHER CHANNEL IS ALREADY IN ANOTHER GROUP. LEAVE IT FIRST.",
           "missing": "⚠️ CHANNEL NOT FOUND."}.get(why, "⚠️ CANNOT SHARE.")
    await show(update, msg, K.back(f"apc:{cid}"))


async def show_group(update, cid: int, note: str = ""):
    ch = await db.ap_get_channel(cid)
    if not ch or not ch.get("group"):
        await show_channel(update, cid) if ch else await _gone(update)
        return
    g = await db.ap_group_get(ch["group"]) or {}
    qs = g.get("queue_state") or {}
    members = await db.ap_group_members(ch["group"])
    total = await db.ap_group_total(ch["group"])
    left = max(0, len(qs.get("queue") or []) - int(qs.get("cursor", 0)))
    per_day = 0
    for m in members:
        if m.get("enabled", True):
            per_day += sum(int(s.get("n", 1)) for s in m.get("slots", []))
    need = per_day * int(g.get("gap_days", db.GROUP_GAP_DAYS))
    stock = (f"📦 STOCK ▸ <b>{total // per_day if per_day else '∞'}</b> DAYS AT <b>{per_day}</b> POSTS/DAY"
             + (f"\n⚠️ <b>NEED {need}+ POSTS</b> TO KEEP THE {g.get('gap_days', db.GROUP_GAP_DAYS)}-DAY GAP"
                if per_day and total < need else ""))
    lines = [f"• {html.escape(m['title'][:26])} — {AP.fmt_slots(m.get('slots', []))}{'' if m.get('enabled', True) else ' (OFF)'}"
             for m in members]
    await show(update,
               f"{note}🔗 <b>SHARED GROUP</b>\n\n" + "\n".join(lines) + "\n\n"
               f"📚 POOL ▸ <b>{total}</b> POSTS · ⏳ LEFT IN CYCLE ▸ <b>{left}</b>\n{stock}\n\n"
               "COMMON: CAPTION, BUTTON, THUMBNAIL, ADS, LIMIT, MODE. SEPARATE: TIMINGS, ON / OFF.",
               M([[U("➕ Add Channel", f"adm:apshare:{cid}"), U("🔀 Reshuffle", f"adm:apresh:{cid}")],
                  [U("🔓 Leave Group", f"adm:apleave:{cid}")],
                  [U("🔙 Back", f"adm:apc:{cid}")]]))


@action("apgrp")
async def a_apgrp(update, context, args):
    await show_group(update, int(args[0]))


@action("apleave")
async def a_apleave(update, context, args):
    cid = int(args[0])
    await db.ap_group_leave(cid)
    await show_channel(update, cid, "🔓 LEFT THE GROUP. THIS CHANNEL POSTS ITS OWN POSTS AGAIN.\n\n")


# ===================================================================== caption
async def show_cb(update, cid: int, note: str = ""):
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return
    await show(update,
               f"{note}🎨 <b>CAPTION</b> — {html.escape(ch['title'])}\n\nSELECT AN OPTION TO CUSTOMIZE YOUR POSTS.",
               M([[U("📝 Caption", f"adm:apcap:{cid}"), U("🔘 Button", f"adm:apbtn:{cid}")],
                  [U("🖼 Thumbnail", f"adm:apthumb:{cid}"), U("🎬 Duo Buttons", f"adm:appbtn:{cid}")],
                  [U("🌐 Imgbb Keys", f"adm:apimg:{cid}"), U("📰 TG Title", f"adm:aptgt:{cid}")],
                  [U("🔢 Post No", f"adm:appno:{cid}"), U("📆 Spacing", f"adm:apgap:{cid}")],
                  [U("👇 Album Emoji", f"adm:apalb:{cid}")],
                  [U("♻️ Reset", f"adm:apcbr:{cid}")],
                  [U("🔙 Back", f"adm:apc:{cid}")]]))


@action("apcb")
async def a_apcb(update, context, args):
    await show_cb(update, int(args[0]))


@action("apcbr")
async def a_apcbr(update, context, args):
    cid = int(args[0])
    await db.ap_set(cid, cap_tpl="", btn="", btn_img="", btn_vid="", fthumb="", album_txt="")
    await show_cb(update, cid, "♻️ RESET DONE.\n\n")


async def _saved(msg, cid: int, text: str):
    await msg.reply_text(styled(text), reply_markup=K.back(f"apcb:{cid}"))


@action("apcap")
async def a_apcap(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    tpl = (ch.get("cap_tpl") or "").replace("{caption}", "").strip()
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_cap",
              f"📝 <b>CAPTION</b>\n\n{tpl or '<i>NOT SET</i>'}\n\n"
              "SEND A NEW CAPTION TO REPLACE IT.\n"
              "TAGS: <code>{Preview Image}</code> <code>{Video Link}</code> <code>{Post Number}</code>\n"
              "SEND <code>-</code> TO REMOVE IT.")


@state("ap_cap")
async def st_ap_cap(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    if not msg.text or cid is None:
        await msg.reply_text("⚠️ SEND THE CAPTION AS TEXT.", reply_markup=K.cancel())
        return
    tpl = "" if msg.text.strip() == "-" else msg.text_html.strip()
    if AP._plain_len(tpl) > AP.CAPTION_MAX:
        await msg.reply_text("⚠️ TOO LONG (MAX 1024).", reply_markup=K.cancel())
        return
    await db.ap_set(cid, cap_tpl=tpl)
    context.user_data.pop("state", None)
    await _saved(msg, cid, "✅ CAPTION SAVED.")


@action("apbtn")
async def a_apbtn(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_btn",
              f"🔘 <b>BUTTON</b>\n\nNOW: <b>{html.escape(ch.get('btn') or AP.DEFAULT_BTN)}</b>\n\n"
              f"SEND NEW BUTTON TEXT (MAX {AP.BTN_MAX} CHARS).\nSEND <code>-</code> FOR DEFAULT.")


@state("ap_btn")
async def st_ap_btn(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    txt = (msg.text or "").strip()
    if not txt or cid is None or len(txt) > AP.BTN_MAX:
        await msg.reply_text(f"⚠️ SEND TEXT UP TO {AP.BTN_MAX} CHARS.", reply_markup=K.cancel())
        return
    await db.ap_set(cid, btn="" if txt == "-" else txt)
    context.user_data.pop("state", None)
    await _saved(msg, cid, "✅ BUTTON SAVED.")


@action("apalb")
async def a_apalb(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    context.user_data["ap_cid"] = cid
    now = ch.get("album_txt")
    shown = "<i>INVISIBLE</i>" if now is not None and now.strip(" \u2800") == "" and now != "" else html.escape(now or AP.ALBUM_BTN_TEXT)
    await ask(update, context, "ap_alb",
              f"👇 <b>ALBUM EMOJI</b>\n\nNOW: <b>{shown}</b>\n\n"
              "WHEN A POST HAS AN ALBUM THUMBNAIL, THE BUTTON COMES IN A SMALL MESSAGE BELOW IT.\n"
              f"SEND THE EMOJI / TEXT FOR THAT MESSAGE (MAX {AP.ALBUM_TXT_MAX} CHARS).\n"
              "SEND <code>blank</code> FOR AN INVISIBLE ONE, <code>-</code> FOR DEFAULT.")


@state("ap_alb")
async def st_ap_alb(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    txt = (msg.text or "").strip()
    if not txt or cid is None or len(txt) > AP.ALBUM_TXT_MAX:
        await msg.reply_text(f"⚠️ SEND AN EMOJI / TEXT UP TO {AP.ALBUM_TXT_MAX} CHARS.", reply_markup=K.cancel())
        return
    val = "" if txt == "-" else AP.ALBUM_BLANK if txt.lower() == "blank" else txt
    await db.ap_set(cid, album_txt=val)
    context.user_data.pop("state", None)
    await _saved(msg, cid, "✅ ALBUM EMOJI SAVED.")


@action("apthumb")
async def a_apthumb(update, context, args):
    cid = int(args[0])
    if not S.get("db_channel"):
        await show(update, "⚠️ SET THE DATABASE CHANNEL FIRST.", M([[U("📡 DB Channel", "adm:dbch")], [U("🔙 Back", f"adm:apc:{cid}")]]))
        return
    ch = await db.ap_get_channel(cid) or {}
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_thumb",
              f"🖼 <b>THUMBNAIL</b>\n\nNOW: <b>{'SET ✅' if ch.get('fthumb') else 'NOT SET ⚠️'}</b>\n\n"
              f"SEND ONE PHOTO FOR {TYPES['pair']} POSTS.\nSEND <code>-</code> TO REMOVE IT.")


@state("ap_thumb")
async def st_ap_thumb(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    if cid is None:
        return
    if msg.text and msg.text.strip() == "-":
        await db.ap_set(cid, fthumb="")
        context.user_data.pop("state", None)
        await _saved(msg, cid, "✅ THUMBNAIL REMOVED.")
        return
    kind, name = media_info(msg)
    channel = S.get("db_channel")
    if kind != "photo" or not channel:
        await msg.reply_text("⚠️ SEND ONE PHOTO.", reply_markup=K.cancel())
        return
    it = AP.item_from_ptb(msg, kind, name)
    it["cap"], it["cap_html"] = "", ""                 # only the backup code is written under it
    token = db.new_token()
    try:
        await AP._store(context.bot, channel["id"], it, db.make_code(token, 0), update.effective_user.id)
    except Exception as e:
        await msg.reply_text(f"⚠️ COULD NOT SAVE: <code>{html.escape(str(e))}</code>", reply_markup=K.cancel())
        return
    await db.ap_set(cid, fthumb=token)
    context.user_data.pop("state", None)
    await _saved(msg, cid, "✅ THUMBNAIL SAVED.")


@action("appbtn")
async def a_appbtn(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_pbtn",
              f"🎬 <b>DUO BUTTONS</b>\n\nNOW: <b>{html.escape(ch.get('btn_img') or AP.DEFAULT_BTN_IMG)}</b> · "
              f"<b>{html.escape(ch.get('btn_vid') or AP.DEFAULT_BTN_VID)}</b>\n\n"
              f"SEND TWO LINES: IMAGE BUTTON, THEN VIDEO BUTTON (MAX {AP.BTN_MAX} CHARS).\nSEND <code>-</code> FOR DEFAULT.")


@state("ap_pbtn")
async def st_ap_pbtn(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    lines = [x.strip() for x in (msg.text or "").splitlines() if x.strip()]
    if cid is None or not lines:
        await msg.reply_text("⚠️ SEND TWO LINES (OR <code>-</code>).", reply_markup=K.cancel())
        return
    if lines == ["-"]:
        img, vid = "", ""
    elif len(lines) == 2 and all(len(x) <= AP.BTN_MAX for x in lines):
        img, vid = lines
    else:
        await msg.reply_text(f"⚠️ TWO LINES, MAX {AP.BTN_MAX} CHARS EACH.", reply_markup=K.cancel())
        return
    await db.ap_set(cid, btn_img=img, btn_vid=vid)
    context.user_data.pop("state", None)
    await _saved(msg, cid, "✅ BUTTONS SAVED.")


# ---------------------------------------------------------------------- imgbb keys
async def show_keys(update, context, cid: int, note: str = ""):
    ks = BT.keys()
    rows = [[nm(f"🔑 {BT.mask(k)} · {BT.key_state(k)}", "adm:noop"), U("❌ Remove", f"adm:apimgrm:{cid}:{i}")]
            for i, k in enumerate(ks)]
    rows.append([U("➕ Add Key", f"adm:apimgadd:{cid}")])
    rows.append([U("🔙 Back", f"adm:apcb:{cid}")])
    await show(update,
               f"{note}🌐 <b>IMGBB KEYS</b>\n\n"
               + (f"🌐 KEYS: <b>{len(ks)}</b> · USED IN ROTATION." if ks else "NO KEY YET. GET ONE AT <code>api.imgbb.com</code>."),
               M(rows))


@action("apimg")
async def a_apimg(update, context, args):
    await show_keys(update, context, int(args[0]))


@action("apimgadd")
async def a_apimgadd(update, context, args):
    context.user_data["ap_cid"] = int(args[0])
    await ask(update, context, "ap_imgkey",
              "🌐 <b>ADD IMGBB KEY</b>\n\nSEND THE KEY. " + hl("YOUR MESSAGE IS DELETED AFTER SAVING."))


@action("apimgrm")
async def a_apimgrm(update, context, args):
    await BT.remove_key(int(args[1]))
    await show_keys(update, context, int(args[0]), "🗑 KEY REMOVED.\n\n")


@state("ap_imgkey")
async def st_ap_imgkey(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    txt = (msg.text or "").strip()
    if not txt or cid is None or " " in txt or len(txt) > 100:
        await msg.reply_text("⚠️ SEND JUST THE API KEY.", reply_markup=K.cancel())
        return
    await BT.add_key(txt)
    context.user_data.pop("state", None)
    try:
        await msg.delete()                      # do not leave the key in the chat
    except Exception:
        pass
    await context.bot.send_message(msg.chat_id, f"✅ KEY SAVED ({len(BT.keys())} IN TOTAL).",
                                   reply_markup=K.back(f"apimg:{cid}"))


# ---------------------------------------------------------------------- telegraph / post no / spacing
@action("aptgt")
async def a_aptgt(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_tgtitle",
              f"📰 <b>TG TITLE</b> — {TYPES['batch']}\n\n"
              f"NOW: <code>{html.escape(ch.get('tg_title') or BT.DEFAULT_TG_TITLE)}</code>\n\n"
              "SEND A NEW TITLE. <code>{folder_name}</code> = FOLDER NAME.\n"
              "SEND <code>-</code> FOR DEFAULT.")


@state("ap_tgtitle")
async def st_ap_tgtitle(update, context):
    msg = update.effective_message
    cid, txt = context.user_data.get("ap_cid"), (msg.text or "").strip()
    if not txt or cid is None or len(txt) > 200:
        await msg.reply_text("⚠️ SEND THE TITLE AS TEXT (MAX 200 CHARS).", reply_markup=K.cancel())
        return
    await db.ap_set(cid, tg_title="" if txt == "-" else txt)
    context.user_data.pop("state", None)
    await _saved(msg, cid, "✅ TITLE SAVED.")


@action("appno")
async def a_appno(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_postno",
              f"🔢 <b>POST NUMBER</b>\n\nLAST NUMBER USED: <b>{ch.get('post_no', 0)}</b>\n"
              "SEND THE NUMBER YOUR CHANNEL IS AT NOW (<code>50</code> → NEXT POST IS 51).\n"
              "⚠️ DON'T SET IT LOWER THAN THE REAL LAST NUMBER.")


@state("ap_postno")
async def st_ap_postno(update, context):
    msg = update.effective_message
    cid, txt = context.user_data.get("ap_cid"), (msg.text or "").strip()
    if cid is None or not txt.isdigit() or int(txt) > 10_000_000:
        await msg.reply_text("⚠️ SEND A WHOLE NUMBER, E.G. <code>50</code>.", reply_markup=K.cancel())
        return
    await db.ap_set(cid, post_no=int(txt))
    context.user_data.pop("state", None)
    await _saved(msg, cid, f"✅ DONE. NEXT POST NUMBER: <b>{int(txt) + 1}</b>.")


@action("apgap")
async def a_apgap(update, context, args):
    cid = int(args[0])
    ch = await db.ap_get_channel(cid) or {}
    gap, min_h = BT.settings_of(ch)
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_gap",
              f"📆 <b>SPACING</b> ({TYPES['batch']})\n\n"
              f"NOW: <b>{gap}</b> DAYS (+0-{BT.GAP_JITTER_DAYS}) PER FOLDER · <b>{min_h:g}</b> HOURS BETWEEN POSTS.\n\n"
              "SEND TWO NUMBERS:\n<code>30</code> DAYS\n<code>3</code> HOURS")


@state("ap_gap")
async def st_ap_gap(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    try:
        a, b = [float(x) for x in (msg.text or "").split()[:2]]
        if cid is None or not (1 <= a <= 365) or not (0 <= b <= 240):
            raise ValueError
    except ValueError:
        await msg.reply_text("⚠️ TWO NUMBERS: DAYS (1-365) AND HOURS (0-240).", reply_markup=K.cancel())
        return
    await db.ap_set(cid, gap_days=int(a), min_hours=b)
    context.user_data.pop("state", None)
    await _saved(msg, cid, f"✅ SAVED: {int(a)} DAYS · {b:g} HOURS.")


# ===================================================================== timings
async def show_timings(update, cid: int, note: str = ""):
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return
    rows = []
    for s in sorted(ch.get("slots", []), key=lambda s: s["t"]):
        k = s["t"].replace(":", "")       # ":" is the callback separator
        rows.append([U(f"🕘 {s['t']} · {s['n']} POST{'S' if s['n'] != 1 else ''}", "adm:noop"), U("❌ Remove", f"adm:apsd:{cid}:{k}")])
        rows.append([U("➖ Less", f"adm:apsn:{cid}:{k}:m"), U("➕ More", f"adm:apsn:{cid}:{k}:p")])
    rows.append([U("➕ Add Time", f"adm:apsadd:{cid}")])
    rows.append([U("🔙 Back", f"adm:apc:{cid}")])
    await show(update,
               f"{note}⏰ <b>TIMINGS</b> — {html.escape(ch['title'])}\n\nSET POST TIMES (IST).",
               M(rows))


@action("aptm")
async def a_aptm(update, context, args):
    await show_timings(update, int(args[0]))


def _hhmm(k: str) -> str:
    return f"{k[:2]}:{k[2:]}"


@action("apsn")
async def a_apsn(update, context, args):
    cid, t, d = int(args[0]), _hhmm(args[1]), args[2]
    ch = await db.ap_get_channel(cid)
    slots = list((ch or {}).get("slots", []))
    for s in slots:
        if s["t"] == t:
            s["n"] = max(1, min(AP.MAX_PER_SLOT, s["n"] + (1 if d == "p" else -1)))
    await db.ap_set(cid, slots=slots)
    await show_timings(update, cid)


@action("apsd")
async def a_apsd(update, context, args):
    cid, t = int(args[0]), _hhmm(args[1])
    ch = await db.ap_get_channel(cid)
    await db.ap_set(cid, slots=[s for s in (ch or {}).get("slots", []) if s["t"] != t])
    await show_timings(update, cid, "✅ TIME REMOVED.\n\n")


@action("apsadd")
async def a_apsadd(update, context, args):
    context.user_data["ap_cid"] = int(args[0])
    await ask(update, context, "ap_slot",
              "➕ <b>ADD TIME</b>\n\nSEND <code>HH:MM POSTS</code> (IST, 24H), ONE PER LINE:\n"
              "<code>09:00 2</code>\n<code>14:30 1</code>\n\n"
              f"POSTS IS OPTIONAL (DEFAULT 1, MAX {AP.MAX_PER_SLOT}).")


@state("ap_slot")
async def st_ap_slot(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    try:
        new = AP.parse_slots(msg.text or "")
    except ValueError as e:
        await msg.reply_text(f"⚠️ {html.escape(str(e))}\nEXAMPLE: <code>09:00 2</code>", reply_markup=K.cancel())
        return
    ch = await db.ap_get_channel(cid)
    if not ch:
        context.user_data.pop("state", None)
        return
    merged = {s["t"]: s["n"] for s in ch.get("slots", [])}
    merged.update({s["t"]: s["n"] for s in new})
    await db.ap_set(cid, slots=[{"t": t, "n": n} for t, n in sorted(merged.items())])
    context.user_data.pop("state", None)
    await msg.reply_text("✅ TIMINGS SAVED.", reply_markup=K.back(f"aptm:{cid}"))


# ===================================================================== all posts
@action("apall")
async def a_apall(update, context, args):
    cid, page = int(args[0]), (int(args[1]) if len(args) > 1 else 0)
    total, posted = await db.ap_pool_counts(cid)         # in a share group: the whole pool
    posts = await db.ap_pool_list(cid, page * PAGE, PAGE)
    icon = {"pair": "💎", "batch": "👑"}
    rows = [[nm(f"{'✅' if p['posted'] else '⏳'}{'' if p['chan'] == cid else '🔗'} #{p['seq']} {p['title'][:22]} · {icon.get(p.get('ptype'), '🔥')}",
               f"adm:app:{p['_id']}")]
            for p in posts]
    rows.append(pager(page, -(-total // PAGE), f"adm:apall:{cid}"))
    rows.append([U("🔙 Back", f"adm:apc:{cid}")])
    await show(update,
               f"📚 <b>ALL POSTS ({total})</b>\n✅ {posted} · ⏳ {total - posted}\n\n"
               + ("TAP A POST TO OPEN IT." if total else "NO POSTS YET."),
               M(rows))


async def show_post(update, bot, token: str, note: str = ""):
    p = await db.ap_get_post(token)
    if not p:
        await show(update, "⚠️ POST NOT FOUND.", K.back("ap"))
        return
    if p.get("ptype") == "pair":
        links = (f"🖼 PREVIEW (FREE): <code>{share_link(bot.username, token, p['chan'])}</code>\n"
                 f"🎬 VIDEO (AD): <code>{share_link(bot.username, p['vtoken'], p['chan'])}</code>")
    elif p.get("ptype") == "batch":
        links = (f"🖼 PREVIEW: {p.get('tg_url') or '—'}\n"
                 + (f"🎬 VIDEOS: <code>{share_link(bot.username, p['vtoken'], p['chan'])}</code>\n" if p.get("vtoken") else "")
                 + f"📂 FOLDER: {html.escape(p.get('batch_name') or '')}"
                 + (f"\n🔢 POSTED AS #{p['posted_no']}" if p.get("posted_no") else "")
                 + (f"\n🕓 NEXT POSSIBLE: IN {max(1, int((p['not_before'] - time.time()) // 86400))} D"
                    if not p["posted"] and float(p.get("not_before") or 0) > time.time() else ""))
    else:
        links = f"🔗 <code>{share_link(bot.username, token, p['chan'])}</code>"
    ads_n, cost = db.chan_opts(await db.ap_get_channel(p["chan"]))
    opts = f"\n\n📺 Ads: {ads_n} · 👤 Limit: {cost} (channel setting)"
    await show(update,
               f"{note}📝 <b>#{p['seq']}</b> · {'✅ POSTED' if p['posted'] else '⏳ PENDING'} · "
               f"{TYPES.get(p.get('ptype') or 'classic', TYPES['classic'])}\n"
               f"📁 FILES: {p['n_files']}\n\n{html.escape(p['title'])}\n\n{links}{opts}",
               M([[U("📤 Post Now", f"adm:appnow:{token}")],
                  [U("🗑 Delete", f"adm:apdel:{token}:0"), U("🗑 Delete + Link", f"adm:apdel:{token}:1")],
                  [U("🔙 Back", f"adm:apall:{p['chan']}:0")]]))


@action("app")
async def a_app(update, context, args):
    await show_post(update, context.bot, args[0])


@action("appnow")
async def a_appnow(update, context, args):
    p = await db.ap_get_post(args[0])
    if not p:
        await show(update, "⚠️ POST NOT FOUND.", K.back("ap"))
        return
    err = await AP.send_post(context.bot, p["chan"], p)
    await show_post(update, context.bot, args[0], "✅ POSTED.\n\n" if not err else f"⚠️ <code>{html.escape(err)}</code>\n\n")


@action("apdel")
async def a_apdel(update, context, args):
    p = await db.ap_get_post(args[0])
    with_link = len(args) > 1 and args[1] == "1"
    ids = await db.purge_post(args[0], with_link)          # with_link: the post's links are erased from MongoDB too
    await drop_channel_msgs(context.bot, ids)              # thumbnail / file copies in the Database Channel
    await show(update,
               "🗑 <b>POST AND LINK DELETED</b>\n\n" + hl("REMOVED FROM THE DATABASE FOR GOOD.") if with_link
               else "🗑 POST DELETED. ITS LINK STILL WORKS.",
               K.back(f"apall:{p['chan']}:0" if p else "ap"))


@action("apwipe")
async def a_apwipe(update, context, args):
    cid = int(args[0])
    total, posted = await db.ap_counts(cid)
    await show(update,
               f"🧹 <b>WIPE POSTS</b>\n\n📚 {total} · ✅ {posted} · ⏳ {total - posted}\n\n"
               "POSTS ONLY: OLD LINKS KEEP WORKING.\n" + hl("POSTS + LINKS: LINKS ARE ERASED FROM THE DATABASE TOO."),
               M([[U("🧹 Wipe All", f"adm:apwipey:{cid}:a0"), U("🧹 Wipe All + Links", f"adm:apwipey:{cid}:a1")],
                  [U("✅ Wipe Posted Only", f"adm:apwipey:{cid}:p0")],
                  [U("🔙 Back", f"adm:apc:{cid}")]]))


@action("apwipey")
async def a_apwipey(update, context, args):
    cid, mode = int(args[0]), args[1]
    n, ids = await db.ap_wipe(cid, only_posted=mode[0] == "p", links=mode[1] == "1")
    await drop_channel_msgs(context.bot, ids)
    await show_channel(update, cid, f"🧹 {n} POST(S) DELETED.\n\n")


# ===================================================================== move to a new channel
@action("apmove")
async def a_apmove(update, context, args):
    """Old channel suspended? Shift ALL its posts + settings to another channel."""
    cid = int(args[0])
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return
    total, posted = await db.ap_counts(cid)
    context.user_data["mv_from"] = cid
    await ask_chat(update, context, "ap_move",
                   f"🚚 <b>MOVE ▸ {html.escape(ch['title'])}</b>\n\n📚 {total} POSTS · ✅ {posted} · ⏳ {total - posted}\n"
                   "POSTS, QUEUE, TIMINGS, CAPTION, BUTTON, THUMBNAIL, ADS, LIMIT, FORCE-SUB, SHARE GROUP AND OWN BOT "
                   "ALL MOVE TO THE NEW CHANNEL.\n\nWHICH CHANNEL SHOULD TAKE OVER?",
                   channel=True, group=True)


@state("ap_move")
async def st_ap_move(update, context):
    old = context.user_data.get("mv_from")
    chat = await resolve_channel(update, context, need_post=True)
    if not chat or old is None:
        return
    if chat.id == old:
        await update.effective_message.reply_text("⚠️ THAT IS THE SAME CHANNEL. PICK ANOTHER ONE.", reply_markup=K.cancel())
        context.user_data["state"] = "ap_move"
        return
    tgt = await db.ap_get_channel(chat.id)
    if tgt and tgt.get("moved_from") != old and (tgt.get("group") or (await db.ap_counts(chat.id))[0]):
        await update.effective_message.reply_text(
            "⚠️ THAT CHANNEL ALREADY HAS POSTS / A SHARE GROUP. PICK AN EMPTY OR NEW CHANNEL.", reply_markup=K.cancel())
        context.user_data["state"] = "ap_move"
        return
    context.user_data.pop("state", None)
    old_ch = await db.ap_get_channel(old) or {}
    total, posted = await db.ap_counts(old)
    await update.effective_message.reply_text(
        f"🚚 <b>CONFIRM MOVE</b>\n\n📺 <b>{html.escape(old_ch.get('title', str(old)))}</b>  ➜  "
        f"<b>{html.escape(chat.title or str(chat.id))}</b>\n📚 {total} POSTS · ✅ {posted} · ⏳ {total - posted}\n\n"
        "NOTHING IS POSTED AGAIN. THE OLD CHANNEL IS REMOVED FROM THE AUTOPOSTER AFTER THE MOVE.",
        parse_mode=ParseMode.HTML,
        reply_markup=M([[U("✅ Move Now", f"adm:apmoveyes:{old}:{chat.id}"), U("❌ Cancel", f"adm:apc:{old}")]]))


@action("apmoveyes")
async def a_apmoveyes(update, context, args):
    old, new = int(args[0]), int(args[1])
    context.user_data.pop("mv_from", None)
    try:
        title = (await context.bot.get_chat(new)).title or str(new)
    except TelegramError:
        title = str(new)
    old_ch = await db.ap_get_channel(old) or {}
    st, why = await db.ap_move_channel(old, new, title)
    if why:
        msg = {"missing": "THE OLD CHANNEL IS ALREADY GONE.", "same": "SAME CHANNEL.",
               "busy": "THAT CHANNEL ALREADY HAS POSTS / A SHARE GROUP."}.get(why, why)
        await show(update, f"⚠️ <b>MOVE FAILED</b>\n\n{msg}", K.back("ap"))
        return
    note = ""
    tok = db.chan_bot(old_ch).get("token")
    if tok:                                            # own bot: stop it for the old id, start it for the new one
        try:
            await CB.runtime.stop(old)
            await CB.runtime.start(new, tok)
        except Exception as e:
            CB.runtime.errors[new] = str(e)[:200]
            note = f"⚠️ OWN BOT NOT STARTED: <code>{html.escape(str(e)[:150])}</code>\n"
    await show_channel(update, new,
                       f"✅ <b>MOVED</b> · {st['posts']} POSTS · {st['links']} LINKS · {st['users']} BOT USERS\n{note}\n")


# ===================================================================== create post
@action("apnew")
async def a_apnew(update, context, args):
    cid = int(args[0])
    if not S.get("db_channel"):
        await show(update, "⚠️ SET THE DATABASE CHANNEL FIRST.", M([[U("📡 DB Channel", "adm:dbch")], [U("🔙 Back", f"adm:apc:{cid}")]]))
        return
    ch = await db.ap_get_channel(cid) or {}
    t = ch.get("ptype") or "classic"
    if t == "batch":
        waiting = await ZV.waiting_count(cid)
        busy = await ZV.preparing_count(cid)
        how = ("📦 ZIP — SEND ZIPS (FOLDERS WITH IMAGES + VIDEOS). IMAGES → imgbb (ORIGINAL QUALITY) → TELEGRAPH, "
               "VIDEOS → ONE LINK PER FOLDER. THEN YOU CHOOSE THE THUMBNAILS.\n"
               "🔢 RANGE — FIRST + LAST MESSAGE LINK OF A SOURCE CHANNEL (FOLDERS END WITH A TEXT WITH “UPLOADED”)."
               + (f"\n\n🖼 WAITING FOR THUMBNAIL: {waiting} FOLDER(S)" if waiting else "")
               + (f"\n⚙️ PREPARING LINKS: {busy} FOLDER(S)" if busy else "")
               + ("" if BT.enabled() else "\n\n⚠️ ADD AN IMGBB KEY FIRST (CAPTION → IMGBB KEYS)."))
        kb = M([[U("📦 ZIP Upload", f"adm:zvnew:{cid}"), U("🔢 Range", f"adm:aprange:{cid}")],
                [U(f"🖼 Thumbnails ({waiting})", f"adm:zvthumb:{cid}")],
                [U("🔙 Back", f"adm:apc:{cid}")]])
    else:
        if t == "pair":
            how = ("SEND IMAGE, VIDEO, IMAGE, VIDEO… IN ORDER.\nEACH PAIR = 1 POST."
                   + ("" if ch.get("fthumb") else "\n\n⚠️ SET THE FIXED THUMBNAIL FIRST."))
        else:
            how = "CAPTIONED FILE = THUMBNAIL.\nFILES BELOW IT = POST FILES."
        kb = M([[U("🔢 Range", f"adm:aprange:{cid}"), U("📥 Send Files", f"adm:apcollect:{cid}")],
                [U("🔙 Back", f"adm:apc:{cid}")]])
    await show(update, f"➕ <b>CREATE POST</b> — {_type(ch)}\n\n{how}", kb)


# ---- (a) range mode: the bot reads the source channel by message id
def parse_post_ref(msg):
    """(chat, message_id) from a forwarded channel post or a t.me link, else None."""
    origin = msg.forward_origin
    if origin is not None:
        chat, mid = getattr(origin, "chat", None), getattr(origin, "message_id", None)
        return (chat.id, mid) if chat is not None and mid else None
    if msg.text:
        m = re.search(r"t\.me/c/(\d+)/(?:\d+/)?(\d+)", msg.text)
        if m:
            return int("-100" + m.group(1)), int(m.group(2))
        m = re.search(r"t\.me/([A-Za-z]\w{3,})/(\d+)", msg.text)
        if m:
            return "@" + m.group(1), int(m.group(2))
    return None


@action("aprange")
async def a_aprange(update, context, args):
    cid = int(args[0])
    if not mtproto.ready:
        await show(update,
                   "⚠️ RANGE NEEDS THE MTPROTO SESSION (API_ID, API_HASH).\n"
                   f"STATUS: <code>{html.escape(mtproto.error or 'not running')}</code>\n\n"
                   "USE <b>SEND FILES</b> INSTEAD.",
                   K.back(f"apnew:{cid}"))
        return
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_first",
              "🔢 <b>RANGE</b>\n\nTHE BOT MUST BE A MEMBER / ADMIN OF THE SOURCE CHANNEL.\n\n"
              "STEP 1/2: FORWARD THE <b>FIRST</b> MESSAGE (OR SEND ITS LINK).")


@state("ap_first")
async def st_ap_first(update, context):
    msg = update.effective_message
    ref = parse_post_ref(msg)
    if not ref:
        await msg.reply_text("⚠️ FORWARD A POST OR SEND A LINK (<code>t.me/c/123/45</code>).", reply_markup=K.cancel())
        return
    context.user_data["ap_src"] = ref
    context.user_data["state"] = "ap_last"
    await msg.reply_text("STEP 2/2: FORWARD THE <b>LAST</b> MESSAGE (OR SEND ITS LINK).", reply_markup=K.cancel())


@state("ap_last")
async def st_ap_last(update, context):
    msg = update.effective_message
    ref, first = parse_post_ref(msg), context.user_data.get("ap_src")
    if not ref or not first:
        await msg.reply_text("⚠️ FORWARD THE LAST POST OR SEND ITS LINK.", reply_markup=K.cancel())
        return
    same = type(ref[0]) is not type(first[0]) or str(ref[0]).lower() == str(first[0]).lower()
    if not same or ref[1] < first[1] or ref[1] - first[1] + 1 > MAX_RANGE:
        await msg.reply_text(f"⚠️ SAME CHANNEL, AFTER THE FIRST POST (MAX {MAX_RANGE} MESSAGES).", reply_markup=K.cancel())
        return
    cid = context.user_data.get("ap_cid")
    src, a, b = first[0], first[1], ref[1]
    for k in ("state", "ap_src", "ap_cid"):
        context.user_data.pop(k, None)
    status = await msg.reply_text("⏳ READING THE SOURCE CHANNEL…")
    if ((await db.ap_get_channel(cid)) or {}).get("ptype") == "batch":
        if not BT.enabled():
            await status.edit_text("⚠️ ADD AN IMGBB KEY FIRST (CAPTION → IMGBB KEYS).", reply_markup=K.back(f"apc:{cid}"))
            return
        job = _run_range_batch(context.bot, src, a, b, cid, update.effective_user.id, status)
    else:
        job = _run_range(context.bot, src, a, b, cid, update.effective_user.id, status)
    AP.spawn(_job(job, context.bot, msg.chat_id))


async def _read_range(bot, status, src, first: int, last: int, convert) -> list:
    """Read messages first..last of the source channel (200 at a time) and keep what `convert` accepts."""
    client = mtproto.client
    ids = list(range(first, last + 1))
    out = []
    for i in range(0, len(ids), 200):
        for m in await client.get_messages(src, ids[i:i + 200]):
            it = convert(m)
            if it:
                out.append(it)
        try:
            await bot.edit_message_text(f"⏳ READING THE SOURCE CHANNEL… {min(i + 200, len(ids))}/{len(ids)}",
                                        chat_id=status.chat_id, message_id=status.message_id)
        except Exception:
            pass
    return out


async def _run_range(bot, src, first: int, last: int, cid: int, by: int, status):
    items = await _read_range(bot, status, src, first, last, AP.item_from_pyro)
    if not items:
        await bot.edit_message_text("⚠️ NO FILES FOUND IN THAT RANGE. IS THE BOT A MEMBER OF THE SOURCE CHANNEL?",
                                    chat_id=status.chat_id, message_id=status.message_id,
                                    reply_markup=K.back(f"apc:{cid}"))
        return
    await AP.create_posts(bot, items, cid, by, status.chat_id, status.message_id)


async def _run_range_batch(bot, src, first: int, last: int, cid: int, by: int, status):
    """Vault Pack: read the range, find the folders ("... Uploaded ✅" texts) and queue them as resumable jobs."""
    entries = await _read_range(bot, status, src, first, last, BT.item_or_marker)
    folders, left = BT.scan_folders(entries)
    plans = [BT.plan_folder(f["items"]) for f in folders]
    usable = [p for p in plans if p[0]]
    n_posts = sum(max(1, len(p[2])) for p in usable)
    plain = sum(1 for p in usable if not p[2])
    fixed_ok = bool((await db.ap_get_channel(cid) or {}).get("fthumb"))
    queued = await BT.queue_folders(cid, folders, by)
    no_photo = len(folders) - queued
    if not queued:
        text = ("⚠️ NO FOLDER FOUND. A FOLDER NEEDS A PHOTO AND A TEXT WITH “UPLOADED” BELOW ITS FILES."
                if not folders else "⚠️ THE FOLDERS HAD NO PHOTOS. NOTHING TO PREPARE.")
    else:
        text = (f"✅ <b>{queued}</b> FOLDER(S) QUEUED → <b>{n_posts}</b> POST(S).\n"
                "THEY APPEAR IN 📚 ALL POSTS AS THE BOT PREPARES THEM.")
    if plain:
        text += (f"\n🖼 {plain} FOLDER(S) USE THE FIXED THUMBNAIL"
                 + ("." if fixed_ok else " ⚠️ NOT SET YET (CAPTION → THUMBNAIL)."))
    if no_photo and queued:
        text += f"\n⏭ SKIPPED (NO PHOTO): {no_photo}"
    if left:
        text += f"\n⏭ IGNORED (AFTER THE LAST “UPLOADED”): {left}"
    await bot.edit_message_text(text, chat_id=status.chat_id, message_id=status.message_id,
                                reply_markup=K.back(f"apc:{cid}"))


# ---- (b) collect mode: the admin sends / forwards the files to the bot
def _collect_text(n: int) -> str:
    return styled(f"📥 <b>COLLECTING FILES</b>\n\n{n} FILE(S) RECEIVED.\nSEND THEM IN ORDER, THEN TAP DONE.")


def _collect_kb():
    return M([[U("✅ Done", "adm:apdone"), U("❌ Cancel", "adm:cancel")]])


@action("apcollect")
async def a_apcollect(update, context, args):
    q = update.callback_query
    context.user_data.update(state="ap_collect", ap_cid=int(args[0]), ap_items=[],
                             ap_status=(q.message.chat_id, q.message.message_id), ap_ts=0.0)
    await show(update, _collect_text(0), _collect_kb())


@state("ap_collect")
async def st_ap_collect(update, context):
    msg = update.effective_message
    kind, name = media_info(msg)
    if not kind:
        await msg.reply_text("📎 SEND FILES ONLY, OR TAP <b>DONE</b>.", reply_markup=_collect_kb())
        return
    items = context.user_data.setdefault("ap_items", [])
    items.append(AP.item_from_ptb(msg, kind, name))
    if time.time() - context.user_data.get("ap_ts", 0) > 2.5 and context.user_data.get("ap_status"):
        context.user_data["ap_ts"] = time.time()
        chat_id, mid = context.user_data["ap_status"]
        try:
            await context.bot.edit_message_text(_collect_text(len(items)), chat_id=chat_id, message_id=mid,
                                                reply_markup=_collect_kb())
        except Exception:
            pass


@action("apdone")
async def a_apdone(update, context, args):
    ud = context.user_data
    items, cid = ud.get("ap_items") or [], ud.get("ap_cid")
    if not items or cid is None:
        if cid is not None:
            ud["state"] = "ap_collect"       # the router cleared it; keep collecting
        await show(update, "⚠️ SEND AT LEAST ONE FILE FIRST.\n\n" + _collect_text(0), _collect_kb())
        return
    for k in ("state", "ap_items", "ap_cid", "ap_status", "ap_ts"):
        ud.pop(k, None)
    status = await update.effective_chat.send_message(f"⏳ STARTING… {len(items)} FILE(S)")
    AP.spawn(_job(AP.create_posts(context.bot, items, cid, update.effective_user.id,
                                  status.chat_id, status.message_id),
                  context.bot, status.chat_id))


# ===================================================================== OWN BOT of a channel (token + Monetag zone + postback)
# Owner only (it routes money). No token = the channel uses the main bot, exactly as before.
def _usd(x) -> str:
    return f"${float(x or 0):,.2f}"


async def _chbot_ctx(update, cid: int):
    ch = await db.ap_get_channel(cid)
    if not ch:
        await _gone(update)
        return None, {}
    return ch, db.chan_bot(ch)


async def show_chbot(update, context, cid: int, msg: str = ""):
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    main = context.bot.username
    if not b.get("token"):
        await show(update,
                   _note(msg) + head("🤖", "Own Bot", "", of=ch["title"]) + "\n"
                   f"BOT ▸ <b>NOT CONNECTED</b> — THIS CHANNEL USES THE MAIN BOT <b>@{esc(main)}</b>\n\n"
                   "CONNECT A BOT TO MAKE IT THE BOT OF THIS CHANNEL: EVERY POST (OLD AND NEW) OPENS IT, "
                   "AND IT GETS ITS OWN MONETAG ZONE ID / POSTBACK URL, TADS WIDGET ID, ADSUN BLOCK ID AND ADEXIUM WID.\n"
                   "ADD IT AS ADMIN IN THE DATABASE CHANNEL AFTERWARDS.",
                   kb([[U("🔑 Connect Bot", f"adm:apbtok:{cid}")]], U("🔙 Back", f"adm:apc:{cid}")))
        return
    running = CB.runtime.running(cid)
    ok, why = await CB.runtime.db_access(cid) if running else (False, "")
    zone = ads._zone_ok(b.get("zone"))
    since = await db.bot_stat_sum(cid, 1)
    d30 = await db.bot_stat_sum(cid, 30)
    lines = [
        f"BOT ▸ <b>@{esc(b.get('username'))}</b> · " + ("<b>RUNNING</b>" if running else "<b>NOT RUNNING</b> (MAIN BOT IS USED)"),
        (f"⚠️ {esc(CB.runtime.errors.get(cid) or 'START FAILED')}" if not running else
         ("DB CHANNEL ACCESS ▸ <b>OK ✅</b>" if ok else f"⚠️ {esc(why)}")),
        f"ZONE ID ▸ <b>{zone}</b>" if zone else f"ZONE ID ▸ <b>NOT SET</b> (MAIN ZONE <b>{ads.zone() or 'NOT SET'}</b> IS USED)",
        f"SERVER VERIFY ▸ <b>{onoff(b.get('verify', True) is not False)}</b>" + ("" if zone else " (MAIN SETTING)"),
        (f"TADS WIDGET ▸ <b>{ads._widget_ok(b.get('tads'))}</b>" if ads._widget_ok(b.get("tads"))
         else f"TADS WIDGET ▸ <b>NOT SET</b> (MAIN WIDGET <b>{ads.tads_widget() or 'NOT SET'}</b> IS USED)"),
        (f"ADSUN BLOCK ▸ <b>{ads._block_ok(b.get('adsun'))}</b>" if ads._block_ok(b.get("adsun"))
         else f"ADSUN BLOCK ▸ <b>NOT SET</b> (MAIN BLOCK <b>{ads.adsun_block() or 'NOT SET'}</b> IS USED)"),
        (f"ADEXIUM WID ▸ <b>{esc(ads._wid_ok(b.get('adexium')))}</b>" if ads._wid_ok(b.get("adexium"))
         else f"ADEXIUM WID ▸ <b>NOT SET</b> (MAIN WID <b>{esc(ads.adexium_wid()) or 'NOT SET'}</b> IS USED)"),
        f"LAST POSTBACK ▸ <b>{ago(b.get('last_pb'))}</b>",
        f"USERS ▸ <b>{await db.bot_user_count(cid)}</b> · VIEWS 30D ▸ <b>{int(d30.get('views', 0))}</b>",
        f"EARNED ▸ TODAY <b>{_usd(since.get('rev'))}</b> · 30D <b>{_usd(d30.get('rev'))}</b>",
    ]
    if zone and not b.get("last_pb") and b.get("verify", True) is not False:
        lines.append("⚠️ NO POSTBACK YET. PASTE THE POSTBACK URL IN MONETAG (📡 POSTBACK URL).")
    if not ads.mini_app_ready():
        lines.append("⚠️ BASE_URL MUST BE A PUBLIC HTTPS URL.")
    await show(update,
               _note(msg) + head("🤖", "Own Bot", "", of=ch["title"]) + "\n" + "\n".join(lines),
               kb(grid([("🔑 Change Token", f"adm:apbtok:{cid}"), ("✏️ Zone ID", f"adm:apbzone:{cid}"),
                        ("📡 Postback URL", f"adm:apbpb:{cid}"), ("🔗 SDK URL", f"adm:apbsdk:{cid}"),
                        (f"🛰 Verify: {onoff(b.get('verify', True) is not False)}", f"adm:apbver:{cid}"),
                        ("🎯 TADS Widget", f"adm:apbtads:{cid}"), ("☀️ Adsun Block", f"adm:apbadsun:{cid}"),
                        ("🟣 Adexium WID", f"adm:apbadex:{cid}"),
                        ("📈 Ad Stats", f"adm:apbstat:{cid}"),
                        ("🔄 Refresh", f"adm:apbot:{cid}"), ("🔌 Disconnect", f"adm:apbdis:{cid}")]),
                  U("🔙 Back", f"adm:apc:{cid}")))


@action("apbots")
@owner_only
async def a_apbots(update, context, args):
    """Overview: every channel with its bot."""
    rows = []
    for c in await db.ap_list_channels():
        b = db.chan_bot(c)
        tag = (f"🤖 @{b['username']}" if CB.runtime.running(c["_id"]) else f"⚠️ @{b.get('username') or '?'}") if b.get("token") else "MAIN BOT"
        rows.append([nm(f"📺 {c['title'][:22]} · {tag}", f"adm:apbot:{c['_id']}")])
    rows.append([U("🔙 Back", "adm:ap")])
    await show(update,
               head("🤖", "Channel Bots", "EACH CHANNEL CAN HAVE ITS OWN BOT, MONETAG ZONE, TADS WIDGET, ADSUN BLOCK AND ADEXIUM WID. "
                                          "A CHANNEL WITHOUT A BOT USES THE MAIN BOT.\n\nTAP A CHANNEL TO MANAGE ITS BOT."
                    if len(rows) > 1 else "NO CHANNEL ADDED YET."),
               M(rows))


@action("apbot")
@owner_only
async def a_apbot(update, context, args):
    context.user_data.pop("state", None)
    await show_chbot(update, context, int(args[0]))


@action("apbtok")
@owner_only
async def a_apbtok(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_bottoken",
              head("🔑", "Bot Token", "", of=ch["title"]) + "\n"
              "1. OPEN @BOTFATHER -> /newbot (A NEW BOT JUST FOR THIS CHANNEL).\n"
              "2. SEND ME ITS TOKEN HERE.\n"
              "3. ADD THAT BOT AS ADMIN IN THE DATABASE CHANNEL (IT SENDS THE FILES FROM THERE).\n\n"
              "<i>I DELETE YOUR MESSAGE RIGHT AFTER READING THE TOKEN.</i>")


@state("ap_bottoken")
async def st_ap_bottoken(update, context):
    msg = update.effective_message
    if not is_owner(update.effective_user.id):
        return
    cid = context.user_data.get("ap_cid")
    token = (msg.text or "").strip()
    try:
        if cid is None or not token:
            await msg.reply_text("⚠️ SEND THE BOT TOKEN AS TEXT.", reply_markup=K.cancel())
            return
        wait = await msg.reply_text("⏳ CONNECTING…")
        try:
            name = await CB.runtime.connect(cid, token)
        except ValueError as e:
            await wait.edit_text(f"⚠️ {esc(str(e)).upper()}.", parse_mode=ParseMode.HTML, reply_markup=K.cancel())
            return
        except Exception as e:
            await wait.edit_text(f"⚠️ <b>TOKEN NOT ACCEPTED</b>\n\n<code>{esc(e)}</code>", parse_mode=ParseMode.HTML,
                                 reply_markup=K.cancel())
            return
        context.user_data.pop("state", None)
        ch = await db.ap_get_channel(cid) or {}
        ok, why = await CB.runtime.db_access(cid)
        await wait.edit_text(
            styled(head("✅", "Bot Connected", f"@{esc(name)} NOW OPENS EVERY POST OF <b>{esc(ch.get('title'))}</b>.\n"
                        + ("" if ok else hl(f"⚠️ {why}. WITHOUT THIS ITS USERS GET NO FILES.")) +
                        "\nNEXT: ✏️ ZONE ID, THEN 📡 POSTBACK URL.")),
            parse_mode=ParseMode.HTML, reply_markup=K.back(f"apbot:{cid}"))
    finally:
        try:
            await msg.delete()                          # never leave the token in the chat
        except TelegramError:
            pass


@action("apbzone")
@owner_only
async def a_apbzone(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    if not b.get("token"):
        await show_chbot(update, context, cid, "⚠️ CONNECT THE BOT FIRST.")
        return
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_botzone",
              head("✏️", "Zone ID", f"NOW ▸ <code>{ads._zone_ok(b.get('zone')) or 'NOT SET'}</code>\n\n"
                                    "SEND THE MONETAG <b>SDK ZONE ID</b> OF THIS BOT (DIGITS ONLY).\n"
                                    f"SEND <code>-</code> TO USE THE MAIN ZONE (<code>{ads.zone() or 'NOT SET'}</code>).", of=ch["title"]))


@state("ap_botzone")
async def st_ap_botzone(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    z = (msg.text or "").strip()
    if not is_owner(update.effective_user.id) or cid is None:
        return
    if z != "-" and not re.fullmatch(r"\d{3,14}", z):
        await msg.reply_text("⚠️ SEND THE ZONE ID AS DIGITS ONLY (OR <code>-</code>).", reply_markup=K.cancel())
        return
    await db.ap_set_bot(cid, zone="" if z == "-" else z)
    context.user_data.pop("state", None)
    await msg.reply_text(styled("✅ ZONE ID SAVED." if z != "-" else "✅ THIS BOT NOW USES THE MAIN ZONE."),
                         reply_markup=K.back(f"apbot:{cid}"))


@action("apbtads")
@owner_only
async def a_apbtads(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    if not b.get("token"):
        await show_chbot(update, context, cid, "⚠️ CONNECT THE BOT FIRST.")
        return
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_btads",
              head("🎯", "TADS Widget ID", f"NOW ▸ <code>{ads._widget_ok(b.get('tads')) or 'NOT SET'}</code>\n\n"
                                           "SEND THE TADS <b>WIDGET ID</b> OF THIS BOT (FULLSCREEN WIDGET).\n"
                                           f"SEND <code>-</code> TO USE THE MAIN WIDGET (<code>{ads.tads_widget() or 'NOT SET'}</code>).\n"
                                           "THE WEBHOOK URL IS THE MAIN ONE (MONETIZATION ▸ ADS ▸ 🎯 TADS ▸ WEBHOOK URL).",
                   of=ch["title"]))


@state("ap_btads")
async def st_ap_btads(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    w = (msg.text or "").strip()
    if not is_owner(update.effective_user.id) or cid is None:
        return
    if w != "-" and not ads._widget_ok(w):
        await msg.reply_text("⚠️ SEND THE WIDGET ID (LETTERS / DIGITS ONLY) OR <code>-</code>.", reply_markup=K.cancel())
        return
    await db.ap_set_bot(cid, tads="" if w == "-" else w)
    context.user_data.pop("state", None)
    await msg.reply_text(styled("✅ TADS WIDGET ID SAVED." if w != "-" else "✅ THIS BOT NOW USES THE MAIN TADS WIDGET."),
                         reply_markup=K.back(f"apbot:{cid}"))


@action("apbadsun")
@owner_only
async def a_apbadsun(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    if not b.get("token"):
        await show_chbot(update, context, cid, "⚠️ CONNECT THE BOT FIRST.")
        return
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_badsun",
              head("☀️", "Adsun Block ID", f"NOW ▸ <code>{ads._block_ok(b.get('adsun')) or 'NOT SET'}</code>\n\n"
                                           "SEND THE ADSUN <b>REWARD BLOCK ID</b> OF THIS BOT (NUMBER, E.G. <code>50001</code>).\n"
                                           f"SEND <code>-</code> TO USE THE MAIN BLOCK (<code>{ads.adsun_block() or 'NOT SET'}</code>).\n"
                                           "THE REWARD URL IS THE MAIN ONE (MONETIZATION ▸ ADS ▸ ☀️ ADSUN ▸ REWARD URL): "
                                           "PASTE IT IN THIS BLOCK TOO.",
                   of=ch["title"]))


@state("ap_badsun")
async def st_ap_badsun(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    w = (msg.text or "").strip()
    if not is_owner(update.effective_user.id) or cid is None:
        return
    if w != "-" and not ads._block_ok(w):
        await msg.reply_text("⚠️ SEND THE BLOCK ID (LETTERS / DIGITS ONLY) OR <code>-</code>.", reply_markup=K.cancel())
        return
    await db.ap_set_bot(cid, adsun="" if w == "-" else w)
    if w != "-":
        await ads.ensure_adsun_secret()
    context.user_data.pop("state", None)
    await msg.reply_text(styled("✅ ADSUN BLOCK ID SAVED." if w != "-" else "✅ THIS BOT NOW USES THE MAIN ADSUN BLOCK."),
                         reply_markup=K.back(f"apbot:{cid}"))


@action("apbadex")
@owner_only
async def a_apbadex(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    if not b.get("token"):
        await show_chbot(update, context, cid, "⚠️ CONNECT THE BOT FIRST.")
        return
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_badex",
              head("🟣", "Adexium WID", f"NOW ▸ <code>{ads._wid_ok(b.get('adexium')) or 'NOT SET'}</code>\n\n"
                                        "SEND THE ADEXIUM <b>PLACEMENT ID (WID)</b> OF THIS BOT'S MINI APP PLACEMENT.\n"
                                        f"SEND <code>-</code> TO USE THE MAIN WID (<code>{ads.adexium_wid() or 'NOT SET'}</code>).\n"
                                        "ADEXIUM NEEDS NO CALLBACK URL.",
                   of=ch["title"]))


@state("ap_badex")
async def st_ap_badex(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    w = (msg.text or "").strip()
    if not is_owner(update.effective_user.id) or cid is None:
        return
    if w != "-" and not ads._wid_ok(w):
        await msg.reply_text("⚠️ SEND THE WID (LETTERS / DIGITS / DASH ONLY) OR <code>-</code>.", reply_markup=K.cancel())
        return
    await db.ap_set_bot(cid, adexium="" if w == "-" else w)
    context.user_data.pop("state", None)
    await msg.reply_text(styled("✅ ADEXIUM WID SAVED." if w != "-" else "✅ THIS BOT NOW USES THE MAIN ADEXIUM WID."),
                         reply_markup=K.back(f"apbot:{cid}"))


@action("apbsdk")
@owner_only
async def a_apbsdk(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    if not b.get("token"):
        await show_chbot(update, context, cid, "⚠️ CONNECT THE BOT FIRST.")
        return
    context.user_data["ap_cid"] = cid
    await ask(update, context, "ap_botsdk",
              head("🔗", "SDK URL", f"NOW ▸ <code>{esc(ads._sdk_ok(b.get('sdk')) or ads.sdk_url())}</code>"
                                    f"{'' if b.get('sdk') else ' (MAIN)'}\n\n"
                                    "SEND THE <code>src</code> OF THE SCRIPT TAG FROM THIS ZONE'S MONETAG CODE.\n"
                                    "SEND <code>-</code> TO USE THE MAIN SDK URL.", of=ch["title"]))


@state("ap_botsdk")
async def st_ap_botsdk(update, context):
    msg = update.effective_message
    cid = context.user_data.get("ap_cid")
    u = (msg.text or "").strip()
    if not is_owner(update.effective_user.id) or cid is None:
        return
    if u.startswith("//"):
        u = "https:" + u
    if u != "-" and not ads._sdk_ok(u):
        await msg.reply_text("⚠️ SEND A VALID HTTPS URL (OR <code>-</code>).", reply_markup=K.cancel())
        return
    await db.ap_set_bot(cid, sdk="" if u == "-" else u)
    context.user_data.pop("state", None)
    await msg.reply_text("✅ SDK URL SAVED.", reply_markup=K.back(f"apbot:{cid}"))


@action("apbver")
@owner_only
async def a_apbver(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    await db.ap_set_bot(cid, verify=not (b.get("verify", True) is not False))
    await show_chbot(update, context, cid, "✅ SAVED.")


async def show_chbot_pb(update, cid: int, msg: str = ""):
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    await show(update,
               _note(msg) + head("📡", "Postback URL",
                                 "MONETAG → THIS BOT'S SDK ZONE → POSTBACK URL:\n"
                                 f"<code>{esc(await ads.postback_url(cid))}</code>\n\n"
                                 "MONETAG → TELEGRAM MINI APP URL:\n"
                                 f"<code>{esc(config.BASE_URL or 'BASE_URL NOT SET')}</code>\n\n"
                                 "THIS URL IS ONLY FOR THIS BOT'S ZONE. THE MAIN BOT HAS ITS OWN (MONETIZATION ▸ ADS).",
                                 of=ch["title"]),
               kb(grid([("🔑 New Secret", f"adm:apbsec:{cid}"), ("🔙 Back", f"adm:apbot:{cid}")])))


@action("apbpb")
@owner_only
async def a_apbpb(update, context, args):
    await show_chbot_pb(update, int(args[0]))


@action("apbsec")
@owner_only
async def a_apbsec(update, context, args):
    cid = int(args[0])
    if not (await db.ap_get_channel(cid)):
        await _gone(update)
        return
    await db.ap_bot_secret(cid, renew=True)
    await show_chbot_pb(update, cid, "🔑 NEW SECRET CREATED. PASTE THE NEW URL IN MONETAG.")


@action("apbstat")
@owner_only
async def a_apbstat(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    t, w, m, a = (await db.bot_stat_sum(cid, 1), await db.bot_stat_sum(cid, 7),
                  await db.bot_stat_sum(cid, 30), await db.bot_stat_sum(cid, 0))

    def n(d, k):
        return int(d.get(k, 0))
    imp30 = n(m, "imp")
    await show(update,
               head("📈", "Ad Stats",
                    f"EARNED (MONETAG) ▸ TODAY <b>{_usd(t.get('rev'))}</b> · 7D <b>{_usd(w.get('rev'))}</b> · "
                    f"30D <b>{_usd(m.get('rev'))}</b> · ALL <b>{_usd(a.get('rev'))}</b>\n"
                    f"🎯 eCPM (30D) ▸ <b>{_usd(m.get('rev', 0) / imp30 * 1000) if imp30 else '—'}</b>\n\n"
                    f"ADS SHOWN (30D) ▸ 🟦 MONETAG <b>{n(m, 'imp')}</b> · 🎯 TADS <b>{n(m, 't_imp')}</b> · ☀️ ADSUN <b>{n(m, 'a_imp')}</b> · 🟣 ADEXIUM <b>{n(m, 'x_imp')}</b>\n"
                    f"CLICKS (30D) ▸ 🟦 MONETAG <b>{n(m, 'clk')}</b> · 🎯 TADS <b>{n(m, 't_clk')}</b>\n"
                    f"GATES ▸ <b>{n(m, 'gates')}</b> · VERIFIED ▸ <b>{n(m, 'verified')}</b> · "
                    f"FREE ▸ <b>{n(m, 'fallback')}</b> · BLOCKED ▸ <b>{n(m, 'blocked')}</b> (30D)\n"
                    f"VIEWS ▸ <b>{n(m, 'views')}</b> (30D) · <b>{n(a, 'views')}</b> (ALL)\n"
                    f"USERS ▸ <b>{await db.bot_user_count(cid)}</b>\n\n"
                    f"🛰 LAST POSTBACK ▸ <b>{ago(b.get('last_pb'))}</b>\n"
                    "<i>EARNED = MONETAG ESTIMATE (TADS / ADSUN / ADEXIUM SHOW ADS ONLY). UTC DAYS.</i>", of=ch["title"]),
               kb(grid([("🔄 Refresh", f"adm:apbstat:{cid}"), ("🔙 Back", f"adm:apbot:{cid}")])))


@action("apbdis")
@owner_only
async def a_apbdis(update, context, args):
    cid = int(args[0])
    ch, b = await _chbot_ctx(update, cid)
    if not ch:
        return
    await show(update,
               head("🔌", "Disconnect Bot?", f"@{esc(b.get('username'))} STOPS. EVERY POST OF THIS CHANNEL OPENS THE MAIN BOT AGAIN "
                                              "(LINKS KEEP WORKING). THE ZONE ID AND POSTBACK URL OF THIS BOT ARE DELETED.\n"
                                              + hl("THE BOT TOKEN IS DELETED FROM THE DATABASE."), of=ch["title"]),
               M([[U("✅ Yes, Disconnect", f"adm:apbdisy:{cid}"), U("❌ No", f"adm:apbot:{cid}")]]))


@action("apbdisy")
@owner_only
async def a_apbdisy(update, context, args):
    cid = int(args[0])
    await CB.runtime.disconnect(cid)
    await show_channel(update, cid, "🔌 BOT DISCONNECTED. THIS CHANNEL USES THE MAIN BOT AGAIN.\n\n")
