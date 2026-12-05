"""
tests/test_miniapp_first.py - Mini-App-first links: https://<domain>/<token> opens the Mini App; force-sub / limit / ad session happen
inside it (handlers.start.web_access + ads.gate(web=True)); the bot chat gets nothing but the files.
Reuses the stubs of test_channel_opts.py. Run:  python tests/test_miniapp_first.py
"""
import asyncio, os, types
from unittest.mock import AsyncMock, MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "test_channel_opts.py"), encoding="utf-8").read()
exec(compile(src.split("fails = []")[0], "test_channel_opts_preamble", "exec"))   # stubs + fake Mongo + imports

db.ads_col = Col(); db.usage_col = Col(); db.earn_col = Col(); db.stats_col = Col()
from utils import ads, chanbots, web as webmod  # noqa: E402
from handlers import start  # noqa: E402
import config  # noqa: E402

fails = []
def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)

UID = 777
config.BASE_URL = "https://x.example"
config.MINIAPP_LINK = "https://t.me/mainbot/ad"
config.MINIAPP_FIRST = True
ads.mini_app_ready = lambda: True
S._data.update(ads_enabled=True, ads_zone="1111", ads_secret="s", ads_postback=True, ads_daily_cap=5, ads_min_gap=0)
async def noop(*a, **k): return None
db.stat_inc = db.bot_stat_inc = db.earn_inc = noop
async def need1(l): return 1
db.link_ads = need1
async def cost1(l): return 1
db.link_cost = cost1
async def used0(u): return 0
db.used_today = used0
async def not_banned(u): return False
db.touch_user = not_banned
LINK = {"_id": "TOKEN123", "ids": [1, 2], "chan": None}
async def get_link(t): return LINK if t == "TOKEN123" else None
db.get_link = get_link
MISSING = []
async def get_missing(bot, uid, cid=None): return MISSING
start.get_missing = get_missing
async def inactive(u): return False
start.premium.is_active = ads.premium.is_active = inactive
chanbots.runtime.handoff = lambda link: None

bot = MagicMock(); bot.username = "mainbot"
bot.send_message = AsyncMock(); bot.send_chat_action = AsyncMock(); bot.delete_message = AsyncMock()
delivered = []
async def fake_deliver(b, uid, link): delivered.append(uid)
start.deliver = fake_deliver

async def main():
    print("1) permanent link opens the Mini App")
    class Found(Exception):
        def __init__(self, *a, **k): super().__init__(*a)
    webmod.web.HTTPFound = Found                       # aiohttp is a stub in these tests
    req = MagicMock(); req.match_info = {"token": "TOKEN123"}; req.query = {}; req.app = {"bot": bot}
    try:
        await webmod.open_link(req); check(False, "open_link redirected")
    except Exception as e:
        loc = getattr(e, "args", [None])[0]
        check(str(loc) == "https://t.me/mainbot/ad?startapp=TOKEN123", f"redirect = Mini App ({loc})")

    print("2) unknown token / banned")
    r = await start.web_access(bot, {"id": UID}, "NOPE1234"); check(r["state"] == "gone", "unknown token -> gone")
    async def banned(u): return True
    db.touch_user = banned
    r = await start.web_access(bot, {"id": UID}, "TOKEN123"); check(r["state"] == "banned", "banned user -> banned")
    db.touch_user = not_banned

    print("3) force-sub is shown inside the Mini App")
    MISSING[:] = [{"id": -100, "title": "My Channel", "link": "https://t.me/+abc"}]
    r = await start.web_access(bot, {"id": UID}, "TOKEN123")
    check(r["state"] == "join" and r["channels"][0]["url"] == "https://t.me/+abc", "missing channel -> join screen")
    check(not bot.send_message.called, "no chat message was sent")
    MISSING[:] = []

    print("4) ad session is created for the Mini App, nothing is sent to the chat")
    start._last_open.clear()
    r = await start.web_access(bot, {"id": UID}, "TOKEN123")
    check(r["state"] == "ad" and len(r["sid"]) == 24, "state=ad with a session id")
    s = await db.ads_col.find_one({"_id": r["sid"]})
    check(s and s["uid"] == UID and s["token"] == "TOKEN123" and s["status"] == "open" and s.get("mini") is True and not s.get("msg_id"),
          "session: right user + link, mini=True, no chat message")
    check(not bot.send_message.called, "bot.send_message never called (ad is NOT in the chat)")
    check(delivered == [], "files wait for the ad")

    print("5) claim after a verified ad delivers the files into the chat")
    await db.ads_col.update_one({"_id": r["sid"]}, {"$set": {"shown": True, "ad_seen": True}})
    ads._auth = None
    async def fake_auth(request): return {}, await db.ads_col.find_one({"_id": r["sid"]})
    ads._auth = fake_auth
    ads._reply = lambda **kw: kw
    ads._deliver_after_ad = lambda b, s: start.deliver(b, s["uid"], LINK)
    ads._bot_of = lambda bk, default=None: bot
    out = await ads.api_claim(MagicMock(app={"bot": bot}))
    await asyncio.sleep(0.05)
    check(out.get("state") == "done" and delivered == [UID], "claim -> files delivered once")

    print("6) premium / ads off -> files right away")
    delivered.clear(); start._last_open.clear()
    S._data["ads_enabled"] = False
    r = await start.web_access(bot, {"id": UID}, "TOKEN123"); await asyncio.sleep(0.05)
    check(r["state"] == "done" and delivered == [UID], "ads off -> done + delivered")
    S._data["ads_enabled"] = True

    print("7) bot cannot write to the user yet")
    start._last_open.clear()
    bot.send_chat_action = AsyncMock(side_effect=start.Forbidden("bot can't initiate conversation with a user"))
    r = await start.web_access(bot, {"id": UID}, "TOKEN123"); check(r["state"] == "need_start", "Forbidden -> need_start")
    bot.send_chat_action = AsyncMock()

    print("8) cooldown")
    start._last_open.clear()
    await start.web_access(bot, {"id": UID}, "TOKEN123")
    r = await start.web_access(bot, {"id": UID}, "TOKEN123"); check(r["state"] == "msg", "second open inside 5s -> wait message")

