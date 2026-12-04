"""
handlers/admin.py
The whole admin panel. Nothing here is typed as a command:

  callback_router  every inline-button press whose data starts with "adm:"
                   (format "adm:<action>:<arg>:<arg>"), dispatched through ACTIONS.
  message_router   every non-command private message. For an admin it is either
                   (a) the answer to a pending prompt -> STATES (conversation state machine), or
                   (b) a file upload -> handlers.upload.

State machine: context.user_data["state"] = name of the prompt being answered.
Every prompt has a CANCEL button; every result screen has a BACK button.
Design: utils/ui.py (text) + utils/keyboards.py (buttons).
"""
import logging
import re

import config

from telegram import LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError

from database import db
from database.db import settings as S
from handlers import broadcast, upload
from utils import ads
from utils import chats as CH
from utils import keyboards as K
from utils.helpers import (
    answer_soon,
    admin_only,
    owner_only,
    is_admin,
    is_owner,
    extract_chat_ref,
    extract_user_id,
    extract_post_id,
    drop_channel_msgs,
)
from utils.keyboards import grid, kb, nm, pager, ub
from utils.links import share_link
from utils.ui import ago, esc, head, hl, mb, note, onoff, styled

log = logging.getLogger(__name__)

NOPREVIEW = LinkPreviewOptions(is_disabled=True)
PAGE = 8
MAX_RANGE = 10000
TEMP_KEYS = ("state", "mv_from", "batch_ids", "batch_status", "batch_token", "restore_status", "restore_n", "range_first",
             "bc_msg", "ap_cid", "ap_items", "ap_status", "ap_src", "ap_ts", "tr_dl", "tr_src", "tr_dst", "tr_cl",
             "tr_wp", "pick_state", "pick_kind", "picked_chat", "ct_uid",
             "zv_cid", "zv_zips", "zv_bid", "zv_thumbs", "zv_skip", "zv_status", "zv_ts")

ACTIONS = {}
STATES = {}
SELF_ANSWER = {"batchdone"}


def action(name):
    def deco(fn):
        ACTIONS[name] = fn
        return fn
    return deco


def state(name):
    def deco(fn):
        STATES[name] = fn
        return fn
    return deco


# ===================================================================== helpers

async def show(update, text, markup=None):
    """Edit the panel message in place, or send a new one."""
    q = update.callback_query
    text = styled(text)     # title stays as is; everything below it -> quote + small font
    opts = dict(reply_markup=markup, parse_mode=ParseMode.HTML, link_preview_options=NOPREVIEW)
    try:
        if q:
            await q.edit_message_text(text, **opts)
        else:
            await update.effective_message.reply_text(text, **opts)
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
        await update.effective_chat.send_message(text, **opts)


async def ask(update, context, state_name, text):
    """Open a conversational prompt."""
    context.user_data["state"] = state_name
    await show(update, text, K.cancel())


async def warn(update, text):
    """Typed answer was not usable: say why, keep the prompt open."""
    await update.effective_message.reply_text(f"⚠️ {text}", reply_markup=K.cancel())


async def done(update, context, text, to="home"):
    """Typed answer accepted: close the prompt and show the result with a BACK button."""
    context.user_data.pop("state", None)
    await update.effective_message.reply_text(text, reply_markup=K.back(to))


async def ask_chat(update, context, state_name, text, channel=True, group=False):
    """Prompt with the bot's known channels / groups as buttons right in the chat."""
    context.user_data["state"] = state_name
    context.user_data["pick_state"] = state_name
    context.user_data["pick_kind"] = (channel, group)
    items = await CH.listing(channel, group)
    rows = [[nm(f"{'📢' if d.get('type') == 'channel' else '👥'} {(d.get('title') or str(d['_id']))[:40]}",
                f"adm:pickch:{d['_id']}")] for d in items]
    hint = ("TAP A CHANNEL, OR FORWARD A POST / SEND ITS @USERNAME OR ID." if items else
            "NO CHANNEL SAVED YET. ADD THE BOT AS ADMIN, OR FORWARD A POST / SEND ITS @USERNAME OR ID.")
    await show(update, f"{text}\n\n{hint}", kb(rows, ub("❌ Cancel", "adm:cancel")))


@action("pickch")
async def a_pickch(update, context, args):
    st = context.user_data.get("pick_state")
    if st not in STATES or not args:
        await show(update, "⚠️ SESSION EXPIRED. START AGAIN.", K.back())
        return
    try:
        cid = int(args[0])
    except ValueError:
        await show(update, "⚠️ INVALID CHANNEL.", K.back())
        return
    context.user_data["state"] = st
    context.user_data["picked_chat"] = cid
    await STATES[st](update, context)


def panel_text() -> str:
    return head("⚙️", "Admin Control Panel", "SELECT AN OPTION TO MANAGE YOUR BOT.")


async def send_panel(update, context):
    """Used by /start for admins."""
    await update.effective_message.reply_text(
        panel_text(),
        reply_markup=K.main_panel(is_owner(update.effective_user.id)),
        parse_mode=ParseMode.HTML,
    )


async def bot_admin_status(bot, chat_id, need_post=False):
    me = await bot.get_me()
    member = await bot.get_chat_member(chat_id, me.id)
    if member.status not in ("administrator", "creator"):
        return False, "THE BOT IS NOT AN ADMIN THERE. ADD IT AS ADMIN AND TRY AGAIN."
    if need_post and getattr(member, "can_post_messages", None) is False:
        return False, "THE BOT NEEDS THE “POST MESSAGES” PERMISSION IN THAT CHANNEL."
    return True, ""


async def resolve_channel(update, context, need_post: bool):
    """Resolve a channel from an inline pick, a forwarded message, ID, or username."""
    msg = update.effective_message
    picked = context.user_data.pop("picked_chat", None)
    ref = picked if picked is not None else extract_chat_ref(msg)

    if ref is None:
        await warn(update, "TAP A CHANNEL ABOVE, OR FORWARD A POST / SEND ITS @USERNAME OR ID.")
        return None
    try:
        chat = await context.bot.get_chat(ref)
        ok, why = await bot_admin_status(context.bot, chat.id, need_post)
    except TelegramError as e:
        await warn(update, f"CANNOT ACCESS THIS CHAT ▸ <code>{esc(e)}</code>\nADD THE BOT AS ADMIN AND TRY AGAIN.")
        return None
    if not ok:
        await warn(update, why)
        return None
    await CH.remember(chat)
    return chat


async def make_invite_link(bot, chat):
    if chat.username:
        return f"https://t.me/{chat.username}"
    if chat.invite_link:
        return chat.invite_link
    try:
        return (await bot.create_chat_invite_link(chat.id)).invite_link
    except TelegramError:
        try:
            return await bot.export_chat_invite_link(chat.id)
        except TelegramError:
            return None


# ===================================================================== routers

@admin_only
async def callback_router(update, context):
    q = update.callback_query
    name, args = q.data.split(":")[1], q.data.split(":")[2:]
    fn = ACTIONS.get(name)
    if not fn:
        await q.answer("UNKNOWN ACTION")
        return
    if name not in SELF_ANSWER:
        answer_soon(q)                       # spinner stops now; the screen below is built in parallel
    if name not in ("batchdone", "noop"):
        context.user_data.pop("state", None)
    try:
        await fn(update, context, args)
    except TelegramError as e:
        log.exception("Admin action %s failed", name)
        await show(update, head("⚠️", "Telegram Error", f"<code>{esc(e)}</code>"), K.back())


