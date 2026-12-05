# File Sharing Telegram Bot (button-only)

Async Python bot (python-telegram-bot v21 + MongoDB/Motor). The **only typed command is `/start`**;
everything else is inline buttons and conversational prompts. Settings live in MongoDB and are cached in memory.

```
main.py              entry point (polling + health server + auto-delete worker)
config.py            env vars (BOT_TOKEN, API_ID, API_HASH, MONGO_URI, OWNER_ID)
database/db.py      Motor collections + settings cache
handlers/start.py   /start, force-sub gate, "I've Joined", file delivery
handlers/admin.py   the whole admin panel (buttons + state machine)
handlers/upload.py  admin uploads, batch mode, link creation
handlers/broadcast.py  broadcast with progress + flood control
handlers/usage.py   VPS Usage + Contabo plan advice screens (owner only)
utils/usage.py      CPU/RAM/bandwidth sampler, hourly stats in MongoDB, plan recommender
utils/              helpers, keyboards, membership check, scheduler, web server (/health, /ad, /<token>)
```

## 1. Get the credentials
| Variable | Where |
|---|---|
| `BOT_TOKEN` | Telegram **@BotFather** -> /newbot |
| `API_ID`, `API_HASH` | https://my.telegram.org -> API development tools (optional: only for Autoposter Range + preview image) |
| `MONGO_URI` | MongoDB Atlas free cluster -> Connect -> Drivers (allow your host IP / 0.0.0.0/0) |
| `OWNER_ID` | Message **@userinfobot** to see your numeric ID |

## 2. Deploy on a VPS (recommended: Docker + automatic HTTPS)
1. Point a domain / subdomain (A record) to your VPS IP. Open ports **80** and **443** in the VPS firewall.
2. In MongoDB Atlas -> Network Access, allow the VPS IP (or 0.0.0.0/0).
3. Upload this folder to the VPS, then:
```bash
cp .env.example .env && nano .env     # BOT_TOKEN, OWNER_ID, MONGO_URI, API_ID, API_HASH, DOMAIN
bash deploy.sh                        # installs Docker if needed, builds, starts bot + Caddy (HTTPS)
```
Update later: upload the new files and run `bash deploy.sh` again. Logs: `docker compose logs -f bot`.

`BASE_URL` is set automatically to `https://$DOMAIN` (needed for Monetag ads and permanent links).
Only **one** instance may run per `BOT_TOKEN` (stop old deployments on Koyeb/Replit/Render first).

**Without Docker:**
```bash
python3 -m venv venv && . venv/bin/activate && pip install -r requirements.txt && python main.py
```
Put your own reverse proxy (nginx/Caddy, `proxy_buffering off`) in front of port 8080 and set `BASE_URL`.

**Koyeb / Render / Heroku:** deploy as a Docker service, add the env vars, health check path `/health`.

## 3. First-time setup (inside Telegram)
1. Create a **private channel** for storage and add the bot as **admin** (Post Messages).
2. Send `/start` as the owner -> Admin Panel -> **Database Channel** -> forward any message from that channel.
3. Done - send any file to get a link. (Force-sub is set per Autoposter channel.)

## 4. Panel buttons
- **Create Batch** - *Send files* then **Done** = one link for all; or forward the **first + last** post from the DB channel.
- **My Links** - list, view views/count, **Revoke** any link (owner sees all links).
- **Database Channel** - forward a message from it / send ID / @username; bot verifies admin rights.
- **Per-channel Force-Sub** (Autoposter -> channel -> 🔔 Force-Sub) - every Autoposter channel has its OWN force-sub channels. Add a channel by **sending its invite link** (`https://t.me/+xxxx` or `https://t.me/username`) - no picker. For a private link the bot then asks you to forward a post of that channel (or send its ID) once. The bot must be **admin** there to check who joined. A user who sent a join request through the link passes the gate; the bot only remembers the request and **never approves it** (the channel admin does). Per channel: add / remove / reorder, 🔒 request or 🔓 direct link, new link, paste your own link, ON / OFF. A channel without its own list uses the global Force-Sub above.
- The old *Join Requests* auto-approver has been removed.
- **Auto-Delete** - Off / 5 / 10 / 30 min (survives restarts). **Protect Content** - blocks forwarding/saving.
- **Broadcast** - send/forward a message, confirm, watch live progress (flood-safe).
- **Stats** - users, files, links, banned, blocked. **Ban/Unban** - forward a message or send an ID.
- **Admins** (owner only) - add/remove by forwarded message or ID. **Reset** - defaults (keeps admins + DB channel).

