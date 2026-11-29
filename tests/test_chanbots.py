"""
tests/test_chanbots.py - one OWN bot (token + Monetag zone + postback) per Autoposter channel.
Reuses the in-memory Mongo / Telegram stubs of test_channel_opts.py. Run:  python tests/test_chanbots.py
"""
import asyncio, copy, hashlib, hmac, json, os, time
from urllib.parse import urlencode
from unittest.mock import AsyncMock, MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "test_channel_opts.py"), encoding="utf-8").read()
exec(compile(src.split("fails = []")[0], "test_channel_opts_preamble", "exec"))   # stubs + fake Mongo + imports

db.pb_col = Col(); db.ads_col = Col(); db.usage_col = Col(); db.earn_col = Col(); db.stats_col = Col()
from utils import ads, chanbots, links  # noqa: E402
import config  # noqa: E402

fails = []
def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        fails.append(msg)

UID, CH_A, CH_B = 555, -1001, -1002
TOK_MAIN, TOK_A = config.BOT_TOKEN, "777777:" + "A" * 35
config.BASE_URL = "https://x.example"
config.WORKER_URL = ""
ads.mini_app_ready = lambda: True
ads._reply = lambda **kw: kw
S._data.update(ads_enabled=True, ads_zone="1111", ads_secret="mainsec", ads_postback=True, ads_block_adblock=False,
               ads_tries=3, ads_nofill_free=False)
chans = {CH_A: {"_id": CH_A, "title": "A", "bot": {"token": TOK_A, "username": "abot", "zone": "2222", "secret": "asec"}},
         CH_B: {"_id": CH_B, "title": "B"}}
async def get_ch(cid): return chans.get(cid)
async def by_secret(sec): return next((c for c, d in chans.items() if db.chan_bot(d).get("secret") == sec), None)
async def noop(*a, **k): return None
db.ap_get_channel, db.ap_by_bot_secret = get_ch, by_secret
db.ap_set_bot = noop
bstat = {}
async def bsi(key, **f):
    for k, v in f.items():
        bstat.setdefault(str(key), {}).setdefault(k, 0); bstat[str(key)][k] += v
db.bot_stat_inc = bsi
db.earn_inc = noop; db.stat_inc = noop
async def need1(l): return 1
db.link_ads = need1

def mk_bot(tok, name):
    b = MagicMock(); b.token, b.username, b.id = tok, name, 1
    b.send_message = AsyncMock(return_value=MagicMock(message_id=9)); b.delete_message = AsyncMock()
    return b
main_b, a_b = mk_bot(TOK_MAIN, "mainbot"), mk_bot(TOK_A, "abot")
app = MagicMock(); app.bot = a_b
chanbots.runtime.apps[CH_A] = app; chanbots.runtime.names[CH_A] = "abot"; chanbots.runtime.by_token[TOK_A] = CH_A

def req(body=None, q=None):
    r = MagicMock(); r.app = {"bot": main_b}; r.query = q or {}
    async def j(): return body or {}
    r.json = j
    return r

def init_data(tok, uid=UID):
    p = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid})}
    chk = "\n".join(f"{k}={v}" for k, v in sorted(p.items()))
    key = hmac.new(b"WebAppData", tok.encode(), hashlib.sha256).digest()
    p["hash"] = hmac.new(key, chk.encode(), hashlib.sha256).hexdigest()
    return urlencode(p)

