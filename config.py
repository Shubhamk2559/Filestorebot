"""
config.py
Only the bare minimum lives in environment variables. Everything else
(channels, captions, timers, admins...) is configured from the Telegram admin
panel and stored in MongoDB.
"""
import os
from dotenv import load_dotenv

load_dotenv()


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


BOT_TOKEN = _required("BOT_TOKEN")
MONGO_URI = _required("MONGO_URI")
OWNER_ID = int(_required("OWNER_ID"))

# Optional: only for the MTProto session (Autoposter "Range" + Duo Reel preview). Plain forwarding does not need them.
API_ID = int(os.getenv("API_ID", "0") or 0)
API_HASH = os.getenv("API_HASH", "")

# Public https URL of this deployment, no trailing slash (e.g. https://myapp.koyeb.app). Needed for the ads Mini App / web panel / permanent links.
BASE_URL = os.getenv("BASE_URL", "").strip().rstrip("/")

# Cloudflare Worker that makes every share link permanent (see cloudflare-worker/worker.js). Optional.
WORKER_URL = os.getenv("WORKER_URL", "").strip().rstrip("/")
WORKER_SECRET = os.getenv("WORKER_SECRET", "").strip()

# Invisible padding so message bubbles are as wide as their inline buttons (0 = off). See utils/padding.py
PAD_WIDTH = int(os.getenv("PAD_WIDTH", "34") or 0)

DB_NAME = os.getenv("DB_NAME", "filesharebot")
PORT = int(os.getenv("PORT", "8080"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Storage quota of your MongoDB plan in MB (Atlas free M0 = 512) - used for the "storage left" bar in Stats
MONGO_LIMIT_MB = float(os.getenv("MONGO_LIMIT_MB", "512"))

# Premium plans paid through FamGateway (https://famgateway.in). All optional: the API key can also be pasted in
# Panel -> Monetization -> Premium. Webhook secret: only if your FamGateway dashboard shows a separate "Secret Key".
FAMGATEWAY_API_KEY = os.getenv("FAMGATEWAY_API_KEY", "").strip()
FAMGATEWAY_SECRET = os.getenv("FAMGATEWAY_SECRET", "").strip()
FAMGATEWAY_URL = os.getenv("FAMGATEWAY_URL", "https://famgateway.in").strip().rstrip("/")


# ---- Shortener + Blog verification (utils/blogverify.py). Secrets live ONLY here (never in MongoDB, never logged).
def _flag(name: str, default: bool) -> bool:
    v = os.getenv(name, "").strip().lower()
    return default if not v else v not in ("0", "false", "no", "off")


def _num(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v > 0 else default
    except ValueError:
        return default


# master switch / kill switch: false = the method is OFF whatever the panel says (needs a restart)
VERIFY_METHOD_ENABLED = _flag("VERIFY_METHOD_ENABLED", True)
VERIFY_VALIDITY_HOURS = _num("VERIFY_VALIDITY_HOURS", 24)       # default; Panel -> Blog Verify -> Validity can override it
TOKEN_TTL_MINUTES = int(_num("TOKEN_TTL_MINUTES", 30))          # how long one verification link stays valid

BLOG_API_URL = os.getenv("BLOG_API_URL", "").strip().rstrip("/")       # e.g. https://instatime.online/api
BLOG_API_KEY = os.getenv("BLOG_API_KEY", "").strip()
BLOG_VERIFY_URL = os.getenv("BLOG_VERIFY_URL", "").strip().rstrip("/")  # optional; default = <origin of BLOG_API_URL>/verify
BLOG_CONSUME = _flag("BLOG_CONSUME", False)                             # also call the OPTIONAL POST /tokens/<token>/consume

SHORTENER_API_URL = os.getenv("SHORTENER_API_URL", "").strip()
SHORTENER_API_KEY = os.getenv("SHORTENER_API_KEY", "").strip()
SHORTENER_KEY_PARAM = os.getenv("SHORTENER_KEY_PARAM", "api").strip() or "api"        # GPLinks style: ?api=KEY&url=LONG
SHORTENER_URL_PARAM = os.getenv("SHORTENER_URL_PARAM", "url").strip() or "url"
SHORTENER_RESPONSE_FIELD = os.getenv("SHORTENER_RESPONSE_FIELD", "shortenedUrl").strip()  # JSON field with the short link
SHORTENER_EXTRA_PARAMS = os.getenv("SHORTENER_EXTRA_PARAMS", "format=json").strip()      # extra query string, "" = none
