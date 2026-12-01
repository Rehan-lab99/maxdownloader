"""Video Saver - download YouTube videos as MP4 or audio as MP3 (yt-dlp)."""
from __future__ import annotations

import copy, glob, hmac, json, logging, mimetypes, os, re, shutil, subprocess, tempfile, threading, time, webbrowser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlparse

import yt_dlp
import instagram_core as ig
import twitter_core as xc
from guides import BY_SLUG, GUIDES, OLD_SLUGS, UPDATED as GUIDES_UPDATED
from seo_content import PAGE_EXTRA, HOME_EXTRA, SITE_UPDATED, LEGAL_UPDATED
import pinterest_core as core
import thumbnail_core as tc
import facebook_core as fbc
import sites_core as sc
from werkzeug.utils import secure_filename
from audio_cache import AudioCache
import requests
from flask import Flask, Response, jsonify, render_template, request, redirect, send_file, send_from_directory

app = Flask(__name__)
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "150"))            # Video to MP3: biggest file people may upload
app.config["MAX_CONTENT_LENGTH"] = (MAX_UPLOAD_MB + 5) * 1024 * 1024
# Render forwards the visitor's scheme (http/https) in a header. Trust only that one, so url_root is https.
from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_host=0, x_port=0, x_prefix=0)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 7 * 24 * 3600  # logo, icons and og-image can be cached for a week
log = logging.getLogger("ytsaver")

YT_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*(?:youtube\.com|youtu\.be)$", re.I)
VIDEO_ID = re.compile(r"[\w-]{11}")
MAX_SECONDS = int(os.environ.get("MAX_DURATION_SECONDS", 3 * 3600))
STANDARD_HEIGHTS = [2160, 1440, 1080, 720, 480, 360, 240, 144]

# A lookup already did the slow part (talking to YouTube), so the download step reuses it for a few minutes.
INFO_TTL, INFO_MAX = 300, 12
_info_cache: dict[str, tuple[float, dict]] = {}
_info_lock = threading.Lock()
# On a small server, many parallel downloads make every one of them slow, so we queue them.
MAX_PARALLEL = max(1, int(os.environ.get("MAX_PARALLEL_DOWNLOADS", "2")))
QUEUE_WAIT = int(os.environ.get("DOWNLOAD_QUEUE_WAIT", "75"))
_dl_slots = threading.BoundedSemaphore(MAX_PARALLEL)


def _cache_info(data: dict) -> None:
    with _info_lock:
        now = time.time()
        for k in [k for k, (ts, _) in _info_cache.items() if now - ts > INFO_TTL]:
            _info_cache.pop(k, None)
        while len(_info_cache) >= INFO_MAX:
            _info_cache.pop(min(_info_cache, key=lambda k: _info_cache[k][0]), None)
        _info_cache[data["id"]] = (now, data)


def _cached_info(vid: str):
    with _info_lock:
        hit = _info_cache.get(vid)
        return hit[1] if hit and time.time() - hit[0] <= INFO_TTL else None


def _video_id_from_url(url: str):
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host.endswith("youtu.be"):
        cand = p.path.strip("/").split("/")[0]
    else:
        q = dict(x.split("=", 1) for x in p.query.split("&") if "=" in x)
        cand = q.get("v", "")
        if not cand:
            parts = [s for s in p.path.split("/") if s]
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
                cand = parts[1]
    return cand if VIDEO_ID.fullmatch(cand or "") else None

# Secret files on hosts are often read-only; yt-dlp wants to write cookies back.
COOKIES = None
_src = os.environ.get("YT_COOKIES_FILE")
if _src and os.path.isfile(_src):
    COOKIES = os.path.join(tempfile.gettempdir(), "yt_cookies.txt")
    shutil.copyfile(_src, COOKIES)


# YouTube is blocking this server's IP address, so the YouTube tools are switched off for now.
# This also stops the server from sending YouTube requests, which lets a rate limit cool down.
# To turn YouTube back on: set the environment variable YT_PAUSED=0 on Render (or on your own server) and redeploy.
# YouTube can also be done by a "home worker": a small copy of this app on your own computer (home IP address, which YouTube
# accepts), reached through a free Cloudflare tunnel. Set YT_USE_WORKER=1 and WORKER_KEY on the website server to use it.
# The worker (home_worker.py) tells the website where it is every 30 seconds, so nothing needs to be typed in by hand.
WORKER_KEY = os.environ.get("WORKER_KEY", "")
YT_USE_WORKER = os.environ.get("YT_USE_WORKER") == "1" and bool(WORKER_KEY)
WORKER_ONLY = os.environ.get("WORKER_ONLY") == "1"           # on the home computer: answer only the worker addresses
# Backup mode for a VPS: YouTube is tried from the server first. If YouTube blocks the server and the home worker is connected,
# the worker does the job. YT_WORKER_FALLBACK=1 and WORKER_KEY switch it on.
YT_WORKER_FALLBACK = os.environ.get("YT_WORKER_FALLBACK") == "1" and bool(WORKER_KEY)
_worker = {"url": "", "seen": 0.0}
_yt_state = {"blocked_at": 0.0}        # when YouTube last blocked this server
LOCAL_BLOCK_SECONDS = 600              # after a block, don't try YouTube from the server again for 10 minutes
YT_PAUSED = os.environ.get("YT_PAUSED", "1") != "0" and not YT_USE_WORKER
YT_PAUSED_MSG = ("YouTube downloads are temporarily unavailable. We are working on it. "
                 "You can still use our Instagram, Pinterest and X (Twitter) tools.")


# Facebook can be switched off the same way: set FB_PAUSED=1 on Render and redeploy.
PAUSED_SITES = {s.strip().lower() for s in os.environ.get("PAUSED_SITES", "").split(",") if s.strip()}   # e.g. PAUSED_SITES=tiktok,reddit
FB_PAUSED = os.environ.get("FB_PAUSED", "0") == "1"
FB_PAUSED_MSG = "Facebook downloads are temporarily unavailable. You can still use our Instagram, Pinterest and X (Twitter) tools."


YT_WORKER_MSG = ("YouTube downloads are offline right now. Please try again a little later. "
                 "You can still use our Instagram, Pinterest, X (Twitter) and Facebook tools.")


def worker_alive() -> bool:
    return (YT_USE_WORKER or YT_WORKER_FALLBACK) and bool(_worker["url"]) and time.time() - _worker["seen"] < 90


def _recently_blocked() -> bool:
    return time.time() - _yt_state["blocked_at"] < LOCAL_BLOCK_SECONDS


def yt_block_message() -> str:
    """Why the YouTube video tools can't be used right now, or an empty string when they can."""
    if YT_PAUSED:
        return YT_PAUSED_MSG
    if YT_USE_WORKER and not worker_alive():
        return YT_WORKER_MSG
    if not YT_USE_WORKER and _recently_blocked() and not worker_alive():
        return YT_PAUSED_MSG          # YouTube blocked this server a moment ago: stop asking, so the block can wear off
    return ""


class YTError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def ffmpeg_path() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def base_opts() -> dict:
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "socket_timeout": 20, "retries": 3}
    runtimes = {n: {} for n in ("deno", "node", "bun") if shutil.which(n)}
    if runtimes:
        opts["js_runtimes"] = runtimes
    if COOKIES:
        opts["cookiefile"] = COOKIES
    return opts


class YtLog:
    """Collects what yt-dlp says while it works. Its warnings usually explain WHY an extraction failed."""
    def __init__(self):
        self.lines: list[str] = []

    def debug(self, msg):
        if not str(msg).startswith("[debug]"):
            self.lines.append(str(msg))

    def info(self, msg):
        self.lines.append(str(msg))

    def warning(self, msg):
        self.lines.append("WARNING: " + str(msg))

    def error(self, msg):
        self.lines.append("ERROR: " + str(msg))

    def text(self, limit: int = 900) -> str:
        return re.sub(r"\x1b\[[0-9;]*m", "", " | ".join(self.lines))[-limit:]


def friendly(exc: Exception) -> YTError:
    raw = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "")
    low = raw.lower()
    if any(k in low for k in ("not a bot", "sign in to confirm", "failed to extract any player response",
                              "http error 429", "http error 403", "too many requests")):
        _yt_state["blocked_at"] = time.time()
        return YTError(YT_PAUSED_MSG, 503)
    if "private video" in low:
        return YTError("This video is private.")
    if "age" in low and "restrict" in low:
        return YTError("This video is age-restricted. A cookies file from a logged-in browser is needed.")
    if "unavailable" in low or "removed" in low or "not available" in low:
        return YTError("This video isn't available (removed, private, or blocked in this country).", 404)
    return YTError(f"Couldn't read this video: {raw[:160]}", 502)


def clean_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise YTError("Paste a YouTube link.")
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").lower()
    if not YT_HOST.match(host):
        raise YTError("That isn't a YouTube link.")
    return raw


SITE_NAME = os.environ.get("SITE_NAME", "MaxDownloader")
CONTACT = os.environ.get("CONTACT_EMAIL", "your-email@example.com")

FAQ = [
    ("Is MaxDownloader free to use?",
     "Yes. You don't need an account, and there are no watermarks or sign-up steps. Paste a link, choose a format and download."),
    ("How do I download a YouTube video?",
     "Copy the video link from YouTube, paste it into the box at the top of this page, press Get video, choose MP4 or MP3, then press Download."),
    ("Which formats and qualities are available?",
     "Video is saved as MP4, in every quality the video offers from 144p up to 4K. Audio-only downloads are saved as MP3. For MP4 files that play on every device, choose 1080p or lower."),
    ("Do I need to install any app or extension?",
     "No. MaxDownloader runs in your browser on Windows, Mac, Android, iPhone and Linux."),
    ("Is it legal to download YouTube videos?",
     "It depends on the video and where you live. Download only videos you own, videos with a Creative Commons or public-domain licence, or videos you have permission to save. YouTube's terms of service restrict other downloads."),
    ("Why is my download taking a while?",
     "Our server fetches the file first and then sends it to you, so long or high-quality videos take longer. Choosing a lower quality such as 480p makes it faster."),
    ("Can I download playlists or live streams?",
     "Not at the moment. MaxDownloader handles one regular video at a time."),
]

PAGES = [
    dict(path="/youtube-video-downloader", fmt="mp4", nav="YouTube",
         title="MaxDownloader: Free YouTube Video Downloader (MP4 & MP3)",
         h1="Free YouTube Video Downloader",
         desc="Download YouTube videos as MP4 or MP3 for free with MaxDownloader. No sign-up, no software to install. Paste a link, pick a quality and save.",
         lede="Paste a YouTube link, choose MP4 video or MP3 audio, and download. Free, fast and no sign-up.",
         intro="MaxDownloader is a simple online tool for saving videos you are allowed to keep, such as your own uploads, Creative Commons videos and public-domain clips. It works in any modern browser, so there is nothing to install."),
    dict(path="/youtube-to-mp4", fmt="mp4", nav="YouTube to MP4",
         title="YouTube to MP4 Downloader (HD & 4K) | MaxDownloader",
         h1="YouTube to MP4 Downloader",
         desc="Convert and download YouTube videos to MP4 in HD, Full HD or 4K with MaxDownloader. Free, no registration, works on phone and PC.",
         lede="Save a YouTube video as an MP4 file in the quality you choose, from 144p up to 4K.",
         intro="MP4 is the most widely supported video format, so files saved here open on phones, tablets, laptops and TVs. Pick 1080p or lower for the best compatibility, or a higher quality if your player supports it."),
    dict(path="/youtube-to-mp3", fmt="mp3", nav="YouTube to MP3",
         title="YouTube to MP3 Converter: Free & Fast | MaxDownloader",
         h1="YouTube to MP3 Converter",
         desc="Convert YouTube videos to MP3 audio for free. MaxDownloader saves the sound as a 192 kbps MP3 file. No sign-up and no app needed.",
         lede="Turn a YouTube video into an MP3 audio file. Ideal for lectures, podcasts and your own music.",
         intro="Need only the sound? This converter extracts the audio from the video and saves it as a 192 kbps MP3 you can play anywhere. Only convert audio you have the right to keep."),
]

PAGES.append(dict(
    path="/pindownloader", kind="pin", nav="Pinterest Downloader",
    title="Pinterest Video & Image Downloader: Free, HD | MaxDownloader",
    desc="Download Pinterest videos, images and GIFs in original quality for free. Paste a pin link (pin.it works too) and save. No sign-up, no watermark.",
    h1="Pinterest Video & Image Downloader",
    lede="Paste a Pinterest link and get the full-size photo, video or GIF. Not the thumbnail.",
    intro="Pinterest doesn't give you a download button for most pins. Paste the pin's link here and we fetch the original file for you: the largest version of a photo, the MP4 of a video, or the actual .gif of an animated pin.",
))
PAGES.append(dict(
    path="/pinterest-gif-downloader", kind="pin", nav="Pinterest GIF",
    title="Pinterest GIF Downloader: Save GIFs for Free | MaxDownloader",
    desc="Download GIFs from Pinterest as real .gif files for free. Paste a pin link, press Download. No sign-up, no app, works on phone and PC.",
    h1="Pinterest GIF Downloader",
    lede="Save an animated pin as a real .gif file you can send, upload or keep.",
    intro="When a pin is an animated GIF, this page downloads the original .gif file, not a still image or a screen recording. If the pin is a normal photo or video, you'll get that instead and it will be labelled so you know.",
))
for _pg in PAGES:
    _pg["title"] = _pg["title"].replace("MaxDownloader", SITE_NAME)

