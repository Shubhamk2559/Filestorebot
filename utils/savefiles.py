"""
utils/savefiles.py - SaveFiles API client (https://savefiles.com/api.html).

ALL partner files live in the OWNER's SaveFiles account (one folder per partner). The API key is read from
SAVEFILES_API_KEY (env) or Panel -> Partners -> SaveFiles Key. It never leaves the server and is never logged.

  upload_file()   local file -> SaveFiles (multipart, streamed from disk)        -> {"code", "name"}
  file_info()     title / length / canplay / thumbnail of a file code
  direct_link()   stream URLs (mp4 versions + HLS) of a file code (used by the /w player page)
  delete()        remove a file
  folder_create() folder per partner

Every call checks the HTTP status, the JSON "status", and for uploads the status + filecode of EACH file
(HTTP 200 alone does not mean the upload worked).
"""
import asyncio
import ipaddress
import logging
import mimetypes
import os
from urllib.parse import urlparse

import aiohttp

from database.db import settings as S

log = logging.getLogger(__name__)

API = os.getenv("SAVEFILES_API", "https://savefiles.com/api").strip().rstrip("/")
SITE = os.getenv("SAVEFILES_SITE", "https://savefiles.com").strip().rstrip("/")
# Optional allow-list for the upload server host, e.g. "savefiles.com,sfcdn.net" (suffix match). Empty = any public https host.
HOSTS = tuple(h.strip().lower() for h in os.getenv("SAVEFILES_HOSTS", "").split(",") if h.strip())


class SFError(Exception):
    """A SaveFiles problem with a short, user-safe reason (never contains the API key)."""


def api_key() -> str:
    return os.getenv("SAVEFILES_API_KEY", "").strip() or (S.get("sf_key") or "")


def ready() -> bool:
    return bool(api_key())


def watch_url(code: str) -> str:
    return f"{SITE}/{code}"


_session = None


def _http() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
    return _session


async def close():
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


async def _get(path: str, **params):
    if not ready():
        raise SFError("SaveFiles API key is not set")
    q = {k: v for k, v in params.items() if v is not None}
    q["key"] = api_key()
    try:
        async with _http().get(f"{API}/{path}", params=q) as r:
            data = await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        raise SFError(f"SaveFiles not reachable ({type(e).__name__})")      # the exception text can hold the URL (key): never use it
    if not isinstance(data, dict) or data.get("status") != 200:
        raise SFError(str((data or {}).get("msg") if isinstance(data, dict) else "bad response")[:120])
    return data.get("result")


def _safe_server(url) -> str:
    """The upload server comes from the API: only an https URL on a public host gets the API key and the file."""
    u = urlparse(str(url or ""))
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or host == "localhost" or host.endswith((".local", ".internal")):
        raise SFError("upload server is not a public https address")
    try:
        ipaddress.ip_address(host)
        raise SFError("upload server must be a host name, not an IP address")
    except ValueError:
        pass
    if HOSTS and not any(host == h or host.endswith("." + h) for h in HOSTS):
        raise SFError("upload server host is not in SAVEFILES_HOSTS")
    return str(url)


async def upload_server() -> str:
    return _safe_server(await _get("upload/server"))


async def upload_file(path: str, title: str, fld_id=None, snapshot: str = None) -> dict:
    """Upload ONE local file. Returns {"code", "name"}. Raises SFError with the reason SaveFiles gave."""
    server = await upload_server()
    name = os.path.basename(path)
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    fh = open(path, "rb")
    snap = open(snapshot, "rb") if snapshot else None
    try:
        form = aiohttp.FormData()
        form.add_field("key", api_key())
        form.add_field("file_title", (title or name)[:200])
        form.add_field("file_public", "0")
        form.add_field("file_adult", "0")
        if fld_id:
            form.add_field("fld_id", str(fld_id))
        if snap:
            form.add_field("snapshot", snap, filename="thumb.jpg", content_type="image/jpeg")
        form.add_field("file", fh, filename=name, content_type=ctype)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=900)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.post(server, data=form) as r:
                    data = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise SFError(f"upload failed ({type(e).__name__})")
    finally:
        fh.close()
        if snap:
            snap.close()
    files = (data or {}).get("files") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.get("status") != 200 or not files:
        raise SFError(str((data or {}).get("msg") if isinstance(data, dict) else "bad response")[:120])
    f = files[0]
    code = (f.get("filecode") or "").strip()
    if not code or str(f.get("status", "")).upper() != "OK":
        raise SFError(str(f.get("status") or "rejected")[:120])           # e.g. "0:0:0:video is too short"
    return {"code": code, "name": f.get("filename") or name}


async def file_info(code: str) -> dict:
    """{"title", "length" (sec), "canplay", "thumb", "views"} of one file; {} when unknown."""
    res = await _get("file/info", file_code=code)
    if isinstance(res, list):
        res = res[0] if res else {}
    res = res if isinstance(res, dict) else {}
    return {"title": res.get("file_title") or "", "length": int(res.get("file_length") or 0),
            "canplay": int(res.get("canplay") or 0), "thumb": res.get("player_img") or "",
            "views": int(res.get("file_views") or 0)}


async def direct_link(code: str) -> dict:
    """{"mp4": [{"url", "q", "size"}...], "hls": url|""}. mp4 sorted as returned by SaveFiles (best first)."""
    out = {"mp4": [], "hls": ""}
    res = await _get("file/direct_link", file_code=code, q="n")
    items = []
    if isinstance(res, dict):
        out["hls"] = str(res.get("hls_direct") or "")
        items = res.get("versions") or []
        if isinstance(items, dict):
            items = [items]
    for v in items if isinstance(items, list) else []:
        if isinstance(v, dict) and str(v.get("url", "")).startswith("https://"):
            out["mp4"].append({"url": v["url"], "q": str(v.get("name") or v.get("quality") or ""), "size": v.get("size")})
    if not out["hls"]:
        try:
            res = await _get("file/direct_link", file_code=code, hls=1)
            if isinstance(res, dict) and str(res.get("hls_direct") or "").startswith("https://"):
                out["hls"] = str(res["hls_direct"])
        except SFError:
            pass
    if not str(out["hls"]).startswith("https://"):
        out["hls"] = ""
    return out


async def delete(code: str) -> bool:
    try:
        await _get("file/delete", file_code=code)
        return True
    except SFError as e:
        log.warning("SaveFiles delete %s failed: %s", code, e)
        return False


async def folder_create(name: str):
    res = await _get("folder/create", name=name[:60], parent_id=0)
    return str((res or {}).get("fld_id") or "") if isinstance(res, dict) else ""
