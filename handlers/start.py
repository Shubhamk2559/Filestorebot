"""
handlers/start.py
The ONLY typed command: /start.
  admin, no token  -> admin panel
  user, no token   -> join screen (channel buttons + "Verify")
  with token       -> force-sub check -> deliver files (or show the join screen)
Also: the "✅ I've Joined" / "Verify" callback and the file delivery routine.
"""
import asyncio
import logging
import time

from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from database import db
from database.db import settings as S
from handlers import admin
from utils.helpers import answer_soon, call, is_admin, notify_owner, render_caption, retry_seconds
from utils import ads
from utils import chanbots
from utils import premium
from utils import support as SUP
from utils.keyboards import grid, kb, link as url_btn, ub
from utils.ui import esc, head, hl
from utils.membership import channels_for, get_missing

log = logging.getLogger(__name__)
GATE_TEXT = (
    "👋 <b>HELLO {mention}</b>\n\n"
    "JOIN ALL CHANNELS BELOW, THEN TAP <b>VERIFY</b>."
)
USER_GONE = ("blocked", "deactivated", "can't initiate", "user is deleted")

COOLDOWN_SECONDS = 5          # gap between two link opens per user (admins exempt)
_last_open: dict = {}         # user_id -> monotonic time of the last accepted link open


# ------------------------------------------------------------------ /start
async def start_cmd(update, context: ContextTypes.DEFAULT_TYPE):
    user, msg = update.effective_user, update.effective_message
    token = context.args[0] if context.args else ""
    if token:                                  # user row + link lookup in parallel (two DB round trips -> one wait)
        banned, link = await asyncio.gather(db.touch_user(user.id), db.get_link(token))
    else:
        banned, link = await db.touch_user(user.id), None   # register + ban check in ONE database round trip
    context.user_data.clear()  # drop any half-finished admin prompt

    if banned and not is_admin(user.id):
        await msg.reply_text(head("🚫", "Banned", hl("YOU CANNOT USE THIS BOT.")))
        return

    if not token:
        if is_admin(user.id):
            await admin.send_panel(update, context)
        else:
            await send_gate(context, user, msg.chat_id, token="")
        return
    await handle_token(context, user, msg.chat_id, token, link)


def _chan_of_bot(bot):
    """Autoposter channel id when `bot` is a channel bot, else None (main bot)."""
    return chanbots.runtime.chan_of(bot)


async def handle_token(context, user, chat_id: int, token: str, link=None):
    if link is None:                     # callers that already fetched it pass it in (saves one DB round trip)
        link = await db.get_link(token)
    missing = []
    if link and not is_admin(user.id):   # admins bypass force-subscribe
        # the force-sub list of the Autoposter channel this link / bot belongs to (own list only)
        cid = _chan_of_bot(context.bot)
        if cid is None:
            cid = link.get("chan")
        missing = await get_missing(context.bot, user.id, cid)
    if not link:
        await call(context.bot.send_message, chat_id, head("❌", "Invalid Link", "THIS LINK IS WRONG OR REVOKED."),
                   reply_markup=SUP.markup())
        return
    if await _handoff(context.bot, user, chat_id, link):
        return
    if missing:
        await send_gate(context, user, chat_id, token, missing, cid=cid)
        return
    await request_access(context.bot, chat_id, link)


async def _handoff(bot, user, chat_id: int, link: dict) -> bool:
    """MAIN bot only: the link belongs to an Autoposter channel that has its OWN bot (an old post / worker link still points
    here) -> send the user there. Admins are served here (they test links). True = handled."""
    if chanbots.runtime.chan_of(bot) is not None or is_admin(user.id):
        return False
    name = chanbots.runtime.handoff(link)
    if not name:
        return False
    await call(bot.send_message, chat_id,
               head("🤖", "Open Our Bot", f"THIS POST OPENS IN <b>@{esc(name)}</b>.\n" + hl("TAP THE BUTTON TO GET YOUR FILES.")),
               reply_markup=kb([[url_btn(f"🤖 OPEN @{name}", f"https://t.me/{name}?start={link['_id']}", raw=True)]]
                               + SUP.row(link["_id"])))
    return True


# ------------------------------------------------------------------ join screen
async def send_gate(context, user, chat_id: int, token: str = "", missing=None, cid=None):
    """Join screen: fixed greeting + channel buttons + verify button.
    cid = Autoposter channel (decides the force-sub list); None -> the channel of this bot, else no force-sub."""
    if missing is not None:
        channels = missing
    else:
        channels = await channels_for(cid if cid is not None else _chan_of_bot(context.bot))
    rows = grid([url_btn(f"📢 {ch['title'][:28]}", ch["link"], raw=True) for ch in channels])
    rows.append([ub("✅ Verify" if token else "🔄 Verify", f"chk:{token}")])
    rows += SUP.row(token)
    if not token and chanbots.runtime.chan_of(context.bot) is None and S.get("partners_open"):
        from utils import partners
        btn = partners.app_button()
        if btn:                                     # main bot, plain /start: how to become a partner (Mini App)
            rows.append([btn])

    await call(context.bot.send_message, chat_id, render_caption(GATE_TEXT, user), reply_markup=kb(rows),
               parse_mode=ParseMode.HTML)


