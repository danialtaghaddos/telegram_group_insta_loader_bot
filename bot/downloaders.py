# bot/downloaders.py
import os, shutil, asyncio, subprocess, yt_dlp, tempfile
import re
import json
import time
from urllib.parse import urljoin

import requests as requests_module

from .config import logger, BOT_TOKEN, ADMIN_USER_ID
from .storage import (
    load_instagram_cookies,
    load_facebook_cookies,
    load_youtube_cookies,
    load_twitter_cookies,
)

TMP_PATH = tempfile.gettempdir()

# Name YouTube files after the video title. Capped in bytes, not characters, since
# filesystems limit names to 255 bytes and non-Latin titles use several per character.
YOUTUBE_FILENAME_TEMPLATE = "%(title).150B.%(ext)s"

# Matches yt-dlp warnings/errors indicating expired, invalid, or rotated
# cookies (e.g. "The provided YouTube account cookies are no longer valid.
# They have likely been rotated in the browser as a security measure.")
_COOKIE_ISSUE_RE = re.compile(
    r"cookies?[^.\n]{0,60}(no longer valid|invalid|expired|rotated)",
    re.IGNORECASE,
)

# Avoid spamming the admin: at most one notification per platform per hour.
_COOKIE_NOTICE_COOLDOWN_SECONDS = 3600
_last_cookie_notice: dict[str, float] = {}


def _maybe_notify_cookie_issue(platform: str, message: str) -> None:
    """If `message` looks like a yt-dlp cookie-expiration warning/error,
    alert the admin (rate-limited per platform)."""
    if not _COOKIE_ISSUE_RE.search(message):
        return

    now = time.time()
    last = _last_cookie_notice.get(platform, 0)
    if now - last < _COOKIE_NOTICE_COOLDOWN_SECONDS:
        return
    _last_cookie_notice[platform] = now

    logger.warning(f"Detected possible {platform} cookie expiration: {message}")

    if not (ADMIN_USER_ID and BOT_TOKEN):
        return
    try:
        requests_module.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={
                "chat_id": ADMIN_USER_ID,
                "text": (
                    f"⚠️ {platform} cookies appear to be expired/invalid. "
                    f"Downloads from {platform} may fail until they're refreshed.\n\n"
                    f"yt-dlp says:\n{message}"
                ),
            },
            timeout=10,
        )
    except Exception as e:
        logger.warning(f"Failed to notify admin about {platform} cookie issue: {e}")


class _YtdlpAlertLogger:
    """yt-dlp logger that forwards warnings/errors to the app logger and
    flags cookie-expiration messages for admin notification. yt-dlp routes
    all output through this when set, ignoring `quiet`/`no_warnings`."""

    def __init__(self, platform: str):
        self.platform = platform

    def debug(self, msg):
        pass

    def warning(self, msg):
        logger.warning(f"[yt-dlp/{self.platform}] {msg}")
        _maybe_notify_cookie_issue(self.platform, msg)

    def error(self, msg):
        logger.error(f"[yt-dlp/{self.platform}] {msg}")
        _maybe_notify_cookie_issue(self.platform, msg)


def _youtube_js_runtimes() -> dict:
    """JavaScript runtimes yt-dlp may use to solve YouTube's challenges.

    yt-dlp only enables deno by default, but our install scripts and Dockerfile
    provide Node.js (20+ required). The solver scripts come from yt-dlp-ejs,
    installed through the yt-dlp[default] extra."""
    return {"deno": {}, "node": {}}


def _video_format_selector(height_cap: int | None) -> str:
    """Build a yt-dlp format selector that prefers H.264 (avc1) video.

    yt-dlp's plain "best video at this height" pick often lands on VP9/AV1
    (especially with no height cap, i.e. the "max" quality tier), which some
    Telegram clients can't decode: the video renders as a black frame while
    audio keeps playing. H.264 is broadly supported, so try it first and only
    fall back to other codecs if avc1 isn't available at all.
    """
    if height_cap:
        return (
            f"bv*[height<={height_cap}][vcodec^=avc1]+ba/"
            f"bv*[height<={height_cap}]+ba/"
            f"b[height<={height_cap}]/best"
        )
    return (
        "bv*[vcodec^=avc1][filesize_approx<=50M]+ba/"
        "bv*[vcodec^=avc1][height<=720]+ba/"
        "bv*[filesize_approx<=50M]/"
        "bv*[height<=720]/best"
    )


