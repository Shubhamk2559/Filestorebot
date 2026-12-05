"""
utils/partner_web.py - the PARTNER Mini App and the stream player.

  GET  /partner            Mini App (same sky-blue theme as the home page): what you get for free, apply, status, connect bot
  POST /api/pt/me          {initData}                -> state of the user (none / pending / approved / rejected / suspended)
  POST /api/pt/apply       {initData, channel, about}
  POST /api/pt/connect     {initData, token}         -> starts the partner's bot (token is never logged or stored in the page)
  POST /api/pt/disconnect  {initData}
  GET  /w/<token>/<i>?u&e&s   stream player for file i of a partner link (signed by the bot, valid 6 h)

The Mini App is opened by a web_app button of the MAIN bot (utils/partners.app_button), so initData is signed with BOT_TOKEN.
"""
import html
import logging
import time

from aiohttp import web

import config
from database import db
from utils import ads
from utils import chanbots
from utils import home
from utils import partners as P
from utils import savefiles as SF

log = logging.getLogger(__name__)
HDR = {"Cache-Control": "no-store"}
_dl_cache: dict = {}            # file code -> (time, direct_link result) : SaveFiles is not asked again for every viewer
DL_TTL = 240


def _free_list() -> list:
    """What every partner gets for free (the Mini App home). Edit here."""
    return [
        ("🤖", "Your own bot", "Your bot, your name. We run it for you - no server needed."),
        ("☁️", "Free cloud storage", "Upload videos to your bot, we store them. No limits on links."),
        ("▶️", "Instant streaming", "Viewers watch online inside Telegram, no waiting for downloads."),
        ("🔔", "Force-subscribe", "Make viewers join your channels before they watch."),
        ("📢", "Channel posts", "Post any link to your channel with a Watch button in one tap."),
        ("📊", "Live stats", "Links, views and users for your bot, any time."),
        ("🛡", "Safe & permanent links", "Links keep working. Delete any link whenever you like."),
        ("🆓", "100% free", "No fee, no card. Ads on your links keep the service free."),
    ]


CSS = home.CSS + """
.sec{margin-top:6px;text-align:left}
.in{width:100%;padding:12px 14px;border-radius:14px;border:1px solid var(--line);background:#f8fcff;color:var(--ink);
font:inherit;font-weight:500;font-size:1.05rem;margin-top:6px}
.in:focus{outline:2px solid var(--sky2);outline-offset:1px}
textarea.in{min-height:84px;resize:vertical}
label{display:block;margin-top:12px;font-weight:700;font-size:.98rem;color:var(--ink)}
.btn{border:0;cursor:pointer;font-family:inherit;margin-top:14px}
.btn[disabled]{opacity:.55}
.btn.ghost{background:#fff;color:var(--sky-d);border:1px solid var(--line);box-shadow:none}
.pill{display:inline-block;padding:4px 14px;border-radius:99px;font-weight:800;font-size:.95rem;background:#e3f3fe;color:var(--sky-d)}
.pill.ok{background:#dcf7e6;color:#1b8a4b}.pill.bad{background:#fde4e4;color:#c0392b}.pill.wait{background:#fff3d6;color:#a8730a}
.msg{margin-top:10px;font-size:.98rem;font-weight:600;color:var(--muted)}.msg.err{color:#c0392b}
.kv{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin-top:12px}
.kv div{padding:10px;border-radius:14px;background:#f1f9ff;border:1px solid var(--line);text-align:center}
.kv b{display:block;font-size:1.5rem;font-weight:800;color:var(--sky-d)}.kv small{color:var(--muted);font-weight:600}
.note{margin-top:12px;padding:11px 13px;border-radius:14px;background:#fff8e6;border:1px solid #f3dca0;color:#7a5a0a;font-size:.92rem;text-align:left}
.steps{counter-reset:s;list-style:none;padding:0;margin:8px 0 0;text-align:left}
.steps li{counter-increment:s;padding:8px 0 8px 38px;position:relative;font-weight:600}
.steps li:before{content:counter(s);position:absolute;left:0;top:7px;width:26px;height:26px;border-radius:50%;background:var(--sky2);color:#fff;
display:grid;place-items:center;font-weight:800;font-size:.9rem}
.hide{display:none}
"""