async def check_callback(update, context):
    """Handles 'chk:<token>' (✅ I've Joined) and 'chk:' (Try Again / Verify)."""
    q, user = update.callback_query, update.callback_query.from_user
    token = q.data.split(":", 1)[1]
    link = None
    if not is_admin(user.id):
        cid = _chan_of_bot(context.bot)
        if token and cid is None:                      # main bot: the force-sub list of the link's Autoposter channel
            link = await db.get_link(token)
            cid = (link or {}).get("chan")
        banned, missing = await asyncio.gather(db.is_banned(user.id), get_missing(context.bot, user.id, cid))
        if banned:
            await q.answer("🚫 YOU ARE BANNED.", show_alert=True)
            return
        if missing:
            names = ", ".join(c["title"] for c in missing)[:150]
            await q.answer(f"❌ JOIN FIRST ▸ {names}", show_alert=True)
            return
    answer_soon(q)
    if token:
        link_task = asyncio.ensure_future(db.get_link(token))      # fetch while the old message is being deleted
    else:
        vip_task = asyncio.ensure_future(premium.status_line(user.id))
    try:
        await q.message.delete()
    except TelegramError:
        pass
    if not token:
        vip = await vip_task
        await call(context.bot.send_message, q.message.chat_id,
                   head("✅", "Verified", "OPEN A FILE LINK TO GET YOUR FILES.\n\n"
                        + (vip if vip and premium.unlimited() else f"📊 LIMIT ▸ <b>{db.limit_value()}</b> LINKS PER DAY"
                           + (f"\n{vip}" if vip else ""))),
                   reply_markup=await premium.attach_for(user.id, SUP.markup()))
        return
    link = await link_task
    if not link:
        await call(context.bot.send_message, q.message.chat_id, head("❌", "Invalid Link", "THIS LINK IS WRONG OR REVOKED."),
                   reply_markup=SUP.markup())
        return
    if await _handoff(context.bot, user, q.message.chat_id, link):
        return
    await request_access(context.bot, q.message.chat_id, link)


# ------------------------------------------------------------------ delivery
async def _copy_one(bot, chat_id, from_chat, mid, protect, caption, safe=False):
    """copy_message with flood-wait retry; drops the caption override if Telegram rejects it.
    safe=True: the original caption holds the hidden backup code, so on failure send NO caption instead."""
    kw = dict(chat_id=chat_id, from_chat_id=from_chat, message_id=mid, protect_content=protect)
    if caption is not None:
        kw.update(caption=caption, parse_mode=ParseMode.HTML)
    for _ in range(4):
        try:
            return await bot.copy_message(**kw)
        except RetryAfter as e:
            await asyncio.sleep(retry_seconds(e) + 1)
        except BadRequest as e:
            if "caption" in kw and "chat not found" not in str(e).lower() \
                    and "message to copy not found" not in str(e).lower():
                if safe and kw["caption"] == "":
                    raise
                if safe:
                    kw["caption"] = ""
                    kw.pop("parse_mode", None)
                else:
                    kw.pop("caption")
                    kw.pop("parse_mode", None)
                continue
            raise
    return await bot.copy_message(**kw)


async def _limit_reached(bot, chat_id: int):
    pitch = ("\n" + hl("GO 💎 PREMIUM FOR NO ADS" + (" AND NO DAILY LIMIT." if premium.unlimited() else "."))) if premium.ready() else ""
    await call(bot.send_message, chat_id,
               head("🚫", "Daily Limit Reached", f"ONLY <b>{db.limit_value()}</b> LINKS PER DAY.\n" + hl("COME BACK TOMORROW (RESETS 12:00 AM IST).") + pitch),
               parse_mode=ParseMode.HTML, reply_markup=await premium.attach_for(chat_id, SUP.markup()))


