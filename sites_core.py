"""TikTok, Reddit, Snapchat and SoundCloud, through yt-dlp. Public links only: no login, no cookies.

Works like facebook_core.py: the pasted address must belong to the site (checked by host name), yt-dlp is limited to that
site's extractors, and the finished file is converted to H.264 + AAC when needed so it plays in every player.
"""
from __future__ import annotations

import glob
import logging
import os
import re
from urllib.parse import urlparse

import yt_dlp

from facebook_core import FBError as SiteError, _Log, _ffmpeg, ensure_playable, MAX_BYTES

log = logging.getLogger(__name__)

SITES = {
    "tiktok": dict(label="TikTok", host=r"(?:[\w-]+\.)*tiktok\.com", extractors=[".*tiktok.*"], audio_only=False),
    "reddit": dict(label="Reddit", host=r"(?:[\w-]+\.)*(?:reddit\.com|redd\.it)", extractors=[".*reddit.*"], audio_only=False),
    "snapchat": dict(label="Snapchat", host=r"(?:[\w-]+\.)*snapchat\.com", extractors=[".*snapchat.*"], audio_only=False),
    "soundcloud": dict(label="SoundCloud", host=r"(?:[\w-]+\.)*(?:soundcloud\.com|snd\.sc)", extractors=[".*soundcloud.*"], audio_only=True),
}
MP3_MAX_SECONDS = 3 * 3600


def _cfg(site: str) -> dict:
    if site not in SITES:
        raise SiteError("Unknown site.", 404)
    return SITES[site]


def normalize(site: str, raw: str) -> str:
    """The first link in the text, as https, and only if its host name belongs to the site."""
    cfg = _cfg(site)
    raw = (raw or "").strip()
    m = re.search(r"(?<![\w.@/-])(?:https?://)?(?:%s)/[^\s\"'<>]+" % cfg["host"], raw, re.I)
    if not m:
        raise SiteError(f"Paste the link of a public {cfg['label']} post.")
    url = m.group(0)
    if not url.lower().startswith("http"):
        url = "https://" + url
    if not re.fullmatch(cfg["host"], (urlparse(url).hostname or "").lower()):
        raise SiteError(f"That isn't a {cfg['label']} link.")
    return url


def _classify(site: str, low: str) -> SiteError:
    label = _cfg(site)["label"]
    if any(k in low for k in ("http error 429", "http error 403", "too many requests", "rate-limit", "rate limit", "ip address is blocked")):
        return SiteError(f"{label} is limiting our server right now. Please try again in a few minutes.", 503)
    if any(k in low for k in ("login", "log in", "private", "registered users", "not available", "removed", "deleted", "404")):
        return SiteError(f"This post is private, removed, or needs a {label} login. Only public posts can be downloaded.", 404)
    if "unsupported url" in low or "no suitable extractor" in low:
        return SiteError(f"That doesn't look like a link to a {label} video or track.", 400)
    if "no video formats" in low or "there is no video" in low:
        return SiteError(f"This {label} post has no video to download. It may be only pictures.", 404)
    return SiteError("Couldn't read this link. Check that it is public and that you pasted the whole link.", 502)


def _friendly(site: str, exc: Exception, cap: _Log | None = None) -> SiteError:
    raw = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "")
    detail = (raw[:300] + (" | " + cap.text() if cap else "")).strip()
    log.warning("%s: yt-dlp said: %s", site, detail)
    err = _classify(site, raw.lower())
    err.detail = detail
    return err


def _opts(site: str) -> dict:
    opts = {"quiet": True, "no_warnings": False, "noplaylist": True, "socket_timeout": 20, "retries": 2,
            "allowed_extractors": _cfg(site)["extractors"]}
    proxy = os.environ.get(site.upper() + "_PROXY")
    if proxy:
        opts["proxy"] = proxy
    return opts


def lookup(site: str, raw: str) -> dict:
    cfg, url = _cfg(site), normalize(site, raw)
    cap = _Log()
    try:
        with yt_dlp.YoutubeDL({**_opts(site), "skip_download": True, "logger": cap}) as ydl:
            data = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise _friendly(site, exc, cap) from exc
    if not data:
        raise SiteError("Couldn't read this link.", 502)
    if data.get("_type") == "playlist":
        entries = [e for e in (data.get("entries") or []) if e]
        if not entries:
            raise SiteError("Nothing to download was found at this link.", 404)
        data = entries[0]
    formats = data.get("formats") or []
    heights = sorted({int(f["height"]) for f in formats if f.get("height") and f.get("vcodec") not in (None, "none")}, reverse=True)[:5]
    if not formats and not data.get("url"):
        raise SiteError("No downloadable media was found at this link.", 404)
    return {"id": str(data.get("id") or ""), "title": data.get("title") or f"{cfg['label']} post",
            "uploader": data.get("uploader") or data.get("channel") or "", "duration": data.get("duration") or 0,
            "thumbnail": data.get("thumbnail"), "heights": [] if cfg["audio_only"] else heights,
            "url": url, "audio_only": cfg["audio_only"]}


def download(site: str, raw: str, quality: str, out_dir: str) -> str:
    """quality: "best", "mp3" or a height such as "720"."""
    cfg, url = _cfg(site), normalize(site, raw)
    ff = _ffmpeg()
    opts = {**_opts(site), "outtmpl": os.path.join(out_dir, f"{site}-%(id)s.%(ext)s"), "merge_output_format": "mp4",
            "max_filesize": MAX_BYTES}
    if ff:
        opts["ffmpeg_location"] = ff
    if cfg["audio_only"]:
        quality = "mp3"
    if quality == "mp3":
        if not ff:
            raise SiteError("MP3 conversion isn't available on this server right now.", 503)
        opts["match_filter"] = yt_dlp.utils.match_filter_func(f"duration <=? {MP3_MAX_SECONDS}")
        opts["format"] = "ba/b"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
    elif quality.isdigit() and 100 <= int(quality) <= 4320:
        h = int(quality)
        opts["format"] = f"bv*[height<={h}]+ba/b[height<={h}]/b" if ff else f"b[height<={h}]/b"
    else:
        opts["format"] = "bv*+ba/b" if ff else "b"
    if quality != "mp3":
        opts["format_sort"] = ["vcodec:h264", "res", "acodec:aac"]
    cap = _Log()
    opts["logger"] = cap
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        raise _friendly(site, exc, cap) from exc
    files = [f for f in glob.glob(os.path.join(out_dir, "*")) if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise SiteError("Couldn't download this link. If it is a very long track, it may be over the length limit.", 502)
    best = max(files, key=os.path.getsize)
    return best if quality == "mp3" or not ff else ensure_playable(best, ff)