_INSTAGRAM_SHARE_RE = re.compile(r"https?://(?:www\.)?instagram\.com/share/[^/?#]", re.IGNORECASE)
_INSTAGRAM_POST_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/(?:[^/?#]+/)?(p|tv|reels?)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


def _resolve_instagram_share_url(url: str) -> str:
    # Instagram only answers with an HTTP redirect when the request looks like
    # a same-origin navigation; otherwise it returns a 200 JavaScript page.
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
    }
    try:
        response = requests_module.head(url, headers=headers, allow_redirects=False, timeout=15)
        location = urljoin(url, response.headers.get("Location", ""))
    except requests_module.RequestException as e:
        logger.warning(f"Failed to resolve Instagram share link {url}: {e}")
        return url

    match = _INSTAGRAM_POST_RE.match(location)
    if not match or _INSTAGRAM_SHARE_RE.match(location):
        logger.warning(
            f"Instagram share link {url} did not resolve to a post "
            f"(HTTP {response.status_code}, location: {location})"
        )
        return url

    resolved = f"https://www.instagram.com/{match.group(1)}/{match.group(2)}/"
    logger.info(f"Resolved Instagram share link {url} -> {resolved}")
    return resolved


async def resolve_instagram_share_url(url: str) -> str:
    """Resolve an instagram.com/share/... link to its canonical post URL.

    Other URLs, and share links that can't be resolved, are returned unchanged."""
    if not _INSTAGRAM_SHARE_RE.match(url):
        return url
    return await asyncio.to_thread(_resolve_instagram_share_url, url)


def _shortcode_to_pk(shortcode: str) -> int:
    """Convert Instagram shortcode to numeric ID (pk)"""
    chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
    pk = 0
    for c in shortcode:
        pk = pk * 64 + chars.index(c)
    return pk


def _extract_instagram_caption_from_page(url: str) -> str:
    """
    Fallback method to extract Instagram caption using Instagram's API directly.
    This handles photo-only posts that yt-dlp cannot process.
    Uses cookies for authentication.
    """
    try:
        # Extract shortcode from URL
        # URLs can be: instagram.com/p/SHORTCODE/, instagram.com/reel/SHORTCODE/, etc.
        match = re.search(r'(?:instagram\.com)/(?:p|reel|tv)/([A-Za-z0-9_-]+)', url)
        if not match:
            logger.debug("Could not extract shortcode from URL")
            return ""
        shortcode = match.group(1)
        
        # Get cookies for authentication
        cookiefile = get_instagram_cookies_file()
        if not cookiefile or not os.path.exists(cookiefile):
            logger.debug("No cookies file available for API access")
            return ""
        
        # Parse cookies from Netscape format file
        cookies_dict = {}
        with open(cookiefile, 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    parts = line.split('\t')
                    if len(parts) >= 6:
                        domain = parts[0]
                        name = parts[5]
                        value = parts[6] if len(parts) > 6 else ''
                        if '.instagram.com' in domain:
                            cookies_dict[name] = value
        
        if not cookies_dict:
            logger.debug("No Instagram cookies found")
            return ""
        
        # Method 1: Try the Instagram Media API (simpler, works for most posts)
        pk = _shortcode_to_pk(shortcode)
        api_url = f'https://i.instagram.com/api/v1/media/{pk}/info/'
        headers = {
            "User-Agent": "Instagram 275.0.0.27.94 Android (30/11; 320dpi; 720x1280; Xiaomi; Redmi 4X; santoni; qcom; en_US; 458220556)",
            "X-IG-App-ID": "936619743392459",
            "X-IG-WWW-Claim": "0",
            "X-ASBD-ID": "198387",
            "Accept-Language": "en-US",
            "Accept": "*/*",
        }
        
        try:
            response = requests_module.get(api_url, headers=headers, cookies=cookies_dict, timeout=15)
            if response.status_code == 200:
                data = response.json()
                if data.get('status') == 'ok' and data.get('items'):
                    item = data['items'][0]
                    caption = item.get('caption', {}).get('text', '')
                    if caption:
                        return caption
        except Exception as e:
            logger.debug(f"Media API failed: {e}")
        
        # Method 2: Try the GraphQL query (more reliable, used by yt-dlp)
        csrf_token = cookies_dict.get('csrftoken', '')
        graphql_url = 'https://www.instagram.com/graphql/query/'
        
        variables = {
            'shortcode': shortcode,
            'child_comment_count': 3,
            'fetch_comment_count': 40,
            'parent_comment_count': 24,
            'has_threaded_comments': True,
        }
        
        params = {
            'doc_id': '8845758582119845',
            'variables': json.dumps(variables, separators=(',', ':')),
        }
        
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "X-IG-App-ID": "936619743392459",
            "X-IG-WWW-Claim": "0",
            "X-ASBD-ID": "198387",
            "X-CSRFToken": csrf_token,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": url,
            "Accept": "application/json, text/plain, */*",
        }
        
        try:
            response = requests_module.get(graphql_url, headers=headers, cookies=cookies_dict, params=params, timeout=15)
            if response.status_code == 200:
                data = response.json()
                caption_data = data.get('data', {}).get('xdt_shortcode_media', {})
                caption = caption_data.get('edge_media_to_caption', {}).get('edges', [{}])[0].get('node', {}).get('text', '')
                if caption:
                    return caption
        except Exception as e:
            logger.debug(f"GraphQL API failed: {e}")
        
        logger.debug("No caption found via API methods")
        return ""
        
    except Exception as e:
        logger.debug(f"Failed to extract caption from page: {e}")
        return ""


async def fetch_instagram_caption(url: str) -> str:
    """Fetch the caption/description from an Instagram post"""
    caption = ""
    
    # Method 1: Try yt-dlp first (works for videos and carousels)
    try:
        cookiefile = get_instagram_cookies_file()
        
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "logger": _YtdlpAlertLogger("Instagram"),
            "skip_download": True,
            "cookiefile": cookiefile,
            "extract_flat": False,
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            },
        }
        
        def _extract_with_ytdlp():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                return info.get("description", "")
        
        # Run in thread pool to avoid blocking
        loop = asyncio.get_event_loop()
        caption = await loop.run_in_executor(None, _extract_with_ytdlp)
        
        if caption:
            logger.info(f"Fetched Instagram caption via yt-dlp: {caption[:50]}...")
            return caption
            
    except Exception as e:
        error_msg = str(e)
        # Check if it's a photo-only post error - these are expected for non-video posts
        # yt-dlp raises various errors for photo posts: "no video", "No video formats found", etc.
        if any(keyword in error_msg.lower() for keyword in ['no video', 'there is no video', 'no video formats']):
            logger.debug(f"yt-dlp: Photo-only post detected, trying fallback method: {error_msg}")
        else:
            logger.warning(f"yt-dlp caption fetch failed: {error_msg}")
    
    # Method 2: Fallback to direct page scraping for photo posts
    if not caption:
        try:
            logger.debug("Trying fallback caption extraction...")
            caption = await asyncio.get_event_loop().run_in_executor(
                None, _extract_instagram_caption_from_page, url
            )
            if caption:
                logger.info(f"Fetched Instagram caption via fallback: {caption[:50]}...")
        except Exception as e:
            logger.warning(f"Fallback caption fetch failed: {e}")
    
    return caption or ""