## 🛟 Support Bot (one topic per user)
A **second bot** (its own token) that runs inside this same process. Users write to it, the owner answers in a
Telegram **forum group** where **every user has his own topic** - nothing gets mixed, the old chat never scrolls away.

**Setup (owner, 2 minutes):**
1. @BotFather -> `/newbot` (a NEW bot, not the file bot).
2. Panel -> **Settings -> 🛟 Support -> Connect Bot** -> send the token (your message is deleted right away).
3. Create a Telegram group -> turn **Topics ON** -> add the Support Bot as **admin with "Manage Topics"**. It is detected automatically
   (or pick it under Support -> Group). Always turn Topics on *before* adding the bot (turning it on later changes the group id).

**How you use it:** open the group, tap a topic, type your answer. That is all.
- Topic title: `🔴 name · id` = user waiting · `🟢` = you answered · `✅` = closed.
- First message of a topic = info card (name, @username, ID, ticket no., **which link/post he came from**) with **Ban** / **Close Ticket**.
- A message starting with `#` is a **private note** (not sent to the user). Don't post as "anonymous admin" (the bot can't see who you are).
- User writes after you closed the ticket -> the topic is reopened automatically.
- Without a group the bot works in **DM mode** (fallback): messages come to your private chat with the Support Bot - use Reply on them.

**Where users see the Support button** (only while the Support Bot is connected + ON):
start / join screen, after every file delivery (next to the daily-limit line, with the link as context), Invalid Link, Files Unavailable,
Daily Limit, Verified, the Monetag ad screen, **channel posts of the Autoposter** (Settings -> Support -> *Posts* ON/OFF, text editable
with *Button Text*), and the landing page. `https://<your-domain>/support` always redirects to the current Support Bot.
If a user types to the *file* bot, he is pointed to the Support Bot instead of mixing into your chat.

## 5. Behaviour notes
- **Daily limit = 10 links per user** (1 link = 1 count, every file inside the link is delivered). 5 second cooldown between two link opens. Admins are exempt.
- Users get files **only** via `t.me/<bot>?start=<token>`; tokens are random, stored in MongoDB.
- Non-admin uploads/messages are ignored. Admins skip force-sub.
- If the bot loses admin rights in a channel, users are not blocked and the owner gets a warning message.
- Hidden-forward users/channels can't be read from forwards: send the numeric ID instead.

## 🔄 Transfer controls (Panel → Transfer)
- **⏸ Pause / ▶️ Resume** – freeze the running transfer and continue exactly where it stopped.
- **⏹ Stop** – ends the job, progress is saved (start the same source → destination again to resume).
- **❌ Cancel** – ends the job and throws the saved progress away.
- **🐢 / ⚖️ / ⚡ Speed** – change the pause between requests live.
- **Live counts** – videos, photos, files, audio, text … found in the source vs. transferred, plus *Not forwarded* (with reason, message links and **🔁 Retry failed**).
- **🗑 Delete copied files** – removes exactly the messages the bot copied into a destination in one go (ids are stored in MongoDB, so it also works after a restart). **🧹 Wipe a whole chat** deletes *everything* in a chat (e.g. Saved Messages) after a confirmation.

## 🖥 VPS Usage & Contabo plan advice (Panel → VPS Usage, owner only)
- The bot samples CPU, RAM and network speed every 15 s and saves one small record per hour (kept ~13 months, IST days).
- **Daily** (7 days) · **Weekly** (8 weeks) · **Monthly** (6 months) tables: CPU/RAM average + peak, data sent, highest Mbps. Monthly also shows the busiest hours and weekdays.
- **💡 Plan advice** picks the cheapest Contabo plan that fits your real peaks (70 % CPU target, +40 % RAM, +30 % disk/speed headroom), tells which plan your VPS looks like and how much you would save. It needs ~2 weeks of data to be reliable.
- Plan prices are approximate: check https://contabo.com/en/pricing/ and edit `DEFAULT_PLANS` in `utils/usage.py`, or set `CONTABO_PLANS_JSON` in `.env`.
- Files sent inside Telegram chats use Telegram's servers, not your VPS. Only the ads page and uploads use VPS bandwidth.