IG_PAGES = [
    dict(path="/instagram-downloader", nav="Instagram Downloader", ph="Paste Instagram link or @username here",
         title="Instagram Downloader: Reels, Photos, DP | MaxDownloader",
         h1="Instagram Downloader",
         desc="Download Instagram reels, videos, photos and profile pictures (DP) for free. Paste a public link or username. No sign-up, no app.",
         lede="Paste a public reel, photo or story link, or just a username to get the profile picture.",
         intro="Works with public posts, stories and profiles. Paste a post or reel link to download the video or photos, paste a story link to save that account's active stories, or type a username to get the profile picture in the largest size Instagram offers."),
    dict(path="/instagram-reels-downloader", nav=None, ph="Paste Instagram reel link here",
         title="Instagram Reels Downloader: Save as MP4 | MaxDownloader",
         h1="Instagram Reels Downloader",
         desc="Download Instagram reels as MP4 video for free. Paste the reel link and save it. No watermark overlay, no sign-up.",
         lede="Copy a reel's link, paste it here and save the video as an MP4 file.",
         intro="Open the reel in Instagram, tap Share, then Copy link. Paste it above and we fetch the video file for you. Only public reels work."),
    dict(path="/instagram-photo-downloader", nav=None, ph="Paste Instagram photo link here",
         title="Instagram Photo Downloader: Full Size | MaxDownloader",
         h1="Instagram Photo Downloader",
         desc="Download Instagram photos and carousel images in full size for free. Paste a public post link and save each picture.",
         lede="Paste a public photo post and save the picture in full size.",
         intro="For posts with several photos, each picture appears as its own card with a Download button. Only public posts work."),
    dict(path="/instagram-story-downloader", nav=None, ph="Paste story link or @username here", mode="story",
         title="Instagram Story Downloader: Photo & Video | MaxDownloader",
         h1="Instagram Story Downloader",
         desc="Download Instagram stories (photos and videos) from public accounts for free. Type a username or paste a story link.",
         lede="Type a username or paste a story link to save the account's active stories.",
         intro="Stories disappear after 24 hours, so save them while they're live. Every active story from a public account shows up as its own card: photos as JPG and videos as MP4. Stories from private accounts can't be downloaded."),
    dict(path="/instagram-dp-downloader", nav=None, ph="Paste @username or profile link here",
         title="Instagram DP Downloader: Save Profile Pic | MaxDownloader",
         h1="Instagram DP Downloader",
         desc="Download an Instagram profile picture (DP) in full size for free. Type a username or paste a profile link.",
         lede="Type a username or paste a profile link to save the profile picture in the biggest size available.",
         intro="Profile pictures are public, so this works for most accounts. You'll get the largest version Instagram serves, which is usually 320 pixels or bigger."),
    dict(path="/instagram-reels-to-mp3", nav=None, ph="Paste Instagram Reel link here", mode="mp3",
         title="Instagram Reels to MP3 Converter | MaxDownloader",
         h1="Instagram Reels to MP3 Converter",
         desc="Convert Instagram Reels to MP3 audio for free. Paste a public Reel link and save the sound as a 192 kbps MP3. No sign-up, no app.",
         lede="Paste a Reel's link and save its sound as an MP3 file.",
         intro="Heard a song or a voice in a Reel and want just the audio? Paste the Reel's link and we extract the sound and save it as a 192 kbps MP3. Only public Reels work. Audio in Reels is often protected by copyright, so keep only audio you have the right to use.",
         steps=[("Copy the Reel link", "Open the Reel in Instagram, tap Share and choose Copy link."),
                ("Paste it", "Paste the link in the box and press Get media. The Reel appears as a card."),
                ("Download the MP3", "Press Download MP3. The server converts the sound and sends you the file.")]),
    dict(path="/instagram-highlights-downloader", nav=None, ph="Paste Instagram highlight link here", mode="highlight",
         title="Instagram Highlights Downloader | MaxDownloader",
         h1="Instagram Highlights Downloader",
         desc="Download Instagram highlights (photos and videos) from public accounts for free. Paste the highlight link and save every item. No sign-up.",
         lede="Paste a highlight's link and save every photo and video in it.",
         intro="Highlights are the story collections pinned to a profile. Paste the highlight's link and every photo and video in it appears as its own card: photos save as JPG and videos as MP4. Only highlights from public accounts work.",
         steps=[("Copy the highlight link", "In a browser, open the highlight and copy the address (it contains /stories/highlights/). In the app, use Share or the ... menu and choose Copy link if it is offered."),
                ("Paste it", "Paste the link in the box and press Get media. Each photo or video appears as its own card."),
                ("Download", "Press Download on a card. Photos save as JPG and videos as MP4.")]),
]
for _g in IG_PAGES:
    _g["kind"] = "ig"
    _g["title"] = _g["title"].replace("MaxDownloader", SITE_NAME)
PAGES.extend(IG_PAGES)

IG_FAQ = [
    ("Can I download Instagram reels, photos and profile pictures?",
     "Yes, as long as they are public. Paste a reel or post link, or type a username for the profile picture."),
    ("Can I download from a private account?",
     "No. Private accounts and their posts can't be downloaded."),
    ("Can I download Instagram stories?",
     "Yes, active stories from public accounts. Open the Story Downloader, type the username or paste a story link, and each story appears as its own card. Stories disappear after 24 hours. For highlights, use the Highlights Downloader."),
    ("Will the person know I viewed their story?",
     "Stories are fetched through an account used by this site, so that account may appear in the story's viewer list. Your own account is never involved."),
    ("Why does it say Instagram wants a login?",
     "Instagram often asks servers to log in before showing a post. Wait a minute and try again, or try a different link."),
    ("What size is the profile picture?",
     "We fetch the largest version Instagram makes available for that account."),
    ("Is it okay to reuse what I download?",
     "Photos and videos belong to their creators. Save them for personal use, and get permission and give credit before sharing or posting someone else's work."),
]

PIN_FAQ = [
    ("Can I download a GIF from Pinterest?",
     "Yes. Paste the link of the animated pin and press Find media. If the pin is a GIF it is labelled GIF and downloads as a .gif file."),
    ("How do I download a Pinterest video or image?",
     "Open the pin, copy its link (or the pin.it short link), paste it into the box on this page and press Find media. Then press Download on the result."),
    ("Do you save the original quality?",
     "Yes. For photos we fetch the largest version available, and for video pins we fetch the best MP4 we can find, not the thumbnail."),
    ("Can I download several pins at once?",
     "Yes. Paste up to 20 links, one per line or all together, and each one gets its own Download button."),
    ("Does it work with pin.it links?",
     "Yes. Short pin.it links from the Pinterest app's Share button are supported."),
    ("Can I download private pins or boards?",
     "No. Only public individual pins work. Whole boards and private content are not supported."),
    ("Is it okay to reuse downloaded pins?",
     "Pins belong to their creators. Save them for personal reference, and always get permission and give credit before sharing or publishing someone else's work."),
]

THUMB_PAGE = dict(
    path="/youtube-thumbnail-downloader", kind="thumb", nav="YouTube Thumbnail", no_pause_notice=True,
    title="YouTube Thumbnail Downloader: HD Images | MaxDownloader",
    desc="Download any YouTube video's thumbnail in HD and other sizes for free. Paste a video link and save the JPG. No sign-up, no app, works on phone and PC.",
    h1="YouTube Thumbnail Downloader",
    lede="Paste a YouTube link and save the video's thumbnail in the biggest size available.",
    intro="Every YouTube video has a thumbnail image in several sizes. Paste the video's link and you get each size that exists for that video, from a small preview up to the maximum quality (HD) image, ready to save as a JPG. Use thumbnails you made yourself, or get permission from the creator before reusing someone else's.",
    steps=[("Copy the video link", "Open the video on YouTube, press Share and copy the link, or copy the address from your browser."),
           ("Paste it", "Paste the link and press Get thumbnails. Every size available for that video appears."),
           ("Download", "Press Download under the size you want. It is saved as a JPG file.")])
FB_PAGE = dict(
    path="/facebook-video-downloader", kind="fb", nav="Facebook Video",
    title="Facebook Video Downloader: Free & HD | MaxDownloader",
    desc="Download public Facebook videos and Reels as MP4 or MP3 for free. Paste the video link, choose a quality and save. No login, no app.",
    h1="Facebook Video Downloader",
    lede="Paste a public Facebook video or Reel link and download it as MP4 or MP3.",
    intro="Works with public Facebook videos, Reels and fb.watch links. Paste the link, choose a quality or MP3, and download. Private videos and videos that need a login can't be downloaded.")
FB_REELS_PAGE = dict(
    path="/facebook-reels-downloader", kind="fb", nav=None, ph="Paste Facebook Reel link here",
    title="Facebook Reels Downloader: Save Reels | MaxDownloader",
    desc="Download public Facebook Reels as MP4 or MP3 for free. Paste the Reel link, choose a quality and save. No login, no app.",
    h1="Facebook Reels Downloader",
    lede="Paste a public Facebook Reel link and save it as an MP4 video or an MP3.",
    intro="Reels on Facebook are short vertical videos. Copy the Reel's link (Share, then Copy link), paste it here and choose a quality. Share links such as facebook.com/share/r/... work too. Only public Reels can be downloaded.")
FB_PHOTO_PAGE = dict(
    path="/facebook-photo-downloader", kind="fbphoto", nav=None, ph="Paste Facebook photo link here",
    title="Facebook Photo Downloader: Save Photos | MaxDownloader",
    desc="Download photos from public Facebook posts for free. Paste the photo link and save the picture. No login, no app, works on phone and PC.",
    h1="Facebook Photo Downloader",
    lede="Paste the link of a public Facebook photo post and save the picture.",
    intro="Open the photo on Facebook, copy its link and paste it here. You get the largest picture Facebook offers for that post. It is sometimes smaller than the original the owner uploaded. Only photos from public posts work.",
    steps=[("Copy the photo link", "On Facebook, open the photo, tap Share and choose Copy link. In a browser, copy the address."),
           ("Paste it", "Paste the link and press Get photo. Each picture in the post appears as a card."),
           ("Download", "Press Download on the picture you want. It is saved as a JPG file.")])
FB_MP3_PAGE = dict(
    path="/facebook-to-mp3", kind="fbmp3", nav=None, ph="Paste Facebook video link here",
    title="Facebook Video to MP3 Converter | MaxDownloader",
    desc="Convert a public Facebook video or Reel to MP3 for free. Listen to a preview first, then save the 192 kbps MP3. No login, no app.",
    h1="Facebook Video to MP3 Converter",
    lede="Paste a Facebook video link, listen to a preview and save the sound as an MP3.",
    intro="Want only the sound of a Facebook video or Reel? Paste its link, press Listen first to hear it, then download a 192 kbps MP3. Videos up to one hour long can be converted. Only convert audio you have the right to keep.",
    steps=[("Copy the video link", "On Facebook, press Share on a public video or Reel and choose Copy link."),
           ("Paste it and listen", "Paste the link, press Get video, then press Listen first to hear the audio before you save it."),
           ("Download the MP3", "Press Download MP3. The file is saved as a 192 kbps MP3.")])
for _pg in (THUMB_PAGE, FB_PAGE, FB_REELS_PAGE, FB_PHOTO_PAGE, FB_MP3_PAGE):
    _pg["title"] = _pg["title"].replace("MaxDownloader", SITE_NAME)
    PAGES.append(_pg)

THUMB_FAQ = [
    ("How do I download a YouTube thumbnail?",
     "Copy the video's link, paste it here, press Get thumbnails, then press Download under the size you want."),
    ("Which thumbnail sizes can I get?",
     "Up to five sizes: maximum quality (HD), 640 x 480, 480 x 360, 320 x 180 and 120 x 90. Only the sizes that exist for that video are shown. Some videos, especially older ones, don't have the HD size."),
    ("Do I need to log in or install anything?",
     "No. It works in your browser and needs no login."),
    ("Does it work with Shorts and youtu.be links?",
     "Yes. Normal watch links, youtu.be short links, Shorts, embed and live links all work."),
    ("Can I use a thumbnail I download?",
     "Thumbnails belong to the video's creator. Use your own, or get permission and give credit before reusing someone else's."),
]
FB_PHOTO_FAQ = [
    ("Can I download photos from Facebook?", "Yes, from public posts. Paste the link of the photo, press Get photo and download the picture."),
    ("Why is the picture smaller than the original?", "We get the largest picture Facebook offers for the post. Facebook doesn't always share the original upload, so some pictures are medium sized."),
    ("Can I download photos from a private profile or group?", "No. Only photos that anyone can open without logging in can be downloaded."),
    ("Which links work?", "Photo links from facebook.com and share links such as facebook.com/share/p/..., as long as the post is public."),
    ("Is it okay to reuse what I download?", "Photos belong to the person who took them. Save them for personal use, and get permission and give credit before you share or post them."),
]
FB_MP3_FAQ = [
    ("How do I convert a Facebook video to MP3?", "Copy the video's link, paste it here, press Get video, then press Download MP3. You can press Listen first to hear a preview before you save it."),
    ("What quality is the MP3?", "Audio is saved as a 192 kbps MP3."),
    ("How long can the video be?", "Videos up to one hour can be converted. Longer videos are refused to keep the server fast for everyone."),
    ("Why does the preview take a few seconds?", "The server downloads the video and takes out the sound before it can play it. The same file is then used for your download, so it is not converted twice."),
    ("Can I convert a private video?", "No. Only public videos and Reels can be converted."),
]
FB_FAQ = [
    ("Can I download Facebook videos and Reels?",
     "Yes, if they are public. Paste the link, press Get video, choose a quality or MP3 and download."),
    ("Can I download a private video?",
     "No. Private videos and videos that need a Facebook login can't be downloaded."),
    ("Which links work?",
     "Links from facebook.com, including watch pages and Reels, and short fb.watch links."),
    ("Which quality will I get?",
     "You can pick from the qualities Facebook offers for that video, or choose the best one. Choose MP3 if you only want the sound."),
    ("Why does it say Facebook is limiting our server?",
     "Facebook sometimes restricts requests that come from servers. Wait a few minutes and try the same link again."),
    ("Is it okay to reuse what I download?",
     "Videos belong to their creators. Save them for personal use, and get permission and give credit before sharing or posting someone else's work."),
]