def get_instagram_cookies_file():
    """Returns Instagram cookies file, loading from Google Drive storage."""
    path = f"{TMP_PATH}/instagram_cookies.txt"
    
    # Check if file already exists and is valid
    if os.path.exists(path) and os.path.getsize(path) > 10:
        return path
    
    # Load cookies from Google Drive storage
    cookies = load_instagram_cookies()
    if not cookies or not cookies.strip():
        return None

    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(cookies.strip())
        return path
    except Exception as e:
        logger.error(f"Failed to write Instagram cookies: {e}")
        return None


def get_facebook_cookies_file():
    """Returns Facebook cookies file, loading from Google Drive storage."""
    path = f"{TMP_PATH}/facebook_cookies.txt"
    
    # Check if file already exists and is valid
    if os.path.exists(path) and os.path.getsize(path) > 10:
        return path
    
    # Load cookies from Google Drive storage
    cookies = load_facebook_cookies()
    if not cookies or not cookies.strip():
        return None

    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(cookies.strip())
        return path
    except Exception as e:
        logger.error(f"Failed to write Facebook cookies: {e}")
        return None


def get_youtube_cookies_file():
    """Returns YouTube cookies file, loading from Google Drive storage."""
    path = f"{TMP_PATH}/youtube_cookies.txt"
    
    # Check if file already exists and is valid
    if os.path.exists(path) and os.path.getsize(path) > 10:
        return path
    
    # Load cookies from Google Drive storage
    cookies = load_youtube_cookies()
    if not cookies or not cookies.strip():
        return None

    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(cookies.strip())
        return path
    except Exception as e:
        logger.error(f"Failed to write YouTube cookies: {e}")
        return None

