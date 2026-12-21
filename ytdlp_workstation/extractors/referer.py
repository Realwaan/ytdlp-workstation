"""
Intelligent Video CDN and Cloud Streaming Referer Engine.
Automatically matches cloud embed streams (.m3u8 / .mpd) with their required parent referer
to eliminate HTTP 403 Forbidden hotlink blocks.
"""

__all__ = [
    "auto_detect_referer",
    "is_valid_streaming_referer",
    "is_mainstream_platform",
    "CDN_TO_REFERER_MAP",
    "KNOWN_STREAMING_DOMAINS",
    "MAINSTREAM_PLATFORMS",
]

import urllib.parse
from typing import Iterable, Optional

MAINSTREAM_PLATFORMS = (
    "youtube.com",
    "youtu.be",
    "twitch.tv",
    "vimeo.com",
    "tiktok.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "fb.watch",
    "reddit.com",
    "dailymotion.com",
    "soundcloud.com",
    "bilibili.com",
    "rumble.com",
    "bitchute.com",
    "odysee.com",
    "spotify.com",
)

CDN_TO_REFERER_MAP = {
    # VidEasy / Peakpine / Moon servers (used by Movy, Cinejoy, etc.)
    "zenoak.top": "https://movy.sx/",
    "peakpine.top": "https://movy.sx/",
    "videasy.net": "https://movy.sx/",
    # MegaCloud / Rabbitstream (used by Aniwave, Zoro, HiAnime, 1Movies)
    "megacloud.tv": "https://megacloud.tv/",
    "rabbitstream.net": "https://rabbitstream.net/",
    "dokicloud.one": "https://dokicloud.one/",
    # VidSrc
    "vidsrc.to": "https://vidsrc.to/",
    "vidsrc.me": "https://vidsrc.me/",
    "vidsrc.xyz": "https://vidsrc.xyz/",
    "vidsrc.stream": "https://vidsrc.stream/",
    # Streamtape
    "streamtape.com": "https://streamtape.com/",
    # Mixdrop
    "mixdrop.co": "https://mixdrop.co/",
    "mixdrop.to": "https://mixdrop.to/",
    # DoodStream
    "doodstream.com": "https://doodstream.com/",
    "dood.to": "https://dood.to/",
    # Filemoon
    "filemoon.sx": "https://filemoon.sx/",
    "filemoon.to": "https://filemoon.to/",
    # Streamwish
    "streamwish.to": "https://streamwish.to/",
    # VidMoly
    "vidmoly.to": "https://vidmoly.to/",
    # Voe
    "voe.sx": "https://voe.sx/",
    # Upstream
    "upstream.to": "https://upstream.to/",
    # 2Embed / SuperEmbed
    "2embed.cc": "https://2embed.cc/",
    "superembed.stream": "https://superembed.stream/",
    # Cinejoy
    "cinejoy.pk": "https://cinejoy.pk/",
    # PopcornMovies
    "popcornmovies.ac": "https://popcornmovies.ac/",
    # BingeBox
    "bingebox.ac": "https://bingebox.ac/",
}

KNOWN_STREAMING_DOMAINS = {
    "movy.sx": "https://movy.sx/",
    "dramabox.com": "https://www.dramabox.com/",
    "dramaboxapp.com": "https://www.dramabox.com/",
    "cinejoy.pk": "https://cinejoy.pk/",
    "bingebox.ac": "https://bingebox.ac/",
    "popcornmovies.ac": "https://popcornmovies.ac/",
    "vidsrc.to": "https://vidsrc.to/",
    "vidsrc.me": "https://vidsrc.me/",
    "soap2day.to": "https://soap2day.to/",
    "lookmovie2.to": "https://lookmovie2.to/",
    "flixtor.to": "https://flixtor.to/",
    "fmovies.to": "https://fmovies.to/",
}


def _extract_host(url: str) -> str:
    raw = (url or "").strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    return (urllib.parse.urlparse(raw).hostname or "").lower()


def _matches_domain(host: str, domains: Iterable[str]) -> Optional[str]:
    for d in domains:
        dl = d.lower()
        if host == dl or host.endswith(f".{dl}"):
            return d
    return None


def is_mainstream_platform(url: str) -> bool:
    """Return True if URL belongs to a mainstream platform (exact host/subdomain match)."""
    if not url:
        return False
    host = _extract_host(url)
    return _matches_domain(host, MAINSTREAM_PLATFORMS) is not None if host else False


def is_valid_streaming_referer(site_url: Optional[str]) -> bool:
    """Return True if site_url is a valid streaming site origin/referer (not YouTube/CDN/etc.)."""
    if not site_url or not isinstance(site_url, str):
        return False
    low = site_url.strip().lower()
    if not low.startswith(("http://", "https://")):
        return False
    host = _extract_host(low)
    if is_mainstream_platform(low):
        return False
    if _matches_domain(host, ("zenoak.top", "peakpine.top", "videasy.net")) is not None:
        return False
    if any(ext in low for ext in (".mp4", ".m3u8", ".webm", ".mkv", ".mpd", ".ts", "/vd/", "/hls/")):
        return False
    return True


def auto_detect_referer(url: str, last_seen_website: Optional[str] = None, default_referer: str = "https://movy.sx/") -> Optional[str]:
    """
    Intelligently deduce the required Referer for cloud video servers and m3u8 streams
    so the user never has to manually hunt or type referer URLs.
    """
    if not url:
        return None
    url_lower = url.lower()
    host = _extract_host(url_lower)

    # If it's a mainstream platform (YouTube, Twitch, Instagram, X/Twitter, etc.), no referer needed
    if is_mainstream_platform(url_lower):
        return None

    safe_default = default_referer if is_valid_streaming_referer(default_referer) else "https://movy.sx/"
    active_site = last_seen_website if is_valid_streaming_referer(last_seen_website) else safe_default

    # 1. Direct CDN / Cloud Server pattern matching
    matched_cdn = _matches_domain(host, CDN_TO_REFERER_MAP.keys()) if host else None
    if matched_cdn:
        if any(k in matched_cdn for k in ("zenoak.top", "peakpine.top", "videasy")):
            return active_site
        return CDN_TO_REFERER_MAP[matched_cdn]

    # 2. Check if URL itself matches a known streaming domain
    matched_site = _matches_domain(host, KNOWN_STREAMING_DOMAINS.keys()) if host else None
    if matched_site:
        return KNOWN_STREAMING_DOMAINS[matched_site]

    # 3. For any cloud HLS (.m3u8), DASH (.mpd) or video stream chunk, attach active streaming site
    if any(ext in url_lower for ext in (".m3u8", ".mpd", "/vd/", "/hls/", "/stream/", "/frag")):
        return active_site

    return None