## Post type 3 - 👑 Vault Pack

Autoposter → channel → 🎭 Post Type (cycles 🔥 Solo Drop → 💎 Duo Reel → 👑 Vault Pack).

* Create Post → range (first + last message link). A text containing "Uploaded" (e.g. `Wedding Uploaded ✅`) closes a folder; every file above it is one folder.
* Photos → imgbb (random 5-15 s cooldown, several keys in rotation) → ONE Telegraph article. Other files → ONE file-store link.
* Every captioned photo = its own post (same Telegraph + video link). No captioned photo → one post with the first photo.
* Work is saved after every step (collection `ap_batches`), so restarts / empty imgbb keys just pause and resume.
* Posting: max 1 post per time slot; same folder min 30 days (+0-8 random) apart; any two posts min 3 h apart (🎨 Caption & Button → 📆 Spacing).
* Caption tags (Vault Pack channels only, otherwise they stay as typed): `{Preview Image}`, `{Video Link}`, `{Post Number}`. The number is taken at posting time (last + 1, no repeat, no gap).
* 🎨 Caption & Button → imgbb API Keys / Telegraph Title (`{folder_name}`) / Post Number.

## 📦 Vault Pack - ZIP upload (new)

Autoposter → channel (type 👑 Vault Pack) → ➕ Create Post → **📦 ZIP Upload**.

**ZIP layout:** one ZIP = many folders, one folder = many images + videos. A single wrapper folder inside the ZIP is skipped;
files inside sub-folders belong to their first-level folder; "Wedding Uploaded ✅" style names are shortened to "Wedding".
```
pack.zip
  Wedding/  1.jpg 2.jpg ... clip1.mp4 clip2.mp4
  Puja/     a.png b.png ... video.mp4
```
**Steps**
1. Send one or more `.zip` files (as *file*) → **▶️ Start**. The bot downloads, unpacks and queues one job per folder.
2. Per folder, in the background and resumable (restart / empty imgbb key = it pauses and continues):
   * **images → imgbb → ONE Telegraph article** - the original bytes are uploaded, nothing is compressed, resized or re-encoded
     (imgbb limit: 32 MB per image; jpg / png / gif / webp / bmp). Very big folders are split into linked Telegraph parts.
   * **videos → Database Channel → ONE file-store link** per folder.
   * **🎞 folder with ONLY videos (no image)** → the bot captures **10 frames** from the videos at random moments
     (`utils/framegrab.py`): clear human faces are preferred (OpenCV), the rest are filled with the sharpest frames.
     Frames are lossless PNG at the original video resolution (no compression, no resize) → imgbb → Telegraph preview link.
     Its post is created **automatically with the channel's fixed thumbnail** (Caption → Thumbnail must be set, otherwise
     the folder waits in 🖼 Thumbnails like the others). Needs `ffmpeg` (in the Docker image) + `opencv-python-headless`.
3. When the links are ready you get a message with **🖼 Thumbnails** (also in Create Post and Queue).
4. The bot names a folder - you send its thumbnail(s):
   * 1 image → 1 post · 2 images → 2 posts · … (same Telegraph + video link, different thumbnail, normal Vault Pack gap rules)
   * **✅ Done** create the posts · **📌 Fixed Thumbnail** no image, use the channel's fixed thumbnail (1 post)
   * **⏭ Skip** decide later · **📌 Fixed For All Left** · **⏹ Stop** (folders keep waiting, nothing is lost)

Notes: ZIPs over 20 MB and big videos need `API_ID` + `API_HASH` (MTProto). `ffmpeg` (in the Docker image) gives uploaded videos
duration / size / preview. Unpacked files live in `ZIP_WORK_DIR` (`/data/zipwork`, a docker volume) and are deleted file by file.
Offline tests: `python3 tests/test_zipscan.py` · `python3 tests/test_zipvault_flow.py` · `python3 tests/test_framegrab.py`