async def message_router(update, context):
    """Every non-command private message lands here."""
    user, msg = update.effective_user, update.effective_message
    if not user or not msg:
        return
    if not is_admin(user.id):
        from utils import support as SUP
        if SUP.available():            # Support Bot connected -> send the user there (one topic per user, no mixing)
            await SUP.hint(update)
            return
        from handlers import contact   # no Support Bot yet -> old behaviour: forwarded to the owner
        await contact.relay(update, context)
        return

    st = context.user_data.get("state")

    # owner used Telegram's Reply on a forwarded user message -> deliver to that user
    if is_owner(user.id) and msg.reply_to_message and st != "batch":
        from handlers import contact
        if await contact.try_native_reply(update, context):
            return

    if st == "batch":
        await upload.handle_upload(update, context)
    elif st in STATES:
        await STATES[st](update, context)
    elif upload.media_info(msg)[0]:
        await upload.handle_upload(update, context)
    else:
        await send_panel(update, context)


# ===================================================================== menus

@action("home")
async def a_home(update, context, args):
    await show(update, panel_text(), K.main_panel(is_owner(update.effective_user.id)))


@action("settings")
async def a_settings(update, context, args):
    await show(update, head("⚙️", "Settings", "SELECT AN OPTION TO CONFIGURE THE BOT."), K.settings_panel(is_owner(update.effective_user.id)))


@action("users")
async def a_users(update, context, args):
    await show(update, head("👥", "Users", "BANS AND ADMINS."), K.users_panel(is_owner(update.effective_user.id)))


@action("monet")
async def a_monet(update, context, args):
    await show(update, head("💰", "Monetization", "ADS AND EARNINGS."),
               K.monetization_panel(is_owner(update.effective_user.id)))


@action("servers")
async def a_servers(update, context, args):
    if not is_owner(update.effective_user.id):
        return
    await show(update, head("🖥️", "Servers", "VPS USAGE AND TRANSFER."), K.servers_panel())


@action("close")
async def a_close(update, context, args):
    try:
        await update.callback_query.message.delete()
    except TelegramError:
        pass


@action("cancel")
async def a_cancel(update, context, args):
    for k in TEMP_KEYS:
        context.user_data.pop(k, None)
    await a_home(update, context, args)


@action("noop")
async def a_noop(update, context, args):
    pass


# ===================================================================== database channel

@action("dbch")
async def a_dbch(update, context, args):
    cur = S.get("db_channel")
    now = f"<b>{esc(cur['title'] or '')}</b>" if cur else "NOT SET"
    await ask_chat(update, context, "dbch",
                   head("📡", "Database Channel", f"CURRENT ▸ {now}\n\nCHOOSE WHERE FILES ARE STORED."))


@state("dbch")
async def st_dbch(update, context):
    chat = await resolve_channel(update, context, need_post=True)
    if not chat:
        return
    await S.set("db_channel", {"id": chat.id, "title": chat.title or str(chat.id)})
    await done(update, context, f"✅ DATABASE CHANNEL SET ▸ <b>{esc(chat.title or '')}</b>.", "settings")


# ===================================================================== admins (owner only)

async def show_admins(update, msg=""):
    admins = S.get("admins")
    rows = [[ub(f"👤 {uid}", "adm:noop"), ub("❌ Remove", f"adm:rmadmin:{uid}")] for uid in admins]
    rows.append([ub("➕ Add Admin", "adm:addadmin")])
    await show(update,
               note(msg) + head("👮", "Admins", f"OWNER ▸ <code>{config.OWNER_ID}</code>\n"
                                               f"ADMINS ▸ <b>{len(admins) or 'NONE'}</b>"),
               kb(rows, ub("🔙 Back", "adm:users")))


@action("admins")
@owner_only
async def a_admins(update, context, args):
    await show_admins(update)


@action("addadmin")
@owner_only
async def a_addadmin(update, context, args):
    await ask(update, context, "addadmin",
              head("👮", "Add Admin", "FORWARD A MESSAGE FROM THE USER, OR SEND THEIR USER ID."))


@state("addadmin")
async def st_addadmin(update, context):
    if not is_owner(update.effective_user.id):
        return
    uid = extract_user_id(update.effective_message)
    if uid is None:
        await warn(update, "COULD NOT READ THE USER ID. SEND IT AS DIGITS.")
        return
    admins = list(S.get("admins"))
    if uid not in admins and not is_owner(uid):
        admins.append(uid)
        await S.set("admins", admins)
    await done(update, context, f"✅ <code>{uid}</code> IS NOW AN ADMIN.", "admins")


@action("rmadmin")
@owner_only
async def a_rmadmin(update, context, args):
    uid = int(args[0])
    await S.set("admins", [a for a in S.get("admins") if a != uid])
    await show_admins(update, f"✅ REMOVED <code>{uid}</code>.")


# ===================================================================== website channel

def _hch_text(msg: str = "") -> str:
    c = S.get("home_channel")
    cur = f"<b>{esc(c['title'])}</b>\n{esc(c['link'])}" if c else "NOT SET (THE ENV / FORCE-SUB CHANNEL IS USED, IF ANY)"
    return note(msg) + head("🌐", "Site Channel",
                            "THE CHANNEL SHOWN ON TOP OF THE WEBSITE MAIN PAGE.\n"
                            "THE BOT MUST BE AN ADMIN IN THAT CHANNEL.\n\n"
                            f"<b>CURRENT</b>\n{cur}")


@action("hch")
async def a_hch(update, context, args):
    rows = [[ub("✏️ Set / Change", "adm:hchset")]]
    if S.get("home_channel"):
        rows.append([ub("🗑 Remove", "adm:hchrm")])
    await show(update, _hch_text(), kb(rows, ub("🔙 Back", "adm:settings")))


@action("hchset")
async def a_hchset(update, context, args):
    await ask_chat(update, context, "hch",
                   head("🌐", "Site Channel", "CHOOSE THE CHANNEL FOR THE WEBSITE MAIN PAGE."))


@state("hch")
async def st_hch(update, context):
    chat = await resolve_channel(update, context, need_post=False)
    if not chat:
        return
    link = await make_invite_link(context.bot, chat)
    if not link:
        await warn(update, "COULD NOT GET A LINK. MAKE THE CHANNEL PUBLIC OR GIVE THE BOT THE “INVITE USERS” PERMISSION.")
        return
    await S.set("home_channel", {"id": chat.id, "title": chat.title or str(chat.id), "link": link})
    await done(update, context, f"✅ WEBSITE CHANNEL SET ▸ <b>{esc(chat.title or '')}</b>.", "hch")


@action("hchrm")
async def a_hchrm(update, context, args):
    await S.set("home_channel", None)
    await show(update, _hch_text("🗑 REMOVED."), kb([[ub("✏️ Set / Change", "adm:hchset")]], ub("🔙 Back", "adm:settings")))


# ===================================================================== auto-delete / protect

@action("autodel")
async def a_autodel(update, context, args):
    msg = ""
    if args and args[0] in ("0", "5", "10", "30"):
        await S.set("autodelete", int(args[0]))
        msg = "✅ SAVED."
    cur = S.get("autodelete")

    def b(m, label):
        return ub(("✅ " if cur == m else "") + label, f"adm:autodel:{m}")

    await show(update,
               note(msg) + head("⏱", "Auto-Delete", f"CURRENT ▸ <b>{f'{cur} MIN' if cur else 'OFF'}</b>\n\n"
                                                  "FILES VANISH FROM THE USER'S CHAT AFTER THIS TIME."),
               kb([[b(0, "Off"), b(5, "5 min")], [b(10, "10 min"), b(30, "30 min")]], ub("🔙 Back", "adm:settings")))


