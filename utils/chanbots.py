"""
utils/chanbots.py - ONE OWN BOT PER AUTOPOSTER CHANNEL.

Panel -> Autoposter -> channel -> 🤖 BOT: the owner sends a bot token (from @BotFather) and that bot becomes the bot of the channel:

  * every post of the channel (old and new) opens ITS bot:  post button -> https://<domain>/<token>?c=<channel id>
    -> redirect to  t.me/<channel bot>?start=<token>   (utils/web.py).  Change / reconnect the token later and
    all old posts follow, exactly like the main bot's permanent links.
  * the channel bot runs inside this same process (long polling, like the Support Bot) and does the whole user flow:
    /start <token> -> force-subscribe -> daily limit -> Monetag ad gate (Mini App) -> files.
  * the bot has its OWN Monetag zone id, SDK url and Postback URL (secret). No own zone -> it uses the main zone.
  * a channel WITHOUT a token keeps working through the main bot, nothing changes for it.

What a channel bot needs from you
  * be ADMIN of the Database Channel (it copies the files from there)  <- the panel checks this and tells you
  * nothing else: it does not need to be admin of the Autoposter channel (the main bot still publishes the posts) and
    it does not need to be admin of the force-sub channels (the main bot checks the membership for it).

The module keeps one tiny registry (`runtime`):  which channel -> which running bot / username / token.
"""
import asyncio
import logging
import re

from telegram.constants import ParseMode
from telegram.error import Conflict, NetworkError, TelegramError
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler, CommandHandler, Defaults, MessageHandler, filters)

import config
from database import db
from database.db import settings as S
from utils.helpers import is_admin, notify_owner
from utils.ui import esc, head, hl

log = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")
ALLOWED = ["message", "callback_query"]
MAIN = "main"            # stats key of the main bot


