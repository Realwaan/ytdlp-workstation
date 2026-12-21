"""
Dedicated No-Watermark video extraction engine.

Resolves clean, watermark-free direct video streams from TikTok, Douyin,
CapCut, Xiaohongshu, Instagram Reels, and Threads.
"""

from __future__ import annotations

import re
import json
import urllib.request
import urllib.parse
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, Tuple

from ..engine.rust_accel import is_rust_enabled, rust_core


def _is_urlopen_unpatched() -> bool:
    fn = urllib.request.urlopen
    return (
        getattr(fn, "__module__", "") == "urllib.request"
        and getattr(fn, "__name__", "") == "urlopen"
    )


def _http_get_text(url: str, headers: Dict[str, str], timeout: float) -> Optional[str]:
    """Fetch URL response body using Rust HTTP/2 pool when unpatched, else urllib."""
    if (
        is_rust_enabled()
        and rust_core is not None
        and _is_urlopen_unpatched()
        and hasattr(rust_core, "fetch_urls_parallel")
    ):
        res = rust_core.fetch_urls_parallel([(url, headers)], float(timeout))
        if res and res[0] is not None:
            status, _final_url, body = res[0]
            if 200 <= int(status) < 400:
                return body
        return None
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


USER_AGENT_DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
USER_AGENT_MOBILE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"


@dataclass
class CleanMediaResult:
    """Represents a resolved clean media stream without watermarks."""
    direct_url: str
    title: str
    thumbnail: str = ""
    duration: str = ""
    referer: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    platform: str = ""


# Convenient alias
NoWatermarkMedia = CleanMediaResult



# Domains that typically embed or overlay watermarks during app playback
WATERMARK_DOMAINS = [
    "tiktok.com",
    "douyin.com",
    "capcut.com",
    "xiaohongshu.com",
    "xhslink.com",
    "kuaishou.com",
    "kwai.com",
]


def is_no_watermark_candidate(url: str) -> bool:
    """Return True if URL is from a platform that typically requires clean stream unwatermarking."""
    if not url:
        return False
    lower = url.lower()
    return any(d in lower for d in WATERMARK_DOMAINS)


def follow_redirects(url: str, timeout: float = 5.0) -> str:
    """Follow HTTP 301/302 shortlinks (e.g. vt.tiktok.com, v.douyin.com, xhslink.com) to final destination."""
    lower = (url or "").lower()
    if any(p in lower for p in ("/video/", "/template-detail/", "/explore/", "/note/")):
        return url
    if is_rust_enabled() and rust_core is not None and _is_urlopen_unpatched() and hasattr(rust_core, "follow_redirects"):
        return str(rust_core.follow_redirects(url, float(timeout)))
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT_DESKTOP}, method="HEAD"
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.geturl()
    except Exception:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT_DESKTOP, "Range": "bytes=0-0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.geturl()
        except Exception:
            return url


def clean_douyin_watermark_url(url: str) -> str:
    """Rewrite Douyin video CDN URL to replace 'playwm' with 'play' for watermark removal."""
    if not url:
        return ""
    if is_rust_enabled() and rust_core is not None and hasattr(rust_core, "clean_douyin_watermark_url"):
        return str(rust_core.clean_douyin_watermark_url(url))
    # Douyin's watermark removal trick: replace /playwm/ with /play/
    cleaned = url.replace("/playwm/", "/play/")
    cleaned = re.sub(r'([?&])watermark=[0-9]+', '', cleaned)
    return cleaned


def resolve_tiktok_clean(url: str, timeout: float = 8.0) -> Optional[CleanMediaResult]:
    """Resolve TikTok video to clean unwatermarked MP4 stream."""
    canonical_url = follow_redirects(url, timeout=timeout)

    # 1. First attempt: TikWM high-speed clean API
    try:
        api_url = f"https://www.tikwm.com/api/?url={urllib.parse.quote(canonical_url)}"
        raw = _http_get_text(
            api_url,
            headers={
                "User-Agent": USER_AGENT_DESKTOP,
                "Accept": "application/json",
            },
            timeout=timeout,
        )
        if raw:
            data = json.loads(raw)
            if data and data.get("code") == 0 and "data" in data:
                d = data["data"]
                # 'play' is the clean stream without watermark
                clean_url = d.get("play") or d.get("hdplay")
                if clean_url:
                    title = d.get("title") or "TikTok Video"
                    author = d.get("author", {}).get("nickname") or d.get("author", {}).get("unique_id", "")
                    if author:
                        title = f"{author} - {title}"
                    return CleanMediaResult(
                        direct_url=clean_url,
                        title=title.strip()[:80],
                        thumbnail=d.get("cover", ""),
                        duration=str(d.get("duration", "")),
                        referer="https://www.tiktok.com/",
                        platform="TikTok (No-Watermark)",
                    )
    except Exception:
        pass

    # 2. Second attempt: Official oEmbed / Web Metadata
    try:
        oembed_url = f"https://www.tiktok.com/oembed?url={urllib.parse.quote(canonical_url)}"
        raw_oembed = _http_get_text(
            oembed_url,
            headers={"User-Agent": USER_AGENT_DESKTOP},
            timeout=timeout,
        )
        if raw_oembed:
            oembed_data = json.loads(raw_oembed)
            title = oembed_data.get("title") or "TikTok Video"
            author = oembed_data.get("author_name")
            if author:
                title = f"{author} - {title}"
            thumb = oembed_data.get("thumbnail_url", "")
            return CleanMediaResult(
                direct_url=canonical_url,
                title=title[:80],
                thumbnail=thumb,
                referer="https://www.tiktok.com/",
                platform="TikTok",
            )
    except Exception:
        pass

    return None