def _features_html() -> str:
    cells = "".join(f"<div><i>{e}</i><b>{html.escape(t)}</b><small>{html.escape(d)}</small></div>" for e, t, d in _free_list())
    return f'<div class="div">Free for every partner</div><div class="feat">{cells}</div>'


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#9bd7fa"><title>Partner Program</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Baloo+Bhai+2:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>__CSS__</style></head>
<body class="noimg"><div class="sky"><i></i><i></i><i></i></div>
<main><section class="card">
<h1>__TITLE__ <span>Partners</span></h1>
<p class="sub">Run your own channel bot on our platform. Free.</p>
<div id="app"><p class="msg">Loading…</p></div>
__FEATURES__
<div class="div">How the ads work</div>
<div class="note" style="margin-top:0">Everything is free because <b>ads are shown on the links of every partner</b>. All ad earnings belong to the platform. You cannot change or disable them.</div>
<div class="fine">18+ only. Upload only content you own or are allowed to share.</div>
</section></main>
<script>
const tg=window.Telegram&&Telegram.WebApp; if(tg){tg.ready();tg.expand();}
const $=s=>document.querySelector(s), app=$('#app'), init=tg?tg.initData:'';
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(p,b){const r=await fetch('/api/pt/'+p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({initData:init},b||{}))});
 let j={};try{j=await r.json()}catch(e){} if(!r.ok&&!j.why)j.why='Please try again.'; return j;}