class Runtime:
    """Starts / stops the channel bots next to the main bot."""

    def __init__(self):
        self.apps: dict = {}        # channel id -> running Application
        self.names: dict = {}       # channel id -> bot username
        self.by_token: dict = {}    # bot token -> channel id
        self.errors: dict = {}      # channel id -> why it could not start (shown in the panel)
        self.partner_ids: set = set()   # ids (= partner user ids) whose bot is a PARTNER bot (utils/partners.py)
        self.main_bot = None

    # ------------------------------------------------------------ lookups (cheap, no I/O)
    def running(self, cid) -> bool:
        return cid in self.apps

    def username(self, cid):
        """Username of the channel's bot, or None (no bot / not running -> the main bot is used)."""
        return self.names.get(cid) if cid in self.apps else None

    def bot(self, cid):
        app = self.apps.get(cid)
        return app.bot if app else None

    def token_of(self, cid):
        app = self.apps.get(cid)
        return app.bot.token if app else None

    def tokens(self) -> list:
        return [a.bot.token for a in self.apps.values()]

    def chan_of(self, bot):
        """Channel id when `bot` is a channel bot, None for the main bot."""
        return self.by_token.get(getattr(bot, "token", None))

    def key_of(self, bot):
        """Stats key of a bot object: the channel id of a channel bot, else "main"."""
        cid = self.chan_of(bot)
        return MAIN if cid is None else cid

    def handoff(self, link):
        """Username of the bot that must serve this link (the bot of its Autoposter channel), or None = the main bot."""
        cid = (link or {}).get("chan")
        return self.username(cid) if cid is not None else None

    # ------------------------------------------------------------ application
    def _build(self, token: str, cid=None):
        app = (ApplicationBuilder().token(token)
               .defaults(Defaults(parse_mode=ParseMode.HTML))
               .concurrent_updates(64)
               .connection_pool_size(32).pool_timeout(15).connect_timeout(10).read_timeout(30).write_timeout(30)
               .get_updates_connection_pool_size(1).get_updates_read_timeout(40).get_updates_connect_timeout(10)
               .build())
        private = filters.ChatType.PRIVATE
        from handlers import start as H                      # lazy: handlers.start imports utils.ads, which imports this module
        if cid in self.partner_ids:                          # the partner himself: upload / panel (everybody else: normal user flow below)
            from utils import partner_bot as PB
            mine = private & filters.User(user_id=cid)
            app.add_handler(CallbackQueryHandler(PB.on_cb, pattern=r"^pt:"))
            app.add_handler(MessageHandler(mine & (filters.VIDEO | filters.Document.ALL | filters.ANIMATION), PB.on_media))
            app.add_handler(MessageHandler(mine & filters.TEXT & ~filters.COMMAND, PB.on_text))
            app.add_handler(MessageHandler(mine & ~filters.COMMAND & ~filters.TEXT, PB.on_text))   # forwarded media etc. -> panel
        app.add_handler(CommandHandler("start", on_start, filters=private))
        app.add_handler(CallbackQueryHandler(H.check_callback, pattern=r"^chk:"))   # "Verify" / "I've joined"
        app.add_handler(MessageHandler(private & ~filters.COMMAND, on_text))
        app.add_error_handler(self._on_error)
        return app

    async def _on_error(self, update, context):
        if isinstance(context.error, Conflict):
            log.warning("Channel bot: another instance uses this token - only one may run")
        elif isinstance(context.error, NetworkError):
            log.warning("Channel bot network error: %s", context.error)
        else:
            log.error("Channel bot error", exc_info=context.error)

    async def start(self, cid: int, token: str) -> str:
        """Start polling with `token` for channel `cid`; returns the bot's username. Raises on a bad token."""
        await self.stop(cid)
        other = self.by_token.get(token)
        if other is not None and other != cid:
            raise ValueError("this bot token is already used by another channel")
        app = self._build(token, cid)
        try:
            await app.initialize()                     # get_me -> InvalidToken for a wrong token
            await app.start()
            await app.updater.start_polling(allowed_updates=ALLOWED, timeout=30)
        except Exception:
            await self._teardown(app)
            raise
        self.apps[cid], self.names[cid], self.by_token[token] = app, app.bot.username, token
        self.errors.pop(cid, None)
        log.info("Channel bot @%s started for channel %s", app.bot.username, cid)
        return app.bot.username

    @staticmethod
    async def _teardown(app):
        for step in (app.updater.stop, app.stop, app.shutdown):      # each one is allowed to fail (not started yet)
            try:
                await step()
            except Exception as e:
                log.debug("channel bot stop: %s", e)

    async def stop(self, cid: int):
        app = self.apps.pop(cid, None)
        self.names.pop(cid, None)
        if cid in self.partner_ids:
            from utils import partner_bot as PB
            await PB.mt.close(cid)                           # his big-file session goes with his bot
        if app:
            self.by_token.pop(app.bot.token, None)
            await self._teardown(app)

    async def stop_all(self):
        await asyncio.gather(*(self.stop(c) for c in list(self.apps)), return_exceptions=True)

    async def boot(self, main_bot):
        """Called at start-up (and after a restore): reconnect every saved channel bot. Never raises."""
        self.main_bot = main_bot
        chans = await db.ap_bot_channels()

        async def one(ch):
            cid, b = ch["_id"], db.chan_bot(ch)
            if ch.get("partner"):
                self.partner_ids.add(cid)
            try:
                name = await self.start(cid, b["token"])
                if name != b.get("username"):
                    await db.ap_set_bot(cid, username=name)
            except Exception as e:
                self.errors[cid] = str(e)[:200]
                log.warning("Channel bot of %s could not start: %s", cid, e)
                await notify_owner(main_bot, f"cb_boot_{cid}",
                                   head("⚠️", "Channel Bot Not Running",
                                        f"<b>{esc(ch.get('title'))}</b> USES THE MAIN BOT UNTIL YOU FIX IT.\n"
                                        f"<code>{esc(e)}</code>\n\n"
                                        + hl("AUTOPOSTER ▸ CHANNEL ▸ 🤖 BOT ▸ CHANGE TOKEN.")), every=900)

        await asyncio.gather(*(one(c) for c in chans), return_exceptions=True)

    async def reload(self):
        """Restart all channel bots from the database (after a backup restore)."""
        await self.stop_all()
        await self.boot(self.main_bot)

    # ------------------------------------------------------------ connect / disconnect (used by the panel)
    async def connect(self, cid: int, token: str) -> str:
        """Validate `token`, start the bot and save it for channel `cid`. Returns the username. Raises ValueError with a
        user-readable reason, or the Telegram error for a token Telegram does not accept."""
        token = (token or "").strip()
        if not TOKEN_RE.match(token):
            raise ValueError("that does not look like a bot token - send it exactly as copied from @BotFather")
        if token == config.BOT_TOKEN:
            raise ValueError("that is the MAIN bot's token - a channel needs its own, separate bot")
        if token == S.get("support_token"):
            raise ValueError("that is the Support Bot's token - a channel needs its own, separate bot")
        if await db.ap_channels_col.find_one({"bot.token": token, "_id": {"$ne": cid}}, {"_id": 1}):
            raise ValueError("this bot token is already used by another channel")
        name = await self.start(cid, token)
        await db.ap_set_bot(cid, token=token, username=name)
        await db.ap_bot_secret(cid)
        return name

    async def disconnect(self, cid: int):
        await self.stop(cid)
        await db.ap_clear_bot(cid)

    async def db_access(self, cid: int):
        """(ok, why): can this channel bot read the Database Channel (it copies the files from there)?"""
        bot, channel = self.bot(cid), S.get("db_channel")
        if bot is None:
            return False, "BOT IS NOT RUNNING"
        if not channel:
            return False, "DATABASE CHANNEL IS NOT SET"
        try:
            m = await bot.get_chat_member(channel["id"], bot.id)
        except TelegramError as e:
            return False, f"ADD @{bot.username} AS ADMIN IN THE DATABASE CHANNEL ({str(e)[:60]})"
        if m.status in ("administrator", "creator"):
            return True, ""
        return False, f"MAKE @{bot.username} ADMIN IN THE DATABASE CHANNEL"