def get_twitter_cookies_file():
    """Returns Twitter/X cookies file, loading from Google Drive storage."""
    path = f"{TMP_PATH}/twitter_cookies.txt"
    if os.path.exists(path) and os.path.getsize(path) > 10:
        return path
    cookies = load_twitter_cookies()
    if not cookies or not cookies.strip():
        return None
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(cookies.strip())
        return path
    except Exception as e:
        logger.error(f"Failed to write Twitter cookies: {e}")
        return None


async def download_with_ytdlp(url: str, temp_dir: str, height_cap: int | None = None):
    is_facebook = "facebook.com" in url or "fb.watch" in url
    cookiefile = get_facebook_cookies_file() if is_facebook else get_instagram_cookies_file()
    platform = "Facebook" if is_facebook else "Instagram"

    ydl_opts = {
        "outtmpl": f"{temp_dir}/%(id)s.%(ext)s",
        "quiet": True,
        "logger": _YtdlpAlertLogger(platform),
        "cookiefile": cookiefile,
        "format": _video_format_selector(height_cap),
        "merge_output_format": "mp4",
        "postprocessors": [{
            "key": "FFmpegVideoConvertor",
            "preferedformat": "mp4",
        }],
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        },
        "retries": 3,
        "fragment_retries": 3,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filepath = ydl.prepare_filename(info)

    if not filepath.endswith(".mp4"):
        new_path = os.path.splitext(filepath)[0] + ".mp4"
        if os.path.exists(filepath):
            shutil.move(filepath, new_path)
        filepath = new_path

    return [filepath]


async def download_with_gallery_dl(url: str, temp_dir: str):
    cmd = [
        "gallery-dl",
        "--cookies", get_instagram_cookies_file() or "",  # fallback to Instagram cookies
        "-d", temp_dir,
        url,
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    await proc.communicate()

    files = []
    for root, _, filenames in os.walk(temp_dir):
        for f in filenames:
            files.append(os.path.join(root, f))

    return sorted(files)


async def download_youtube_audio(url: str, temp_dir: str, format: str = "m4a", bitrate: str = "192"):
    """Download YouTube video as audio file (MP3 or M4A)"""
    if format not in ("mp3", "m4a"):
        format = "m4a"

    logger.info(f"Downloading YouTube audio from {url} as {format.upper()} ({bitrate}k)")

    # Get YouTube cookies file to prevent 403 errors
    cookiefile = get_youtube_cookies_file()

    ydl_opts = {
        "outtmpl": f"{temp_dir}/{YOUTUBE_FILENAME_TEMPLATE}",
        "js_runtimes": _youtube_js_runtimes(),
        "quiet": True,
        "no_warnings": False,  # Show warnings for debugging
        "logger": _YtdlpAlertLogger("YouTube"),
        "cookiefile": cookiefile,  # Use YouTube cookies if available
        "format": "bestaudio/best",
        "extract_flat": False,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": format,
            "preferredquality": str(bitrate),
        }],
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        },
        "retries": 3,
        "fragment_retries": 3,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            # After FFmpegExtractAudio postprocessor, the extension changes
            expected_ext = format
            filepath = os.path.splitext(ydl.prepare_filename(info))[0] + f".{expected_ext}"
            
            logger.info(f"Looking for audio file at: {filepath}")
            
            # If the expected file doesn't exist, try to find the actual output
            if not os.path.exists(filepath):
                # yt-dlp might have created a file with a different extension
                base_path = os.path.splitext(ydl.prepare_filename(info))[0]
                logger.info(f"Expected file not found, searching in: {base_path}.*")
                for ext in [expected_ext, "m4a", "mp3", "webm", "opus", "m4a"]:
                    test_path = f"{base_path}.{ext}"
                    if os.path.exists(test_path):
                        filepath = test_path
                        logger.info(f"Found audio file: {filepath}")
                        break
            
            if os.path.exists(filepath):
                logger.info(f"Successfully downloaded audio: {filepath}")
                return [filepath]
            else:
                logger.error(f"Audio file not found after download. Expected: {filepath}")
                # List files in temp_dir for debugging
                files_in_dir = os.listdir(temp_dir)
                logger.error(f"Files in temp dir: {files_in_dir}")
                return []
    except Exception as e:
        logger.error(f"YouTube audio download error for {url}: {e}")
        raise