@action("dlimit")
async def a_dlimit(update, context, args):
    """dlimit:<-1|0|1> - global daily limit (links per user per day), changed one by one (1..1000, 0 = just refresh)."""
    step = int(args[0]) if args else 0
    cur = db.limit_value()
    msg = ""
    if step:
        new = min(1000, max(1, cur + step))
        if new != cur:
            await S.set("daily_limit", new)
            cur, msg = new, "✅ SAVED."
    await show(update,
               note(msg) + head("📊", "Daily Limit", f"CURRENT ▸ <b>{cur}</b> LINKS PER USER PER DAY\n\n"
                                                    "EACH LINK USES ITS CHANNEL'S LIMIT COUNT (DEFAULT 1). ADMINS ARE EXEMPT."),
               kb([[ub("➖", "adm:dlimit:-1"), ub(f"📊 {cur}", "adm:dlimit:0"), ub("➕", "adm:dlimit:1")]],
                  ub("🔙 Back", "adm:settings")))


@action("protect")
async def a_protect(update, context, args):
    msg = ""
    if args and args[0] == "t":
        await S.set("protect", not S.get("protect"))
        msg = "✅ UPDATED."
    on = S.get("protect")
    await show(update,
               note(msg) + head("🛡", "Protect Content", f"STATUS ▸ <b>{'ON 🔒' if on else 'OFF 🔓'}</b>\n\n"
                                                         "ON BLOCKS FORWARDING AND SAVING OF DELIVERED FILES."),
               kb([[ub("🔓 Turn OFF" if on else "🔒 Turn ON", "adm:protect:t")]], ub("🔙 Back", "adm:settings")))


# ===================================================================== broadcast

@action("bc")
async def a_bc(update, context, args):
    await ask(update, context, "bc", head("📢", "Broadcast", "SEND OR FORWARD THE MESSAGE FOR ALL USERS."))


@state("bc")
async def st_bc(update, context):
    msg = update.effective_message
    total = await db.count_broadcastable()
    context.user_data["bc_msg"] = (msg.chat_id, msg.message_id)
    context.user_data.pop("state", None)
    await msg.reply_text(head("📢", "Broadcast", f"SEND THIS MESSAGE TO <b>{total}</b> USERS?"),
                         reply_to_message_id=msg.message_id,
                         reply_markup=kb([[ub("✅ Send Now", "adm:bcgo")]], ub("❌ Cancel", "adm:cancel")))


@action("bcgo")
async def a_bcgo(update, context, args):
    data = context.user_data.pop("bc_msg", None)
    if not data:
        await show(update, "⚠️ NOTHING TO BROADCAST.", K.back())
        return
    q = update.callback_query
    await show(update, head("📢", "Broadcast", "STARTING…"))
    context.application.create_task(
        broadcast.run_broadcast(context.bot, data[0], data[1], q.message.chat_id, q.message.message_id))


# ===================================================================== stats / mongo

def _speed(ms) -> str:
    if ms is None:
        return "—"
    return f"{'🟢' if ms < 150 else '🟡' if ms < 500 else '🔴'} {ms:.0f} ms"


def mongo_text(m: dict, detail: bool = False) -> str:
    if not m["ok"]:
        return ("🍃 <b>MONGODB</b> ▸ 🔴 <b>NOT REACHABLE</b>\n"
                f"<code>{esc(m['error'] or 'unknown error')}</code>")
    limit = m["limit_mb"] * 1048576
    pct = min(100.0, m["used"] / limit * 100) if limit else 0
    left = max(0, limit - m["used"])
    bar = "🟩" * round(pct / 10) + "⬜" * (10 - round(pct / 10))
    health = "🔴 ALMOST FULL" if pct >= 90 else "🟡 GETTING FULL" if pct >= 80 else "🟢 HEALTHY"
    t = (f"🍃 <b>MONGODB</b> ▸ {health}\n"
         f"{bar} <b>{pct:.1f}%</b>\n"
         f"💾 USED ▸ <b>{mb(m['used'])}</b> / {m['limit_mb']:g} MB\n"
         f"🆓 LEFT ▸ <b>{mb(left)}</b>")
    if detail:
        t += (f"\n\n⚡ PING ▸ {_speed(m['ping_ms'])} · READ ▸ {_speed(m['read_ms'])}\n"
              f"📄 DOCS ▸ <b>{m['objects']}</b> · 🗂 COLLECTIONS ▸ <b>{m['collections']}</b>")
        if m.get("conn"):
            t += f"\n🔌 CONNECTIONS ▸ <b>{m['conn'].get('current')}</b> USED · {m['conn'].get('available')} FREE"
        t += f"\n\n📦 DATA {mb(m['data'])} · DISK {mb(m['storage'])} · INDEX {mb(m['index'])}\n"
        t += "\n".join(f"• <code>{esc(n)}</code> ▸ {c} · {mb(sz)}" for n, c, sz in m.get("cols", []))
    return t


@action("stats")
async def a_stats(update, context, args):
    s = await db.stats()
    m = await db.mongo_status()
    await show(update,
               head("📊", "Statistics",
                    f"👥 USERS ▸ <b>{s['users']:,}</b>\n"
                    f"📁 FILES ▸ <b>{s['files']:,}</b>\n"
                    f"🔗 LINKS ▸ <b>{s['links']:,}</b>\n"
                    f"🚫 BANNED ▸ <b>{s['banned']:,}</b>\n"
                    f"💤 BLOCKED ▸ <b>{s['blocked']:,}</b>\n\n") + mongo_text(m),
               kb(grid([("🍃 MongoDB", "adm:mongo"), ("🔄 Refresh", "adm:stats")]), ub("🔙 Back", "adm:home")))


@action("mongo")
async def a_mongo(update, context, args):
    await show(update, mongo_text(await db.mongo_status(), detail=True),
               kb(grid([("🔄 Refresh", "adm:mongo"), ("🔙 Back", "adm:stats")])))


# ===================================================================== ban / reset

@action("ban")
async def a_ban(update, context, args):
    s = await db.stats()
    await show(update, head("🚫", "Ban / Unban", f"BANNED ▸ <b>{s['banned']}</b>"),
               kb(grid([("🚫 Ban", "adm:banask"), ("✅ Unban", "adm:unbanask")]), ub("🔙 Back", "adm:users")))


@action("banask")
async def a_banask(update, context, args):
    await ask(update, context, "ban", head("🚫", "Ban User", "FORWARD A MESSAGE FROM THE USER, OR SEND THEIR ID."))


@action("unbanask")
async def a_unbanask(update, context, args):
    await ask(update, context, "unban", head("✅", "Unban User", "FORWARD A MESSAGE FROM THE USER, OR SEND THEIR ID."))


async def _ban_flow(update, context, flag: bool):
    uid = extract_user_id(update.effective_message)
    if uid is None:
        await warn(update, "COULD NOT READ THE USER ID. SEND IT AS DIGITS.")
        return
    if flag and is_admin(uid):
        await warn(update, "ADMINS CANNOT BE BANNED.")
        return
    await db.set_banned(uid, flag)
    await done(update, context, f"{'🚫 BANNED' if flag else '✅ UNBANNED'} ▸ <code>{uid}</code>", "ban")


