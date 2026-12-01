"""Offline test: a captioned album in Solo Drop becomes an ALBUM thumbnail (stdlib only, telegram / motor stubbed).
Run:  python3 tests/test_album_thumb.py"""
import asyncio
import os
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for k, v in dict(BOT_TOKEN="1:x", API_ID="1", API_HASH="x", MONGO_URI="mongodb://x", OWNER_ID="1", BASE_URL="https://x.y").items():
    os.environ.setdefault(k, v)
for m in ("telegram", "telegram.constants", "telegram.error", "telegram.ext", "motor", "motor.motor_asyncio", "pymongo",
          "pymongo.errors", "aiohttp", "pyrogram", "dns", "bson"):
    sys.modules[m] = MagicMock()
sys.modules["telegram.error"].TelegramError = type("TelegramError", (Exception,), {})

from utils import autoposter as AP  # noqa: E402
from database import db  # noqa: E402


def it(mid, cap="", gid=None, kind="photo"):
    return {"chat": 5, "mid": mid, "kind": kind, "name": kind, "cap": cap, "cap_html": cap, "gid": gid}


# 1) grouping: captioned album -> ONE post, whole album is the thumbnail
posts, orphans = AP.group_posts([it(1, "hello", "g"), it(2, "", "g"), it(3, "", "g", "video"), it(4, "single")])
assert len(posts) == 2 and orphans == 0
assert [x["mid"] for x in posts[0]["thumb_album"]] == [1, 2, 3] and len(posts[0]["files"]) == 3
assert "thumb_album" not in posts[1]

# 2) storing: copy_messages keeps the album, every item gets its own code
bot = MagicMock()
bot.copy_messages = AsyncMock(return_value=[NS(message_id=10), NS(message_id=11), NS(message_id=12)])
bot.edit_message_caption = AsyncMock()
db.add_file = AsyncMock()
AP.COPY_DELAY = 0
n = asyncio.run(AP._store_album(bot, -100, posts[0]["thumb_album"], "TOK", 1))
assert n == 3 and bot.edit_message_caption.await_count == 3
assert [c.args[0].__class__ for c in db.add_file.await_args_list] and \
    [c.kwargs["code"] for c in db.add_file.await_args_list] == ["FSB:TOK:0", "FSB:TOK:1", "FSB:TOK:2"]
bot.copy_messages = AsyncMock(return_value=[NS(message_id=10)])           # a source message is gone -> fallback
bot.delete_message = AsyncMock()
assert asyncio.run(AP._store_album(bot, -100, posts[0]["thumb_album"], "TOK", 1)) == 0

# 3) sending: album copied w/o captions, caption on the first item, button below
db.thumb_msg_id = AsyncMock(side_effect=lambda code: {"FSB:TOK:0": 10, "FSB:TOK:1": 11, "FSB:TOK:2": 12}.get(code))
bot = MagicMock()
bot.copy_messages = AsyncMock(return_value=[NS(message_id=90), NS(message_id=91), NS(message_id=92)])
bot.edit_message_caption = AsyncMock()
bot.send_message = AsyncMock()
post = {"_id": "P", "thumb_token": "TOK", "thumb_n": 3, "cap": "own caption"}
err = asyncio.run(AP._send_album_thumb(bot, -200, {"id": -100}, {"cap_tpl": "FIXED", "album_txt": "🔥"}, post, "KB"))
assert err is None
assert bot.copy_messages.await_args.args == (-200, -100, [10, 11, 12]) and bot.copy_messages.await_args.kwargs["remove_caption"]
assert bot.edit_message_caption.await_args.args == (-200, 90) and bot.edit_message_caption.await_args.kwargs["caption"] == "FIXED"
assert bot.send_message.await_args.kwargs["reply_markup"] == "KB" and bot.send_message.await_args.args[1] == "🔥"
# missing thumbnail copy -> error, nothing posted
db.thumb_msg_id = AsyncMock(return_value=None)
bot.copy_messages.reset_mock()
assert asyncio.run(AP._send_album_thumb(bot, -200, {"id": -100}, {}, post, "KB")).startswith("thumbnail not found")
bot.copy_messages.assert_not_awaited()
assert db.thumb_codes({"thumb_token": "T", "thumb_n": 2}) == ["FSB:T:0", "FSB:T:1"] and db.thumb_codes({"thumb_token": "T"}) == ["FSB:T:0"]
print("OK album thumbnail")
