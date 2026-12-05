"""
utils/player_home.py - HOMEPAGE of the Mini App (Player). Served at /ad when no ad-session is attached (utils/ads.py -> page()).

What it does
  * Hero + "paste your link" box. The user pastes ANY share link (https://domain/<token>, t.me/bot?start=<token>, startapp link, raw token),
    the page checks it with GET /api/home/go and opens the right bot chat -> force-sub -> ad (if on) -> files are forwarded there.
  * Autoposter links that open the Mini App directly (t.me/<bot>/<app>?startapp=<token>, see AUTOPOST_MINIAPP in utils/links.py):
    the page reads start_param and does the same thing at once - no tap on the homepage needed.
    start_param of 24 hex chars = an ad session (the old flow, kept untouched) -> redirected to /ad?s=<sid>.
  * Same look as the landing page (utils/home.py) and the ads page: light sky blue, Baloo Bhai 2, ring picture, white card.
    Content: paste box, short "how it works", channel + support links, optional sponsor banners (only if you set them).

Settings (all optional, .env)
  HOME_TITLE / HOME_CHANNEL / HOME_CHANNEL_NAME   same as the landing page (utils/home.py)
  HOME_AD1_IMG, HOME_AD1_URL, HOME_AD2_IMG, HOME_AD2_URL   your own sponsor banners (image + click url).
      Not set -> nothing is shown (no empty slot).
"""
import html
import json
import os
import re

from aiohttp import web

import config
from database import db
from database.db import settings as S
from utils import ads
from utils import chanbots
from utils import home
from utils import premium
from utils import support as SUP

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def _ads():
    out = []
    for n in (1, 2):
        img, url = os.getenv(f"HOME_AD{n}_IMG", "").strip(), os.getenv(f"HOME_AD{n}_URL", "").strip()
        if img.startswith("https://") and url.startswith("https://"):
            out.append({"img": img, "url": url})
    return out


async def go(request: web.Request) -> web.Response:
    """GET /api/home/go?t=<token>[&c=<channel id>] -> {ok, url}: the t.me link of the bot that must open (same rules as GET /<token>)."""
    token = request.query.get("t", "")
    hdr = {"Cache-Control": "no-store"}
    if not TOKEN_RE.match(token):
        return web.json_response({"ok": False, "why": "bad"}, headers=hdr)
    link = await db.get_link(token)
    if not link:
        return web.json_response({"ok": False, "why": "gone"}, headers=hdr)
    c = request.query.get("c", "")
    if re.fullmatch(r"-?\d{1,20}", c):
        cb = chanbots.runtime.username(int(c))
        if not cb:
            mv = await db.ap_channels_col.find_one({"moved_from": int(c)}, {"_id": 1})
            cb = chanbots.runtime.username(mv["_id"]) if mv else None
    else:
        cb = chanbots.runtime.handoff(link)
    bot = request.app.get("bot")
    name = cb or (bot.username if bot and getattr(bot, "username", None) else "")
    if not name:
        return web.json_response({"ok": False, "why": "busy"}, headers=hdr)
    return web.json_response({"ok": True, "url": f"https://t.me/{name}?start={token}"}, headers=hdr)


async def open_api(request: web.Request) -> web.Response:
    """POST /api/home/open {initData, token} -> the next Mini App screen (see handlers.start.web_access). initData is HMAC-verified with the
    MAIN bot token, so the user cannot be spoofed. The ad itself runs on /ad?s=<sid> (same Mini App), files go to the bot chat."""
    hdr = {"Cache-Control": "no-store"}
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad json")
    user = ads.validate_init_data(str(body.get("initData", "")), config.BOT_TOKEN)
    if not user:
        raise web.HTTPUnauthorized(text="bad init data")
    if ads._limited(user["id"]):
        raise web.HTTPTooManyRequests(text="slow down")
    token = str(body.get("token", ""))
    if not TOKEN_RE.match(token):
        return web.json_response({"state": "gone"}, headers=hdr)
    from utils.helpers import main_bot
    from handlers import start        # lazy: handlers.start imports utils.ads
    bot = main_bot(request.app.get("bot"))
    if bot is None:
        return web.json_response({"state": "msg", "title": "Busy", "text": "The bot is busy right now. Please try again shortly."}, headers=hdr)
    res = await start.web_access(bot, user, token)
    res["bot"] = getattr(bot, "username", "") or ""
    return web.json_response(res, headers=hdr)