@state("ban")
async def st_ban(update, context):
    await _ban_flow(update, context, True)


@state("unban")
async def st_unban(update, context):
    await _ban_flow(update, context, False)


@action("reset")
async def a_reset(update, context, args):
    await show(update,
               head("♻️", "Reset Settings", "ADMINS AND DATABASE CHANNEL ARE KEPT.\n\n"
                                            + hl("ALL OTHER SETTINGS RETURN TO DEFAULT. <b>CONTINUE?</b>")),
               K.confirm("adm:resetyes", "adm:settings", "✅ Yes, Reset"))


@action("resetyes")
async def a_resetyes(update, context, args):
    await S.reset()
    await show(update, "✅ SETTINGS RESET.", K.back("settings"))


# ===================================================================== ads: HUB + ONE PAGE PER NETWORK (Monetag / TADS / Adsun / Adexium) + rotation & limits
# MAIN bot; channel bots: Autoposter -> channel -> 🤖 Bot

NET_UI = {"monetag": ("🟦", "Monetag"), "tads": ("🎯", "TADS"), "adsun": ("☀️", "Adsun"), "adexium": ("🟣", "Adexium")}
NET_PAGE = {"monetag": "netmt", "tads": "nettads", "adsun": "netadsun", "adexium": "netadex"}
NET_W = {"monetag": "wm", "tads": "wt", "adsun": "wa", "adexium": "wx"}      # weight button of each network


def _net_id(net: str) -> str:
    return {"monetag": ads.zone(), "tads": ads.tads_widget(), "adsun": ads.adsun_block(), "adexium": ads.adexium_wid()}[net]


def _net_on(net: str) -> bool:
    return S.get(f"{net}_enabled") is not False


def _net_line(net: str) -> str:
    ico, name = NET_UI[net]
    label = {"monetag": "ZONE", "tads": "WIDGET", "adsun": "BLOCK", "adexium": "WID"}[net]
    return f"{ico} {name.upper()} ▸ <b>{onoff(_net_on(net))}</b> · {label} <code>{esc(_net_id(net)) or 'NOT SET'}</code>"


async def _any_chan_net() -> int:
    return await db.ap_channels_col.count_documents({"$or": [{"bot.zone": {"$exists": True, "$ne": ""}},
                                                             {"bot.tads": {"$exists": True, "$ne": ""}},
                                                             {"bot.adsun": {"$exists": True, "$ne": ""}},
                                                             {"bot.adexium": {"$exists": True, "$ne": ""}}]})


@action("ads")
async def a_ads(update, context, args):
    msg = ""
    a = args[0] if args else ""

    legacy = {"zone": "zone", "sdk": "sdk", "pb": "pb", "newsec": "newsec", "pburl": "url"}      # old buttons of Monetag -> its own page
    if a in legacy:
        await a_netmt(update, context, [legacy[a]])
        return
    if a == "t":
        if not S.get("ads_enabled") and not (ads.zone() or ads.tads_widget() or ads.adsun_block() or ads.adexium_wid()) and not await _any_chan_net():
            msg = "⚠️ SET A MONETAG ZONE ID, A TADS WIDGET ID, AN ADSUN BLOCK ID OR AN ADEXIUM WID FIRST (MAIN OR A CHANNEL BOT'S)."
        else:
            await S.set("ads_enabled", not S.get("ads_enabled"))
    elif a == "nf":
        await S.set("ads_nofill_free", not S.get("ads_nofill_free"))
    elif a == "ab":
        await S.set("ads_block_adblock", not S.get("ads_block_adblock"))
    elif a == "tst":
        await S.set("ads_admin_test", not S.get("ads_admin_test"))
    elif a == "stat":
        await show_ads_stats(update)
        return

    on = S.get("ads_enabled")
    warns = []
    if not ads.mini_app_ready():
        warns.append("BASE_URL MUST BE A PUBLIC HTTPS URL.")
    if not (ads.zone() or ads.tads_widget() or ads.adsun_block() or ads.adexium_wid()):
        warns.append("NO AD NETWORK IS SET (MONETAG ZONE ID / TADS WIDGET ID / ADSUN BLOCK ID / ADEXIUM WID).")
    if S.get("ads_nofill_free"):
        warns.append("FREE FILES ON NO-FILL ARE ON (USERS CAN SKIP ADS WHEN NO AD LOADS). TURN OFF FOR STRICT MODE.")

    def st(key):
        return onoff(S.get(key))

    nets = (await ads.resolve(None))["nets"]
    await show(update,
               note(msg) + head("📺", "Ads (Main Bot)",
                                "EVERY NETWORK HAS ITS OWN PAGE (ID, URL, SECRET, WEIGHT, NUMBERS). EACH AUTOPOSTER CHANNEL CAN HAVE ITS OWN BOT: 🤖 CHANNEL BOTS.\n\n"
                                + "\n".join(_net_line(n) for n in ads.NETS) + "\n"
                                f"ROTATION ▸ <b>{' → '.join(n.upper() for n in nets) or 'NONE'}</b>")
               + "".join(f"\n⚠️ {w}" for w in warns),
               kb([[ub("🔕 Turn OFF" if on else "🔔 Turn ON", "adm:ads:t")]]
                  + grid([("🟦 Monetag", "adm:netmt"), ("🎯 TADS", "adm:nettads"), ("☀️ Adsun", "adm:netadsun"),
                          ("🟣 Adexium", "adm:netadex"), ("🔀 Rotation & Limits", "adm:adsnet"),
                          (f"🎁 No-fill free: {st('ads_nofill_free')}", "adm:ads:nf"), (f"🛡 AdBlock: {st('ads_block_adblock')}", "adm:ads:ab"),
                          (f"🧪 Test: {st('ads_admin_test')}", "adm:ads:tst"), ("🤖 Channel Bots", "adm:apbots"),
                          ("📈 Ad Stats", "adm:ads:stat")]),
                  ub("🔙 Back", "adm:monet")))


def _money(x) -> str:
    return f"${float(x or 0):,.2f}"


def _tot_line(net: str, label: str, t: dict) -> str:
    """'TODAY ▸ ADS 12 · CLICKS 1 · EARNED $0.03'. TADS / Adsun / Adexium: EARNED n/a when they sent no price; Adsun / Adexium have no clicks."""
    earned = _money(t["rev"]) if t["rev"] or net == "monetag" else "n/a"
    clicks = "" if net in ("adsun", "adexium") else f" · CLICKS <b>{t['clk']}</b>"
    return f"{label} ▸ ADS <b>{t['imp']}</b>{clicks} · EARNED <b>{earned}</b>"