ALL_NEW = [
    dict(path="/tiktok-video-downloader", kind="site", site="tiktok", nav="TikTok Video", ph="Paste TikTok video link here",
         title="TikTok Video Downloader: Save Videos & MP3 | MaxDownloader",
         h1="TikTok Video Downloader",
         desc="Download public TikTok videos as MP4 or MP3 for free. Paste the video link, choose a quality and save. No login, no app.",
         lede="Paste a public TikTok link and save the video as MP4, or only the sound as MP3.",
         intro="Copy the link of a public TikTok video (Share, then Copy link), paste it here and choose MP4 or MP3. Short vm.tiktok.com links work too. Only public videos can be downloaded.",
         steps=[("Copy the link", "In TikTok, press Share on the video and choose Copy link. In a browser, copy the address."),
                ("Paste it", "Paste the link and press Get video. The title, length and available qualities appear."),
                ("Download", "Choose MP4 or MP3 and press Download.")]),
    dict(path="/reddit-video-downloader", kind="site", site="reddit", nav="Reddit Video", ph="Paste Reddit post link here",
         title="Reddit Video Downloader: Videos With Sound | MaxDownloader",
         h1="Reddit Video Downloader",
         desc="Download Reddit videos with sound for free. Paste the post link and save the video as MP4 or MP3. No login, no app.",
         lede="Paste a Reddit post link and get the video with its sound, as one MP4 file.",
         intro="Reddit keeps a video and its sound in two separate files. This tool joins them for you, so the MP4 you download plays with sound everywhere. Only posts from public subreddits work.",
         steps=[("Copy the post link", "In Reddit, press Share on the post and choose Copy link."),
                ("Paste it", "Paste the link and press Get video."),
                ("Download", "Choose MP4 or MP3 and press Download. The sound is already joined to the video.")]),
    dict(path="/snapchat-video-downloader", kind="site", site="snapchat", nav="Snapchat Video", ph="Paste Snapchat Spotlight link here",
         title="Snapchat Video Downloader: Spotlight Videos | MaxDownloader",
         h1="Snapchat Video Downloader",
         desc="Download public Snapchat Spotlight videos as MP4 or MP3 for free. Paste the link and save. No login, no app.",
         lede="Paste a public Snapchat Spotlight link and save the video as MP4 or MP3.",
         intro="This works with public Snapchat Spotlight videos and other Snapchat links that open without logging in. Many stories are only visible inside the app to logged-in people, and those can't be downloaded.",
         steps=[("Copy the link", "In Snapchat, open the Spotlight video, press Share and choose Copy link."),
                ("Paste it", "Paste the link and press Get video."),
                ("Download", "Choose MP4 or MP3 and press Download.")]),
    dict(path="/soundcloud-downloader", kind="site", site="soundcloud", nav="SoundCloud", ph="Paste SoundCloud track link here",
         title="SoundCloud to MP3 Downloader: Save Tracks | MaxDownloader",
         h1="SoundCloud Downloader",
         desc="Convert a public SoundCloud track to MP3 for free. Paste the track link and save a 192 kbps MP3. No login, no app.",
         lede="Paste a public SoundCloud track link and save it as an MP3 file.",
         intro="Paste the link of a public SoundCloud track and press Get track. The sound is saved as a 192 kbps MP3. Download only tracks you made or tracks whose owner allows downloads.",
         steps=[("Copy the track link", "In SoundCloud, press Share on the track and choose Copy link."),
                ("Paste it", "Paste the link and press Get track."),
                ("Download", "Press Download MP3. Tracks up to three hours long can be converted.")]),
    dict(path="/youtube-playlist-downloader", kind="ytplaylist", nav="YouTube Playlist", ph="Paste a YouTube playlist link here",
         title="YouTube Playlist Downloader: MP4 & MP3 | MaxDownloader",
         h1="YouTube Playlist Downloader",
         desc="List every video of a YouTube playlist and download each one as MP4 or MP3. Free, no login, no app.",
         lede="Paste a playlist link and get the list of its videos, each with its own MP4 and MP3 button.",
         intro="Paste the link of a public YouTube playlist. Every video appears in a list, and you choose which ones to save as MP4 or MP3, one at a time. The first 100 videos are listed.",
         steps=[("Copy the playlist link", "Open the playlist on YouTube and copy the address. It contains list=PL..."),
                ("Paste it", "Paste the link and press Get playlist."),
                ("Pick the videos", "Press MP4 or MP3 next to each video you want.")]),
    dict(path="/youtube-subtitle-downloader", kind="ytsubs", nav="YouTube Subtitles", ph="Paste a YouTube video link here",
         title="YouTube Subtitle Downloader: Get SRT Files | MaxDownloader",
         h1="YouTube Subtitle Downloader",
         desc="Download the subtitles of a YouTube video as an .srt file in any available language. Free, no login, no app.",
         lede="Paste a video link, pick a language and save the subtitles as an .srt file.",
         intro="Every language the video has subtitles in is listed, and the automatic captions are listed separately. Each one downloads as a standard .srt file that works in any video player and editor.",
         steps=[("Copy the video link", "Open the video on YouTube and copy its link."),
                ("Paste it", "Paste the link and press Get subtitles. The languages appear."),
                ("Download", "Press Download .srt next to the language you want.")]),
    dict(path="/video-to-mp3-converter", kind="convert", nav="Video to MP3", ph="",
         title="Video to MP3 Converter: Upload & Convert | MaxDownloader",
         h1="Video to MP3 Converter",
         desc="Convert a video or audio file from your phone or computer to MP3 for free. Choose 128, 192 or 320 kbps. No sign-up.",
         lede="Upload a video file, choose the quality and download the MP3.",
         intro="Drop a video or audio file from your own device, choose 128, 192 or 320 kbps and get an MP3. The file is deleted from the server right after it is sent to you. Use it for files you own.",
         steps=[("Choose your file", "Drag a file onto the box, or press it to pick one from your phone or computer."),
                ("Pick the quality", "128 kbps is small, 192 kbps is balanced and 320 kbps is the highest."),
                ("Convert and download", "Press Convert to MP3. Your file is uploaded, converted, and saved.")]),
    dict(path="/music-downloader", kind="music", nav="Music Downloader", ph="Type a song name or paste a YouTube link", needs_youtube=True,
         title="Music Downloader: Find a Song, Save as MP3 | MaxDownloader",
         h1="Music Downloader",
         desc="Type a song name, pick the right result and save it as an MP3 for free. No login, no app.",
         lede="Type the name of a song, pick a result and save it as an MP3.",
         intro="Type a song name (with the singer, to be exact) or paste a YouTube link. Pick the right result from the list and press Download MP3. Spotify links are not supported. Music is usually protected by copyright, so only keep music you have the right to keep.",
         steps=[("Type the song", "Write the song name and, if you can, the singer."),
                ("Pick the result", "Check the picture, title and length, and choose the right one."),
                ("Download", "Press Download MP3.")]),
]
for _pg in ALL_NEW:
    _pg["title"] = _pg["title"].replace("MaxDownloader", SITE_NAME)
    PAGES.append(_pg)

SITE_FAQ = [
    ("Which links work?", "Links to public posts. Open the post, press Share and choose Copy link, then paste it here."),
    ("Do I need to log in?", "No. Private posts and posts that need a login can't be downloaded."),
    ("Which quality will I get?", "You choose from the qualities the site offers for that video, or take the best one. MP3 saves only the sound."),
    ("Why does it say the site is limiting our server?", "Some sites restrict requests that come from servers. Wait a few minutes and try the same link again."),
    ("Is it okay to reuse what I download?", "Videos and music belong to their creators. Save them for personal use, and get permission and give credit before you share or post someone else's work."),
]
YTPLAYLIST_FAQ = [
    ("How many videos does it list?", "The first 100 videos of the playlist. Paste a link to a smaller playlist, or to a later part, if you need more."),
    ("Can I download the whole playlist at once?", "Not at once. Each video has its own MP4 and MP3 button, so you decide which ones to save and the server is not overloaded."),
    ("Which playlists work?", "Public and unlisted playlists. Private playlists and automatic mixes can't be used."),
    ("Why is the YouTube part offline sometimes?", "YouTube blocks hosting servers, so the YouTube tools run through a connection at home. When it is switched off you see a notice, and the other tools keep working."),
]
YTSUBS_FAQ = [
    ("What is the difference between subtitles and automatic captions?", "Subtitles are written by the uploader or by viewers. Automatic captions are made by YouTube's speech recognition and can have mistakes."),
    ("What is an .srt file?", "A plain text file with the words and the time each line appears. Video players, editors like CapCut and sites like YouTube can open it."),
    ("Why are no subtitles listed?", "The video has none, or the uploader switched them off. Try the automatic captions list if it is shown."),
    ("Can I translate the subtitles?", "Only the languages the video already has are listed. You can translate the downloaded .srt in an editor."),
]
CONVERT_FAQ = [
    ("Which files can I convert?", "Most video and audio files: MP4, MKV, MOV, AVI, WebM, 3GP, M4A, WAV, FLAC, OGG and more."),
    ("How big can the file be?", "Up to 150 MB per file. For a bigger file, cut it into parts first."),
    ("Which quality should I choose?", "128 kbps for small files and speech, 192 kbps for most music, 320 kbps for the highest quality."),
    ("Is my file kept?", "No. The file is deleted from the server right after the MP3 is sent to you."),
    ("Why does it say there is no sound?", "The file has no audio track, or it is damaged."),
]
MUSIC_FAQ = [
    ("Can I paste a Spotify link?", "No. Spotify links are not supported. Type the name of the song instead."),
    ("How do I find the right song?", "Add the singer's name to the song name, and check the title and length in the list before you download."),
    ("What quality is the MP3?", "Audio is saved as a 192 kbps MP3."),
    ("Is it legal to download music?", "Most music is protected by copyright. Only keep music you own, music released with a free licence, or music the artist allows you to download."),
]

LEGAL = {
    "privacy": ("Privacy Policy", """<p>MaxDownloader does not require an account and does not ask for your name or email.</p>
<h2>What we process</h2><p>When you paste a link, our server contacts YouTube to read the video details and, if you download, to fetch the file. The file is kept only for the few moments it takes to send it to your browser, then deleted. We do not keep copies of videos.</p>
<h2>Logs</h2><p>Like most websites, our hosting provider may record technical data such as IP address, browser type and requested page for security and troubleshooting.</p>
<h2>Cookies and third parties</h2><p>We do not set our own tracking cookies. Fonts are loaded from Google Fonts, which may receive your IP address. This site shows advertising from third-party ad networks (currently HilltopAds). These providers may use cookies or similar technologies to show and measure ads. Their use of data is covered by their own privacy policies.</p>
<h2>Contact</h2><p>Questions about privacy: <a href="mailto:{contact}">{contact}</a>.</p>"""),
    "terms": ("Terms of Use", """<p>By using MaxDownloader you agree to these terms.</p>
<h2>Permitted use</h2><p>The service is for personal, lawful use. You may download only content you own, content under a licence that allows it (such as Creative Commons or public domain), or content you have permission to save.</p>
<h2>Your responsibility</h2><p>You are responsible for complying with copyright law and the terms of the platform the content comes from. MaxDownloader does not host any videos and is not affiliated with or endorsed by YouTube or Google.</p>
<h2>No warranty</h2><p>The service is provided "as is" without warranties. It may change or be unavailable at any time, and we are not liable for any loss arising from its use.</p>
<h2>Contact</h2><p><a href="mailto:{contact}">{contact}</a></p>"""),
    "dmca": ("Copyright / DMCA", """<p>MaxDownloader does not store or host any video or audio. Files are fetched on request from the original platform and deleted after delivery.</p>
<p>If you are a copyright owner and believe the service is being used to infringe your work, email <a href="mailto:{contact}">{contact}</a> with: the link to the content, proof that you own the rights, your contact details, and a statement that you are acting in good faith. We will review the request promptly and can block the specific content from being processed.</p>"""),
    "contact": ("Contact Us", """<p>Questions, feedback or a copyright request? Email us at <a href="mailto:{contact}">{contact}</a>.</p><p>We usually reply within a few days.</p>"""),
}


def site_url() -> str:
    return (os.environ.get("SITE_URL") or request.url_root).rstrip("/")


def tool_ld(page: dict, canonical: str, faq) -> str:
    """JSON-LD for a tool page: the app itself, its FAQ and the breadcrumb trail."""
    base = site_url()
    group = TOOL_META.get(page["path"], ("", ""))[0]
    crumbs = [("Home", base + "/")]
    if group:
        home_path = next((h for n, h, _i, _t in PLATFORMS if n == group), page["path"])
        crumbs.append((PLATFORM_LABEL.get(group, group), base + home_path))
    crumbs.append((page["h1"], canonical))
    seen, items = set(), []
    for name, url in crumbs:          # skip a level that points to the same page (e.g. the platform's main tool)
        if url in seen:
            continue
        seen.add(url)
        items.append({"@type": "ListItem", "position": len(items) + 1, "name": name, "item": url})
    ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "WebApplication", "name": f"{SITE_NAME} {page['h1']}", "url": canonical,
         "applicationCategory": "MultimediaApplication", "operatingSystem": "Any", "inLanguage": "en",
         "isAccessibleForFree": True, "description": page["desc"],
         "image": f"{base}/static/og-image.png",
         "publisher": {"@type": "Organization", "name": SITE_NAME, "url": base + "/"},
         "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"}},
        {"@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in faq]},
        {"@type": "BreadcrumbList", "itemListElement": items}]}
    return json.dumps(ld).replace("</", "<\\/")


def make_tool_view(page):
    def view():
        canonical = site_url() + page["path"]
        faq = page.get("faq", FAQ)
        return render_template("index.html", page=page, faq=faq, pages=PAGES, canonical=canonical,
                               title=page["title"], desc=page["desc"], jsonld=tool_ld(page, canonical, faq))
    view.__name__ = "tool_" + (page["path"].strip("/").replace("-", "_").replace("/", "_") or "home")
    return view


LEGAL_DESC = {
    "privacy": "How {site} handles your links, files and data. No accounts, no tracking cookies, and files are deleted right after they are sent to you.",
    "terms": "Terms of use for {site}: use the tools only with content you own or have permission to save. No warranty is given.",
    "dmca": "Copyright and DMCA information for {site}. Rights holders can contact us to report content and ask us to block it.",
    "contact": "Contact {site} with questions, feedback or a copyright request. We usually reply within a few days.",
}


def make_legal_view(slug, title, body):
    def view():
        return render_template("legal.html", pages=PAGES, heading=title, body=body.format(contact=CONTACT),
                               canonical=f"{site_url()}/{slug}", title=f"{title} | {SITE_NAME}",
                               desc=LEGAL_DESC[slug].format(site=SITE_NAME))
    view.__name__ = "legal_" + slug
    return view


for _p in [x for x in PAGES if not x.get("kind")]:
    app.add_url_rule(_p["path"], view_func=make_tool_view(_p))