async def info_api(request: web.Request) -> web.Response:
    """POST /api/home/info {initData, token} -> what the link holds, for the preview card BEFORE any ad:
    {ok, files, size (bytes, 0 = unknown), kinds {kind: n}, ad (will this user have to watch an ad?)}."""
    hdr = {"Cache-Control": "no-store"}
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad json")
    user = ads.validate_init_data(str(body.get("initData", "")), config.BOT_TOKEN)
    if not user:
        raise web.HTTPUnauthorized(text="bad init data")
    if ads._limited(user["id"]):
        raise web.HTTPTooManyRequests(text="slow down")
    token = str(body.get("token", ""))
    link = await db.get_link(token) if TOKEN_RE.match(token) else None
    if not link:
        return web.json_response({"ok": False}, headers=hdr)
    info = await db.link_info(link)
    from utils.helpers import is_admin
    uid = user["id"]
    need_ad = False
    if S.get("ads_enabled") and not link.get("no_ads") and not (is_admin(uid) and not S.get("ads_admin_test")):
        need_ad = (await db.link_ads(link)) > 0 and not await premium.is_active(uid)
    return web.json_response({"ok": True, **info, "ad": need_ad}, headers=hdr)


async def page(request: web.Request) -> web.Response:
    bot = request.app.get("bot")
    ch = home._channel(bot)
    title = os.getenv("HOME_TITLE", "File XStream").strip() or "File XStream"
    boot = {
        "brand": title,
        "img": home._image()[0] is not None,
        "bot": (bot.username if bot and getattr(bot, "username", None) else ""),
        "base": config.BASE_URL,
        "channel": {"name": ch[0], "url": ch[1]} if ch else None,
        "support": SUP.url() or "",
        "premium": bool(premium.ready()),
        "adsOn": bool(S.get("ads_enabled")),
        "ads": _ads(),
    }
    body = PAGE.replace("__TITLE__", html.escape(title)).replace("__BOOT__", json.dumps(boot).replace("</", "<\\/"))
    return web.Response(text=body, content_type="text/html", charset="utf-8", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<meta name="theme-color" content="#9bd7fa">
<title>__TITLE__</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Baloo+Bhai+2:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--sky:#87cefa;--sky2:#5bb7ef;--sky-d:#2b8fd8;--ink:#12354d;--muted:#4d7088;--line:#b5defa;--bg1:#eaf6fe;--bg2:#c9e8fb}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;min-height:100%}
body{min-height:100vh;color:var(--ink);font-family:"Baloo Bhai 2",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;font-weight:500;
line-height:1.4;background:linear-gradient(180deg,var(--bg1),var(--bg2)) fixed;overflow-x:hidden;position:relative}
.sky{position:fixed;inset:0 0 auto 0;height:340px;pointer-events:none;z-index:0;
background:linear-gradient(180deg,#9bd7fa 0%,rgba(155,215,250,.55) 45%,rgba(234,246,254,0) 100%)}
.sky i{position:absolute;border-radius:50%;background:#fff;opacity:.55}
.sky i:nth-child(1){width:150px;height:46px;left:-40px;top:70px}
.sky i:nth-child(2){width:110px;height:34px;right:-24px;top:120px;opacity:.45}
.sky i:nth-child(3){width:80px;height:26px;left:62%;top:36px;opacity:.35}
main{position:relative;z-index:1;max-width:420px;margin:0 auto;display:flex;flex-direction:column;align-items:center;
padding:max(34px,env(safe-area-inset-top)) 18px max(26px,env(safe-area-inset-bottom))}
.ringwrap{width:min(46vw,170px);aspect-ratio:1;border-radius:50%;padding:5px;background:#fff;
box-shadow:0 0 0 5px var(--sky2),0 16px 34px rgba(35,120,180,.25);position:relative;z-index:2;animation:up .5s ease both}
.ring{width:100%;height:100%;border-radius:50%;overflow:hidden;background:#dff1fd}
.ring img{width:100%;height:100%;object-fit:cover;display:block}
.card{width:100%;margin-top:-62px;padding:78px 20px 22px;border-radius:26px;background:#fff;border:1px solid var(--line);text-align:center;
box-shadow:0 14px 36px rgba(43,143,216,.16);animation:up .55s .08s ease both}
.noimg .card{margin-top:0;padding-top:26px}
h1{margin:0;font-weight:800;font-size:clamp(2rem,9.6vw,2.55rem);line-height:1.08;letter-spacing:-.2px;color:var(--ink)}
h1 span{background:linear-gradient(100deg,#4db3f0,#1f7cc6);-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{margin:6px auto 0;max-width:330px;color:var(--muted);font-weight:500;font-size:1.08rem;line-height:1.35}
.div{display:flex;align-items:center;gap:10px;margin:18px 0 10px;color:#5f819a;font-size:.86rem;font-weight:700;letter-spacing:1.6px;text-transform:uppercase}
.div:before,.div:after{content:"";flex:1;height:1px;background:var(--line)}
.fld{display:flex;align-items:center;gap:8px;padding:6px 6px 6px 14px;border-radius:16px;background:#f1f9ff;border:1px solid var(--line)}
.fld:focus-within{border-color:var(--sky-d)}
.fld.bad{border-color:#d9534f}
.fld input{flex:1;min-width:0;border:0;outline:0;background:none;color:var(--ink);font:600 1.05rem "Baloo Bhai 2",system-ui,sans-serif;padding:9px 0}
.fld input::placeholder{color:#7d9bb0;font-weight:500}
.pb{flex:none;border:0;border-radius:11px;padding:9px 14px;cursor:pointer;color:var(--ink);background:var(--sky);font:700 1rem "Baloo Bhai 2",system-ui,sans-serif}
.pb:active{background:var(--sky-d)}
.msg{min-height:22px;margin:8px 2px 0;font-size:.98rem;font-weight:600;color:#c0443f;text-align:left}
.msg.ok{color:var(--sky-d)}
.btn{display:flex;align-items:center;justify-content:center;gap:10px;width:100%;margin-top:4px;padding:13px 18px 14px;border:0;border-radius:15px;cursor:pointer;
color:#fff;font:700 1.24rem/1.2 "Baloo Bhai 2",system-ui,sans-serif;background:linear-gradient(180deg,#4db3f0,#2b8fd8);
box-shadow:0 8px 18px rgba(43,143,216,.32)}
.btn:active{transform:translateY(1px);box-shadow:0 4px 10px rgba(43,143,216,.3)}
.btn[disabled]{opacity:.7}
.steps{text-align:left}
.gstep{margin:0 0 12px}
.gh{display:flex;align-items:flex-start;gap:10px;font-weight:500;font-size:1.06rem;line-height:1.3;color:var(--ink)}
.gh .n{flex:0 0 26px;height:26px;border-radius:50%;background:var(--sky);color:var(--ink);font-weight:700;font-size:1rem;display:flex;align-items:center;justify-content:center}
.gh span:last-child{padding-top:2px}
.gh small{display:block;margin-top:1px;color:var(--muted);font-size:.95rem;font-weight:500;line-height:1.3}
.note{margin:6px 0 0;padding:12px 14px;border-radius:12px;background:#eef8fe;border:1px solid #cfe8f9;color:var(--muted);font-size:1rem;line-height:1.4;text-align:left}
.note b{color:var(--ink)}
.ch{display:flex;align-items:center;gap:13px;padding:12px 14px;border-radius:16px;text-decoration:none;text-align:left;cursor:pointer;
color:var(--ink);background:#f1f9ff;border:1px solid var(--line)}
.ch:active{background:#e3f3fe}
.ch .ic{flex:none;width:46px;height:46px;border-radius:13px;display:grid;place-items:center;background:var(--sky2)}
.ch .tx{flex:1;min-width:0}.ch b{display:block;font-size:1.2rem;font-weight:700;line-height:1.2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ch small{display:block;margin-top:1px;color:var(--muted);font-size:.92rem;font-weight:500;line-height:1.2}
.ch .go{flex:none;color:var(--sky-d);font-size:1.7rem;line-height:1;font-weight:700}
.ad{position:relative;width:100%;margin-top:14px;border-radius:18px;overflow:hidden;border:1px solid var(--line);background:#fff}
.ad .tag{position:absolute;top:8px;left:8px;padding:2px 8px;border-radius:7px;font-size:.72rem;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--muted);background:rgba(255,255,255,.88)}
.ad img{display:block;width:100%;height:auto;aspect-ratio:16/7;object-fit:cover}
.feat{display:grid;grid-template-columns:1fr 1fr;gap:9px;text-align:left}
.feat>div{padding:11px 12px;border-radius:15px;background:#f1f9ff;border:1px solid var(--line)}
.feat i{display:block;font-style:normal;font-size:1.35rem;line-height:1}
.feat b{display:block;margin-top:5px;font-weight:700;font-size:1.04rem;line-height:1.15}
.feat small{display:block;margin-top:2px;color:var(--muted);font-size:.88rem;font-weight:500;line-height:1.25}
.types{display:flex;flex-wrap:wrap;justify-content:center;gap:6px;margin-top:10px}
.types span{padding:3px 11px;border-radius:99px;background:#fff;border:1px solid var(--line);font-size:.92rem;font-weight:700;color:var(--ink)}
.on{margin-top:16px;color:var(--muted);font-size:1rem;font-weight:600}
.on b{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--sky-d);margin-right:8px;vertical-align:1px}
.sup{display:inline-block;margin-top:6px;color:var(--muted);font-size:1rem;font-weight:600;text-decoration:underline;text-underline-offset:3px;cursor:pointer}
.fine{margin-top:12px;color:#6c8ca3;font-size:.86rem;font-weight:400;text-align:center}
.ov{position:fixed;inset:0;z-index:50;display:none;align-items:center;justify-content:center;padding:24px;background:rgba(201,232,251,.88)}
.ov.on{display:flex}
.ovc{width:100%;max-width:340px;padding:26px 22px;text-align:center;border-radius:20px;background:#fff;border:1px solid var(--line)}
.ovc h2{margin:0 0 6px;font-weight:800;font-size:1.5rem;line-height:1.15}.ovc p{margin:0;color:var(--muted);font-size:1.06rem}
#ovl{display:flex;flex-direction:column;gap:8px;margin-top:14px}
#ovl .btn{margin:0;font-size:1.08rem;padding:11px 14px}
#ovl .btn.alt{background:#eaf6fe;color:var(--ink);box-shadow:none;border:1px solid var(--line)}
.info{margin:12px 0 4px;padding:14px 12px 12px;border-radius:18px;background:linear-gradient(180deg,#f1f9ff,#e3f3fe);border:1px solid var(--line);text-align:center}
.info .st{display:flex;justify-content:center;gap:10px}
.info .st>div{flex:1;padding:10px 6px;border-radius:14px;background:#fff;border:1px solid var(--line)}
.info .st b{display:block;font-weight:800;font-size:1.7rem;line-height:1.05;color:var(--sky-d)}
.info .st small{display:block;margin-top:2px;color:var(--muted);font-size:.9rem;font-weight:600;letter-spacing:.5px;text-transform:uppercase}
.info .kd{margin-top:10px;display:flex;flex-wrap:wrap;justify-content:center;gap:6px}
.info .kd span{padding:3px 11px;border-radius:99px;background:#fff;border:1px solid var(--line);font-size:.95rem;font-weight:700;color:var(--ink)}
.info .hint{margin-top:10px;color:var(--muted);font-size:.95rem;font-weight:600}
.spin{width:40px;height:40px;margin:0 auto 14px;border-radius:50%;border:4px solid #d6eefb;border-top-color:var(--sky-d);animation:r .9s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}
@keyframes up{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
.hide{display:none!important}
@media (prefers-reduced-motion:reduce){*{animation:none!important}.spin{animation:r 2.4s linear infinite!important}}
</style>
</head>
<body class="noimg">
<div class="sky"><i></i><i></i><i></i></div>
<main>
  <div class="ringwrap hide" id="rw"><div class="ring"><img id="rimg" alt="" width="170" height="170"></div></div>
  <section class="card">
    <h1 id="ttl">__TITLE__</h1>
    <p class="sub">Your file link is pasted below. Check the details and tap the button to get your files.</p>

    <div class="div">Your link</div>
    <div class="fld" id="fld">
      <input id="inp" type="text" inputmode="url" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="Paste your file link here">
      <button class="pb" id="pb" type="button">Paste</button>
    </div>
    <div class="msg" id="msg"></div>
    <div class="info hide" id="info">
      <div class="st"><div><b id="iF">0</b><small>Files</small></div><div id="iSw"><b id="iS">-</b><small>Size</small></div></div>
      <div class="kd" id="iK"></div>
      <div class="hint" id="iH"></div>
    </div>
    <button class="btn" id="go" type="button">Get Files</button>

    <div class="div">How it works</div>
    <div class="steps">
      <div class="gstep"><div class="gh"><span class="n">1</span><span>Copy a file link<small>Use a link shared by the creator.</small></span></div></div>
      <div class="gstep"><div class="gh"><span class="n">2</span><span>Open it, or paste it here<small>Links in channel posts open this player directly and paste themselves.</small></span></div></div>
      <div class="gstep" id="stAd"><div class="gh"><span class="n">3</span><span>Tap the button, watch a short ad<small>Ads keep this service free for everyone.</small></span></div></div>
      <div class="gstep"><div class="gh"><span class="n" id="lastn">4</span><span>Receive your files<small>You first see how many files and how many MB. They are forwarded straight to your Telegram chat.</small></span></div></div>
    </div>
    <div class="div">Why File XStream</div>
    <div class="feat">
      <div><i>⚡</i><b>Instant delivery</b><small>Files land straight in your Telegram chat.</small></div>
      <div><i>🎞</i><b>Original quality</b><small>Forwarded as uploaded, not re-compressed.</small></div>
      <div><i>🆓</i><b>Free to use</b><small>No sign-up, no payment.</small></div>
      <div><i>🛡</i><b>Safe links</b><small>Creators can revoke any link anytime.</small></div>
    </div>
    <div class="types"><span>🎬 Videos</span><span>🖼 Photos</span><span>📄 Documents</span><span>🎵 Audio</span><span>🗜 ZIP packs</span></div>
    <div class="note" style="margin-top:14px"><b>Free to use.</b> Files are delivered inside Telegram and links can be revoked by the owner at any time.</div>

    <div id="chw"></div>
  </section>
  <div id="ad1"></div>
  <div id="ad2"></div>
  <div class="on"><b></b>Always Online</div>
  <a class="sup hide" id="sup">Want to share your own files? Request creator access</a>
  <div class="fine">18+ only. By continuing you confirm you are an adult.</div>
</main>

<div class="ov" id="ov"><div class="ovc"><div class="spin" id="ovs"></div><h2 id="ovh">Opening your files</h2><p id="ovp">Please wait a moment.</p><div id="ovl"></div><button class="btn hide" id="ovb" type="button" style="margin-top:16px">Close</button></div></div>

<script>
(function(){
"use strict";
var BOOT = __BOOT__;
var tg = window.Telegram && window.Telegram.WebApp;
var $ = function(i){return document.getElementById(i)};
try{ if(tg){ tg.ready(); tg.expand(); tg.setHeaderColor&&tg.setHeaderColor("#9bd7fa"); tg.setBackgroundColor&&tg.setBackgroundColor("#eaf6fe"); } }catch(e){}

/* start_param: 24 hex = an ad session (old flow, untouched); anything else = a file-link token from an Autoposter link */
var sp = "";
try{ sp = (tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param) || ""; }catch(e){}
if(/^[0-9a-f]{24}$/.test(sp)){ location.replace("/ad?s="+encodeURIComponent(sp)+location.hash); return; }

var busy = false;
var PLANE = '<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path fill="#fff" d="M21.9 3.6 2.8 10.9c-1.3.5-1.3 1.3-.2 1.6l4.9 1.5 1.9 5.8c.2.6.1.8.7.8.4 0 .6-.2.9-.5l2.3-2.3 4.8 3.5c.9.5 1.5.2 1.7-.8l3.2-15.1c.3-1.2-.5-1.8-1.4-1.4ZM8.5 13.6l9.9-6.2c.5-.3.9-.1.5.2l-8.1 7.3-.3 3.3-2-4.6Z"/></svg>';

function openTg(url){ if(tg && tg.openTelegramLink){ tg.openTelegramLink(url); } else { window.open(url,"_blank"); } }
function openAny(url){
  if(/^https:\/\/t\.me\//i.test(url)){ openTg(url); }
  else if(tg && tg.openLink){ tg.openLink(url); } else { window.open(url,"_blank","noopener"); }
}

/* take the file token out of whatever was pasted */
function parse(raw){
  raw = (raw||"").trim(); if(!raw) return null;
  var ok = /^[A-Za-z0-9_-]{6,64}$/;
  if(ok.test(raw)) return {t:raw,c:""};
  var m = raw.match(/[?&](?:start|startapp)=([A-Za-z0-9_-]{6,64})/);
  var c = (raw.match(/[?&]c=(-?\d{1,20})/)||[])[1]||"";
  if(m) return {t:m[1],c:c};
  try{
    var u = new URL(/^[a-z]+:\/\//i.test(raw)?raw:"https://"+raw);
    var seg = u.pathname.split("/").filter(Boolean);
    if(!/(^|\.)t\.me$/i.test(u.hostname) && seg.length===1 && ok.test(seg[0])) return {t:seg[0],c:u.searchParams.get("c")||""};
  }catch(e){}
  return null;
}

function setMsg(t,good){ var m=$("msg"); m.textContent=t||""; m.className="msg"+(good?" ok":""); $("fld").classList.toggle("bad",!!t&&!good); }
function overlay(on,h,p,closable){
  $("ov").classList.toggle("on",on);
  if(h) $("ovh").textContent=h; if(p!==undefined) $("ovp").textContent=p;
  $("ovb").classList.toggle("hide",!closable); $("ovs").classList.toggle("hide",!!closable);
}
function reset(){ busy=false; $("go").disabled=false; $("go").textContent="Get Files"; }

function olist(items){            /* buttons under the overlay text: [{t, fn, alt}] */
  var h=$("ovl"); h.innerHTML="";
  (items||[]).forEach(function(it){ var b=document.createElement("button"); b.type="button"; b.className="btn"+(it.alt?" alt":""); b.textContent=it.t; b.onclick=it.fn; h.appendChild(b); });
}
function show(h,p,items,closable){ overlay(true,h,p,!!closable&&!(items&&items.length)); olist(items); $("ovs").classList.toggle("hide",!!(items&&items.length)||!!closable); }

/* the whole flow runs INSIDE the Mini App: force-sub -> (limit) -> ad -> verify; the bot chat only receives the files */
async function flow(token, again){
  var d, j;
  try{
    var r = await fetch("/api/home/open",{method:"POST",cache:"no-store",headers:{"Content-Type":"application/json"},
                        body:JSON.stringify({initData:tg.initData,token:token})});
    if(!r.ok) throw new Error("http "+r.status);
    j = await r.json();
  }catch(e){
    show("Connection problem","Please check your connection and try again.",[{t:"Try again",fn:function(){ flow(token); }}]); return;
  }
  var st = j.state;
  if(st==="ad"){ show("Loading ad","Please wait…"); location.replace("/ad?s="+encodeURIComponent(j.sid)+location.hash); return; }
  if(st==="done"){
    show("Done!","Your files are being sent to the chat.");
    setTimeout(function(){ try{ if(j.bot && tg.openTelegramLink){ tg.openTelegramLink("https://t.me/"+j.bot); } }catch(e){} try{ tg.close(); }catch(e){} },900); return;
  }
  if(st==="join"){
    var items=(j.channels||[]).map(function(c){ return {t:"Join "+c.title, alt:true, fn:function(){ openAny(c.url); }}; });
    items.push({t:"Verify", fn:function(){ show("Checking…","Please wait a moment."); flow(token,true); }});
    show("Join to unlock", again ? "You have not joined all channels yet. Join them, then tap Verify." : "Join the channel(s) below, then tap Verify.", items); return;
  }
  if(st==="need_start"){
    var ask=function(){
      var ok=function(){ flow(token); };
      try{ if(tg.requestWriteAccess){ tg.requestWriteAccess(function(allowed){ if(allowed){ ok(); } else { openBot(); } }); return; } }catch(e){}
      openBot();
    };
    var openBot=function(){ show("Start the bot once","Tap the button, press START in the chat, then open your file link again.",[{t:"Open bot",fn:function(){ openTg("https://t.me/"+(j.bot||BOOT.bot)); }}]); };
    show("Allow the bot to send files","So the bot can send your files here, tap Allow.",[{t:"Allow",fn:ask}]); return;
  }
  if(st==="redirect"){ openTg(j.url); setTimeout(function(){ try{ tg.close(); }catch(e){} },900); return; }
  if(st==="msg"){ show(j.title||"Please wait",j.text||"",[{t:"Try again",fn:function(){ show("Checking…","Please wait a moment."); flow(token); }}]); return; }
  if(st==="banned"){ show("Not allowed","You cannot use this bot.",null,true); return; }
  show("Link not working","This link is invalid or has been revoked.",null,true);
}

/* preview card: files / size / types, shown BEFORE the ad. The ad starts only when the user taps the button. */
var armed = null;
function fmtSize(b){ if(!b) return "-"; var mb=b/1048576; return mb>=1024 ? (mb/1024).toFixed(2).replace(/\.?0+$/,"")+" GB" : (mb>=10?Math.round(mb):mb.toFixed(1).replace(/\.0$/,""))+" MB"; }
var KIND = {video:["🎬","video"],photo:["🖼","photo"],document:["📄","file"],audio:["🎵","audio"],animation:["🎞","GIF"],voice:["🎙","voice"],video_note:["⭕","video note"],sticker:["💟","sticker"]};
function disarm(){ armed=null; $("info").classList.add("hide"); $("go").textContent="Get Files"; }
async function showInfo(p){
  var j;
  try{
    var r = await fetch("/api/home/info",{method:"POST",cache:"no-store",headers:{"Content-Type":"application/json"},body:JSON.stringify({initData:tg.initData,token:p.t})});
    if(!r.ok) throw 0; j = await r.json();
  }catch(e){ setMsg("Network error. Please check your connection and try again."); return false; }
  if(!j.ok){ setMsg("This link is invalid or has been revoked."); return false; }
  $("iF").textContent = j.files; $("iS").textContent = fmtSize(j.size); $("iSw").classList.toggle("hide", !j.size);
  var k=$("iK"); k.innerHTML="";
  Object.keys(j.kinds||{}).forEach(function(x){ var d=KIND[x]||["📁",x], n=j.kinds[x], s=document.createElement("span"); s.textContent=d[0]+" "+n+" "+d[1]+(n>1&&d[1]!=="GIF"?"s":""); k.appendChild(s); });
  $("iH").textContent = j.ad ? "Watch one short ad to unlock all files. They arrive in your Telegram chat." : "Tap below to receive all files in your Telegram chat.";
  $("info").classList.remove("hide");
  $("go").textContent = j.ad ? "🎬 Watch Ad & Get Files" : "📥 Get Files";
  armed = p; setMsg("");
  return true;
}

async function openFile(p, fromLink){
  if(busy) return; busy = true;
  $("go").disabled = true;
  if(tg && tg.initData){                            /* inside Telegram: preview first, the ad starts on the button */
    var prev = $("go").textContent; $("go").textContent = "Checking link…";
    var ok = await showInfo(p);
    $("go").disabled = false; if(!ok) $("go").textContent = "Get Files";
    busy = false; return;
  }
  $("go").textContent = "Checking link…";
  if(fromLink) overlay(true,"Opening your files","Please wait a moment.",false);   /* opened in a normal browser: old behaviour (open the bot) */
  try{
    var r = await fetch("/api/home/go?t="+encodeURIComponent(p.t)+(p.c?"&c="+encodeURIComponent(p.c):""),{cache:"no-store"});
    var j = await r.json();
    if(j && j.ok){
      overlay(true,"Opening Telegram","Your files will arrive in the chat.",false);
      openTg(j.url);
      setTimeout(function(){ try{ tg && tg.close && tg.close(); }catch(e){} overlay(false); reset(); }, 1400);
      return;
    }
    var why = j && j.why;
    var txt = why==="gone" ? "This link is invalid or has been revoked." :
              why==="busy" ? "The bot is busy right now. Please try again shortly." :
                             "This does not look like a valid file link. Please paste the full link.";
    if(fromLink){ overlay(true,"Link not working",txt,true); } else { setMsg(txt); }
  }catch(e){
    var t2 = "Network error. Please check your connection and try again.";
    if(fromLink){ overlay(true,"Connection problem",t2,true); } else { setMsg(t2); }
  }
  reset();
}

async function startArmed(){
  var p = armed; if(!p || busy) return; busy = true; $("go").disabled = true;
  overlay(true,"Opening your files","Please wait a moment.",false); olist([]);
  await flow(p.t);
  busy=false; $("go").disabled=false;
}

function submit(){
  if(armed){ startArmed(); return; }
  var v = $("inp").value, p = parse(v);
  if(!p){ setMsg(v.trim() ? "This does not look like a valid file link. Please paste the full link." : "Please paste your file link first."); return; }
  setMsg(""); openFile(p,false);
}

$("go").onclick = submit;
$("inp").addEventListener("keydown",function(e){ if(e.key==="Enter"){ e.preventDefault(); submit(); } });
$("inp").addEventListener("input",function(){ setMsg(""); disarm(); });
$("pb").onclick = function(){
  function put(t){
    if(!t){ $("inp").focus(); return; }
    $("inp").value = t.trim();
    parse(t) ? setMsg("Link found. Tap Get Files to continue.",true) : setMsg("The clipboard does not contain a valid file link.");
  }
  try{ if(tg && tg.readTextFromClipboard && tg.isVersionAtLeast && tg.isVersionAtLeast("6.4")){ tg.readTextFromClipboard(put); return; } }catch(e){}
  if(navigator.clipboard && navigator.clipboard.readText){
    navigator.clipboard.readText().then(put,function(){ $("inp").focus(); setMsg("Clipboard access was denied. Long-press the field and choose Paste."); });
  } else { $("inp").focus(); }
};
$("ovb").onclick = function(){ overlay(false); olist([]); };

/* title: first word plain, the rest in the blue gradient (same as the landing page) */
(function(){ var w=(BOOT.brand||"").split(" "), h=$("ttl"); if(w.length>1){ h.textContent=w[0]+" "; var sp2=document.createElement("span"); sp2.textContent=w.slice(1).join(" "); h.appendChild(sp2); } else { h.textContent=""; var s1=document.createElement("span"); s1.textContent=BOOT.brand||""; h.appendChild(s1); } })();
/* picture */
if(BOOT.img){ $("rimg").src="/assets/home-image"; $("rw").classList.remove("hide"); document.body.classList.remove("noimg"); }
/* ad step only when ads are on */
if(!BOOT.adsOn){ var s3=$("stAd"); s3.parentNode.removeChild(s3); $("lastn").textContent="3"; }

/* channel + support */
if(BOOT.channel){
  var a=document.createElement("a"); a.className="ch";
  a.innerHTML='<span class="ic">'+PLANE+'</span><span class="tx"><b></b><small>Tap to join</small></span><span class="go">&rsaquo;</span>';
  a.querySelector("b").textContent=BOOT.channel.name;
  a.onclick=function(){ openAny(BOOT.channel.url); };
  $("chw").innerHTML='<div class="div">Official channel</div>'; $("chw").appendChild(a);
}
if(BOOT.support){ var su=$("sup"); su.classList.remove("hide"); su.onclick=function(){ openAny(BOOT.support); }; }

/* sponsor banners: only the ones you configured */
function slot(id,n){
  var a=BOOT.ads[n]; if(!a) return;
  var host=$(id); host.innerHTML='<div class="ad"><span class="tag">Sponsored</span><a href="#"><img alt="" loading="lazy"></a></div>';
  var im=host.querySelector("img"); im.src=a.img; im.onerror=function(){ host.innerHTML=""; };
  host.querySelector("a").onclick=function(e){ e.preventDefault(); openAny(a.url); };
}
slot("ad1",0); slot("ad2",1);

/* Autoposter / permanent link opened the Player directly: the link is pasted for the user and the file details show up at once */
if(sp && /^[A-Za-z0-9_-]{6,64}$/.test(sp)){ $("inp").value=(BOOT.base||"")+"/"+sp; openFile({t:sp,c:""},true); }
})();
</script>
</body>
</html>
"""