async def show_net(update, net: str, msg: str = ""):
    """The page of ONE network: switch, id, callback URL, secret, weight, last callback and its own numbers."""
    ico, name = NET_UI[net]
    nets = (await ads.resolve(None))["nets"]
    w = ads.weights()
    tot_w = sum(w[n] for n in nets) or 1
    if net in nets:
        share = f"<b>{w[net]}</b> (≈ <b>{round(w[net] * 100 / tot_w)}%</b> OF THE FIRST AD OF A USER'S DAY)"
    else:
        share = f"<b>{w[net]}</b> · NOT IN ROTATION (OFF OR NO ID)"
    t = await ads.net_totals(net)
    owner = is_owner(update.effective_user.id) if update.effective_user else False
    warns = []
    if not ads.mini_app_ready():
        warns.append("BASE_URL MUST BE A PUBLIC HTTPS URL.")
    if net == "monetag":
        pv = bool(S.get("ads_postback"))
        info = (f"ZONE ID ▸ <code>{esc(ads.zone()) or 'NOT SET'}</code>\n"
                f"SDK URL ▸ <code>{esc(ads.sdk_url())}</code>\n"
                f"SERVER VERIFY ▸ <b>{onoff(pv)}</b>\n"
                f"LAST POSTBACK (MAIN) ▸ <b>{ago(S.get('ads_last_postback'))}</b>")
        if not ads.zone():
            warns.append("MONETAG ZONE ID IS NOT SET: MONETAG IS NOT USED.")
        elif _net_on(net) and pv and not S.get("ads_last_postback"):
            warns.append("NO POSTBACK YET. PASTE THE URL IN MONETAG (📡 POSTBACK URL).")
        if not pv:
            warns.append("SERVER VERIFY IS OFF. KEEP IT ON.")
        btns = [("✏️ Zone ID", "adm:netmt:zone"), ("🔗 SDK URL", "adm:netmt:sdk"),
                (f"🛰 Verify: {onoff(pv)}", "adm:netmt:pb"), ("📡 Postback URL", "adm:netmt:url"),
                ("🔑 New Secret", "adm:netmt:newsec")]
    elif net == "tads":
        info = (f"WIDGET ID ▸ <code>{esc(ads.tads_widget()) or 'NOT SET'}</code> (FULLSCREEN REWARDED WIDGET)\n"
                f"LAST WEBHOOK ▸ <b>{ago(S.get('tads_last_webhook'))}</b>")
        if not ads.tads_widget():
            warns.append("TADS WIDGET ID IS NOT SET: TADS IS NOT USED.")
        elif _net_on(net) and not S.get("tads_last_webhook"):
            warns.append("NO TADS WEBHOOK YET. PASTE THE WEBHOOK URL IN THE TADS DASHBOARD (🛰 WEBHOOK URL). WITHOUT IT NO TADS AD CAN BE CONFIRMED.")
        btns = [("✏️ Widget ID", "adm:nettads:wid"), ("🛰 Webhook URL", "adm:nettads:url"), ("🔑 New Secret", "adm:nettads:newsec")]
    elif net == "adexium":
        info = (f"WID ▸ <code>{esc(ads.adexium_wid()) or 'NOT SET'}</code> (PLACEMENT ID OF A TELEGRAM MINI APP PLACEMENT)\n"
                f"SDK ▸ <code>{ads.ADEXIUM_JS}</code>\n"
                f"LAST WATCHED AD ▸ <b>{ago(S.get('adexium_last_event'))}</b>")
        if not ads.adexium_wid():
            warns.append("ADEXIUM WID IS NOT SET: ADEXIUM IS NOT USED.")
        warns.append("ADEXIUM HAS NO SERVER CALLBACK: A WATCHED AD IS CONFIRMED BY THE MINI APP (TIMED ON THE SERVER). EARNINGS ▸ ADEXIUM DASHBOARD.")
        btns = [("✏️ WID", "adm:netadex:wid"), ("ℹ️ Setup", "adm:netadex:url")]
    else:
        info = (f"BLOCK ID ▸ <code>{esc(ads.adsun_block()) or 'NOT SET'}</code> (REWARD BLOCK OF A TELEGRAM MINI APP PLATFORM)\n"
                f"SDK ▸ <code>{ads.ADSUN_JS}</code>\n"
                f"LAST REWARD CALL ▸ <b>{ago(S.get('adsun_last_reward'))}</b>")
        if not ads.adsun_block():
            warns.append("ADSUN BLOCK ID IS NOT SET: ADSUN IS NOT USED.")
        elif _net_on(net) and not S.get("adsun_last_reward"):
            warns.append("NO ADSUN REWARD CALL YET. PASTE THE REWARD URL IN THE ADSUN PANEL (☀️ REWARD URL). WITHOUT IT NO ADSUN AD CAN BE CONFIRMED.")
        btns = [("✏️ Block ID", "adm:netadsun:blk"), ("☀️ Reward URL", "adm:netadsun:url"), ("🔑 New Secret", "adm:netadsun:newsec")]
    if owner:
        btns.append(("⚖️ Weight", f"adm:adsnet:{NET_W[net]}"))
    await show(update,
               note(msg) + head(ico, name,
                                f"{name.upper()} ▸ <b>{onoff(_net_on(net))}</b> (ALSO NEEDS ITS ID BELOW)\n" + info + "\n"
                                f"WEIGHT ▸ {share}\n\n"
                                + _tot_line(net, "TODAY", t["today"]) + "\n" + _tot_line(net, "30 DAYS", t["d30"]) + "\n"
                                + _tot_line(net, "ALL TIME", t["all"]) + "\n<i>UTC DAYS · ALL BOTS TOGETHER.</i>")
               + "".join(f"\n⚠️ {w_}" for w_ in warns),
               kb([[ub(f"{ico} {name}: {onoff(_net_on(net))} (tap to switch)", f"adm:{NET_PAGE[net]}:t")]]
                  + grid(btns + [("🔄 Refresh", f"adm:{NET_PAGE[net]}")]),
                  ub("🔙 Back", "adm:ads")))


async def show_postback(update, msg: str = ""):
    await show(update,
               note(msg) + head("📡", "Monetag Postback URL",
                                "MONETAG → SDK ZONE → POSTBACK URL:\n"
                                f"<code>{esc(await ads.postback_url())}</code>\n\n"
                                "MONETAG → TELEGRAM MINI APP URL:\n"
                                f"<code>{esc(config.BASE_URL or 'BASE_URL NOT SET')}</code>"),
               kb(grid([("🔑 New Secret", "adm:netmt:newsec")]), ub("🔙 Back", "adm:netmt")))


async def show_tads_webhook(update, msg: str = ""):
    await show(update,
               note(msg) + head("🛰", "TADS Webhook URL",
                                "TADS DASHBOARD → PUBLISHER → WIDGETS → YOUR WIDGET → WEBHOOK URL:\n"
                                f"<code>{esc(await ads.tads_webhook_url())}</code>\n\n"
                                "KEEP THE <code>?secret=</code> PART. TADS SENDS <code>telegram_id</code> AND <code>widget_id</code> "
                                "(GET OR POST). A MAIN BOT AND EVERY CHANNEL BOT USE THIS SAME URL."),
               kb(grid([("🔑 New Secret", "adm:nettads:newsec")]), ub("🔙 Back", "adm:nettads")))


async def show_adsun_reward(update, msg: str = ""):
    await show(update,
               note(msg) + head("☀️", "Adsun Reward URL",
                                "ADSUN PANEL → PUBLISHERS → YOUR TELEGRAM MINI APP PLATFORM → YOUR <b>REWARD</b> BLOCK → REWARD URL:\n"
                                f"<code>{esc(await ads.adsun_reward_url())}</code>\n\n"
                                "KEEP IT EXACTLY AS IT IS: <code>[userId]</code>, <code>[blockId]</code> AND <code>[timestamp]</code> ARE "
                                "ADSUN'S OWN PLACEHOLDERS AND <code>secret=</code> IS YOURS. ADSUN CALLS IT ONLY AFTER A FULL, "
                                "VERIFIED WATCH. THE MAIN BOT AND EVERY CHANNEL BOT USE THIS SAME URL (THE BLOCK ID TELLS THEM APART).\n"
                                "TEST ADS (DEBUG) DO NOT CALL IT."),
               kb(grid([("🔑 New Secret", "adm:netadsun:newsec")]), ub("🔙 Back", "adm:netadsun")))