for _slug, (_t, _b) in LEGAL.items():
    app.add_url_rule(f"/{_slug}", view_func=make_legal_view(_slug, _t, _b))


@app.get("/robots.txt")
def robots():
    body = (f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /download\nDisallow: /pin/download\nDisallow: /ig/\nDisallow: /thumb/download\nDisallow: /fb/\nDisallow: /site/\nDisallow: /yt/\nDisallow: /worker/\nDisallow: /ig/mp3\n"
            f"Disallow: /x/download\nDisallow: /x/preview\n\nSitemap: {site_url()}/sitemap.xml\n")
    return Response(body, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    base = site_url()
    rows = [("/", SITE_UPDATED)] + [(p["path"], SITE_UPDATED) for p in PAGES] + [("/guides", SITE_UPDATED)]
    rows += [(f"/guides/{g['slug']}", g.get("date", GUIDES_UPDATED)) for g in GUIDES]
    rows += [(f"/{s}", LEGAL_UPDATED) for s in LEGAL]
    xml = ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + "".join(f"<url><loc>{base}{path}</loc><lastmod>{day}</lastmod></url>" for path, day in rows) + "</urlset>")
    return Response(xml, mimetype="application/xml")


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(os.path.join(app.root_path, "static"), "favicon-48.png", mimetype="image/png")


TOOL_META = {
    "/youtube-video-downloader": ("YouTube", "YouTube Video Downloader"),
    "/youtube-to-mp4": ("YouTube", "YouTube to MP4"),
    "/youtube-to-mp3": ("YouTube", "YouTube to MP3"),
    "/pindownloader": ("Pinterest", "Video & Image Downloader"),
    "/pinterest-gif-downloader": ("Pinterest", "GIF Downloader"),
    "/instagram-downloader": ("Instagram", "Instagram Downloader"),
    "/instagram-reels-downloader": ("Instagram", "Reels Downloader"),
    "/instagram-photo-downloader": ("Instagram", "Photo Downloader"),
    "/instagram-story-downloader": ("Instagram", "Story Downloader"),
    "/instagram-dp-downloader": ("Instagram", "DP Downloader"),
    "/twitter-video-downloader": ("Twitter", "Video Downloader"),
    "/twitter-photo-downloader": ("Twitter", "Photo Downloader"),
    "/twitter-gif-downloader": ("Twitter", "GIF Downloader"),
    "/youtube-thumbnail-downloader": ("YouTube", "Thumbnail Downloader"),
    "/instagram-reels-to-mp3": ("Instagram", "Reels to MP3"),
    "/instagram-highlights-downloader": ("Instagram", "Highlights Downloader"),
    "/facebook-video-downloader": ("Facebook", "Video Downloader"),
    "/facebook-reels-downloader": ("Facebook", "Reels Downloader"),
    "/facebook-photo-downloader": ("Facebook", "Photo Downloader"),
    "/facebook-to-mp3": ("Facebook", "Video to MP3"),
    "/tiktok-video-downloader": ("TikTok", "Video Downloader"),
    "/reddit-video-downloader": ("Reddit", "Video Downloader"),
    "/snapchat-video-downloader": ("Snapchat", "Video Downloader"),
    "/soundcloud-downloader": ("SoundCloud", "Track Downloader"),
    "/youtube-playlist-downloader": ("YouTube", "Playlist Downloader"),
    "/youtube-subtitle-downloader": ("YouTube", "Subtitle Downloader"),
    "/video-to-mp3-converter": ("Audio", "Video to MP3 Converter"),
    "/music-downloader": ("Audio", "Music Downloader"),
}

TOOL_GUIDES = {
    "/youtube-video-downloader": ["how-to-download-youtube-videos", "how-to-convert-youtube-to-mp3", "is-it-legal-to-download-videos"],
    "/youtube-to-mp4": ["how-to-download-youtube-videos", "is-it-legal-to-download-videos"],
    "/youtube-to-mp3": ["how-to-convert-youtube-to-mp3", "is-it-legal-to-download-videos"],
    "/pindownloader": ["how-to-download-pinterest-videos", "how-to-download-pinterest-gifs"],
    "/pinterest-gif-downloader": ["how-to-download-pinterest-gifs", "how-to-download-pinterest-videos"],
    "/instagram-downloader": ["how-to-download-instagram-reels", "how-to-download-instagram-profile-picture", "how-to-download-instagram-stories"],
    "/instagram-reels-downloader": ["how-to-download-instagram-reels", "how-to-download-instagram-reels-on-iphone"],
    "/instagram-photo-downloader": ["how-to-download-instagram-photos", "how-to-download-instagram-profile-picture"],
    "/instagram-story-downloader": ["how-to-download-instagram-stories", "is-it-legal-to-download-videos"],
    "/instagram-dp-downloader": ["how-to-download-instagram-profile-picture", "how-to-download-instagram-photos"],
    "/twitter-video-downloader": ["how-to-download-twitter-videos", "how-to-save-twitter-photos-and-gifs"],
    "/twitter-photo-downloader": ["how-to-save-twitter-photos-and-gifs", "how-to-download-twitter-videos"],
    "/twitter-gif-downloader": ["how-to-save-twitter-photos-and-gifs", "how-to-download-twitter-videos"],
    "/youtube-thumbnail-downloader": ["is-it-legal-to-download-videos"],
    "/instagram-reels-to-mp3": ["how-to-download-instagram-reels", "is-it-legal-to-download-videos"],
    "/instagram-highlights-downloader": ["how-to-download-instagram-stories", "is-it-legal-to-download-videos"],
    "/facebook-video-downloader": ["is-it-legal-to-download-videos"],
    "/facebook-reels-downloader": ["is-it-legal-to-download-videos"],
    "/facebook-photo-downloader": ["is-it-legal-to-download-videos"],
    "/facebook-to-mp3": ["is-it-legal-to-download-videos"],
}

# ---- design data: icons, platform tabs, default steps, feature list ----
ICONS = {
    "play": '<circle cx="12" cy="12" r="9"/><path d="m10 8.5 5.5 3.5-5.5 3.5z"/>',
    "camera": '<rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.5" cy="6.5" r="1"/>',
    "pin": '<path d="M12 21s7-6.2 7-11.5A7 7 0 0 0 5 9.5C5 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/>',
    "xmark": '<path d="M5 4l14 16M19 4 5 20"/>',
    "film": '<rect x="4" y="3" width="16" height="18" rx="3"/><path d="M4 8h16M4 16h16M9 3v5M15 3v5M9 16v5M15 16v5"/>',
    "music": '<path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>',
    "image": '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.5"/><path d="m4 18 5-5 4 4 3-3 4 4"/>',
    "story": '<circle cx="12" cy="12" r="9" stroke-dasharray="3.2 3"/><circle cx="12" cy="12" r="4"/>',
    "user": '<circle cx="12" cy="8" r="4"/><path d="M4 20c1.5-4 5-5 8-5s6.5 1 8 5"/>',
    "loop": '<path d="m17 2 4 4-4 4"/><path d="M3 11V9a3 3 0 0 1 3-3h15"/><path d="m7 22-4-4 4-4"/><path d="M21 13v2a3 3 0 0 1-3 3H3"/>',
    "layers": '<path d="m12 3 9 5-9 5-9-5z"/><path d="m3 13 9 5 9-5"/>',
    "download": '<path d="M12 4v11"/><path d="m7 11 5 5 5-5"/><path d="M5 20h14"/>',
    "bolt": '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
    "hd": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 9v6M11 9v6M7 12h4M15 9h2a2 2 0 0 1 0 6h-2z"/>',
    "shield": '<path d="M12 3 5 6v6c0 4.5 3 7.5 7 9 4-1.5 7-4.5 7-9V6z"/><path d="m9 12 2 2 4-4"/>',
    "phone": '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
    "check": '<path d="m5 12 5 5 9-10"/>',
    "arrow": '<path d="M5 12h14"/><path d="m13 6 6 6-6 6"/>',
    "facebook": '<path d="M16 4.5h-1.5A3 3 0 0 0 11.5 7.5V10H9v3h2.5v8"/><path d="M11.5 13H15"/>',
}
PLATFORMS = [  # name, home page, icon, one-line description
    ("YouTube", "/youtube-video-downloader", "play", "Save videos as MP4 or audio as MP3."),
    ("Instagram", "/instagram-downloader", "camera", "Reels, photos, stories, highlights and profile pictures."),
    ("Pinterest", "/pindownloader", "pin", "Videos, images and GIFs from pins."),
    ("Twitter", "/twitter-video-downloader", "xmark", "Videos, photos and GIFs from tweets."),
    ("Facebook", "/facebook-video-downloader", "facebook", "Videos, Reels, photos and MP3 from public posts."),
    ("TikTok", "/tiktok-video-downloader", "play", "Public TikTok videos as MP4 or MP3."),
    ("Reddit", "/reddit-video-downloader", "play", "Reddit videos, joined with their sound."),
    ("Snapchat", "/snapchat-video-downloader", "play", "Spotlight and other public Snapchat videos."),
    ("SoundCloud", "/soundcloud-downloader", "music", "Public SoundCloud tracks as MP3."),
    ("Audio", "/video-to-mp3-converter", "music", "Convert your own files to MP3 and find songs."),
]
PLATFORM_LABEL = {"Twitter": "X (Twitter)", "Audio": "Audio tools"}
PILLS = {  # tab label and icon for each tool page
    "/youtube-video-downloader": ("Video", "play"), "/youtube-to-mp4": ("MP4", "film"), "/youtube-to-mp3": ("MP3", "music"),
    "/pindownloader": ("Video & Image", "pin"), "/pinterest-gif-downloader": ("GIF", "loop"),
    "/instagram-downloader": ("All-in-one", "layers"), "/instagram-reels-downloader": ("Reels", "film"),
    "/instagram-photo-downloader": ("Photo", "image"), "/instagram-story-downloader": ("Story", "story"),
    "/instagram-dp-downloader": ("Profile photo", "user"),
    "/twitter-video-downloader": ("Video", "play"), "/twitter-photo-downloader": ("Photo", "image"), "/twitter-gif-downloader": ("GIF", "loop"),
    "/youtube-thumbnail-downloader": ("Thumbnail", "image"), "/instagram-reels-to-mp3": ("Reels to MP3", "music"),
    "/instagram-highlights-downloader": ("Highlights", "story"), "/facebook-video-downloader": ("Video", "play"),
    "/facebook-reels-downloader": ("Reels", "film"), "/facebook-photo-downloader": ("Photo", "image"), "/facebook-to-mp3": ("MP3", "music"),
    "/tiktok-video-downloader": ("Video", "play"), "/reddit-video-downloader": ("Video", "play"), "/snapchat-video-downloader": ("Video", "play"),
    "/soundcloud-downloader": ("Track", "music"), "/youtube-playlist-downloader": ("Playlist", "film"), "/youtube-subtitle-downloader": ("Subtitles", "image"),
    "/video-to-mp3-converter": ("Video to MP3", "music"), "/music-downloader": ("Music", "music"),
}
GROUP_STEPS = {
    "YouTube": [("Copy the video link", "In YouTube, press Share and copy the link, or copy the address from your browser."),
                ("Paste it and pick a format", "Paste the link, press Get video, then choose an MP4 quality or MP3."),
                ("Download", "Press Download. Lower qualities are ready sooner.")],
    "Instagram": [("Copy the link", "Press Share on a Reel, photo or story and choose Copy link. For a profile picture, copy the profile link or just the username."),
                  ("Paste it", "Paste it in the box and press Get media. Each photo or video appears as its own card."),
                  ("Download", "Press Download on a card. Photos save as JPG and videos as MP4.")],
    "Pinterest": [("Copy the pin's link", "Open the pin, press Share and copy the link. pin.it short links work too."),
                  ("Paste it", "Paste one or more links and press Find media. You can add up to 20 at a time."),
                  ("Download", "Videos save as MP4, photos in a large size and GIFs as .gif files.")],
    "Twitter": [("Copy the tweet link", "On X, press Share under the tweet and choose Copy link. In a browser, copy the address."),
                ("Paste it", "Press Get media. Each video, photo or GIF in the tweet appears as its own card."),
                ("Download", "Videos and GIFs save as MP4. Photos save in their original size.")],
    "Facebook": [("Copy the video link", "On Facebook, press Share on a public video or Reel and choose Copy link. In a browser, copy the address."),
                 ("Paste it and pick a format", "Paste the link, press Get video, then choose a quality or MP3."),
                 ("Download", "Press Download. Lower qualities are ready sooner.")],
}
FEATURES = [
    ("layers", "One site for the common ones", "Reels, photos, stories, highlights, videos, thumbnails, GIFs and MP3 from Instagram, YouTube, Pinterest, X and Facebook."),
    ("bolt", "Nothing to set up", "Paste a link and press the button. No sign-up and no app."),
    ("hd", "The file the site gives us", "You get the best quality the source offers, not a squashed copy."),
    ("shield", "Your files are not kept", "We delete the temporary file right after it is sent to you."),
    ("phone", "Phone or computer", "It works in any modern browser, on Android, iPhone, Windows and Mac."),
    ("check", "Ads pay for the server", "The site shows ads so it can stay free. Only download things you own or have permission to save."),
]
REDIRECTS = {  # retired addresses -> current ones (301)
    "/hi/instagram-reel-download": "/instagram-reels-downloader", "/hi/instagram-dp-download": "/instagram-dp-downloader",
    "/hi/instagram-story-download": "/instagram-story-downloader", "/hi/youtube-video-download": "/youtube-video-downloader",
    "/hi/youtube-to-mp3": "/youtube-to-mp3", "/hi/pinterest-video-download": "/pindownloader",
    "/hi/twitter-video-download": "/twitter-video-downloader",
}
REDIRECTS.update({f"/guides/{old}": f"/guides/{new}" for old, new in OLD_SLUGS.items()})


def tool_groups():
    groups: dict[str, dict] = {}
    for pg in PAGES:
        meta = TOOL_META.get(pg["path"])
        if not meta:
            continue
        g = groups.setdefault(meta[0], {"name": meta[0], "home": pg["path"], "tools": [],
                                        "top": meta[0] in ("YouTube", "Pinterest", "Instagram", "Twitter", "Facebook", "TikTok", "Reddit", "Snapchat", "SoundCloud", "Audio")})
        g["tools"].append((pg["path"], meta[1]))
    out = list(groups.values())
    out.append({"name": "Guides", "home": "/guides", "top": True,
                "tools": [("/guides", "All guides")] + [(f"/guides/{g['slug']}", g["h1"]) for g in GUIDES[:5]]})
    return out