## 5. Panel design
One style everywhere (`utils/ui.py` text, `utils/keyboards.py` buttons): bold CAPS heading, minimal CAPS description,
`LABEL ▸ VALUE` lines, CAPS buttons in two columns, BACK / CLOSE / CANCEL full width. Channel names, captions and
post / link titles keep their own case. Settings values are shown only inside their own screen, never in the parent menu.

Offline UI test (no Telegram / MongoDB needed): `python3 tests/test_ui.py`

---

## Ads (Monetag + TADS + Adsun + Adexium) + one OWN bot per Autoposter channel

Adsgram is **removed completely** (code, panel buttons, settings, stats; old Adsgram data is deleted from MongoDB on start-up).
Ads come from **four networks: Monetag, TADS.me, Adsun.io and Adexium** - each one has its **own page** with its own id, callback URL (where the network has one), secret, weight and numbers.

Panel -> Monetization -> **📺 Ads** (hub, main bot):

| Button | What it does |
|---|---|
| 🔔 Turn ON / OFF | the whole ad gate |
| 🟦 Monetag · 🎯 TADS · ☀️ Adsun · 🟣 Adexium | one page per network (below) |
| 🔀 Rotation & Limits | weights, daily cap, min gap (owner only) |
| 🎁 No-fill free · 🛡 AdBlock · 🧪 Test | OFF = no ad, no files · block ad-blocker users · show the gate to admins |
| 🤖 Channel Bots · 📈 Ad Stats | per-channel bots · numbers of all networks |

### One page per network

| Network | Page buttons | Confirmed by |
|---|---|---|
| 🟦 **Monetag** | ✏️ Zone ID · 🔗 SDK URL · 🛰 Verify · 📡 Postback URL · 🔑 New Secret · ⚖️ Weight | `GET /monetag/postback?secret=...` |
| 🎯 **TADS** (owner) | ✏️ Widget ID · 🛰 Webhook URL · 🔑 New Secret · ⚖️ Weight | `GET\|POST /tads/webhook?secret=...` |
| ☀️ **Adsun** (owner) | ✏️ Block ID · ☀️ Reward URL · 🔑 New Secret · ⚖️ Weight | `GET\|POST /adsun/reward?userid=[userId]&block=[blockId]&ts=[timestamp]&secret=...` |

| 🟣 **Adexium** (owner) | ✏️ WID · ℹ️ Setup · ⚖️ Weight | the Mini App report (`adPlaybackCompleted`), timed on the server - Adexium has **no** server callback |

Every page has an ON / OFF switch for that network, its last callback time and its own numbers (today / 30 days / all time).

### Adsun.io setup (3rd network)
1. Sign up at <https://adsun.io/publishers>, add your **Telegram Mini App** platform (URL = your `BASE_URL`) and create a **Reward** block.
2. Panel -> Ads -> ☀️ Adsun -> **✏️ Block ID** -> send the numeric block id (e.g. `50001`).
3. Panel -> Ads -> ☀️ Adsun -> **☀️ Reward URL** -> copy the URL into the block's *Reward URL* field in the Adsun panel. Keep `[userId]`, `[blockId]`,
   `[timestamp]` and `secret=` exactly as shown. **Without the Reward URL no Adsun ad can be confirmed.**
4. Done: Adsun joins the rotation. Test ads (`debug`) never call the Reward URL, so they cannot unlock files (that is on purpose).

The Mini App loads `https://api.adsun.io/sdk.js`, runs `Adsun.init({blockId}).show()` and treats `onBannerNotFound / onNonStopShow /
onTooLongSession / onError` as no-fill (automatic switch to the next network) and `onSkip` as "user closed the ad". The SDK promise alone never
unlocks files; only the server-to-server Reward URL does.

### Adexium setup (4th network)
1. Sign up at <https://publisher.adexium.io/auth/register/> -> **New placement** -> **Telegram Mini App**. Docs: <https://docs.adexium.io/publisher/integration>.
2. *Mini App link* = the public `t.me` link of your Mini App (BotFather `/newapp`, Web App URL = `BASE_URL/ad`; the same link as `MINIAPP_LINK` in `.env`).
   *Bot ID* = the number before `:` in the bot token (number only, never the token). Adexium reviews the link; it cannot be changed afterwards.