async def show_adexium_setup(update, msg: str = ""):
    await show(update,
               note(msg) + head("🟣", "Adexium Setup",
                                "1. ADEXIUM PUBLISHER CABINET → <b>NEW PLACEMENT</b> → <b>TELEGRAM MINI APP</b>.\n"
                                f"2. MINI APP LINK ▸ <code>{esc(config.MINIAPP_LINK or 'YOUR t.me MINI APP LINK (BOTFATHER /newapp)')}</code>\n"
                                "3. BOT ID ▸ THE NUMBER BEFORE <code>:</code> IN THE BOT TOKEN (NUMBER ONLY, NEVER THE TOKEN).\n"
                                "4. COPY THE <b>PLACEMENT ID (WID)</b> → ✏️ WID.\n\n"
                                "NO CALLBACK URL IS NEEDED. REGISTER THE MINI APP IN BOTFATHER (/newapp, WEB APP URL = "
                                f"<code>{esc(config.BASE_URL or 'BASE_URL NOT SET')}/ad</code>) AND USE ITS t.me LINK HERE "
                                "(ALSO SET IT AS <code>MINIAPP_LINK</code> IN .env). "
                                "A CHANNEL BOT CAN HAVE ITS OWN WID (AUTOPOSTER ▸ CHANNEL ▸ 🤖 BOT)."),
               kb([], ub("🔙 Back", "adm:netadex")))


async def show_ads_stats(update):
    st = await ads.get_stats()
    lines = []
    for n in ads.NETS:
        t = await ads.net_totals(n)
        lines.append(_tot_line(n, f"{NET_UI[n][0]} {NET_UI[n][1].upper()} TODAY", t["today"]) + f" · 30D <b>{t['d30']['imp']}</b>")
    await show(update,
               head("📈", "Ad Stats",
                    f"✅ VERIFIED ▸ <b>{st.get('verified', 0)}</b>\n"
                    f"🎁 FREE FILES ▸ <b>{st.get('fallback', 0)}</b>\n"
                    f"🚫 BLOCKED ▸ <b>{st.get('blocked', 0)}</b>\n"
                    f"🔀 NETWORK SWITCHES (NO-FILL) ▸ <b>{st.get('switched', 0)}</b>\n"
                    "<i>MAIN + CHANNEL BOTS TOGETHER. PER BOT: AUTOPOSTER ▸ CHANNEL ▸ 🤖 BOT ▸ 📈 AD STATS.</i>\n\n"
                    + "\n".join(lines) + "\n\n"
                    f"🛰 LAST MONETAG POSTBACK (MAIN) ▸ <b>{ago(S.get('ads_last_postback'))}</b>\n"
                    f"🛰 LAST TADS WEBHOOK ▸ <b>{ago(S.get('tads_last_webhook'))}</b>\n"
                    f"☀️ LAST ADSUN REWARD CALL ▸ <b>{ago(S.get('adsun_last_reward'))}</b>\n"
                    f"🟣 LAST ADEXIUM WATCHED AD ▸ <b>{ago(S.get('adexium_last_event'))}</b>\n"
                    f"🔁 NO-FILL TRIES ▸ <b>{S.get('ads_tries')}</b> (MAX {ads.FALLBACK_DAILY} / USER / DAY)"),
               kb(grid([("🔄 Refresh", "adm:ads:stat")]), ub("🔙 Back", "adm:ads")))


# ---- Monetag page ---------------------------------------------------------
@action("netmt")
async def a_netmt(update, context, args):
    a = args[0] if args else ""
    msg = ""
    if a == "t":
        await S.set("monetag_enabled", S.get("monetag_enabled") is False)
    elif a == "pb":
        await S.set("ads_postback", not S.get("ads_postback"))
    elif a == "newsec":
        await S.set("ads_secret", "")
        await ads.ensure_secret()
        await show_postback(update, "🔑 NEW SECRET CREATED. PASTE THE NEW URL IN MONETAG.")
        return
    elif a == "url":
        await show_postback(update)
        return
    elif a == "zone":
        await ask(update, context, "ads_zone",
                  head("✏️", "Zone ID", f"NOW ▸ <code>{esc(ads.zone()) or 'NOT SET'}</code>\n\n"
                                        "SEND YOUR MAIN <b>SDK ZONE ID</b> (DIGITS ONLY)."))
        return
    elif a == "sdk":
        await ask(update, context, "ads_sdk",
                  head("🔗", "SDK URL", f"NOW ▸ <code>{esc(ads.sdk_url())}</code>\n\n"
                                        "SEND THE <code>src</code> OF THE SCRIPT TAG FROM YOUR MONETAG CODE."))
        return
    await show_net(update, "monetag", msg)


# ---- TADS page ------------------------------------------------------------
@action("nettads")
@owner_only
async def a_nettads(update, context, args):
    a = args[0] if args else ""
    if a == "t":
        await S.set("tads_enabled", S.get("tads_enabled") is False)
    elif a == "url":
        await show_tads_webhook(update)
        return
    elif a == "newsec":
        await S.set("tads_secret", "")
        await ads.ensure_tads_secret()
        await show_tads_webhook(update, "🔑 NEW SECRET CREATED. PASTE THE NEW URL IN TADS.")
        return
    elif a == "wid":
        await ask(update, context, "ads_tads_widget",
                  head("✏️", "TADS Widget ID", f"NOW ▸ <code>{esc(ads.tads_widget()) or 'NOT SET'}</code>\n\n"
                                               "SEND THE <b>WIDGET ID</b> OF YOUR FULLSCREEN WIDGET (TADS DASHBOARD → PUBLISHER → WIDGETS → #ID).\n"
                                               "SEND <code>-</code> TO REMOVE IT (TADS IS NOT USED THEN)."))
        return
    await show_net(update, "tads")


# ---- Adsun page -----------------------------------------------------------
@action("netadsun")
@owner_only
async def a_netadsun(update, context, args):
    a = args[0] if args else ""
    if a == "t":
        await S.set("adsun_enabled", S.get("adsun_enabled") is False)
    elif a == "url":
        await show_adsun_reward(update)
        return
    elif a == "newsec":
        await S.set("adsun_secret", "")
        await ads.ensure_adsun_secret()
        await show_adsun_reward(update, "🔑 NEW SECRET CREATED. PASTE THE NEW URL IN ADSUN.")
        return
    elif a == "blk":
        await ask(update, context, "ads_adsun_block",
                  head("✏️", "Adsun Block ID", f"NOW ▸ <code>{esc(ads.adsun_block()) or 'NOT SET'}</code>\n\n"
                                               "SEND THE NUMERIC <b>BLOCK ID</b> OF YOUR <b>REWARD</b> BLOCK (ADSUN PANEL → PUBLISHERS → "
                                               "YOUR MINI APP PLATFORM → BLOCK, E.G. <code>50001</code>).\n"
                                               "SEND <code>-</code> TO REMOVE IT (ADSUN IS NOT USED THEN)."))
        return
    await show_net(update, "adsun")