def _paused_message(group, page):
    """Text for the yellow notice on pages whose platform is switched off, else an empty string."""
    page = page or {}
    if (group == "YouTube" or page.get("needs_youtube")) and not page.get("no_pause_notice"):
        return yt_block_message()
    if page.get("site") in PAUSED_SITES:
        return f"{sc.SITES[page['site']]['label']} downloads are temporarily unavailable. You can still use our other tools."
    if group == "Facebook" and FB_PAUSED:
        return FB_PAUSED_MSG
    return ""


def _crumbs_for(path, group, by_path):
    """Visible breadcrumb trail for tool pages: Home > Platform > This tool."""
    if not group or path not in by_path:
        return []
    home_path = next((h for n, h, _i, _t in PLATFORMS if n == group), path)
    trail = [("Home", "/")]
    if home_path != path:
        trail.append((PLATFORM_LABEL.get(group, group), home_path))
    trail.append((by_path[path]["h1"], None))
    return trail


@app.context_processor
def inject_site():
    path = request.path
    meta = TOOL_META.get(path)
    group = meta[0] if meta else ""
    by_path = {p["path"]: p for p in PAGES}
    if path == "/":
        pills = [dict(label=PLATFORM_LABEL.get(n, n), path=h, icon=i, active=False) for n, h, i, _ in PLATFORMS]
    elif group:
        pills = [dict(label=PILLS[p][0], path=p, icon=PILLS[p][1], active=(p == path))
                 for p, (g, _) in TOOL_META.items() if g == group and p in PILLS]
    else:
        pills = []
    siblings = [dict(path=p, title=by_path[p]["h1"], text=by_path[p].get("lede", ""), icon=PILLS.get(p, ("", "download"))[1])
                for p, (g, _) in TOOL_META.items() if group and g == group and p != path and p in by_path]
    others = [dict(name=PLATFORM_LABEL.get(n, n), path=h, icon=i, text=t) for n, h, i, t in PLATFORMS if n != group][:6]
    return {"site_name": SITE_NAME, "tool_groups": tool_groups(), "site_base": site_url(), "icons": ICONS,
            "related_guides": [BY_SLUG[s] for s in TOOL_GUIDES.get(path, []) if s in BY_SLUG],
            "platform": group.lower(), "pills": pills, "siblings": siblings, "other_platforms": others,
            "group_steps": GROUP_STEPS.get(group, []), "features": FEATURES,
            "nav_platforms": [(PLATFORM_LABEL.get(n, n), h) for n, h, _i, _t in PLATFORMS],
            "adsense_client": os.environ.get("ADSENSE_CLIENT", ""), "adsense_slot": os.environ.get("ADSENSE_SLOT", ""),
            "max_upload_mb": MAX_UPLOAD_MB, "page_extra": PAGE_EXTRA.get(path), "paused_msg": _paused_message(group, by_path.get(path)),
            "crumbs": _crumbs_for(path, group, by_path)}


@app.get("/google6f0c92908fcd9963.html")
def google_site_verification():
    """Google Search Console ownership file. Keep this route; removing it un-verifies the site."""
    return Response("google-site-verification: google6f0c92908fcd9963.html", mimetype="text/html")


_health_cache: dict[str, tuple[float, bool, str]] = {}


def _health_youtube():
    if YT_PAUSED:
        return True, "paused on purpose (YT_PAUSED is on), YouTube is not being contacted"
    if YT_USE_WORKER:
        age = int(time.time() - _worker["seen"]) if _worker["seen"] else None
        return worker_alive(), (f"home worker connected, last heartbeat {age}s ago" if worker_alive()
                                else "home worker offline: start home_worker.py on the computer at home")
    backup = " | home worker connected as backup" if (YT_WORKER_FALLBACK and worker_alive()) else (
        " | home worker backup: not connected" if YT_WORKER_FALLBACK else "")
    cap = YtLog()
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True, "no_warnings": False, "logger": cap}) as ydl:
            data = ydl.extract_info("https://www.youtube.com/watch?v=jNQXAC9IVRw", download=False)
        return bool(data and data.get("id")), ("working" if COOKIES else "working (but no cookies file is loaded)") + backup
    except yt_dlp.utils.DownloadError as exc:
        text = (str(friendly(exc))[:160] + " || yt-dlp log: " + cap.text(700) + f" || cookies loaded: {bool(COOKIES)}" + backup)
        return (YT_WORKER_FALLBACK and worker_alive()), text
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:140]


def _health_instagram():
    st = ig._cookie_status()
    if not st["has_sessionid"]:
        return False, "no Instagram sessionid cookie is loaded"
    status, data = ig._api_get("https://www.instagram.com/api/v1/users/web_profile_info/", {"username": "instagram"},
                               extra={"referer": "https://www.instagram.com/instagram/"}, web=True)
    ok = status == 200 and bool((((data or {}).get("data") or {}).get("user")))
    return ok, "working" if ok else f"Instagram answered HTTP {status}; the cookies probably expired"


def _health_pinterest():
    """Is Pinterest answering this server? Checks the page and the JSON endpoint separately."""
    try:
        page = requests.get("https://www.pinterest.com/", headers=core.HEADERS, timeout=15)
        api = requests.get("https://www.pinterest.com/resource/PinResource/get/",
                           params={"source_url": "/pin/1/", "data": '{"options":{"id":"1"},"context":{}}'},
                           headers={**core.HEADERS, "X-Requested-With": "XMLHttpRequest"}, timeout=15)
    except requests.RequestException as exc:
        return False, f"could not reach Pinterest: {exc.__class__.__name__}"
    blocked = lambda r: r.status_code in (403, 429)
    detail = f"page HTTP {page.status_code}, JSON endpoint HTTP {api.status_code}"
    if blocked(page):
        return False, detail + ". Pinterest is blocking this server's IP address"
    return page.ok, detail + (". JSON endpoint is blocked, the page method still works" if blocked(api) else "")


def _health_twitter():
    try:
        data = xc._fetch_tweet("20")  # the very first tweet ever posted
        return bool(data), "working"
    except xc.XError as exc:
        return False, str(exc)[:140]
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:140]


def _health_facebook():
    """Reachability only. After deploying, also try one or two real public Facebook video links."""
    try:
        r = requests.get("https://www.facebook.com/", headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    except requests.RequestException as exc:
        return False, f"could not reach Facebook: {exc.__class__.__name__}"
    if r.status_code in (403, 429):
        return False, f"HTTP {r.status_code}: Facebook is blocking this server's IP address"
    return r.ok, (f"page HTTP {r.status_code}, cookies loaded: {bool(fbc.COOKIES)} "
                  "(reachability only, test a real public video link too)")


def _health_sites():
    """Is each site answering this server at all? (Reachability only. Test one real link per site too.)"""
    bad, seen = [], []
    for name, url in (("tiktok", "https://www.tiktok.com/"), ("reddit", "https://www.reddit.com/"),
                      ("snapchat", "https://www.snapchat.com/"), ("soundcloud", "https://soundcloud.com/")):
        try:
            code = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12).status_code
        except requests.RequestException as exc:
            code = exc.__class__.__name__
        seen.append(f"{name} {code}")
        if code in (403, 429) or isinstance(code, str):
            bad.append(name)
    return not bad, ("; ".join(seen) + (f". Blocking or unreachable: {', '.join(bad)}" if bad else ""))


def _health_thumbnail():
    try:
        r = requests.head("https://i.ytimg.com/vi/jNQXAC9IVRw/hqdefault.jpg", timeout=10)
    except requests.RequestException as exc:
        return False, f"could not reach YouTube's image server: {exc.__class__.__name__}"
    return r.status_code == 200, f"image server HTTP {r.status_code}"


@app.get("/api/cookie-check")
def cookie_check():
    """For UptimeRobot: answers 200 while the cookies work and 503 when they need replacing."""
    key = os.environ.get("HEALTH_KEY")
    if not key or request.args.get("key") != key:
        return jsonify(error="Not found."), 404
    checks = {"youtube": _health_youtube, "instagram": _health_instagram,
              "pinterest": _health_pinterest, "twitter": _health_twitter,
              "facebook": _health_facebook, "thumbnail": _health_thumbnail, "sites": _health_sites}
    only = request.args.get("only")
    if only in checks:
        names = [only]
    elif request.args.get("all"):
        names = list(checks)                   # ?all=1 tests every downloader
    else:
        names = ["youtube", "instagram"]       # default: what the uptime monitor has always watched
    results = {}
    for name in names:
        hit = _health_cache.get(name)
        ttl = 600 if hit and hit[1] else 120  # re-check a failure sooner, so a fix shows up quickly
        if request.args.get("fresh") or not hit or time.time() - hit[0] > ttl:
            ok, detail = checks[name]()
            hit = (time.time(), ok, detail)
            _health_cache[name] = hit
        results[name] = {"ok": hit[1], "detail": hit[2], "checked_seconds_ago": int(time.time() - hit[0])}
    ok = all(r["ok"] for r in results.values())
    versions = {"yt_dlp": getattr(getattr(yt_dlp, "version", None), "__version__", "unknown"),
                "js_runtimes_found": [n for n in ("deno", "node", "bun") if shutil.which(n)] or "none"}
    return jsonify(ok=ok, versions=versions, **results), (200 if ok else 503)


@app.get("/healthz")
def healthz():
    return "ok"


def _yt_info_local():
    try:
        url = clean_url((request.get_json(silent=True) or {}).get("url", ""))
        data = _cached_info(_video_id_from_url(url) or "")
        if data is None:
            cap = YtLog()
            with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True, "no_warnings": False, "logger": cap}) as ydl:
                data = ydl.extract_info(url, download=False)
    except YTError as exc:
        return jsonify(error=str(exc)), exc.status
    except yt_dlp.utils.DownloadError as exc:
        err = friendly(exc)
        app.logger.warning("YouTube lookup failed for %s. yt-dlp said: %s", url, cap.text(1500))
        msg = str(err)
        if os.environ.get("YT_DEBUG"):
            msg += " || DEBUG: " + cap.text(600)
        return jsonify(error=msg), err.status
    except Exception:  # noqa: BLE001
        app.logger.exception("info failed")
        return jsonify(error="Something went wrong looking up this video."), 500

    if not data or not VIDEO_ID.fullmatch(data.get("id") or ""):
        return jsonify(error="That link doesn't point to a single video."), 400
    if data.get("is_live"):
        return jsonify(error="Live streams can't be downloaded."), 400
    if (data.get("duration") or 0) > MAX_SECONDS:
        return jsonify(error=f"Videos longer than {MAX_SECONDS // 3600} hours aren't supported."), 400

    _cache_info(data)
    top = max((f.get("height") or 0 for f in data.get("formats", [])
               if f.get("vcodec") not in (None, "none")), default=0)
    heights = [h for h in STANDARD_HEIGHTS if h <= top] or [top or 720]
    return jsonify(id=data["id"], title=data.get("title") or data["id"],
                   channel=data.get("uploader") or "", duration=data.get("duration") or 0,
                   thumbnail=data.get("thumbnail"), heights=heights)


def _yt_download_local():
    vid = request.args.get("id", "")
    fmt = request.args.get("fmt", "mp4")
    height = request.args.get("height", type=int) or 720
    if not VIDEO_ID.fullmatch(vid) or fmt not in ("mp4", "mp3") or not 100 <= height <= 4320:
        return jsonify(error="Bad request."), 400

    if not _dl_slots.acquire(timeout=QUEUE_WAIT):
        return jsonify(error="The server is busy with other downloads. Please try again in a minute."), 503
    t_start = time.time()
    tmp = tempfile.mkdtemp(prefix="ytsaver_")
    ff = ffmpeg_path()
    opts = {**base_opts(), "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
            "concurrent_fragment_downloads": 4, "http_chunk_size": 10 * 1024 * 1024,
            "match_filter": yt_dlp.utils.match_filter_func(f"duration <= {MAX_SECONDS} & !is_live")}
    if ff:
        opts["ffmpeg_location"] = ff
    if fmt == "mp3":
        if ff:
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]
        else:
            opts["format"] = "bestaudio[ext=m4a]/bestaudio"
    elif ff and height <= 360:
        # 360p exists as one ready-made file (video+audio), so there is nothing to merge: the fastest option.
        opts["format"] = (f"best[height<={height}][ext=mp4][acodec!=none][vcodec^=avc1]/"
                          f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio[ext=m4a]/best[height<={height}]/best")
        opts["merge_output_format"] = "mp4"
    elif ff:
        # Prefer H.264 + AAC: plays everywhere (VP9/AV1 in MP4 often won't play on Windows).
        opts["format"] = (f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio[ext=m4a]/"
                          f"best[height<={height}][vcodec^=avc1][ext=mp4]/"
                          f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
                          f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best")
        opts["merge_output_format"] = "mp4"
    else:
        opts["format"] = f"best[height<={height}][ext=mp4]/best[height<={height}]/best"

    def media_files():
        return [f for f in glob.glob(os.path.join(tmp, f"{vid}.*")) if not f.endswith((".part", ".ytdl"))]

    try:
        info, how = None, "fresh"
        cached = _cached_info(vid)
        if cached is not None:  # skip the slow YouTube lookup we already did
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.process_ie_result(copy.deepcopy(cached), download=True)
                if info and media_files():
                    how = "reused-lookup"
                else:
                    info = None
            except Exception:  # noqa: BLE001
                app.logger.warning("YT %s: reusing the lookup failed, doing a fresh one", vid)
                info = None
            if info is None:
                for leftover in glob.glob(os.path.join(tmp, "*")):
                    try:
                        os.remove(leftover)
                    except OSError:
                        pass
        if info is None:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=True)
        files = media_files()
        app.logger.warning("YT %s %s %sp: %s, %.1fs", vid, fmt, height, how, time.time() - t_start)
        if not info or not files:
            raise YTError("This video can't be downloaded (live, too long, or restricted).")
        path = max(files, key=os.path.getsize)
    except YTError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        return jsonify(error=str(exc)), exc.status
    except yt_dlp.utils.DownloadError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        err = friendly(exc)
        return jsonify(error=str(err)), err.status
    except Exception:  # noqa: BLE001
        shutil.rmtree(tmp, ignore_errors=True)
        app.logger.exception("download failed")
        return jsonify(error="Something went wrong downloading this video."), 500
    finally:
        _dl_slots.release()

    ext = os.path.splitext(path)[1]
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", info.get("title") or vid).strip()[:100] or vid

    def stream_then_clean_up():
        try:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 16):
                    yield chunk
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    resp = Response(stream_then_clean_up(),
                    mimetype="audio/mpeg" if ext == ".mp3" else "video/mp4" if ext == ".mp4" else "application/octet-stream")
    resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(title + ext)}; filename=\"{vid}{ext}\""
    resp.headers["Content-Length"] = str(os.path.getsize(path))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _forward_post(path):
    try:
        r = requests.post(_worker["url"] + path, json=request.get_json(silent=True) or {},
                          headers={"X-Worker-Key": WORKER_KEY}, timeout=90)
    except requests.RequestException:
        _worker["seen"] = 0.0
        return jsonify(error=YT_WORKER_MSG), 503
    return Response(r.content, status=r.status_code, mimetype="application/json")