async def download_twitter(url: str, temp_dir: str, height_cap: int | None = None):
    cookiefile = get_twitter_cookies_file()
    ydl_opts = {
        "outtmpl": f"{temp_dir}/%(id)s.%(ext)s",
        "quiet": True,
        "logger": _YtdlpAlertLogger("Twitter/X"),
        "cookiefile": cookiefile,
        "format": _video_format_selector(height_cap),
        "merge_output_format": "mp4",
        "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}],
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        },
        "retries": 3,
        "fragment_retries": 3,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(url, download=True)
    files = []
    for root, _, filenames in os.walk(temp_dir):
        for f in sorted(filenames):
            files.append(os.path.join(root, f))
    return files


async def download_youtube_video(url: str, temp_dir: str, height_cap: int = 720):
    """Download a YouTube video (not just audio), capped at the given height."""
    logger.info(f"Downloading YouTube video from {url} (<= {height_cap}p)")

    cookiefile = get_youtube_cookies_file()

    ydl_opts = {
        "outtmpl": f"{temp_dir}/{YOUTUBE_FILENAME_TEMPLATE}",
        "js_runtimes": _youtube_js_runtimes(),
        "quiet": True,
        "logger": _YtdlpAlertLogger("YouTube"),
        "cookiefile": cookiefile,
        "format": _video_format_selector(height_cap),
        "merge_output_format": "mp4",
        "postprocessors": [{
            "key": "FFmpegVideoConvertor",
            "preferedformat": "mp4",
        }],
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        },
        "retries": 3,
        "fragment_retries": 3,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filepath = ydl.prepare_filename(info)

    if not filepath.endswith(".mp4"):
        new_path = os.path.splitext(filepath)[0] + ".mp4"
        if os.path.exists(filepath):
            shutil.move(filepath, new_path)
        filepath = new_path

    return [filepath]


async def download_media(url: str, temp_dir: str, quality: dict | None = None):
    """Download media for a URL.

    `quality` (only populated for the private-chat quality picker) may contain:
      - kind: "audio" | "video" (YouTube only; other platforms are always video/photo)
      - height_cap: max video height to request/re-encode to
      - audio_format: "mp3" | "m4a" (YouTube audio)
      - audio_bitrate: target kbps as a string (YouTube audio)
    """
    quality = quality or {}
    url_lower = url.lower()

    # YouTube: audio (default) or video, depending on user choice
    if "youtube.com" in url_lower or "m.youtube.com" in url_lower or "youtu.be" in url_lower:
        try:
            if quality.get("kind") == "video":
                height_cap = quality.get("height_cap", 720)
                return await download_youtube_video(url, temp_dir, height_cap)

            # Default to M4A format for better quality
            audio_format = quality.get("audio_format") or os.getenv("YOUTUBE_AUDIO_FORMAT", "m4a").lower()
            if audio_format not in ("mp3", "m4a"):
                audio_format = "m4a"
            audio_bitrate = quality.get("audio_bitrate", "192")
            return await download_youtube_audio(url, temp_dir, audio_format, audio_bitrate)
        except Exception as e:
            logger.error(f"YouTube download failed for {url}: {e}")
            return []

    # Twitter/X: use yt-dlp
    if "x.com" in url_lower or "twitter.com" in url_lower:
        try:
            return await download_twitter(url, temp_dir, quality.get("height_cap"))
        except Exception as e:
            logger.error(f"Twitter download failed for {url}: {e}")
            return []

    # Instagram: prefer gallery-dl
    if "instagram.com" in url:
        files = await download_with_gallery_dl(url, temp_dir)
        if files:
            return files
        logger.info("gallery-dl failed for Instagram, falling back to yt-dlp")

    # Facebook or fallback: use yt-dlp with platform-specific cookies
    try:
        files = await download_with_ytdlp(url, temp_dir, quality.get("height_cap"))
        return files
    except Exception as e:
        logger.error(f"Download failed for {url}: {e}")
        return []