# ---- Adexium page ---------------------------------------------------------
@action("netadex")
@owner_only
async def a_netadex(update, context, args):
    a = args[0] if args else ""
    if a == "t":
        await S.set("adexium_enabled", S.get("adexium_enabled") is False)
    elif a == "url":
        await show_adexium_setup(update)
        return
    elif a == "wid":
        await ask(update, context, "ads_adexium_wid",
                  head("✏️", "Adexium WID", f"NOW ▸ <code>{esc(ads.adexium_wid()) or 'NOT SET'}</code>\n\n"
                                            "SEND THE <b>PLACEMENT ID (WID)</b> OF YOUR TELEGRAM MINI APP PLACEMENT "
                                            "(ADEXIUM PUBLISHER CABINET → YOUR PLACEMENT).\n"
                                            "SEND <code>-</code> TO REMOVE IT (ADEXIUM IS NOT USED THEN)."))
        return
    await show_net(update, "adexium")


@state("ads_zone")
async def st_ads_zone(update, context):
    z = (update.effective_message.text or "").strip()
    if not re.fullmatch(r"\d{3,14}", z):
        await warn(update, "SEND THE ZONE ID AS DIGITS ONLY.")
        return
    await S.set("ads_zone", z)
    await done(update, context, f"✅ ZONE ID SAVED ▸ <code>{z}</code>", "netmt")


