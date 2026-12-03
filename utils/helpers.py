"""
utils/helpers.py
Shared helpers: admin decorators, flood-wait retry, forwarded-message parsing,
caption templating, throttled owner notices.
"""
import asyncio
import html
import logging
import re
import time
from functools import wraps

from telegram.error import RetryAfter, TelegramError

import config
from database.db import settings as S

log = logging.getLogger(__name__)


# ------------------------------------------------------------ permissions
def is_owner(uid: int) -> bool:
    return uid == config.OWNER_ID


def is_admin(uid: int) -> bool:
    return uid == config.OWNER_ID or uid in S.get("admins")


async def _deny(update):
    """Callback queries get a popup; plain messages from non-admins are silently ignored."""
    q = update.callback_query
    if q:
        try:
            await q.answer("⛔ NOT ALLOWED", show_alert=True)
        except TelegramError:
            pass


def admin_only(func):
    """Decorator for every admin handler."""
    @wraps(func)
    async def wrapper(update, context, *a, **kw):
        user = update.effective_user
        if not user or not is_admin(user.id):
            return await _deny(update)
        return await func(update, context, *a, **kw)
    return wrapper


def owner_only(func):
    """Decorator for owner-only screens (admin management)."""
    @wraps(func)
    async def wrapper(update, context, *a, **kw):
        user = update.effective_user
        if not user or not is_owner(user.id):
            return await _deny(update)
        return await func(update, context, *a, **kw)
    return wrapper


# ------------------------------------------------------------ instant button feedback
_bg: set = set()


def answer_soon(q, *args, **kwargs):
    """Stop the button's loading spinner WITHOUT making the real work wait for that round trip.
    answerCallbackQuery runs in the background while the screen is already being edited / built."""
    async def _go():
        try:
            await q.answer(*args, **kwargs)
        except TelegramError:                       # query too old / already answered: nothing to do
            pass
    t = asyncio.ensure_future(_go())
    _bg.add(t)
    t.add_done_callback(_bg.discard)


# ------------------------------------------------------------ flood control
def retry_seconds(e: RetryAfter) -> float:
    ra = e.retry_after
    return float(ra.total_seconds() if hasattr(ra, "total_seconds") else ra)


async def call(fn, *args, **kwargs):
    """Await a Bot API call, sleeping and retrying when Telegram says RetryAfter."""
    for _ in range(4):
        try:
            return await fn(*args, **kwargs)
        except RetryAfter as e:
            wait = retry_seconds(e) + 1
            log.warning("Flood wait: sleeping %.0fs", wait)
            await asyncio.sleep(wait)
    return await fn(*args, **kwargs)  # last attempt: let the error propagate


_last_notice: dict = {}
MAIN = {"bot": None}      # the main bot (set in main.py). Channel bots (utils/chanbots.py) never talk to the owner / check force-sub themselves


def main_bot(bot=None):
    """The main bot when it is known, else `bot`. The owner started ONLY the main bot, and only the main bot is admin in the
    force-sub channels - so owner notices and membership checks always go through it, whichever bot a user is talking to."""
    return MAIN["bot"] or bot


async def notify_owner(bot, key: str, text: str, every: int = 3600):
    """Tell the owner about a config problem, at most once per `every` seconds per key."""
    now = time.time()
    if now - _last_notice.get(key, 0) < every:
        return
    _last_notice[key] = now
    try:
        await main_bot(bot).send_message(config.OWNER_ID, text)
    except TelegramError:
        pass


# ------------------------------------------------------------ templating
def render_caption(template: str, user) -> str:
    """Fill {first_name} and {mention} placeholders (HTML-safe)."""
    return (template
            .replace("{first_name}", html.escape(user.first_name or ""))
            .replace("{mention}", user.mention_html()))


# ------------------------------------------------------------ parsing admin input
def extract_chat_ref(msg):
    """Channel from the picker, a forwarded message, a numeric ID, @username or t.me/username link."""
    shared = getattr(msg, "chat_shared", None)
    if shared is not None:
        return shared.chat_id
    origin = msg.forward_origin
    if origin is not None:
        chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
        return chat.id if chat else None
    if msg.text:
        t = msg.text.strip()
        if re.fullmatch(r"-?\d+", t):
            return int(t)
        m = re.fullmatch(r"(?:https?://t\.me/|@)?([A-Za-z][A-Za-z0-9_]{3,})/?", t)
        if m:
            return "@" + m.group(1)
    return None


def extract_user_id(msg):
    """User id from a forwarded message or typed digits (None if hidden / invalid)."""
    origin = msg.forward_origin
    if origin is not None:
        user = getattr(origin, "sender_user", None)
        return user.id if user else None
    if msg.text and re.fullmatch(r"\d{5,}", msg.text.strip()):
        return int(msg.text.strip())
    return None


def extract_post_id(msg, channel_id: int):
    """Message id of a DB-channel post: a forward from that channel, or a t.me post link."""
    origin = msg.forward_origin
    if origin is not None:
        chat = getattr(origin, "chat", None)
        if chat is not None and chat.id == channel_id:
            return origin.message_id
        return None
    if msg.text:
        m = re.search(r"t\.me/(?:c/)?[\w]+/(\d+)", msg.text)
        if m:
            return int(m.group(1))
    return None


async def drop_channel_msgs(bot, ids) -> int:
    """Delete these messages from the Database Channel (best effort, 100 per call). Returns how many were asked for."""
    ids = sorted({int(i) for i in ids or [] if i})
    channel = S.get("db_channel")
    if not ids or not channel:
        return 0
    for i in range(0, len(ids), 100):
        try:
            await bot.delete_messages(channel["id"], ids[i:i + 100])
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                await bot.delete_messages(channel["id"], ids[i:i + 100])
            except TelegramError as e2:
                log.warning("Could not delete channel messages: %s", e2)
        except TelegramError as e:
            log.warning("Could not delete channel messages: %s", e)
    return len(ids)