3. Copy the **Placement ID (WID)** -> Panel -> Ads -> 🟣 Adexium -> **✏️ WID**. There is **no URL to paste anywhere**: Adexium joins the rotation at once.
4. A channel bot can have its own WID (Autoposter -> channel -> 🤖 Own Bot -> 🟣 Adexium WID). Its Mini App link / bot id must belong to that bot.

The Mini App loads `https://cdn.tgads.space/assets/js/adexium-widget.min.js`, creates `new AdexiumWidget({wid, adFormat: "interstitial"})`, calls
`requestRewardedAd("interstitial")`, shows the ad with `displayAd` and treats `adPlaybackCompleted` as "watched". `noAdFound` / `requestAdError`
are no-fill (automatic switch to the next network); `adClosed` before the countdown ended = "user closed the ad".

**Important:** Adexium has no postback / webhook for a rewarded view (only a click check, `bid.tgads.live/task/check/{wid}/{adId}`). So an Adexium ad is
confirmed by the Mini App report, and the SERVER checks the time (an ad that "finished" in under 4 s is rejected; initData is HMAC-verified; one
session = one user = one claim). That is weaker than the callback of Monetag / TADS / Adsun. Impressions (`x_imp`) are counted when the report arrives;
revenue is not sent by Adexium (`n/a`, see the Adexium dashboard).

### Rotation, cap, gap
Panel -> Ads -> **🔀 Rotation & Limits** (owner only):

| Button | What it does |
|---|---|
| ⚖️ Monetag / ⚖️ TADS / ⚖️ Adsun / ⚖️ Adexium | relative weight (0-100) for the FIRST ad of a user's day (default 50 each = equal share) |
| 📺 Ad Cap / Day | max verified ads per user per day, all networks together (default 5, 0 = off) |
| ⏱ Min Gap | minutes between two ad gates of one user (default 10, 0 = off) |

* Every ad of a user comes from the **next network in the cycle Monetag -> TADS -> Adsun -> Adexium -> Monetag**; in a multi-ad link every ad moves one step.
  A network that is OFF or has no id is skipped; with one network configured that one is always used (old behaviour).
* No fill on one network = automatic switch to the next network that was not tried yet inside the same session (no error shown).
  All networks no-fill = the old *No-fill free* logic (FALLBACK_DAILY). `MAX_ATTEMPTS = 4` per session.
* A channel bot can have its own TADS widget id, Adsun block id and Adexium WID (Autoposter -> channel -> 🤖 Own Bot -> 🎯 TADS Widget / ☀️ Adsun Block / 🟣 Adexium WID);
  none = the main one. The TADS webhook URL and the Adsun Reward URL are the main ones for every bot.
* TADS / Adsun are confirmed by their callback only (uid == telegram id / userid, session net matches, id matches, open session,
  attempt running, ad lasted >= 4 s, same callback within 30 s counts once). Monetag stays confirmed by its postback.
* 🌐 By Network (Earnings): ads, clicks, revenue and CPM per network. TADS / Adsun / Adexium revenue shows `n/a` when they send no price; Adsun and Adexium have no clicks.

### Own bot per channel
Autoposter -> channel -> **🤖 Own Bot** (owner only), or Monetization -> Ads -> 🤖 Channel Bots:

| Button | What it does |
|---|---|
| 🔑 Connect Bot / Change Token | send the token of a NEW bot made in @BotFather (your message is deleted at once) |
| ✏️ Zone ID | this bot's own Monetag SDK zone id (`-` = use the main zone) |
| 📡 Postback URL | this bot's own Postback URL (own secret) - paste it in the Monetag zone of this bot |
| 🔗 SDK URL | optional own SDK script URL |
| 🛰 Verify | server verification for this bot's zone |
| 🎯 TADS Widget | this bot's own TADS widget id (`-` = use the main widget) |
| ☀️ Adsun Block | this bot's own Adsun Reward block id (`-` = use the main block); the Reward URL is the main one, paste it in this block too |
| 🟣 Adexium WID | this bot's own Adexium Placement ID (`-` = use the main WID); no callback URL needed |
| 📈 Ad Stats | this bot's earnings, ads, views, users |
| 🔌 Disconnect | the channel uses the main bot again |

What happens
* Every post of the channel (old posts too) opens **that channel's bot**: the post link is `https://<domain>/<token>?c=<channel>` and redirects
  to the channel bot. Without a token the channel keeps using the **main bot**, nothing changes for it.