@state("ads_sdk")
async def st_ads_sdk(update, context):
    u = (update.effective_message.text or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    if not re.fullmatch(r"https://[^\s'\"<>]+", u):
        await warn(update, "SEND A VALID HTTPS URL.")
        return
    await S.set("ads_sdk_url", u)
    await done(update, context, "✅ SDK URL SAVED.", "netmt")


@state("ads_tads_widget")
async def st_ads_tads_widget(update, context):
    w = (update.effective_message.text or "").strip()
    if w != "-" and not ads._widget_ok(w):
        await warn(update, "SEND THE WIDGET ID (LETTERS / DIGITS ONLY) OR <code>-</code>.")
        return
    await S.set("tads_widget", "" if w == "-" else w)
    if w != "-":
        await ads.ensure_tads_secret()
    await done(update, context, "✅ TADS WIDGET ID SAVED. NEXT: 🛰 WEBHOOK URL → PASTE IT IN THE TADS DASHBOARD." if w != "-"
               else "✅ TADS WIDGET ID REMOVED. TADS IS NOT USED.", "nettads")


@state("ads_adsun_block")
async def st_ads_adsun_block(update, context):
    b = (update.effective_message.text or "").strip()
    if b != "-" and not ads._block_ok(b):
        await warn(update, "SEND THE BLOCK ID (LETTERS / DIGITS ONLY) OR <code>-</code>.")
        return
    await S.set("adsun_block", "" if b == "-" else b)
    if b != "-":
        await ads.ensure_adsun_secret()
    await done(update, context, "✅ ADSUN BLOCK ID SAVED. NEXT: ☀️ REWARD URL → PASTE IT IN THE ADSUN PANEL." if b != "-"
               else "✅ ADSUN BLOCK ID REMOVED. ADSUN IS NOT USED.", "netadsun")


@state("ads_adexium_wid")
async def st_ads_adexium_wid(update, context):
    w = (update.effective_message.text or "").strip()
    if w != "-" and not ads._wid_ok(w):
        await warn(update, "SEND THE WID (LETTERS / DIGITS / DASH ONLY) OR <code>-</code>.")
        return
    await S.set("adexium_widget", "" if w == "-" else w)
    await done(update, context, "✅ ADEXIUM WID SAVED. NOTHING ELSE TO PASTE: ADEXIUM NEEDS NO CALLBACK URL." if w != "-"
               else "✅ ADEXIUM WID REMOVED. ADEXIUM IS NOT USED.", "netadex")


# ---- Rotation & limits ----------------------------------------------------

def _off(n: int, unit: str = "") -> str:
    return "OFF" if not n else f"{n}{unit}"


async def show_adsnet(update, msg: str = ""):
    wd = ads.weights()
    nets = (await ads.resolve(None))["nets"]
    tot = sum(wd[n] for n in nets) or 1
    rows = []
    for n in ads.NETS:
        pct = f"{round(wd[n] * 100 / tot)}%" if n in nets else "NOT IN ROTATION"
        rows.append(f"{_net_line(n)} · WEIGHT <b>{wd[n]}</b> (<b>{pct}</b>)")
    await show(update,
               note(msg) + head("🔀", "Rotation & Limits",
                                "EVERY AD COMES FROM THE NEXT NETWORK IN THE CYCLE MONETAG → TADS → ADSUN → ADEXIUM (ALSO INSIDE A MULTI-AD LINK). "
                                "A NETWORK THAT IS OFF OR HAS NO ID IS SKIPPED. THE WEIGHT ONLY DECIDES THE FIRST AD OF A USER'S DAY. "
                                "NO FILL = AUTOMATIC SWITCH TO THE NEXT NETWORK THAT WAS NOT TRIED YET.\n\n"
                                + "\n".join(rows) + "\n\n"
                                f"AD CAP / USER / DAY ▸ <b>{_off(ads.daily_cap())}</b> (ALL NETWORKS)\n"
                                f"MIN GAP BETWEEN ADS ▸ <b>{_off(ads.min_gap(), ' MIN')}</b>"),
               kb(grid([("⚖️ Monetag", "adm:adsnet:wm"), ("⚖️ TADS", "adm:adsnet:wt"), ("⚖️ Adsun", "adm:adsnet:wa"),
                        ("⚖️ Adexium", "adm:adsnet:wx"), ("📺 Ad Cap / Day", "adm:adsnet:cap"), ("⏱ Min Gap", "adm:adsnet:gap")]),
                  ub("🔙 Back", "adm:ads")))


WEIGHT_KEY = {"wm": ("monetag", "ads_w_monetag"), "wt": ("tads", "ads_w_tads"), "wa": ("adsun", "ads_w_adsun"),
              "wx": ("adexium", "ads_w_adexium")}


@action("adsnet")
@owner_only
async def a_adsnet(update, context, args):
    a = args[0] if args else ""
    msg = ""
    legacy = {"mt": ("netmt", "t"), "tt": ("nettads", "t"), "url": ("nettads", "url"), "newsec": ("nettads", "newsec"),
              "wid": ("nettads", "wid")}                     # buttons of the old combined page
    if a in legacy:
        page, sub = legacy[a]
        await ACTIONS[page](update, context, [sub])
        return
    if a == "w":
        a = "wm"
    if a in WEIGHT_KEY:
        net, _ = WEIGHT_KEY[a]
        context.user_data["ads_wnet"] = net
        await ask(update, context, "ads_wt",
                  head("⚖️", f"{NET_UI[net][1]} Weight", f"NOW ▸ <b>{ads.weights()[net]}</b>\n\n"
                                                          "SEND A NUMBER FROM 0 TO 100. WEIGHTS ARE RELATIVE: 50 / 50 / 50 / 50 = A QUARTER EACH, "
                                                          "100 / 0 / 0 / 0 = ALWAYS THIS NETWORK FIRST. IT ONLY DECIDES THE FIRST AD OF A USER'S DAY; "
                                                          "AFTER THAT THE NETWORKS ROTATE. 0 = NEVER FIRST."))
        return
    elif a == "cap":
        await ask(update, context, "ads_cap",
                  head("📺", "Ad Cap / Day", f"NOW ▸ <b>{_off(ads.daily_cap())}</b>\n\n"
                                             "SEND THE MAX NUMBER OF ADS ONE USER CAN WATCH PER DAY (ALL NETWORKS TOGETHER). "
                                             "<code>0</code> = OFF."))
        return
    elif a == "gap":
        await ask(update, context, "ads_gap",
                  head("⏱", "Min Gap", f"NOW ▸ <b>{_off(ads.min_gap(), ' MIN')}</b>\n\n"
                                       "SEND THE MINIMUM MINUTES BETWEEN TWO ADS OF ONE USER. <code>0</code> = OFF."))
        return
    await show_adsnet(update, msg)


@state("ads_wt")
async def st_ads_wt(update, context):
    t = (update.effective_message.text or "").strip().rstrip("%")
    net = context.user_data.get("ads_wnet")
    if net not in ads.NETS:
        context.user_data.pop("state", None)
        return
    if not t.isdigit() or not 0 <= int(t) <= 100:
        await warn(update, "SEND A NUMBER FROM 0 TO 100.")
        return
    await S.set({"monetag": "ads_w_monetag", "tads": "ads_w_tads", "adsun": "ads_w_adsun", "adexium": "ads_w_adexium"}[net], int(t))
    await done(update, context, f"✅ {NET_UI[net][1].upper()} WEIGHT SAVED ▸ <b>{int(t)}</b>", "adsnet")


@state("ads_cap")
async def st_ads_cap(update, context):
    t = (update.effective_message.text or "").strip()
    if not t.isdigit() or int(t) > 1000:
        await warn(update, "SEND A NUMBER (0 = OFF).")
        return
    await S.set("ads_daily_cap", int(t))
    await done(update, context, f"✅ AD CAP SAVED ▸ <b>{_off(int(t))}</b>", "adsnet")


@state("ads_gap")
async def st_ads_gap(update, context):
    t = (update.effective_message.text or "").strip()
    if not t.isdigit() or int(t) > 1440:
        await warn(update, "SEND MINUTES (0 = OFF).")
        return
    await S.set("ads_min_gap", int(t))
    await done(update, context, f"✅ MIN GAP SAVED ▸ <b>{_off(int(t), ' MIN')}</b>", "adsnet")


# ===================================================================== batch + links

async def _need_db_channel(update):
    await show(update, "⚠️ SET THE DATABASE CHANNEL FIRST.", kb([[ub("📡 DB Channel", "adm:dbch")]], ub("🔙 Back", "adm:batch")))


@action("batch")
async def a_batch(update, context, args):
    await show(update, head("📦", "Create Batch", "ONE LINK FOR MANY FILES."),
               kb(grid([("📥 Send Files", "adm:batchstart"), ("🔢 Post Range", "adm:range")]), ub("🔙 Back", "adm:home")))


@action("batchstart")
async def a_batchstart(update, context, args):
    if not S.get("db_channel"):
        await _need_db_channel(update)
        return
    q = update.callback_query
    context.user_data.update(
        state="batch",
        batch_ids=[],
        batch_token=db.new_token(),   # same token is written in every file's backup caption code
        batch_status=(q.message.chat_id, q.message.message_id),
    )
    await show(update, head("📦", "Batch Mode", "SEND YOUR FILES, THEN TAP <b>DONE</b>."), K.batch_kb())


@action("batchdone")
async def a_batchdone(update, context, args):
    q = update.callback_query
    # wait until every file that was sent before "Done" has finished uploading
    async with upload.batch_lock(update.effective_user.id):
        ids = sorted(set(context.user_data.get("batch_ids", [])))
        if not ids:
            await q.answer("SEND AT LEAST ONE FILE FIRST.", show_alert=True)
            return
        await q.answer()
        token = await db.create_link(ids, update.effective_user.id, f"Batch ({len(ids)} files)",
                                     token=context.user_data.get("batch_token"))
        for k in TEMP_KEYS:
            context.user_data.pop(k, None)
    await show(update, f"✅ BATCH CLOSED ▸ <b>{len(ids)}</b> FILES.", K.back())
    await upload.announce_link(context, q.message.chat_id, token, len(ids), f"Batch ({len(ids)} files)")


@action("range")
async def a_range(update, context, args):
    if not S.get("db_channel"):
        await _need_db_channel(update)
        return
    await ask(update, context, "range_first",
              head("🔢", "Post Range", "STEP 1/2 ▸ FORWARD THE <b>FIRST</b> POST FROM THE DATABASE CHANNEL, OR SEND ITS LINK."))


@state("range_first")
async def st_range_first(update, context):
    pid = extract_post_id(update.effective_message, S.get("db_channel")["id"])
    if pid is None:
        await warn(update, "NOT A DATABASE CHANNEL POST. FORWARD IT OR SEND ITS LINK.")
        return
    context.user_data["range_first"] = pid
    context.user_data["state"] = "range_last"
    await update.effective_message.reply_text("STEP 2/2 ▸ FORWARD THE <b>LAST</b> POST OF THE RANGE.",
                                              reply_markup=K.cancel())


@state("range_last")
async def st_range_last(update, context):
    msg = update.effective_message
    last = extract_post_id(msg, S.get("db_channel")["id"])
    first = context.user_data.get("range_first")
    if last is None or first is None or last < first or last - first + 1 > MAX_RANGE:
        await warn(update, f"SEND A LAST POST AFTER THE FIRST ONE (MAX {MAX_RANGE} POSTS).")
        return
    ids = list(range(first, last + 1))
    label = f"Range {first}-{last}"
    token = await db.create_link(ids, update.effective_user.id, label)
    for k in TEMP_KEYS:
        context.user_data.pop(k, None)
    await upload.announce_link(context, msg.chat_id, token, len(ids), label)


@action("links")
async def a_links(update, context, args):
    page = int(args[0]) if args else 0
    uid = update.effective_user.id
    creator = None if is_owner(uid) else uid
    total = await db.count_links(creator)
    rows = [[nm(f"🔗 {r['label'][:28]} · {r['views']}👁", f"adm:lk:{r['_id']}")]
            for r in await db.list_links(page * PAGE, PAGE, creator)]
    rows.append(pager(page, -(-total // PAGE), "adm:links"))
    await show(update,
               head("🔗", "My Links", f"TOTAL ▸ <b>{total}</b>\n\nTAP A LINK TO VIEW OR DELETE IT." if total
                    else "NO LINKS YET. SEND A FILE TO CREATE ONE."),
               kb(rows, ub("🔙 Back", "adm:home")))


@action("lk")
async def a_lk(update, context, args):
    link = await db.get_link(args[0])
    if not link:
        await show(update, "⚠️ LINK NOT FOUND. IT MAY BE DELETED.", K.back("links"))
        return
    await show(update,
               f"🔗 <b>{esc(link['label'])}</b>\n\n"
               f"📁 FILES ▸ <b>{len(link['ids'])}</b> · 👁 VIEWS ▸ <b>{link['views']}</b>\n\n"
               f"<code>{share_link(context.bot.username, link['_id'])}</code>",
               kb([[ub("🗑 Delete Link", f"adm:lkdel:{link['_id']}")]], ub("🔙 Back", "adm:links")))


@action("lkdel")
async def a_lkdel(update, context, args):
    ids = await db.purge_link(args[0])               # link + files + posts + progress, all gone from MongoDB
    await drop_channel_msgs(context.bot, ids)        # and its copies in the Database Channel
    await show(update, "🗑 <b>LINK DELETED</b>\n\n" + hl("REMOVED FROM THE DATABASE FOR GOOD. IT CANNOT BE RESTORED."),
               K.back("links"))
