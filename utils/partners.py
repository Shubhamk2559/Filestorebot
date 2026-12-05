"""
utils/partners.py - PARTNER PROGRAMME.

A user applies in the Mini App (utils/partner_web.py, /partner) -> the owner approves in Panel -> Partners ->
the partner sends his OWN bot token in the Mini App -> his bot starts inside this same process.

How a partner bot works (it reuses utils/chanbots.py, so nothing of the existing flow is duplicated):
  * the bot is registered as a "channel bot" whose id is the PARTNER'S USER ID (ap_channels doc with partner=True,
    hidden from the Autoposter). Force-sub, ad gate, daily limit, stats and permanent links therefore work like for
    any channel bot, and the ads are ALWAYS the owner's (main zone / networks): a partner cannot set his own zone.
  * the partner uploads videos to HIS bot; they go to the OWNER's SaveFiles account (utils/savefiles.py), folder per
    partner. Nothing is stored in the Database Channel.
  * users open  https://<domain>/<token>?c=<partner id>  -> partner bot -> force-sub -> ad -> STREAM message
    (Watch button = player page /w/..., plus a SaveFiles link).
"""
import hashlib
import hmac
import logging
import re
import time

from telegram import InlineKeyboardMarkup, WebAppInfo
from telegram import InlineKeyboardButton as B
from telegram.error import TelegramError

import config
from database import db
from database.db import settings as S
from utils import chanbots
from utils import savefiles as SF
from utils.helpers import call, notify_owner
from utils.ui import esc, head, hl

log = logging.getLogger(__name__)

STATUSES = ("pending", "approved", "rejected", "suspended")
STREAM_TTL = 6 * 3600                  # a Watch button stays valid this long
REAPPLY_AFTER = 24 * 3600              # a rejected user may apply again after this
MAX_LINKS_SHOWN = 8


def col():
    return db.partners_col


async def get(uid):
    return await col().find_one({"_id": uid}) if uid is not None else None


async def is_active(uid) -> bool:
    p = await get(uid)
    return bool(p and p.get("status") == "approved")


def is_partner_bot(cid) -> bool:
    return cid in chanbots.runtime.partner_ids


def app_url() -> str:
    return f"{config.BASE_URL}/partner" if config.BASE_URL.startswith("https://") else ""


def app_button(text="🤝 PARTNER PROGRAM"):
    url = app_url()
    return B(text, web_app=WebAppInfo(url=url)) if url else None