* The channel bot runs the whole flow itself: /start -> force-sub -> daily limit -> Monetag ad (its own zone) -> files sent by **that bot**.
* The Mini App is checked with the token of the bot that sent the button, and a postback only confirms sessions of its own zone owner.
* **Add the channel bot as admin of the Database Channel** (it copies the files from there). The panel checks this and tells you.
  It does NOT need to be admin of the Autoposter channel (the main bot still posts) or of the force-sub channels (the main bot checks membership).
* Channel without its own zone -> it uses the main zone and the main postback. 📈 Earnings -> 🤖 By Bot shows every bot's earnings.
* A bot token can be used by one channel only (and not the main / Support token).

Tests: `python tests/test_chanbots.py`

## Premium plans (FamGateway / FamPay UPI)
Users buy Premium inside Telegram on **our own payment page** (`/premium`, same look as the landing + ad pages) and then open
every link with **no ads** (and, if "Unlimited" is ON, no daily limit).

Setup (5 min): famgateway.in -> register -> set your UPI ID + email relay -> **API Keys** -> copy the key.
Bot panel -> 💰 Monetization -> 💎 Premium -> 🔑 API Key (or `FAMGATEWAY_API_KEY` in `.env`) -> 💳 Plans -> Turn ON.
`BASE_URL` must be a public https URL (the webhook is `BASE_URL/famgateway/webhook`, sent with every order - nothing to paste in FamGateway).
Test: add a `₹1` plan, buy it yourself, check 📈 Sales. If a payment is not detected, send the dashboard **Secret Key** with 🔐 Secret.

Logos: built-in simple marks are used; for the official ones copy `phonepe.png gpay.png paytm.png bhim.png cred.png fampay.png amazonpay.png upi.png`
into `static/logos/` (also .svg / .webp) - picked up automatically.
Tests: `python3 tests/test_premium.py`

## 📱 Mini-App-first links
Set `MINIAPP_LINK` (BotFather `/newapp`, Web App URL = `BASE_URL/ad`, e.g. `https://t.me/your_bot/ad`). Then a link like
`https://yourdomain/<token>` opens the **Mini App** straight away (not the bot chat):
1. force-sub channels are shown **inside** the Mini App (Join buttons + Verify)
2. daily limit / cooldown messages appear inside it too
3. the ad is shown and verified inside it (same Monetag / TADS / Adsun / Adexium flow as before)
4. after the verified ad the bot **only sends the files** to the user's chat

If the bot cannot write to the user yet, the Mini App asks for permission (`requestWriteAccess`) or shows an "Open bot" button.
Links of an Autoposter channel that has its OWN bot still open that channel bot. `LINK_MINIAPP=0` restores the old behaviour.
Code: `handlers/start.py -> web_access`, `utils/ads.py -> gate(web=True)`, `utils/player_home.py -> /api/home/open`.

## 🤝 Partner programme (own bot per partner, files on SaveFiles, your ads)
Anybody can apply in the **Mini App** (`https://<domain>/partner`, button on the main bot's /start). You approve in
**Panel -> Monetization -> 🤝 Partners** (a message with Approve / Decline also arrives when somebody applies).

**Partner side (all inside Telegram):** Mini App -> apply -> after approval send the token of a NEW bot (@BotFather) in the Mini App ->
his bot starts inside this same process (no extra server, same MongoDB). He sends videos to HIS bot -> link. Panel in his bot:
Batch, My Links (post to channel / delete), Channel, Force-Sub (3 channels, his bot must be admin there), Stats.

**Storage:** all partner videos go to YOUR SaveFiles account (one folder per partner) - nothing is stored in the Database Channel.
Set the key with `SAVEFILES_API_KEY` or Panel -> Partners -> SaveFiles Key. Files above 20 MB need `API_ID` + `API_HASH` (a Pyrogram session
with the partner's bot token is opened on demand and closed when idle).

**Viewers:** `https://<domain>/<token>?c=<partner id>` -> partner bot -> force-sub -> **your ad gate** (main zone / networks, partners cannot
set their own) -> stream message (▶️ Watch = player Mini App `/w/...`, plus a SaveFiles link).

**Pause:** Partners -> partner -> Pause stops his bot and his links. Backups include the `partners` collection.