def resolve_douyin_clean(url: str, timeout: float = 8.0) -> Optional[CleanMediaResult]:
    """Resolve Douyin shortlinks and videos to clean unwatermarked stream."""
    canonical_url = follow_redirects(url, timeout=timeout)

    match = re.search(r'video/(\d+)', canonical_url)
    aweme_id = match.group(1) if match else None

    if not aweme_id:
        match_modal = re.search(r'modal_id=(\d+)', canonical_url)
        if match_modal:
            aweme_id = match_modal.group(1)

    if aweme_id:
        try:
            # Query Douyin web item API
            api_url = f"https://www.iesdouyin.com/aweme/v1/web/aweme/detail/?aweme_id={aweme_id}"
            raw = _http_get_text(
                api_url,
                headers={
                    "User-Agent": USER_AGENT_MOBILE,
                    "Referer": "https://www.douyin.com/",
                },
                timeout=timeout,
            )
            if raw:
                data = json.loads(raw)
                item = data.get("aweme_detail", {})
                desc = item.get("desc") or "Douyin Video"
                author = item.get("author", {}).get("nickname")
                full_title = f"{author} - {desc}" if author else desc

                video_obj = item.get("video", {})
                play_list = video_obj.get("play_addr", {}).get("url_list", [])
                if play_list:
                    raw_stream = play_list[0]
                    # Strip Douyin watermark
                    clean_stream = clean_douyin_watermark_url(raw_stream)
                    return CleanMediaResult(
                        direct_url=clean_stream,
                        title=full_title.strip()[:80],
                        thumbnail=video_obj.get("cover", {}).get("url_list", [""])[0],
                        referer="https://www.douyin.com/",
                        platform="Douyin (No-Watermark)",
                    )
        except Exception:
            pass

    return None


def resolve_capcut_clean(url: str, timeout: float = 8.0) -> Optional[CleanMediaResult]:
    """Resolve CapCut video / template links to direct clean MP4."""
    canonical_url = follow_redirects(url, timeout=timeout)
    try:
        html = _http_get_text(
            canonical_url,
            headers={
                "User-Agent": USER_AGENT_DESKTOP,
                "Referer": "https://www.capcut.com/",
            },
            timeout=timeout,
        )
        if html:
            # Look for video URL in JSON state or open graph tags
            og_match = re.search(r'<meta\s+property=["\']og:video["\']\s+content=["\']([^"\']+)["\']', html, re.I)
            if not og_match:
                og_match = re.search(r'<meta\s+content=["\']([^"\']+)["\']\s+property=["\']og:video["\']', html, re.I)

            video_src = og_match.group(1) if og_match else None
            if not video_src:
                json_match = re.search(r'["\']video_url["\']:\s*["\'](https?://[^"\']+)["\']', html)
                if json_match:
                    try:
                        video_src = json.loads(f'"{json_match.group(1)}"')
                    except Exception:
                        video_src = json_match.group(1)

            title_match = re.search(r'<title>([^<]+)</title>', html, re.I)
            title = title_match.group(1).replace("CapCut", "").strip(" -|") if title_match else "CapCut Video"

            if video_src:
                return CleanMediaResult(
                    direct_url=video_src,
                    title=title[:80],
                    referer="https://www.capcut.com/",
                    platform="CapCut (No-Watermark)",
                )
    except Exception:
        pass

    return None


def resolve_no_watermark_media(url: str, timeout: float = 8.0) -> Optional[CleanMediaResult]:
    """Universal dispatcher for no-watermark social and short-form video extraction."""
    if not url:
        return None

    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    for domain, resolver in (("tiktok.com", resolve_tiktok_clean),
                             ("douyin.com", resolve_douyin_clean),
                             ("capcut.com", resolve_capcut_clean)):
        if host == domain or host.endswith("." + domain):
            return resolver(url, timeout=timeout)

    return None