function pill(t,c){return '<span class="pill '+c+'">'+t+'</span>'}
function show(h){app.innerHTML=h}
function say(id,t,err){const e=$(id); if(e){e.className='msg'+(err?' err':''); e.textContent=t;}}
function form(){
 show('<div class="sec"><label>Your channel (link or @username)</label><input id="ch" class="in" maxlength="200" placeholder="https://t.me/yourchannel">'+
  '<label>What will you share?</label><textarea id="ab" class="in" maxlength="500" placeholder="A short description of your channel and content"></textarea>'+
  '<button class="btn" id="go">Apply to become a partner</button><div id="m" class="msg"></div></div>');
 $('#go').onclick=async()=>{$('#go').disabled=true;const r=await api('apply',{channel:$('#ch').value,about:$('#ab').value});
  if(r.ok)load(); else {say('#m',r.why||'Could not apply.',1);$('#go').disabled=false;}};
}
async function load(){
 if(!init){show('<p class="msg">Open this page from Telegram.</p><a class="btn" href="__BOTLINK__">Open on Telegram</a>');return;}
 const m=await api('me'); if(!m.ok){show('<p class="msg err">'+esc(m.why||'Could not load.')+'</p>');return;}
 const st=m.state;
 if(st==='none'){
  if(!m.open){show('<div>'+pill('Applications closed','wait')+'</div><p class="msg">New partners are not accepted right now. Please check back later.</p>');return;}
  form();
 } else if(st==='pending'){
  show('<div>'+pill('Under review','wait')+'</div><p class="msg">Your application was sent. You will get a message here in Telegram once it is approved.</p>');
 } else if(st==='rejected'){
  show('<div>'+pill('Not approved','bad')+'</div><p class="msg">Your application was not approved. You can apply again after a day.</p><button class="btn ghost" id="re">Apply again</button>');
  $('#re').onclick=form;
 } else if(st==='suspended'){
  show('<div>'+pill('Paused','bad')+'</div><p class="msg">Your partner account is paused. Contact the owner.</p>');
 } else if(st==='approved'){
  const s=m.stats||{}, b=m.bot;
  let h='<div>'+pill('Approved','ok')+'</div>';
  if(b){
   h+='<div class="kv"><div><b>'+(s.links||0)+'</b><small>Links</small></div><div><b>'+(s.views||0)+'</b><small>Views</small></div><div><b>'+(s.files||0)+'</b><small>Files</small></div><div><b>'+(s.users||0)+'</b><small>Users</small></div></div>'+
    '<a class="btn" href="https://t.me/'+esc(b)+'">Open @'+esc(b)+'</a>'+
    '<ol class="steps"><li>Open your bot and send a video.</li><li>Copy the link it gives you.</li><li>Add your channel with <b>Channel</b> and post in one tap.</li></ol>'+
    '<button class="btn ghost" id="dc">Change bot</button>';
   if(m.err)h+='<div class="note">Your bot is not running: '+esc(m.err)+'</div>';
   show(h); $('#dc').onclick=async()=>{if(confirm('Disconnect this bot?')){await api('disconnect');load();}};
  } else {
   h+='<ol class="steps"><li>Open <b>@BotFather</b> and create a new bot.</li><li>Copy the bot token it gives you.</li><li>Paste it below.</li></ol>'+
    '<label>Bot token</label><input id="tk" class="in" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="123456:ABC-DEF…">'+
    '<button class="btn" id="go">Connect my bot</button><div id="m" class="msg"></div>'+
    '<div class="note">Only paste the token of a NEW bot made for this. Never share it with anyone else.</div>';
   show(h); $('#go').onclick=async()=>{$('#go').disabled=true;say('#m','Connecting…');const r=await api('connect',{token:$('#tk').value.trim()});
    if(r.ok)load(); else {say('#m',r.why||'Could not connect.',1);$('#go').disabled=false;}};
  }
 }
}
load();
</script></body></html>"""


async def page(request: web.Request) -> web.Response:
    import os
    bot = request.app.get("bot")
    title = html.escape((os.getenv("HOME_TITLE", "File XStream").strip() or "File XStream"))
    body = (PAGE.replace("__CSS__", CSS).replace("__TITLE__", title).replace("__FEATURES__", _features_html())
            .replace("__BOTLINK__", html.escape(home._link(bot), quote=True)))
    return web.Response(text=body, content_type="text/html", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ JSON API
async def _user(request):
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad json")
    user = ads.validate_init_data(str(body.get("initData", "")), config.BOT_TOKEN)
    if not user:
        raise web.HTTPUnauthorized(text="bad init data")
    if ads._limited(user["id"]):
        raise web.HTTPTooManyRequests(text="slow down")
    return user, body


def _out(**kw):
    return web.json_response(kw, headers=HDR)


async def api_me(request):
    user, _ = await _user(request)
    from database.db import settings as S
    p = await P.get(user["id"])
    if not p:
        return _out(ok=True, state="none", open=bool(S.get("partners_open")))
    out = {"ok": True, "state": p["status"], "open": bool(S.get("partners_open"))}
    if p["status"] == "approved":
        out["bot"] = chanbots.runtime.username(user["id"]) or None
        out["err"] = chanbots.runtime.errors.get(user["id"]) if not out["bot"] and p.get("bot_username") else ""
        out["stats"] = await P.stats(user["id"])
    return _out(**out)


async def api_apply(request):
    user, body = await _user(request)
    r = await P.apply(user, body.get("channel"), body.get("about"))
    return _out(**r)


async def api_connect(request):
    user, body = await _user(request)
    r = await P.connect(user["id"], str(body.get("token", "")))
    return _out(**r)                         # the token is never logged and never echoed back


async def api_disconnect(request):
    user, _ = await _user(request)
    if await P.is_active(user["id"]):
        await P.disconnect(user["id"])
    return _out(ok=True)


# ------------------------------------------------------------------ stream player
PLAYER = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"><meta name="referrer" content="no-referrer">
<title>__TITLE__</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>html,body{margin:0;height:100%;background:#0b1620;color:#eaf6fe;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.w{display:flex;flex-direction:column;min-height:100%;padding:env(safe-area-inset-top) 0 env(safe-area-inset-bottom)}
video{width:100%;max-height:70vh;background:#000}.t{padding:12px 16px;font-weight:700;font-size:1.05rem}
.b{display:block;margin:6px 16px;padding:13px;border-radius:14px;text-align:center;text-decoration:none;font-weight:700;color:#fff;
background:linear-gradient(180deg,#4db3f0,#2b8fd8)}.m{padding:6px 16px;color:#9fc0d6;font-size:.9rem}</style></head>
<body><div class="w"><div class="t">__NAME__</div>
__VIDEO__
<div class="m" id="m">__NOTE__</div>
<a class="b" href="__SF__" target="_blank" rel="noopener">Open in SaveFiles</a></div>
<script>try{Telegram.WebApp.ready();Telegram.WebApp.expand();}catch(e){}
const v=document.getElementById('v'),h=__HLS__;
if(v&&h){ if(v.canPlayType('application/vnd.apple.mpegurl')){v.src=h;} else {
 const s=document.createElement('script');s.src='https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js';
 s.onload=()=>{if(window.Hls&&Hls.isSupported()){const x=new Hls();x.loadSource(h);x.attachMedia(v);}};document.head.appendChild(s);} }
if(v)v.addEventListener('error',()=>{document.getElementById('m').textContent='Cannot play here? Use the button below.';});
</script></body></html>"""