def _clean(text, n: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


# ------------------------------------------------------------------ application / decisions
async def apply(user: dict, channel: str, about: str) -> dict:
    """Create / renew an application. Returns {"ok": bool, "why": str}."""
    uid = user["id"]
    channel, about = _clean(channel, 200), _clean(about, 500)
    if not S.get("partners_open"):
        return {"ok": False, "why": "Applications are closed right now."}
    if len(channel) < 3 or len(about) < 10:
        return {"ok": False, "why": "Please fill in your channel and a short description."}
    if await db.is_banned(uid):
        return {"ok": False, "why": "You cannot apply."}
    old = await get(uid)
    if old and old.get("status") in ("pending", "approved", "suspended"):
        return {"ok": False, "why": "You already have an application."}
    if old and old.get("status") == "rejected" and time.time() - old.get("decided", 0) < REAPPLY_AFTER:
        return {"ok": False, "why": "Please wait a day before applying again."}
    name = _clean(" ".join(x for x in (user.get("first_name"), user.get("last_name")) if x), 60) or str(uid)
    await col().update_one(
        {"_id": uid},
        {"$set": {"name": name, "username": user.get("username") or "", "channel": channel, "about": about,
                  "status": "pending", "created": time.time()},
         "$unset": {"decided": "", "decided_by": ""}},
        upsert=True)
    await _notify_owner_new(uid, name, user.get("username"), channel, about)
    return {"ok": True, "why": ""}


async def _notify_owner_new(uid, name, username, channel, about):
    bot = chanbots.runtime.main_bot
    if bot is None:
        return
    text = head("🤝", "New Partner Application",
                f"👤 <b>{esc(name)}</b>{' · @' + esc(username) if username else ''} · <code>{uid}</code>\n"
                f"📢 {esc(channel)}\n\n<i>{esc(about)}</i>")
    from utils.keyboards import kb, ub
    rows = [[ub("✅ Approve", f"adm:pta:{uid}"), ub("❌ Reject", f"adm:ptr:{uid}")]]
    owner = config.OWNER_ID
    try:
        await call(bot.send_message, owner, text, reply_markup=kb(rows))
    except TelegramError as e:
        log.warning("Could not notify the owner about a partner application: %s", e)


async def _tell(uid, text, button=None):
    bot = chanbots.runtime.main_bot
    if bot is None:
        return
    try:
        await call(bot.send_message, uid, text, reply_markup=InlineKeyboardMarkup([[button]]) if button else None)
    except TelegramError:
        pass                                                   # the user never started the main bot / blocked it


async def approve(uid: int, by: int) -> bool:
    r = await col().update_one({"_id": uid, "status": {"$in": ["pending", "rejected", "suspended"]}},
                               {"$set": {"status": "approved", "decided": time.time(), "decided_by": by}})
    if not r.matched_count:
        return False
    await db.ap_channels_col.update_one({"_id": uid}, {"$unset": {"suspended": ""}})
    p = await get(uid)
    if (p or {}).get("bot_username") and chanbots.runtime.running(uid) is False:      # re-approve: bring the bot back
        await _start_saved(uid)
    await _tell(uid, head("✅", "Partner Approved",
                          "YOUR APPLICATION IS APPROVED.\n" + hl("OPEN THE PARTNER APP AND CONNECT YOUR BOT TOKEN.")),
                app_button("🤝 OPEN PARTNER APP"))
    return True


async def reject(uid: int, by: int) -> bool:
    r = await col().update_one({"_id": uid, "status": "pending"},
                               {"$set": {"status": "rejected", "decided": time.time(), "decided_by": by}})
    if r.matched_count:
        await _tell(uid, head("❌", "Application Declined", "YOUR PARTNER APPLICATION WAS NOT APPROVED THIS TIME."))
    return bool(r.matched_count)


async def suspend(uid: int, by: int) -> bool:
    r = await col().update_one({"_id": uid, "status": "approved"},
                               {"$set": {"status": "suspended", "decided": time.time(), "decided_by": by}})
    if not r.matched_count:
        return False
    await db.ap_channels_col.update_one({"_id": uid}, {"$set": {"suspended": True}})
    await chanbots.runtime.stop(uid)                           # his bot goes offline, his links stop working
    await _tell(uid, head("⏸", "Partner Paused", "YOUR PARTNER ACCOUNT WAS PAUSED BY THE OWNER."))
    return True


async def _start_saved(uid: int):
    ch = await db.ap_get_channel(uid)
    tok = db.chan_bot(ch).get("token")
    if tok:
        chanbots.runtime.partner_ids.add(uid)
        try:
            await chanbots.runtime.start(uid, tok)
        except Exception as e:
            chanbots.runtime.errors[uid] = str(e)[:200]
            log.warning("Partner bot %s could not start: %s", uid, e)


# ------------------------------------------------------------------ bot token
async def connect(uid: int, token: str) -> dict:
    """Validate the partner's bot token and start his bot. Returns {"ok", "why", "username"}."""
    p = await get(uid)
    if not p or p.get("status") != "approved":
        return {"ok": False, "why": "Your account is not approved."}
    token = (token or "").strip()
    if not chanbots.TOKEN_RE.match(token):
        return {"ok": False, "why": "That does not look like a bot token. Copy it exactly from @BotFather."}
    if token == config.BOT_TOKEN or token == S.get("support_token"):
        return {"ok": False, "why": "Use a NEW bot of your own (create it in @BotFather)."}
    if await db.ap_channels_col.find_one({"bot.token": token, "_id": {"$ne": uid}}, {"_id": 1}):
        return {"ok": False, "why": "This bot is already used by someone else."}
    await db.ap_channels_col.update_one(
        {"_id": uid},
        {"$set": {"partner": True, "title": f"🤝 {p.get('name', uid)}", "enabled": False},
         "$setOnInsert": {"slots": [], "done": [], "created": time.time(), "loop": True}},
        upsert=True)
    chanbots.runtime.partner_ids.add(uid)
    try:
        name = await chanbots.runtime.start(uid, token)
    except ValueError as e:
        return {"ok": False, "why": str(e)}
    except Exception as e:
        log.info("Partner %s: token rejected: %s", uid, type(e).__name__)
        return {"ok": False, "why": "Telegram did not accept this token. Check it and try again."}
    await db.ap_set_bot(uid, token=token, username=name)
    await db.ap_bot_secret(uid)
    await col().update_one({"_id": uid}, {"$set": {"bot_username": name, "bot_at": time.time()}})
    return {"ok": True, "why": "", "username": name}


async def disconnect(uid: int):
    await chanbots.runtime.stop(uid)
    await db.ap_clear_bot(uid)
    await col().update_one({"_id": uid}, {"$unset": {"bot_username": "", "bot_at": ""}})


# ------------------------------------------------------------------ stats / folder
async def stats(uid: int) -> dict:
    pipeline = [{"$match": {"partner": uid}},
                {"$group": {"_id": None, "links": {"$sum": 1}, "views": {"$sum": "$views"},
                            "files": {"$sum": {"$size": {"$ifNull": ["$sf", []]}}}}}]
    agg = await db.links_col.aggregate(pipeline).to_list(1)
    a = agg[0] if agg else {}
    week = await db.bot_stat_sum(uid, 7)
    return {"links": a.get("links", 0), "files": a.get("files", 0), "views": a.get("views", 0),
            "users": await db.bot_user_count(uid), "views7": int((week or {}).get("views", 0))}


async def ensure_folder(uid: int):
    p = await get(uid) or {}
    if p.get("fld"):
        return p["fld"]
    try:
        fld = await SF.folder_create(f"partner-{uid}")
    except SF.SFError as e:
        log.warning("SaveFiles folder for %s failed: %s", uid, e)
        return None
    if fld:
        await col().update_one({"_id": uid}, {"$set": {"fld": fld}})
    return fld or None


# ------------------------------------------------------------------ signed stream URLs (Watch button)
def _secret() -> bytes:
    return hashlib.sha256(f"stream:{config.BOT_TOKEN}".encode()).digest()


def _sig(token: str, i: int, uid: int, exp: int) -> str:
    return hmac.new(_secret(), f"{token}:{i}:{uid}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def stream_url(token: str, i: int, uid: int) -> str:
    exp = int(time.time()) + STREAM_TTL
    return f"{config.BASE_URL}/w/{token}/{i}?u={uid}&e={exp}&s={_sig(token, i, uid, exp)}"


def stream_ok(token: str, i: int, uid, exp, sig) -> bool:
    try:
        uid, exp = int(uid), int(exp)
    except (TypeError, ValueError):
        return False
    return exp > time.time() and hmac.compare_digest(_sig(token, i, uid, exp), str(sig or ""))


# ------------------------------------------------------------------ delivery (called by handlers/start.py for links with "sf")
def _dur(sec) -> str:
    sec = int(sec or 0)
    if sec <= 0:
        return ""
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _size(n) -> str:
    n = int(n or 0)
    if n <= 0:
        return ""
    return f"{n / 1073741824:.2f} GB" if n >= 1073741824 else f"{n / 1048576:.0f} MB"


async def deliver_stream(bot, chat_id: int, link: dict) -> int:
    """Send one STREAM message per file: Watch (player Mini App) + SaveFiles link. Returns how many were sent."""
    from utils.keyboards import link as url_btn
    pid = link.get("chan") if link.get("chan") is not None else link.get("partner")
    if not await is_active(pid) or not config.BASE_URL.startswith("https://"):
        return 0
    sent = 0
    for i, f in enumerate(link.get("sf") or []):
        meta = " · ".join(x for x in (_dur(f.get("len")), _size(f.get("size"))) if x)
        text = head("🎬", "Ready To Watch", f"<b>{esc(f.get('name') or 'Video')}</b>" + (f"\n{meta}" if meta else ""))
        rows = [[B("▶️ WATCH ONLINE", web_app=WebAppInfo(url=stream_url(link["_id"], i, chat_id)))],
                [url_btn("🔗 OPEN IN SAVEFILES", SF.watch_url(f["code"]), raw=False)]]
        try:
            await call(bot.send_message, chat_id, text, reply_markup=InlineKeyboardMarkup(rows))
            sent += 1
        except TelegramError as e:
            log.info("stream message failed for %s: %s", chat_id, e)
            if "blocked" in str(e).lower() or "deactivated" in str(e).lower():
                break
    if sent:
        await db.inc_views(link["_id"])
        await db.bot_stat_inc(chanbots.runtime.key_of(bot), views=1)
    return sent


async def warn_owner(key: str, text: str):
    bot = chanbots.runtime.main_bot
    if bot is not None:
        await notify_owner(bot, key, text, every=1800)