async def request_access(bot, chat_id: int, link: dict):
    """Entry point for a user who passed force-subscribe: cooldown -> daily limit -> Monetag ad gate -> files."""
    free = bool(link.get("no_ads"))              # Duo Reel post: the image link is a free preview (no ad, no limit)
    vip = not is_admin(chat_id) and await premium.is_active(chat_id)   # Premium member: no ad gate, no cooldown
    if not is_admin(chat_id) and not vip:
        wait = COOLDOWN_SECONDS - (time.monotonic() - _last_open.get(chat_id, 0.0))
        if wait > 0:
            await call(bot.send_message, chat_id,
                       head("⏳", "Please Wait", f"NEXT LINK IN <b>{int(wait) + 1}</b> SEC."),
                       parse_mode=ParseMode.HTML)
            return
        _last_open[chat_id] = time.monotonic()
        if len(_last_open) > 20000:                              # keep memory bounded
            _last_open.clear()
        cost = await db.link_cost(link)                          # channel-wise (live) setting
        if not free and cost and S.get("ads_enabled") and await db.used_today(chat_id) + cost > db.limit_value():
            await _limit_reached(bot, chat_id)                  # don't make them watch an ad for nothing
            return
    if not free and not vip and await ads.gate(bot, chat_id, link):   # Mini App button sent; files follow after the ad
        return
    await deliver(bot, chat_id, link)


async def web_access(bot, user, token: str) -> dict:
    """Mini App version of  /start <token> -> force-sub -> cooldown / limit -> ad -> files.  NOTHING is sent to the chat except the files.
    Returns the screen the Mini App must show next (utils/player_home.py -> POST /api/home/open):
      {"state": "gone"|"banned"|"need_start"}
      {"state": "redirect", "url"}                      the link belongs to a channel bot: open that bot
      {"state": "join", "channels": [{"title","url"}]}  force-sub: join, then call again
      {"state": "msg", "title", "text"}                 cooldown / daily limit / ad limit
      {"state": "ad", "sid"}                            watch the ad on /ad?s=<sid> (verification + delivery happen there)
      {"state": "done"}                                 files are on their way into the bot chat"""
    uid = user["id"]
    banned, link = await asyncio.gather(db.touch_user(uid), db.get_link(token))
    if banned and not is_admin(uid):
        return {"state": "banned"}
    if not link:
        return {"state": "gone"}
    if not is_admin(uid):
        cid = link.get("chan")
        missing = await get_missing(bot, uid, cid)
        if missing:
            return {"state": "join", "channels": [{"title": ch["title"][:40], "url": ch["link"]} for ch in missing]}
    if not is_admin(uid):
        name = chanbots.runtime.handoff(link)
        if name:
            return {"state": "redirect", "url": f"https://t.me/{name}?start={token}"}
    try:                                         # can the bot write to this user? (needed to forward the files)
        await bot.send_chat_action(uid, "typing")
    except Forbidden:
        return {"state": "need_start"}
    except TelegramError:
        pass

    free = bool(link.get("no_ads"))
    vip = not is_admin(uid) and await premium.is_active(uid)
    if not is_admin(uid) and not vip:
        wait = COOLDOWN_SECONDS - (time.monotonic() - _last_open.get(uid, 0.0))
        if wait > 0:
            return {"state": "msg", "title": "Please wait", "text": f"Next link in {int(wait) + 1} sec."}
        _last_open[uid] = time.monotonic()
        if len(_last_open) > 20000:
            _last_open.clear()
        cost = await db.link_cost(link)
        if not free and cost and S.get("ads_enabled") and await db.used_today(uid) + cost > db.limit_value():
            return {"state": "msg", "title": "Daily limit reached",
                    "text": f"Only {db.limit_value()} links per day. Come back tomorrow (resets 12:00 AM IST)."
                            + (" Or go Premium for no ads." if premium.ready() else "")}
    if not free and not vip:
        g = await ads.gate(bot, uid, link, web=True)
        if g:
            return g
    task = asyncio.create_task(deliver(bot, uid, link))      # files are forwarded into the bot chat
    ads._tasks.add(task)
    task.add_done_callback(ads._tasks.discard)
    return {"state": "done"}


async def deliver(bot, chat_id: int, link: dict):
    """Daily-limit gate (admins exempt). A link uses `cost` counts (default 1), however many files it has."""
    ids = [i for i in link["ids"] if i]          # slots not restored yet are None
    if not ids and link.get("sf"):               # partner link: the files live in SaveFiles (utils/partners.py)
        ids = ["sf"]
    if not ids:
        await _unavailable(bot, chat_id)
        return
    vip = premium.unlimited() and await premium.is_active(chat_id)   # Premium members (Panel -> Premium -> Unlimited)
    if is_admin(chat_id) or link.get("no_ads") or vip:      # admins, free preview links, Premium: no daily-limit count
        await _deliver(bot, chat_id, {**link, "ids": ids})
        return

    limit = db.limit_value()
    cost = await db.link_cost(link)                    # channel-wise (live) setting, default 1 (0 = free)
    if cost <= 0:
        await _deliver(bot, chat_id, {**link, "ids": ids})
        return
    granted, used = await db.claim_quota(chat_id, cost)   # atomic, one DB call
    if granted <= 0:
        await _limit_reached(bot, chat_id)
        return

    delivered = await _deliver(bot, chat_id, {**link, "ids": ids})   # ALL files of the link
    if delivered <= 0:
        await db.refund_quota(chat_id, cost)           # nothing was received -> don't burn the counts
        used = max(0, used - cost)
    _last_open[chat_id] = time.monotonic()             # cooldown starts after delivery finishes

    text = f"📊 LIMIT ▸ <b>{used}/{limit}</b> USED · <b>{max(0, limit - used)}</b> LEFT"
    if used >= limit:
        text += "\n🚫 LIMIT REACHED. RESETS 12:00 AM IST."
    if SUP.available():
        text += "\n🛟 VIDEO NOT PLAYING OR ANY PROBLEM? TAP BELOW."
    await call(bot.send_message, chat_id, text, parse_mode=ParseMode.HTML,
               reply_markup=await premium.attach_for(chat_id, SUP.markup(link["_id"])))