runtime = Runtime()


# ===================================================================== what a channel bot answers
async def on_start(update, context):
    """/start [token] in a channel bot: the same user flow as the main bot (force-sub -> limit -> ad -> files)."""
    from handlers import start as H
    user, msg = update.effective_user, update.effective_message
    cid = runtime.chan_of(context.bot)
    if cid is None or not user or not msg:
        return
    admin = is_admin(user.id)
    token = context.args[0] if context.args else ""
    # ban check, "user seen" write and link lookup are independent -> one wait instead of three
    banned, _, link = await asyncio.gather(db.is_banned(user.id), db.bot_user_seen(cid, user.id),
                                           db.get_link(token) if token else asyncio.sleep(0))
    context.user_data.clear()
    if banned and not admin:
        await msg.reply_text(head("🚫", "Banned", hl("YOU CANNOT USE THIS BOT.")))
        return
    if not token and cid in runtime.partner_ids and user.id == cid:       # the partner opens his own bot -> his panel
        from utils import partner_bot as PB
        await PB.send_panel(update, context)
        return
    if not token:
        if admin:
            main = runtime.main_bot.username if runtime.main_bot else ""
            await msg.reply_text(head("ℹ️", "Channel Bot", f"THE ADMIN PANEL IS IN THE MAIN BOT{' @' + esc(main) if main else ''}."))
        else:
            await H.send_gate(context, user, msg.chat_id, token="")
        return
    await H.handle_token(context, user, msg.chat_id, token, link)


async def on_text(update, context):
    """A normal user typed something: point him to the Support Bot (when connected). The owner is in the main bot."""
    from utils import support as SUP
    await SUP.hint(update)