def _forward_get(path, keys):
    params = {k: request.args[k] for k in keys if k in request.args}
    try:
        r = requests.get(_worker["url"] + path, params=params, headers={"X-Worker-Key": WORKER_KEY},
                         stream=True, timeout=(10, 900))
    except requests.RequestException:
        _worker["seen"] = 0.0
        return jsonify(error=YT_WORKER_MSG), 503
    if r.status_code != 200:
        body = r.content
        r.close()
        return Response(body, status=r.status_code, mimetype="application/json")

    def relay():
        try:
            for chunk in r.iter_content(1 << 16):
                yield chunk
        finally:
            r.close()

    resp = Response(relay(), mimetype=r.headers.get("Content-Type", "application/octet-stream"))
    for h in ("Content-Disposition", "Content-Length"):
        if h in r.headers:
            resp.headers[h] = r.headers[h]
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _forward_info():
    return _forward_post("/worker/info")


def _forward_download():
    return _forward_get("/worker/download", ("id", "fmt", "height"))


def _status_of(resp) -> int:
    return resp[1] if isinstance(resp, tuple) else resp.status_code


def _yt_run(local_fn, forward_fn):
    """Run a YouTube job. On the website host with a home worker it is forwarded; on a VPS it runs here first, and if YouTube
    blocks the server while the home worker is connected, the worker takes over."""
    if YT_USE_WORKER:
        return forward_fn()
    if YT_WORKER_FALLBACK and worker_alive() and _recently_blocked():
        return forward_fn()
    resp = local_fn()
    if YT_WORKER_FALLBACK and worker_alive() and _status_of(resp) == 503 and _recently_blocked():
        return forward_fn()
    return resp


@app.post("/api/info")
def api_info():
    msg = yt_block_message()
    if msg:
        return jsonify(error=msg), 503
    return _yt_run(_yt_info_local, _forward_info)


@app.get("/download")
def download():
    msg = yt_block_message()
    if msg:
        return jsonify(error=msg), 503
    return _yt_run(_yt_download_local, _forward_download)


# ---- home worker ----
def _worker_ok() -> bool:
    return bool(WORKER_KEY) and hmac.compare_digest(request.headers.get("X-Worker-Key", ""), WORKER_KEY)


@app.before_request
def worker_only_mode():
    """On the home computer only the worker addresses answer, so the tunnel doesn't expose the whole site."""
    if WORKER_ONLY and not request.path.startswith("/worker/") and request.path != "/healthz":
        return jsonify(error="Not found."), 404
    return None


@app.post("/worker/register")           # runs on the website server: the home computer reports where it is
def worker_register():
    if not (YT_USE_WORKER or YT_WORKER_FALLBACK) or not _worker_ok():
        return jsonify(error="Not found."), 404
    url = ((request.get_json(silent=True) or {}).get("url") or "").rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", url) or re.fullmatch(r"https://[\d.]+", url):
        return jsonify(error="Bad address."), 400                  # a real host name only, never a bare IP address
    _worker["url"], _worker["seen"] = url, time.time()
    return jsonify(ok=True)


@app.get("/worker/ping")                # runs on the home computer
def worker_ping():
    return (jsonify(ok=True), 200) if _worker_ok() else (jsonify(error="Not found."), 404)


@app.post("/worker/info")               # runs on the home computer
def worker_info():
    return _yt_info_local() if _worker_ok() else (jsonify(error="Not found."), 404)


@app.get("/worker/download")            # runs on the home computer
def worker_download():
    return _yt_download_local() if _worker_ok() else (jsonify(error="Not found."), 404)


# ---------------- YouTube extras: playlist, subtitles, music search ----------------
PLAYLIST_MAX = 100
LIST_ID = re.compile(r"(?:PL|UU|OL|FL)[\w-]{10,}")


def _yt_json_error(exc):
    err = friendly(exc)
    return jsonify(error=str(err)), err.status


def _yt_playlist_local():
    raw = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    m = re.search(r"[?&]list=([\w-]+)", raw)
    pid = m.group(1) if m else raw
    if not LIST_ID.fullmatch(pid):
        return jsonify(error="Paste the link of a YouTube playlist (the address contains list=PL...). Automatic mixes can't be used."), 400
    cap = YtLog()
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "extract_flat": "in_playlist", "skip_download": True, "noplaylist": False,
                               "playlistend": PLAYLIST_MAX, "no_warnings": False, "logger": cap}) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/playlist?list={pid}", download=False)
    except yt_dlp.utils.DownloadError as exc:
        app.logger.warning("YouTube playlist failed for %s. yt-dlp said: %s", pid, cap.text(1200))
        return _yt_json_error(exc)
    entries = [{"id": e["id"], "title": e.get("title") or "Untitled", "duration": e.get("duration") or 0,
                "uploader": e.get("uploader") or e.get("channel") or ""}
               for e in ((info or {}).get("entries") or []) if e and VIDEO_ID.fullmatch(e.get("id") or "")]
    if not entries:
        return jsonify(error="No videos were found. The playlist may be private or empty."), 404
    total = (info or {}).get("playlist_count") or len(entries)
    return jsonify(title=(info or {}).get("title") or "Playlist", total=total, entries=entries[:PLAYLIST_MAX],
                   limited=total > PLAYLIST_MAX)


def _yt_subs_local():
    raw = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    vid = _video_id_from_url(raw) or (raw if VIDEO_ID.fullmatch(raw) else None)
    if not vid:
        return jsonify(error="Paste a YouTube video link."), 400
    cap = YtLog()
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True, "no_warnings": False, "logger": cap}) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    except yt_dlp.utils.DownloadError as exc:
        app.logger.warning("YouTube subtitles failed for %s. yt-dlp said: %s", vid, cap.text(1200))
        return _yt_json_error(exc)
    name = lambda v, k: ((v[0].get("name") if v and isinstance(v, list) and isinstance(v[0], dict) else None) or k)
    manual = [{"lang": k, "name": name(v, k), "auto": False} for k, v in ((info or {}).get("subtitles") or {}).items() if k != "live_chat"]
    auto_all = (info or {}).get("automatic_captions") or {}
    keep = [k for k in auto_all if k.endswith("-orig")] + [k for k in ("en", "hi") if k in auto_all and f"{k}-orig" not in auto_all]
    auto = [{"lang": k, "name": name(auto_all[k], k), "auto": True} for k in dict.fromkeys(keep)][:10]
    return jsonify(id=vid, title=(info or {}).get("title") or "Video", languages=manual, automatic=auto)


def _yt_subs_download_local():
    vid, lang, auto = request.args.get("id", ""), request.args.get("lang", ""), request.args.get("auto") == "1"
    if not VIDEO_ID.fullmatch(vid) or not re.fullmatch(r"[A-Za-z0-9-]{2,20}", lang):
        return jsonify(error="Bad request."), 400
    ff = ffmpeg_path()
    if not ff:
        return jsonify(error="Subtitle conversion isn't available on this server right now."), 503
    tmp = tempfile.mkdtemp(prefix="ytsubs_")
    cap = YtLog()
    opts = {**base_opts(), "skip_download": True, "writesubtitles": not auto, "writeautomaticsub": auto, "subtitleslangs": [lang],
            "subtitlesformat": "srt/vtt/best", "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"), "ffmpeg_location": ff,
            "postprocessors": [{"key": "FFmpegSubtitlesConvertor", "format": "srt"}], "no_warnings": False, "logger": cap}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=True)
    except yt_dlp.utils.DownloadError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        app.logger.warning("YouTube subtitle download failed for %s/%s. yt-dlp said: %s", vid, lang, cap.text(1200))
        return _yt_json_error(exc)
    files = glob.glob(os.path.join(tmp, "*.srt"))
    if not files:
        shutil.rmtree(tmp, ignore_errors=True)
        return jsonify(error="No subtitles were found in that language."), 404
    final = os.path.join(tmp, f"{vid}.{lang}.srt")
    os.replace(files[0], final)
    return _send_temp_file(final, tmp)


