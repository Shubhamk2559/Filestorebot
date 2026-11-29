"""
utils/membership.py
Force-subscribe check for MANY channels using get_chat_member with a small cache.
 * Every Autoposter channel can have its OWN force-sub list (database.db.ap_fsub); a channel without one uses the
   global Force-Sub of the panel.
 * A force-sub channel with a JOIN-REQUEST link (req=True): a user who sent the request counts as joined. The bot only
   REMEMBERS the request (on_join_request) - it never approves it, the channel admin does.
 * Only positive results are cached (300 s) so the "I've Joined" button re-checks instantly.
 * If the bot lost admin rights / a channel was deleted, users are NOT blocked;
   the owner gets a throttled warning instead.
"""
import asyncio
import html
import logging
import time

from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from database import db
from database.db import settings as S
from utils.helpers import main_bot, notify_owner, retry_seconds

log = logging.getLogger(__name__)
CACHE_TTL = 300
_cache: dict = {}  # (user_id, chat_id) -> expiry timestamp


async def _is_member(bot, user_id: int, ch: dict) -> bool:
    bot = main_bot(bot)          # the MAIN bot is admin in the force-sub channels (a channel bot is not) - it does the check
    key = (user_id, ch["id"])
    now = time.time()
    if _cache.get(key, 0) > now:
        return True
    for _ in range(2):
        try:
            m = await bot.get_chat_member(ch["id"], user_id)
            ok = m.status in ("member", "administrator", "creator") or (
                m.status == "restricted" and getattr(m, "is_member", False))
            if not ok and ch.get("req") and await db.jr_has(ch["id"], user_id):
                ok = True                # sent a join request through the bot's request link -> counts as joined
            if ok:
                if len(_cache) > 50000:  # keep memory bounded
                    _cache.clear()
                _cache[key] = now + CACHE_TTL
            return ok
        except RetryAfter as e:
            await asyncio.sleep(retry_seconds(e) + 1)
        except (BadRequest, Forbidden) as e:
            text = str(e).lower()
            if "user not found" in text or "participant_id_invalid" in text:
                return False
            # Bot not admin / channel removed -> don't lock users out, warn the owner.
            log.warning("Force-sub check failed for %s: %s", ch["id"], e)
            await notify_owner(
                bot, f"fsub{ch['id']}",
                f"⚠️ <b>FORCE-SUB CHECK FAILED</b>\n\n<b>{html.escape(str(ch.get('title')))}</b>\n"
                f"<code>{html.escape(str(e))}</code>\n\n"
                "MAKE SURE THE BOT IS ADMIN THERE, OR REMOVE THE CHANNEL.\nUSERS ARE NOT BLOCKED MEANWHILE.")
            return True
        except TelegramError as e:
            log.warning("Membership check error: %s", e)
            return True
    return True


async def channels_for(cid=None) -> list:
    """The force-sub channels that apply to Autoposter channel `cid` (None = unknown / main bot without a link).
    The channel's own list wins; no own list -> the global Force-Sub (when it is ON)."""
    own, on = await db.ap_fsub(cid)
    if own:
        return own if on else []
    if not S.get("fsub_enabled"):
        return []
    return list(S.get("fsub_channels") or [])


async def get_missing(bot, user_id: int, cid=None) -> list:
    """Return the force-sub channels the user has NOT joined (empty list = all good).
    cid = the Autoposter channel the link / bot belongs to (decides which force-sub list is used)."""
    channels = await channels_for(cid)
    if not channels:
        return []
    results = await asyncio.gather(*(_is_member(bot, user_id, c) for c in channels))
    return [c for c, ok in zip(channels, results) if not ok]


async def on_join_request(update, context):
    """A user asked to join a chat the bot is admin of. NOTHING is approved or sent here - the request is only
    remembered when the chat is a force-sub channel with a request link, so the user can pass the force-sub gate.
    (The channel admin approves the request in Telegram, whenever he wants.)"""
    req = update.chat_join_request
    if not req or not req.from_user:
        return
    chat_id = req.chat.id
    if any(c.get("id") == chat_id for c in (S.get("fsub_channels") or [])) or await _is_chan_fsub(chat_id):
        await db.jr_add(chat_id, req.from_user.id)


async def _is_chan_fsub(chat_id: int) -> bool:
    """Is this chat in the own force-sub list of any Autoposter channel?"""
    return bool(await db.ap_channels_col.find_one({"fsub.id": chat_id}, {"_id": 1}))