async def main():
    print("1) links: a channel's bot opens its posts")
    check(links.share_link("mainbot", "T", CH_A) == f"https://x.example/T?c={CH_A}", "channel with bot -> ?c= link")
    check(links.share_link("mainbot", "T", CH_B) == f"https://x.example/T?c={CH_B}", "channel without bot -> ?c= (main bot)")
    check(chanbots.runtime.username(CH_A) == "abot" and chanbots.runtime.username(CH_B) is None, "username lookup")
    check(chanbots.runtime.handoff({"chan": CH_A}) == "abot" and chanbots.runtime.handoff({"chan": CH_B}) is None, "hand-off only for channels with a bot")
    check(chanbots.runtime.chan_of(a_b) == CH_A and chanbots.runtime.chan_of(main_b) is None, "bot object -> channel")

    print("2) zone per bot")
    r = await ads.resolve(CH_A); check(r["zone"] == "2222" and r["zk"] == CH_A, "own zone")
    r = await ads.resolve(CH_B); check(r["zone"] == "1111" and r["zk"] == "main", "no bot -> main zone")
    r = await ads.resolve(None); check(r["zone"] == "1111", "main bot -> main zone")
    chans[CH_A]["bot"]["zone"] = ""
    r = await ads.resolve(CH_A); check(r["zone"] == "1111" and r["zk"] == "main", "bot without zone -> main zone")
    chans[CH_A]["bot"]["zone"] = "2222"

    print("3) gate is sent by the channel's bot, session remembers it")
    ok = await ads.gate(a_b, UID, {"_id": "TOK", "ids": [1]})
    s = await db.ads_col.find_one({"uid": UID, "status": "open"})
    check(ok and a_b.send_message.await_count == 1 and main_b.send_message.await_count == 0, "sent by the channel bot")
    check(s["bk"] == CH_A and s["zone"] == "2222" and s["zk"] == CH_A, "session: bot, zone, zone owner")
    import types
    ads.web.Response = lambda **kw: types.SimpleNamespace(**kw)      # aiohttp is stubbed in this test: capture the page text
    p = await ads.page(req(q={"s": s["_id"]}))
    check('"zone": "2222"' in p.text, "Mini App page carries THIS bot's zone")

    print("4) Mini App auth uses the token of the bot that sent the button")
    body = {"sid": s["_id"], "initData": init_data(TOK_A)}
    _, got = await ads._auth(req(body)); check(got["_id"] == s["_id"], "initData signed by the channel bot is accepted")
    try:
        await ads._auth(req({"sid": s["_id"], "initData": init_data(TOK_MAIN)})); bad = False
    except Exception:
        bad = True
    check(bad, "initData signed by ANOTHER bot is refused")
    check(ads.validate_init_data(init_data(TOK_A)) is not None, "premium page: any of our bots is accepted")

    print("5) postback: own secret only, per-bot earnings")
    await db.ads_col.update_one({"_id": s["_id"]}, {"$set": {"shown": True}})
    ev = dict(ymid=s["_id"], event_type="impression", reward_event_type="valued", telegram_id=str(UID), estimated_price="0.004", zone_id="2222")
    try:
        await ads.postback(req(q={**ev, "secret": "nope"})); bad = False
    except Exception:
        bad = True
    check(bad, "unknown secret refused")
    await ads.postback(req(q={**ev, "secret": "mainsec"}))
    s = await db.ads_col.find_one({"_id": s["_id"]})
    check(not s.get("ad_seen"), "MAIN secret cannot confirm a channel-zone session")
    await ads.postback(req(q={**ev, "secret": "asec", "estimated_price": "0.005"}))
    s = await db.ads_col.find_one({"_id": s["_id"]})
    check(s.get("ad_seen") is True, "the channel's own secret confirms it")
    check(abs(bstat[str(CH_A)].get("rev", 0) - 0.005) < 1e-9 and "main" in bstat, "earnings counted for that bot (and main separately)")
    check(ads._verified(s), "session verified")

    print("6) claim delivers with the channel bot")
    import handlers.start as H
    H.deliver = AsyncMock()
    async def gl(t): return {"_id": t, "ids": [1]}
    db.get_link = gl
    r = await ads.api_claim(req({"sid": s["_id"], "initData": init_data(TOK_A)}))
    await asyncio.sleep(0.05)
    check(r["ok"] and H.deliver.await_args.args[0] is a_b, "files come from the channel bot")

    print("7) main-bot session unaffected + Adsgram is gone")
    await db.ads_col.update_many({"uid": UID, "status": "open"}, {"$set": {"status": "expired"}})
    await ads.gate(main_b, UID, {"_id": "TOK", "ids": [1]})
    s2 = await db.ads_col.find_one({"uid": UID, "status": "open"})
    check(s2["bk"] is None and s2["zone"] == "1111" and s2["zk"] == "main", "main bot gate = main zone")
    check(not any(hasattr(ads, n) for n in ("ag_reward", "ag_block", "ag_ready", "providers", "pick_provider")), "no Adsgram code left")

asyncio.run(main())
print("\nFAILED: %d" % len(fails) if fails else "\nALL OK")
raise SystemExit(1 if fails else 0)