def _yt_search_local():
    q = ((request.get_json(silent=True) or {}).get("q") or "").strip()
    if len(q) < 2 or len(q) > 120:
        return jsonify(error="Type a song name first."), 400
    if re.search(r"spotify\.com|spotify:", q, re.I):
        return jsonify(error="Spotify links aren't supported. Type the name of the song instead."), 400
    vid = _video_id_from_url(q)
    cap = YtLog()
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True, "extract_flat": "in_playlist", "no_warnings": False, "logger": cap}) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}" if vid else f"ytsearch8:{q}", download=False)
    except yt_dlp.utils.DownloadError as exc:
        app.logger.warning("YouTube search failed for %r. yt-dlp said: %s", q, cap.text(1200))
        return _yt_json_error(exc)
    raw_entries = (info or {}).get("entries") or [info] if info else []
    entries = []
    for e in raw_entries:
        if e and VIDEO_ID.fullmatch(e.get("id") or "") and (not e.get("duration") or e["duration"] <= 1200):
            entries.append({"id": e["id"], "title": e.get("title") or "Untitled", "uploader": e.get("uploader") or e.get("channel") or "",
                            "duration": e.get("duration") or 0, "thumbnail": f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg"})
    if not entries:
        return jsonify(error="No songs were found. Check the spelling or add the singer's name."), 404
    return jsonify(entries=entries[:8])


def _yt_dispatch(local_fn, worker_path, post=True, keys=()):
    msg = yt_block_message()
    if msg:
        return jsonify(error=msg), 503
    return _yt_run(local_fn, (lambda: _forward_post(worker_path)) if post else (lambda: _forward_get(worker_path, keys)))


@app.post("/api/yt/playlist")
def api_yt_playlist():
    return _yt_dispatch(_yt_playlist_local, "/worker/playlist")


@app.post("/api/yt/subs")
def api_yt_subs():
    return _yt_dispatch(_yt_subs_local, "/worker/subs")


@app.get("/yt/subs-download")
def yt_subs_download():
    return _yt_dispatch(_yt_subs_download_local, "/worker/subs-download", post=False, keys=("id", "lang", "auto"))


@app.post("/api/yt/search")
def api_yt_search():
    return _yt_dispatch(_yt_search_local, "/worker/search")


@app.post("/worker/playlist")
def worker_playlist():
    return _yt_playlist_local() if _worker_ok() else (jsonify(error="Not found."), 404)


@app.post("/worker/subs")
def worker_subs():
    return _yt_subs_local() if _worker_ok() else (jsonify(error="Not found."), 404)


@app.get("/worker/subs-download")
def worker_subs_download():
    return _yt_subs_download_local() if _worker_ok() else (jsonify(error="Not found."), 404)


@app.post("/worker/search")
def worker_search():
    return _yt_search_local() if _worker_ok() else (jsonify(error="Not found."), 404)


# ---------------- Pinterest downloader (/pindownloader) ----------------
MAX_LINKS_PER_REQUEST = 20


def pin_lookup_one(raw: str) -> dict:
    raw = raw.strip()
    try:
        info = core.get_pin_info(raw)
    except core.PinError as exc:
        return {"input": raw, "ok": False, "error": str(exc)}
    except Exception:  # noqa: BLE001
        app.logger.exception("Pin lookup failed for %s", raw)
        return {"input": raw, "ok": False, "error": "Something went wrong looking up this pin."}
    return {"input": raw, "ok": True, **info.public()}


def make_pin_view(page):
    def view():
        canonical = site_url() + page["path"]
        faq = page.get("faq", PIN_FAQ)
        return render_template("pin.html", page=page, pages=PAGES, faq=faq, canonical=canonical,
                               title=page["title"], desc=page["desc"], jsonld=tool_ld(page, canonical, faq))
    view.__name__ = "pin_" + page["path"].strip("/").replace("-", "_").replace("/", "_")
    return view


for _p in [x for x in PAGES if x.get("kind") == "pin"]:
    app.add_url_rule(_p["path"], view_func=make_pin_view(_p))


@app.post("/api/pin/lookup")
def pin_lookup():
    payload = request.get_json(silent=True) or {}
    links = [x for x in (payload.get("urls") or []) if isinstance(x, str) and x.strip()]
    if not links:
        return jsonify(error="Paste at least one pin link."), 400
    if len(links) > MAX_LINKS_PER_REQUEST:
        return jsonify(error=f"Please paste {MAX_LINKS_PER_REQUEST} links or fewer at a time."), 400
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(pin_lookup_one, links))
    return jsonify(results=results)


@app.get("/pin/download")
def pin_download():
    raw = request.args.get("url", "")
    tmp_dir = tempfile.mkdtemp(prefix="pinsaver_")
    try:
        info = core.get_pin_info(raw)
        path = core.download_media(info, tmp_dir)
    except core.PinError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.exception("Pin download failed for %s", raw)
        return jsonify(error="Something went wrong downloading this pin."), 500

    filename = os.path.basename(path)

    def stream_then_clean_up():
        try:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 16):
                    yield chunk
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    resp = Response(stream_then_clean_up(), mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream")
    resp.headers.add("Content-Disposition", "attachment", filename=filename)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Length"] = str(os.path.getsize(path))
    return resp


# ---------------- Instagram downloader ----------------
def make_ig_view(page):
    def view():
        canonical = site_url() + page["path"]
        faq = page.get("faq", IG_FAQ)
        return render_template("ig.html", page=page, pages=PAGES, faq=faq, canonical=canonical,
                               title=page["title"], desc=page["desc"], jsonld=tool_ld(page, canonical, faq))
    view.__name__ = "ig_" + page["path"].strip("/").replace("-", "_").replace("/", "_")
    return view


for _p in IG_PAGES:
    app.add_url_rule(_p["path"], view_func=make_ig_view(_p))


@app.post("/api/ig/lookup")
def ig_lookup():
    raw = (request.get_json(silent=True) or {}).get("url", "")
    try:
        return jsonify(ig.resolve(raw, (request.get_json(silent=True) or {}).get("mode", "auto")).public())
    except ig.IGError as exc:
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("IG lookup failed for %s", raw)
        return jsonify(error="Something went wrong looking this up."), 500


@app.get("/api/ig/debug")
def ig_debug():
    key = os.environ.get("IG_DEBUG_KEY")
    if not key or request.args.get("key") != key:
        return jsonify(error="Not found."), 404
    try:
        return jsonify(ig.debug_report(request.args.get("u", "")))
    except ig.IGError as exc:
        return jsonify(error=str(exc)), 400


@app.get("/ig/preview")
def ig_preview():
    raw = request.args.get("u", "")
    index = request.args.get("i", type=int, default=0)
    try:
        data, ctype = ig.fetch_preview(ig.resolve(raw, request.args.get("mode", "auto")), index)
    except ig.IGError as exc:
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("IG preview failed for %s", raw)
        return jsonify(error="Preview failed."), 500
    resp = Response(data, mimetype=ctype)
    resp.headers["Cache-Control"] = "private, max-age=600"
    return resp


@app.get("/ig/download")
def ig_download():
    raw = request.args.get("u", "")
    index = request.args.get("i", type=int, default=0)
    tmp_dir = tempfile.mkdtemp(prefix="igsaver_")
    try:
        path = ig.download_item(ig.resolve(raw, request.args.get("mode", "auto")), index, tmp_dir)
    except ig.IGError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.exception("IG download failed for %s", raw)
        return jsonify(error="Something went wrong downloading this file."), 500

    filename = os.path.basename(path)

    def stream_then_clean_up():
        try:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 16):
                    yield chunk
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    resp = Response(stream_then_clean_up(), mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream")
    resp.headers.add("Content-Disposition", "attachment", filename=filename)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Length"] = str(os.path.getsize(path))
    return resp


@app.errorhandler(404)
def not_found(_exc):
    if request.path.startswith(("/api/", "/ig/", "/pin/", "/x/", "/thumb/", "/fb/", "/site/", "/yt/", "/worker/", "/download")):
        return jsonify(error="Not found."), 404
    return render_template("404.html", pages=PAGES, canonical=site_url() + "/", title=f"Page not found | {SITE_NAME}",
                           desc="This page doesn't exist.", robots="noindex, follow"), 404


@app.errorhandler(Exception)
def handle_any(exc):
    from werkzeug.exceptions import HTTPException
    if isinstance(exc, HTTPException):
        return exc
    app.logger.exception("Unhandled error")
    if request.path.startswith(("/api/", "/ig/", "/pin/", "/x/", "/thumb/", "/fb/", "/site/", "/yt/", "/worker/", "/download")):
        return jsonify(error="Something went wrong on the server. Please try again."), 500
    return "Server error", 500


# ---------------- YouTube thumbnails, Instagram MP3, Facebook ----------------
def _send_temp_file(path: str, tmp_dir: str) -> Response:
    """Stream a finished file to the browser, then delete its temporary folder."""
    filename = os.path.basename(path)

    def stream_then_clean_up():
        try:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 16):
                    yield chunk
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    resp = Response(stream_then_clean_up(), mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream")
    resp.headers.add("Content-Disposition", "attachment", filename=filename)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Length"] = str(os.path.getsize(path))
    return resp


def make_simple_view(template, page, default_faq):
    def view():
        canonical = site_url() + page["path"]
        faq = page.get("faq", default_faq)
        return render_template(template, page=page, pages=PAGES, faq=faq, canonical=canonical,
                               title=page["title"], desc=page["desc"], jsonld=tool_ld(page, canonical, faq))
    view.__name__ = "view_" + page["path"].strip("/").replace("-", "_")
    return view


app.add_url_rule(THUMB_PAGE["path"], view_func=make_simple_view("thumb.html", THUMB_PAGE, THUMB_FAQ))
app.add_url_rule(FB_PAGE["path"], view_func=make_simple_view("fb.html", FB_PAGE, FB_FAQ))
app.add_url_rule(FB_REELS_PAGE["path"], view_func=make_simple_view("fb.html", FB_REELS_PAGE, FB_FAQ))
app.add_url_rule(FB_PHOTO_PAGE["path"], view_func=make_simple_view("fbphoto.html", FB_PHOTO_PAGE, FB_PHOTO_FAQ))
app.add_url_rule(FB_MP3_PAGE["path"], view_func=make_simple_view("fbmp3.html", FB_MP3_PAGE, FB_MP3_FAQ))
for _pg in ALL_NEW:
    app.add_url_rule(_pg["path"], view_func=make_simple_view({"site": "site.html", "ytplaylist": "ytplaylist.html", "ytsubs": "ytsubs.html",
                                                              "convert": "convert.html", "music": "music.html"}[_pg["kind"]], _pg,
                                                              {"site": SITE_FAQ, "ytplaylist": YTPLAYLIST_FAQ, "ytsubs": YTSUBS_FAQ, "convert": CONVERT_FAQ, "music": MUSIC_FAQ}[_pg["kind"]]))


@app.post("/api/thumb/lookup")
def thumb_lookup():
    raw = (request.get_json(silent=True) or {}).get("url", "")
    try:
        return jsonify(tc.lookup(raw))
    except tc.ThumbError as exc:
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("Thumbnail lookup failed for %s", raw)
        return jsonify(error="Something went wrong looking this up."), 500


@app.get("/thumb/download")
def thumb_download():
    vid, key = request.args.get("id", ""), request.args.get("q", "")
    try:
        data, ctype = tc.fetch(vid, key)
    except tc.ThumbError as exc:
        return jsonify(error=str(exc)), exc.status
    resp = Response(data, mimetype=ctype if ctype.startswith("image/") else "image/jpeg")
    resp.headers.add("Content-Disposition", "attachment", filename=f"youtube-{vid}-{key}.jpg")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


_convert_slots = threading.BoundedSemaphore(2)   # at most two MP3 conversions / Facebook downloads at the same time


audio_cache = AudioCache(ttl=600, max_items=24)


class Busy(Exception):
    pass


def _with_slot(make):
    """Wrap a conversion so that only two run at the same time."""
    def run(folder):
        if not _convert_slots.acquire(timeout=25):
            raise Busy()
        try:
            return make(folder)
        finally:
            _convert_slots.release()
    return run


def _send_audio(path: str, inline: bool):
    return send_file(path, mimetype="audio/mpeg", conditional=True, as_attachment=not inline,
                     download_name=os.path.basename(path), max_age=0)


@app.get("/ig/mp3")
def ig_mp3():
    """Instagram Reel -> MP3. inline=1 streams it for the preview player, otherwise it is a download."""
    raw = request.args.get("u", "")
    index = request.args.get("i", type=int, default=0)
    inline = request.args.get("inline") == "1"
    ffmpeg = ig._ffmpeg()
    if not ffmpeg:
        return jsonify(error="MP3 conversion isn't available on this server right now."), 503

    def make(folder):
        info = ig.resolve(raw, "mp3")
        if not 0 <= index < len(info.media) or info.media[index].kind != "video":
            raise ig.IGError("This item is a photo, so there is no sound to convert.", 400)
        source = ig.download_item(info, index, folder)
        out = os.path.join(folder, os.path.splitext(info.media[index].filename)[0] + ".mp3")
        run = subprocess.run([ffmpeg, "-y", "-i", source, "-vn", "-map", "a:0?", "-c:a", "libmp3lame", "-b:a", "192k", out],
                             capture_output=True, timeout=180)
        if run.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
            raise ig.IGError("This Reel has no sound to convert.", 422)
        os.remove(source)
        return out

    try:
        path = audio_cache.get(f"ig:{raw.strip()}:{index}", _with_slot(make))
    except ig.IGError as exc:
        return jsonify(error=str(exc)), exc.status
    except Busy:
        return jsonify(error="The server is busy converting other files. Please try again in a minute."), 503
    except subprocess.TimeoutExpired:
        return jsonify(error="The conversion took too long. Please try again."), 504
    except Exception:  # noqa: BLE001
        app.logger.exception("IG MP3 failed for %s", raw)
        return jsonify(error="Something went wrong converting this Reel."), 500
    return _send_audio(path, inline)


@app.post("/api/fb/lookup")
def fb_lookup():
    if FB_PAUSED:
        return jsonify(error=FB_PAUSED_MSG), 503
    raw = (request.get_json(silent=True) or {}).get("url", "")
    try:
        return jsonify(fbc.lookup(raw))
    except fbc.FBError as exc:
        app.logger.warning("Facebook lookup failed for %s: %s | %s", raw, exc, exc.detail)
        msg = str(exc) + (" || DEBUG: " + exc.detail if os.environ.get("FB_DEBUG") and exc.detail else "")
        return jsonify(error=msg), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("Facebook lookup failed for %s", raw)
        return jsonify(error="Something went wrong looking this up."), 500


def _site_paused_response(site):
    if site in PAUSED_SITES:
        return jsonify(error=f"{sc.SITES[site]['label']} downloads are temporarily unavailable. You can still use our other tools."), 503
    return None


@app.post("/api/site/<site>/lookup")
def site_lookup(site):
    if site not in sc.SITES:
        return jsonify(error="Not found."), 404
    paused = _site_paused_response(site)
    if paused:
        return paused
    raw = (request.get_json(silent=True) or {}).get("url", "")
    try:
        return jsonify(sc.lookup(site, raw))
    except sc.SiteError as exc:
        app.logger.warning("%s lookup failed for %s: %s | %s", site, raw, exc, exc.detail)
        msg = str(exc) + (" || DEBUG: " + exc.detail if os.environ.get("SITE_DEBUG") and exc.detail else "")
        return jsonify(error=msg), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("%s lookup failed for %s", site, raw)
        return jsonify(error="Something went wrong looking this up."), 500


@app.get("/site/<site>/download")
def site_download(site):
    if site not in sc.SITES:
        return jsonify(error="Not found."), 404
    paused = _site_paused_response(site)
    if paused:
        return paused
    raw, quality = request.args.get("url", ""), request.args.get("q", "best")
    if not _convert_slots.acquire(timeout=25):
        return jsonify(error="The server is busy with other downloads. Please try again in a minute."), 503
    tmp_dir = tempfile.mkdtemp(prefix=f"{site}_")
    try:
        path = sc.download(site, raw, quality, tmp_dir)
    except sc.SiteError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.warning("%s download failed for %s: %s | %s", site, raw, exc, exc.detail)
        msg = str(exc) + (" || DEBUG: " + exc.detail if os.environ.get("SITE_DEBUG") and exc.detail else "")
        return jsonify(error=msg), exc.status
    except Exception:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.exception("%s download failed for %s", site, raw)
        return jsonify(error="Something went wrong downloading this."), 500
    finally:
        _convert_slots.release()
    return _send_temp_file(path, tmp_dir)


CONVERT_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".3gp", ".m4v", ".mpg", ".mpeg", ".ts",
               ".m4a", ".wav", ".flac", ".ogg", ".aac", ".wma", ".opus", ".mp3", ".amr"}


@app.post("/api/convert")
def api_convert():
    """Video (or audio) file from the visitor's device -> MP3 at 128, 192 or 320 kbps."""
    f = request.files.get("file")
    kbps = request.form.get("kbps", type=int)
    if not f or not f.filename:
        return jsonify(error="Choose a file first."), 400
    if kbps not in (128, 192, 320):
        return jsonify(error="Choose 128, 192 or 320 kbps."), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in CONVERT_EXT:
        return jsonify(error="That file type isn't supported. Use a video or audio file such as MP4, MKV, MOV, WebM or M4A."), 400
    ffmpeg = ig._ffmpeg()
    if not ffmpeg:
        return jsonify(error="Conversion isn't available on this server right now."), 503
    if not _convert_slots.acquire(timeout=25):
        return jsonify(error="The server is busy converting other files. Please try again in a minute."), 503
    tmp_dir = tempfile.mkdtemp(prefix="conv_")
    try:
        stem = secure_filename(os.path.splitext(f.filename)[0])[:60] or "audio"
        src = os.path.join(tmp_dir, "input" + ext)
        f.save(src)
        out = os.path.join(tmp_dir, f"{stem}.mp3")
        run = subprocess.run([ffmpeg, "-y", "-i", src, "-vn", "-map", "a:0?", "-c:a", "libmp3lame", "-b:a", f"{kbps}k", out],
                             capture_output=True, timeout=600)
        if run.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return jsonify(error="No sound was found in this file, or the file is damaged."), 422
        os.remove(src)
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify(error="The conversion took too long. Try a shorter file."), 504
    except Exception:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.exception("Convert failed")
        return jsonify(error="Something went wrong converting this file."), 500
    finally:
        _convert_slots.release()
    return _send_temp_file(out, tmp_dir)


@app.errorhandler(413)
def too_large(_exc):
    return jsonify(error=f"That file is too big. The limit is {MAX_UPLOAD_MB} MB."), 413


@app.get("/fb/mp3")
def fb_mp3():
    """Facebook video -> MP3. inline=1 streams it for the preview player, otherwise it is a download."""
    if FB_PAUSED:
        return jsonify(error=FB_PAUSED_MSG), 503
    raw = request.args.get("url", "")
    inline = request.args.get("inline") == "1"
    try:
        key = "fb:" + fbc.normalize(raw)
        path = audio_cache.get(key, _with_slot(lambda folder: fbc.download(raw, "mp3", folder)))
    except fbc.FBError as exc:
        app.logger.warning("Facebook MP3 failed for %s: %s | %s", raw, exc, exc.detail)
        msg = str(exc) + (" || DEBUG: " + exc.detail if os.environ.get("FB_DEBUG") and exc.detail else "")
        return jsonify(error=msg), exc.status
    except Busy:
        return jsonify(error="The server is busy converting other files. Please try again in a minute."), 503
    except Exception:  # noqa: BLE001
        app.logger.exception("Facebook MP3 failed for %s", raw)
        return jsonify(error="Something went wrong converting this video."), 500
    return _send_audio(path, inline)