async def _deliver(bot, chat_id: int, link: dict) -> int:
    """Forward the link's files into the chat. Returns how many files the user actually received."""
    if link.get("sf"):                           # partner link: STREAM messages (Watch + SaveFiles), nothing is forwarded
        from utils import partners
        n = await partners.deliver_stream(bot, chat_id, link)
        if n <= 0:
            await _unavailable(bot, chat_id)
        return n
    channel = S.get("db_channel")
    if not channel:
        await call(bot.send_message, chat_id, head("⚠️", "Not Ready", "THE BOT IS NOT SET UP YET. TRY AGAIN LATER."),
                   reply_markup=SUP.markup())
        return 0
    return await deliver_forward(bot, chat_id, link, channel)


async def deliver_forward(bot, chat_id: int, link: dict, channel: dict) -> int:
    protect = S.get("protect")
    caps = await db.caption_overrides(link["ids"])   # original captions; the hidden backup code is never sent
    sent, skipped, files = [], 0, 0

    for mid in link["ids"]:
        caption = caps.get(mid)
        try:
            m = await _copy_one(bot, chat_id, channel["id"], mid, protect, caption,
                                safe=mid in caps)
            sent.append(m.message_id)
            files += 1
        except Forbidden as e:
            if any(w in str(e).lower() for w in USER_GONE):
                return files  # the user blocked the bot - nothing more to do
            await _config_problem(bot, channel, e)
            await _unavailable(bot, chat_id)
            return files
        except BadRequest as e:
            if "chat not found" in str(e).lower():
                await _config_problem(bot, channel, e)
                await _unavailable(bot, chat_id)
                return files
            skipped += 1  # message deleted from the DB channel -> skip it
            log.info("Skipping message %s: %s", mid, e)
        except TelegramError as e:
            skipped += 1
            log.warning("Delivery error: %s", e)
        await asyncio.sleep(0.05)  # gentle pacing against flood limits

    if not sent:
        await _unavailable(bot, chat_id)
        return 0

    await db.inc_views(link["_id"])
    await db.bot_stat_inc(chanbots.runtime.key_of(bot), views=1)       # views of THIS bot (main bot or channel bot)
    minutes = S.get("autodelete")
    if minutes:
        try:
            notice = await call(
                bot.send_message, chat_id,
                head("⏳", "Auto-Delete", hl(f"FILES VANISH IN <b>{minutes} MIN</b>. SAVE THEM BEFORE THEN.")), parse_mode=ParseMode.HTML)
            sent.append(notice.message_id)
        except TelegramError:
            pass
        await db.schedule_delete(chat_id, sent, minutes)
    if skipped:
        await call(bot.send_message, chat_id, f"ℹ️ <b>{skipped}</b> FILE(S) NO LONGER AVAILABLE.")
    return files


async def _unavailable(bot, chat_id):
    try:
        await bot.send_message(chat_id, head("⚠️", "Files Unavailable", "TRY AGAIN LATER."), reply_markup=SUP.markup())
    except TelegramError:
        pass


async def _config_problem(bot, channel, err):
    cb = chanbots.runtime.chan_of(bot)
    if cb is None:
        who, key, fix = "THE BOT", "dbch", "MAKE SURE THE BOT IS ADMIN THERE, OR SET THE CHANNEL AGAIN."
    else:                                              # a channel bot copies the files itself -> IT must be admin of the Database Channel
        who, key = f"THE CHANNEL BOT <b>@{esc(chanbots.runtime.username(cb))}</b>", f"dbch{cb}"
        fix = f"ADD @{esc(chanbots.runtime.username(cb))} AS ADMIN IN THE DATABASE CHANNEL. UNTIL THEN ITS USERS GET NO FILES."
    await notify_owner(
        bot, key,
        head("⚠️", "Database Channel Error", f"{who} CANNOT READ <b>{esc(channel.get('title'))}</b>\n<code>{esc(err)}</code>\n\n"
             + hl(fix)))