async def extra():
    print("9) link preview: files / size / kinds (before any ad)")
    db.files_col = Col()
    await db.files_col.insert_one({"_id": "f1", "msg_id": 1, "kind": "video", "size": 300 * 1048576})
    await db.files_col.insert_one({"_id": "f2", "msg_id": 2, "kind": "photo", "size": 2 * 1048576})
    await db.files_col.insert_one({"_id": "f3", "msg_id": 3, "kind": "photo"})                      # old file: size unknown
    i = await db.link_info({"ids": [1, 2]})
    check(i == {"files": 2, "size": 302 * 1048576, "kinds": {"video": 1, "photo": 1}}, f"2 files, 302 MB ({i})")
    i = await db.link_info({"ids": [1, 2, 3]})
    check(i["files"] == 3 and i["size"] == 0, "one file without size -> size hidden (count still shown)")
    _ins = db.files_col.insert_one
    async def ins(d): d["_id"] = "f9"; return await _ins(d)
    db.files_col.insert_one = ins
    await db.add_file(9, "video", "v", 1, size=5)
    check((await db.files_col.find_one({"msg_id": 9})).get("size") == 5, "add_file stores the size")

    print("10) info API needs no ad session and sends nothing")
    from utils import player_home as PH
    PH.ads.validate_init_data = lambda d, t=None: {"id": UID}
    PH.web.json_response = lambda d, headers=None: d
    async def link_info(l): return {"files": 2, "size": 100, "kinds": {"video": 2}}
    db.link_info = link_info
    req = MagicMock(); req.json = AsyncMock(return_value={"initData": "x", "token": "TOKEN123"})
    bot.send_message.reset_mock()
    out = await PH.info_api(req)
    check(out["ok"] and out["files"] == 2 and out["ad"] is True, "ok + files + ad required")
    check(not bot.send_message.called and not [d for d in db.ads_col.d.values() if d["status"] == "open" and d.get("mini") and d["created"] > 0 and False],
          "no chat message")
    open_before = len([d for d in db.ads_col.d.values() if d["status"] == "open"])
    await PH.info_api(req)
    check(len([d for d in db.ads_col.d.values() if d["status"] == "open"]) == open_before, "no ad session created by the preview")
    req.json = AsyncMock(return_value={"initData": "x", "token": "NOPE1234"})
    out = await PH.info_api(req); check(out == {"ok": False}, "unknown token -> ok False")

asyncio.run(main()); asyncio.run(extra())
print("\nALL OK" if not fails else f"\nFAILED: {fails}")
raise SystemExit(1 if fails else 0)