@app.post("/api/fb/photo")
def fb_photo_lookup():
    if FB_PAUSED:
        return jsonify(error=FB_PAUSED_MSG), 503
    raw = (request.get_json(silent=True) or {}).get("url", "")
    try:
        return jsonify(fbc.photo_lookup(raw))
    except fbc.FBError as exc:
        app.logger.warning("Facebook photo lookup failed for %s: %s", raw, exc)
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("Facebook photo lookup failed for %s", raw)
        return jsonify(error="Something went wrong looking this up."), 500


@app.get("/fb/photo")
def fb_photo_download():
    src, name = request.args.get("src", ""), request.args.get("name", "facebook-photo.jpg")
    if not re.fullmatch(r"[\w.-]{1,60}", name):
        name = "facebook-photo.jpg"
    try:
        upstream = fbc.photo_fetch(src)
    except fbc.FBError as exc:
        return jsonify(error=str(exc)), exc.status

    def stream():
        try:
            for chunk in upstream.iter_content(1 << 16):
                yield chunk
        finally:
            upstream.close()

    resp = Response(stream(), mimetype=upstream.headers.get("Content-Type", "image/jpeg"))
    resp.headers.add("Content-Disposition", "attachment", filename=name)
    resp.headers["Cache-Control"] = "no-store"
    if upstream.headers.get("Content-Length"):
        resp.headers["Content-Length"] = upstream.headers["Content-Length"]
    return resp


@app.get("/fb/download")
def fb_download():
    if FB_PAUSED:
        return jsonify(error=FB_PAUSED_MSG), 503
    raw, quality = request.args.get("url", ""), request.args.get("q", "best")
    if not _convert_slots.acquire(timeout=25):
        return jsonify(error="The server is busy with other downloads. Please try again in a minute."), 503
    tmp_dir = tempfile.mkdtemp(prefix="fbsaver_")
    try:
        path = fbc.download(raw, quality, tmp_dir)
    except fbc.FBError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.warning("Facebook download failed for %s: %s | %s", raw, exc, exc.detail)
        msg = str(exc) + (" || DEBUG: " + exc.detail if os.environ.get("FB_DEBUG") and exc.detail else "")
        return jsonify(error=msg), exc.status
    except Exception:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.exception("Facebook download failed for %s", raw)
        return jsonify(error="Something went wrong downloading this video."), 500
    finally:
        _convert_slots.release()
    return _send_temp_file(path, tmp_dir)


# ---------------- Twitter / X downloader ----------------
X_FAQ = [
    ("Can I download videos, photos and GIFs from X (Twitter)?",
     "Yes, from public tweets. Paste the tweet's link, choose what you want, and download. No login or app is needed."),
    ("Why can't I download some tweets?",
     "Tweets from protected accounts, deleted tweets and tweets marked as sensitive aren't available. A tweet with only text has nothing to download."),
    ("Are GIFs saved as GIF files?",
     "X stores GIFs as short looping MP4 videos, so they download as MP4. They loop in most players and apps."),
    ("Which video quality will I get?",
     "The best one by default. If the tweet has several sizes, you can pick another from the list on the result card."),
    ("Is it okay to reuse what I download?",
     "Tweets belong to their creators. Save them for personal use, and get permission and give credit before sharing or posting someone else's work."),
]

X_PAGES = [
    dict(path="/twitter-video-downloader", nav=None, ph="Paste the tweet link here",
         title="Twitter Video Downloader: Save X Videos | MaxDownloader",
         desc="Download videos from Twitter (X) for free. Paste the tweet link and save the video as MP4 in the quality you choose. No login, no app.",
         h1="Twitter Video Downloader", lede="Paste a tweet link and save its video as an MP4 file.",
         intro="Open the tweet, copy its link from the browser or the Share button, and paste it above. If the tweet has more than one video size, you can choose the quality. Photos and GIFs in the same tweet show up as their own cards."),
    dict(path="/twitter-photo-downloader", nav=None, ph="Paste the tweet link here",
         title="Twitter Photo Downloader: Full Size Images | MaxDownloader",
         desc="Download photos from Twitter (X) in full size for free. Paste the tweet link and save every picture in the tweet. No login, no app.",
         h1="Twitter Photo Downloader", lede="Save the pictures in a tweet in their original size.",
         intro="Paste the link of a tweet with photos. Each picture appears as its own card with its size, and downloads as the original file, not the smaller preview shown on X."),
    dict(path="/twitter-gif-downloader", nav=None, ph="Paste the tweet link here",
         title="Twitter GIF Downloader: Save GIFs as MP4 | MaxDownloader",
         desc="Download GIFs from Twitter (X) for free. Paste the tweet link and save the GIF as a looping MP4 file. No login, no app.",
         h1="Twitter GIF Downloader", lede="Save a GIF from a tweet as a looping MP4 file.",
         intro="X stores GIFs as tiny looping videos, so that is what you get: an MP4 that plays on a loop in most apps and players. Paste the tweet's link and the GIF appears with a GIF label."),
]
for _x in X_PAGES:
    _x["kind"] = "x"
    _x["title"] = _x["title"].replace("MaxDownloader", SITE_NAME)
    PAGES.append(_x)


def make_x_view(page):
    def view():
        canonical = site_url() + page["path"]
        faq = page.get("faq", X_FAQ)
        return render_template("x.html", page=page, faq=faq, pages=PAGES, canonical=canonical, title=page["title"],
                               desc=page["desc"], jsonld=tool_ld(page, canonical, faq))
    view.__name__ = "x_" + page["path"].strip("/").replace("-", "_").replace("/", "_")
    return view


for _x in X_PAGES:
    app.add_url_rule(_x["path"], view_func=make_x_view(_x))

# Every tool page gets its own extra questions first, then the shared ones for its platform.
_SHARED_FAQ = {None: FAQ, "pin": PIN_FAQ, "ig": IG_FAQ, "x": X_FAQ, "thumb": THUMB_FAQ, "fb": FB_FAQ, "fbphoto": FB_PHOTO_FAQ, "fbmp3": FB_MP3_FAQ,
               "site": SITE_FAQ, "ytplaylist": YTPLAYLIST_FAQ, "ytsubs": YTSUBS_FAQ, "convert": CONVERT_FAQ, "music": MUSIC_FAQ}
for _pg in PAGES:
    _extra = PAGE_EXTRA.get(_pg["path"])
    if _extra and "faq" not in _pg:
        _pg["faq"] = list(_extra.get("faq", [])) + list(_SHARED_FAQ[_pg.get("kind")])


@app.post("/api/x/lookup")
def x_lookup():
    raw = (request.get_json(silent=True) or {}).get("url", "")
    try:
        return jsonify(xc.resolve(raw).public())
    except xc.XError as exc:
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("X lookup failed for %s", raw)
        return jsonify(error="Something went wrong looking this up."), 500


@app.get("/x/preview")
def x_preview():
    raw = request.args.get("u", "")
    index = request.args.get("i", type=int, default=0)
    try:
        data, ctype = xc.fetch_preview(xc.resolve(raw), index)
    except xc.XError as exc:
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        app.logger.exception("X preview failed for %s", raw)
        return jsonify(error="Preview failed."), 500
    resp = Response(data, mimetype=ctype)
    resp.headers["Cache-Control"] = "private, max-age=600"
    return resp


@app.get("/x/download")
def x_download():
    raw = request.args.get("u", "")
    index = request.args.get("i", type=int, default=0)
    variant = request.args.get("v", type=int, default=0)
    if not _dl_slots.acquire(timeout=QUEUE_WAIT):
        return jsonify(error="The server is busy with other downloads. Please try again in a minute."), 503
    tmp_dir = tempfile.mkdtemp(prefix="xsaver_")
    try:
        path = xc.download_item(xc.resolve(raw), index, variant, tmp_dir)
    except xc.XError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify(error=str(exc)), exc.status
    except Exception:  # noqa: BLE001
        shutil.rmtree(tmp_dir, ignore_errors=True)
        app.logger.exception("X download failed for %s", raw)
        return jsonify(error="Something went wrong downloading this file."), 500
    finally:
        _dl_slots.release()
    filename = os.path.basename(path)

    def stream_then_clean_up():
        try:
            with open(path, "rb") as f:
                while chunk := f.read(1 << 16):
                    yield chunk
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    resp = Response(stream_then_clean_up(), mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream")
    resp.headers.add("Content-Disposition", "attachment", filename=filename)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Length"] = str(os.path.getsize(path))
    return resp


# ---------------- Home page (hub with every tool) ----------------
HOME_FAQ = [
    ("What can I download with " + SITE_NAME + "?",
     "YouTube videos (MP4) and audio (MP3), Instagram Reels, photos, stories and profile pictures, Pinterest videos, images and GIFs, and Twitter (X) videos, photos and GIFs."),
    ("Do I need to log in or install an app?", "No. Paste a link in your browser, on a phone or a computer. There is no sign-up."),
    ("Is it free?", "Yes. All tools are free to use."),
    ("Is it private?", "We don't ask for an account. A file is held only while it is sent to you, then deleted."),
    ("Is it legal to download videos and photos?",
     "It depends on the content. Only download things you own or have permission to save. Our guide explains it in plain English."),
]


@app.get("/")
def home():
    base = site_url()
    by_path = {p["path"]: p for p in PAGES}
    groups = []
    order = ["Instagram", "YouTube", "Pinterest", "Facebook", "Twitter", "TikTok", "Reddit", "Snapchat", "SoundCloud", "Audio"]
    for name, home_path, icon, blurb in sorted(PLATFORMS, key=lambda p: order.index(p[0]) if p[0] in order else 99):
        if name == "YouTube" and yt_block_message():
            blurb = "Thumbnails work. Video and MP3 downloads are offline for now."
        tools = [dict(path=p, title=by_path[p]["h1"], text=by_path[p].get("lede", ""), icon=PILLS.get(p, ("", "download"))[1])
                 for p, (g, _) in TOOL_META.items() if g == name and p in by_path]
        groups.append(dict(name=PLATFORM_LABEL.get(name, name), slug=name.lower(), icon=icon, blurb=blurb, tools=tools))
    title = f"{SITE_NAME}: Free Instagram, YouTube, Pinterest Downloader"
    desc = "Download YouTube videos, MP3 and thumbnails, Instagram Reels, stories and highlights, Pinterest pins, X and Facebook videos for free. No login, no app."
    items = [t for g in groups for t in g["tools"]]
    ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "WebSite", "name": SITE_NAME, "url": base + "/"},
        {"@type": "Organization", "name": SITE_NAME, "url": base + "/", "logo": base + "/static/logo.png"},
        {"@type": "ItemList", "itemListElement": [{"@type": "ListItem", "position": i, "name": t["title"], "url": base + t["path"]} for i, t in enumerate(items, 1)]},
        {"@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in HOME_FAQ]}]}
    return render_template("home.html", groups=groups, faq=HOME_FAQ, guides=GUIDES[:3], canonical=base + "/", home_extra=HOME_EXTRA,
                           title=title, desc=desc, jsonld=json.dumps(ld).replace("</", "<\\/"))


# ---------------- Guides (blog) ----------------
def _short_title(text: str) -> str:
    full = f"{text} | {SITE_NAME}"
    return full if len(full) <= 60 else text


@app.get("/guides")
def guides_index():
    canonical = site_url() + "/guides"
    title = _short_title("Guides: How to Download Videos and Photos")
    desc = "Step-by-step guides for downloading Instagram Reels, stories and photos, YouTube videos, Pinterest pins and Twitter (X) videos. Free, on phone and PC."
    ld = {"@context": "https://schema.org", "@type": "CollectionPage", "name": title, "url": canonical, "description": desc}
    return render_template("guides_index.html", guides=GUIDES, pages=PAGES, canonical=canonical,
                           title=title, desc=desc, jsonld=json.dumps(ld).replace("</", "<\\/"))


@app.get("/guides/<slug>")
def guide_page(slug):
    g = BY_SLUG.get(slug)
    if not g:
        return render_template("legal.html", pages=PAGES, heading="Page not found",
                               body="<p>This page doesn't exist. See all <a href='/guides'>guides</a>.</p>",
                               canonical=site_url() + "/guides", title="Not found", desc="Not found.", robots="noindex, follow"), 404
    base = site_url()
    canonical = f"{base}/guides/{slug}"
    ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "Article", "headline": g["h1"], "description": g["desc"], "inLanguage": "en",
         "datePublished": g.get("date", GUIDES_UPDATED), "dateModified": g.get("date", GUIDES_UPDATED), "mainEntityOfPage": canonical,
         "image": f"{base}/static/og-image.png",
         "author": {"@type": "Organization", "name": SITE_NAME}, "publisher": {"@type": "Organization", "name": SITE_NAME}},
        {"@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": q,
                                             "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in g["faq"]]},
        {"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": base + "/"},
            {"@type": "ListItem", "position": 2, "name": "Guides", "item": base + "/guides"},
            {"@type": "ListItem", "position": 3, "name": g["h1"], "item": canonical}]}]}
    return render_template("guide.html", g=g, related=[BY_SLUG[s] for s in g["related"] if s in BY_SLUG], pages=PAGES,
                           canonical=canonical, title=_short_title(g["title"]), desc=g["desc"],
                           updated=g.get("date", GUIDES_UPDATED), jsonld=json.dumps(ld).replace("</", "<\\/"))



# ---------------- retired addresses (301) ----------------
def _redirector(target):
    return lambda: redirect(target, code=301)


for _n, (_src, _dst) in enumerate(REDIRECTS.items()):
    app.add_url_rule(_src, endpoint=f"retired_{_n}", view_func=_redirector(_dst))



if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(f"http://{host}:{port}")).start()
    app.run(host=host, port=port, debug=False, threaded=True)