async def _direct(code: str) -> dict:
    hit = _dl_cache.get(code)
    if hit and time.time() - hit[0] < DL_TTL:
        return hit[1]
    res = await SF.direct_link(code)
    _dl_cache[code] = (time.time(), res)
    if len(_dl_cache) > 2000:
        _dl_cache.clear()
    return res


async def watch(request: web.Request) -> web.Response:
    token, q = request.match_info["token"], request.query
    try:
        i = int(request.match_info["i"])
    except ValueError:
        raise web.HTTPNotFound()
    if not P.stream_ok(token, i, q.get("u"), q.get("e"), q.get("s")):
        raise web.HTTPForbidden(text="This player link has expired. Open the link in the bot again.")
    link = await db.get_link(token)
    sf = (link or {}).get("sf") or []
    if not link or not (0 <= i < len(sf)) or not await P.is_active(link.get("partner")):
        raise web.HTTPNotFound(text="This video is no longer available.")
    f = sf[i]
    src, hls, note = "", "", ""
    try:
        d = await _direct(f["code"])
        src = d["mp4"][0]["url"] if d["mp4"] else ""
        hls = d["hls"]
    except SF.SFError as e:
        log.info("direct link for %s: %s", f["code"], e)
    if not src and not hls:
        note = "The stream is still being prepared or cannot be loaded here. Use the button below."
    video = '<video id="v" controls playsinline preload="metadata"' + (f' src="{html.escape(src, quote=True)}"' if src else "") + "></video>" \
        if (src or hls) else ""
    page_ = (PLAYER.replace("__TITLE__", html.escape(f.get("name") or "Video")).replace("__NAME__", html.escape(f.get("name") or "Video"))
             .replace("__VIDEO__", video).replace("__NOTE__", html.escape(note))
             .replace("__SF__", html.escape(SF.watch_url(f["code"]), quote=True))
             .replace("__HLS__", ("'" + html.escape(hls, quote=True) + "'") if (hls and not src) else "''"))
    return web.Response(text=page_, content_type="text/html",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def setup_routes(app: web.Application):
    app.router.add_get("/partner", page)
    app.router.add_post("/api/pt/me", api_me)
    app.router.add_post("/api/pt/apply", api_apply)
    app.router.add_post("/api/pt/connect", api_connect)
    app.router.add_post("/api/pt/disconnect", api_disconnect)
    app.router.add_get("/w/{token:[A-Za-z0-9_-]{6,64}}/{i:\\d{1,3}}", watch)
