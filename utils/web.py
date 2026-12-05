"""
utils/web.py - aiohttp server.

  GET /ad, POST /api/ad/*, GET /monetag/postback, GET|POST /tads/webhook, GET|POST /adsun/reward   rewarded-ad Mini App (Monetag + TADS + Adsun + Adexium, utils/ads.py)
  GET /premium, POST /api/prem/*, POST /famgateway/webhook   Premium payment page + FamGateway webhook (utils/premium.py)
  GET /<token>[?c=<chan>] permanent share link -> redirects to the current bot (or the channel's own bot) on Telegram
  GET /, /health          health checks (Koyeb / Render / Heroku / VPS)

Files are never served from here: users receive them by forwarding inside Telegram.
"""
import logging
import re
import time

from aiohttp import web

import config
from database import db
from utils import ads
from utils import chanbots
from utils import home
from utils import player_home
from utils import partner_web
from utils import premium

log = logging.getLogger(__name__)
LINK_TTL = 30  # seconds: cache link lookups so the redirect doesn't hit Mongo every time
_link_cache = db.LINK_CACHE   # shared with database.db: purge_link() clears it, so a deleted link dies instantly


async def _valid_link(token: str):
    hit = _link_cache.get(token)
    now = time.time()
    if hit and now - hit[0] < LINK_TTL:
        return hit[1]
    link = await db.get_link(token)
    _link_cache[token] = (now, link)
    if len(_link_cache) > 5000:
        _link_cache.clear()
    return link


async def open_link(request: web.Request) -> web.StreamResponse:
    """https://yourdomain/<token>  ->  the CURRENT bot (permanent link, survives a bot change).
    https://yourdomain/<token>?c=<channel id>  ->  the own bot of that Autoposter channel (else the link's channel, else the main bot)."""
    token = request.match_info["token"]
    link = await _valid_link(token)
    if not link:
        raise web.HTTPNotFound(text="This link is invalid or has been revoked.")
    c = request.query.get("c", "")
    if re.fullmatch(r"-?\d{1,20}", c):             # posted in this channel: ITS bot, or the main bot when it has none
        cb = chanbots.runtime.username(int(c))
        if not cb:                                # that channel was moved to a new one: its bot follows
            mv = await db.ap_channels_col.find_one({"moved_from": int(c)}, {"_id": 1})
            cb = chanbots.runtime.username(mv["_id"]) if mv else None
    else:                                         # old / worker links: the bot of the channel the link was made for
        cb = chanbots.runtime.handoff(link)
    if cb:
        raise web.HTTPFound(f"https://t.me/{cb}?start={token}", headers={"Cache-Control": "no-store"})
    if config.MINIAPP_FIRST:                      # main bot: open the Mini App (force-sub + ad + verify there), not the bot chat
        raise web.HTTPFound(f"{config.MINIAPP_LINK}?startapp={token}", headers={"Cache-Control": "no-store"})
    bot = request.app.get("bot")
    if not bot or not bot.username:
        raise web.HTTPServiceUnavailable(text="Please try again in a moment.")
    raise web.HTTPFound(f"https://t.me/{bot.username}?start={token}",
                        headers={"Cache-Control": "no-store"})


async def open_support(request: web.Request) -> web.StreamResponse:
    """https://yourdomain/support  ->  the CURRENT Support Bot (permanent link, survives a Support Bot change)."""
    from utils import support as SUP
    target = SUP.url()
    if not target:
        raise web.HTTPNotFound(text="Support is not available right now.")
    raise web.HTTPFound(target, headers={"Cache-Control": "no-store"})


async def start_web_server(port: int, bot=None):
    async def health(request):
        try:
            await db.db.command("ping")
            return web.json_response({"status": "ok"})
        except Exception as e:
            return web.json_response({"status": "db_error", "error": type(e).__name__}, status=503)

    async def root(request):
        return web.Response(text="OK")

    app = web.Application()
    app["bot"] = bot
    ads.setup_routes(app)   # /ad (Mini App), /api/ad/*, /monetag/postback
    partner_web.setup_routes(app)   # /partner (Mini App), /api/pt/*, /w/<token>/<i> (stream player)
    premium.setup_routes(app)   # /premium (own payment page), /api/prem/*, /famgateway/webhook, /assets/pay/*
    app.router.add_get("/", home.page)                       # landing page (utils/home.py)
    app.router.add_get("/assets/home-image", home.image)
    app.router.add_get("/api/home/go", player_home.go)        # Player homepage: pasted link -> the bot that must open
    app.router.add_post("/api/home/info", player_home.info_api)   # Mini App: preview of a link (files / size) before the ad
    app.router.add_post("/api/home/open", player_home.open_api)   # Mini App: force-sub / limit / ad session / delivery for a file link
    app.router.add_get("/health", health)
    app.router.add_get("/support", open_support)             # permanent link to the Support Bot
    app.router.add_get("/{token:[A-Za-z0-9_-]{6,64}}", open_link)   # keep LAST: fixed routes above win
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
