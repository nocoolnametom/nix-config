#!/usr/bin/env python3
"""
Fetch a YouTube video transcript and output it as structured JSON.

Local override of the bundled hermes-agent youtube-content helper (bundled
version 1.0.0, hermes-agent v0.23.6). Additions over the bundled script:

  * HTTP 429 / rate-limit retries with exponential backoff (--retries, --backoff);
  * auto-caption fallback: when no requested language is available, the
    API is retried once with no language, so auto-generated captions are
    used (reported with the language YouTube actually picked);
  * direct caption fallback: if the transcript API still fails (still
    rate-limited, or the API is the blocked path), fetch the caption track
    straight from the watch page (timedtext XML/JSON3) and parse it;
  * Shorts (youtube.com/shorts/...), embeds, live links, youtu.be and raw
    11-character IDs are all handled by extract_video_id.

Output (JSON):
    {
        "video_id": "...",
        "method": "api" | "direct",
        "language": "en",
        "segments": [{"text": "...", "start": 0.0, "duration": 2.5}, ...],
        "full_text": "complete transcript as plain text",
        "timestamped_text": "00:00 first line\n00:05 second line\n..."
    }

Use the isolated helper interpreter prepared by this skill's setup section.
"""

import argparse
import html as html_module
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree


def extract_video_id(url_or_id: str) -> str:
    """Extract the 11-character video ID from various YouTube URL formats.

    Handles watch?v=, youtu.be, shorts/, embed/, live/ and bare IDs.
    """
    url_or_id = url_or_id.strip()
    # Query-param form first (watch?v=, &v=), then path forms, then bare ID.
    query = re.search(r"[?&]v=([a-zA-Z0-9_-]{11})", url_or_id)
    if query:
        return query.group(1)
    for pattern in (
        r"(?:youtu\.be/|shorts/|embed/|live/)([a-zA-Z0-9_-]{11})",
        r"^([a-zA-Z0-9_-]{11})$",
    ):
        match = re.search(pattern, url_or_id)
        if match:
            return match.group(1)
    return url_or_id


def format_timestamp(seconds: float) -> str:
    """Convert seconds to HH:MM:SS or MM:SS format."""
    total = int(seconds)
    h, remainder = divmod(total, 3600)
    m, s = divmod(remainder, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def is_rate_limited(exc: Exception) -> bool:
    """True for HTTP 429 / quota / block errors from the transcript API."""
    text = f"{type(exc).__name__}: {exc}".lower()
    markers = ("429", "rate limit", "ratelimit", "too many requests",
               "requestblocked", "quota", "blocked")
    return any(marker in text for marker in markers)


def _api_fetch(video_id: str, languages):
    """One fetch attempt through youtube_transcript_api.

    Returns (segments, language). Raises on failure.
    """
    from youtube_transcript_api import YouTubeTranscriptApi

    api = YouTubeTranscriptApi()
    if languages:
        fetched = api.fetch(video_id, languages=languages)
        language = languages[0]
    else:
        # No language: take the first available transcript and report its
        # real language. Older releases expose .language_code on the fetched
        # object; newer ones on .transcript.language.
        fetched = api.fetch(video_id)
        language = (getattr(fetched, "language_code", None)
                    or getattr(getattr(fetched, "transcript", None),
                               "language", None)
                    or None)

    segments = []
    for snippet in fetched:
        # v1.x yields FetchedTranscriptSnippet objects; older versions expose
        # a .snippets list. Accept both so the helper tracks the API.
        if hasattr(snippet, "text") and hasattr(snippet, "start"):
            segments.append({"text": snippet.text,
                             "start": snippet.start,
                             "duration": snippet.duration})
        else:
            for item in getattr(snippet, "snippets", []):
                segments.append({"text": item.text,
                                 "start": item.start,
                                 "duration": item.duration})
    return segments, language


def fetch_via_api(video_id: str, languages, retries: int, backoff: float):
    """Fetch with 429 backoff and a no-language auto-caption fallback.

    Returns (segments, language, last_error).
    """
    # Each requested language, then one final no-language attempt: it
    # selects the first available transcript (auto captions included) and
    # reports the language it actually picked.
    attempts = list(languages or []) + [None]
    last_error = None
    for language in attempts:
        lang_list = [language] if language else None
        for attempt in range(retries + 1):
            try:
                segments, fetched_language = _api_fetch(video_id, lang_list)
                # When no language was requested, trust the API's answer
                # over our own guess.
                return segments, (language if language else fetched_language), None
            except Exception as e:  # noqa: BLE001 - all API errors funnel here
                last_error = e
                if attempt < retries and is_rate_limited(e):
                    delay = backoff * (3 ** attempt)
                    print(f"rate limited ({e}); retry {attempt + 1}/{retries} "
                          f"in {delay:.0f}s", file=sys.stderr)
                    time.sleep(delay)
                    continue
                break
    return None, None, last_error


def _strip_srv3(url: str) -> str:
    """Drop ?fmt=srv3/&fmt=srv3 so the track is served as classic XML.

    srv3's <p t=... d=...> markup is not what _parse_xml_captions expects,
    and upstream youtube-transcript-api strips the parameter the same way.
    Only the fmt parameter is dropped, so the remaining query (with its
    original percent escapes) is preserved verbatim.
    """
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    kept = []
    for param in parts.query.split("&"):
        parsed = urllib.parse.parse_qsl(param, keep_blank_values=True)
        if parsed and parsed[0] == ("fmt", "srv3"):
            continue  # drop fmt=srv3; keep everything else verbatim
        kept.append(param)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path,
         "&".join(kept), parts.fragment))


def _pick_caption_track(watch_page: str, languages):
    """Pick a caption track from a watch page.

    Returns (url, language_code, last_error). Tracks are matched against
    the requested language preference order (first requested, then
    fallback); when nothing matches (or no language was requested) the
    first track is used, in each case with its real languageCode.
    """
    html = urllib.request.urlopen(watch_page, timeout=30).read().decode(
        "utf-8", errors="replace")
    tracks = None
    # Newer watch pages carry the full captionTracks array inline. Locate the
    # opening bracket and let json's decoder read exactly that array, whatever
    # follows it. The JSON is already URL-decoded, so keep the baseUrl as-is;
    # only percent-decoding it would turn %20 into a space urlopen rejects
    # and %26 into a query separator.
    match = re.search(r'"captionTracks"\s*:\s*\[', html)
    if match:
        try:
            tracks, _ = json.JSONDecoder().raw_decode(html[match.end() - 1:])
        except json.JSONDecodeError:
            tracks = None
    if not tracks:
        # Fallback: a raw timedtext link in the page (HTML-escaped, so
        # decode HTML entities rather than URL escapes).
        match = re.search(r'href="([^"]*timedtext[^"]*)"', html)
        if not match:
            return None, None, RuntimeError(
                "no caption track found on the watch page (transcripts "
                "may be disabled)")
        track = {"baseUrl": html_module.unescape(match.group(1))}
        tracks = [track]

    def track_lang(track):
        return track.get("languageCode") or track.get("language") or None

    preferred = [lang for lang in (languages or []) if lang]
    chosen = None
    for wanted in preferred:
        for track in tracks:
            if track_lang(track) == wanted:
                chosen = track
                break
        if chosen:
            break
    if chosen is None:
        chosen = tracks[0]
    url = _strip_srv3(chosen.get("baseUrl", ""))
    return url, track_lang(chosen), None


def _clean_caption_text(raw: str) -> str:
    """Decode leftover HTML entities and drop any residual markup tags."""
    raw = html_module.unescape(raw)
    raw = re.sub(r"<[^>]+>", "", raw)
    return raw.replace("\n", " ").strip()


def _parse_xml_captions(payload: bytes) -> list:
    """Parse timedtext XML (<?xml ...><transcript ...>) into segments.

    Uses a real XML parser, so attribute order doesn't matter and an entry
    without a dur attribute is kept (duration defaults to zero) instead of
    being dropped mid-transcript.
    """
    text = payload.decode("utf-8", errors="replace")
    segments = []
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return segments
    for elem in root.iter("text"):
        start = elem.get("start")
        if start is None:
            continue
        raw = "".join(elem.itertext())
        cleaned = _clean_caption_text(raw)
        if not cleaned:
            continue
        segments.append({"text": cleaned,
                         "start": float(start),
                         "duration": float(elem.get("dur") or 0.0)})
    return segments


def _parse_json3_captions(payload: bytes) -> list:
    """Parse timedtext JSON3 (events format) into segments."""
    try:
        data = json.loads(payload.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return _parse_xml_captions(payload)
    segments = []
    for event in data.get("events", []):
        segs = event.get("segs")
        if not segs:
            continue
        text = "".join(seg.get("utf8", "") for seg in segs)
        text = (text.replace("\n", " ").replace("&#39;", "'")
                  .replace("&quot;", '"').replace("&amp;", "&").strip())
        if not text:
            continue
        segments.append({"text": text,
                         "start": float(event.get("tStartMs", 0)) / 1000.0,
                         "duration": float(event.get("dDurationMs", 0)) / 1000.0})
    return segments


def fetch_direct(video_id: str, languages):
    """Fetch the caption track straight from the watch page (429 fallback).

    Returns (segments, language, last_error).
    """
    watch = f"https://www.youtube.com/watch?v={video_id}&hl=en"
    try:
        url, language, err = _pick_caption_track(watch, languages)
        if not url:
            return None, None, err
        payload = urllib.request.urlopen(url, timeout=30).read()
        if payload.lstrip()[:1] == b"{":
            segments = _parse_json3_captions(payload)
        else:
            segments = _parse_xml_captions(payload)
        if not segments:
            return None, None, RuntimeError("caption track was empty")
        return segments, language, None
    except Exception as e:  # noqa: BLE001
        return None, None, e


def main():
    parser = argparse.ArgumentParser(description="Fetch YouTube transcript as JSON")
    parser.add_argument("url", help="YouTube URL or video ID")
    parser.add_argument("--language", "-l", default=None,
                        help="Comma-separated language codes (e.g. en,tr). Default: auto")
    parser.add_argument("--timestamps", "-t", action="store_true",
                        help="Include timestamped text in output")
    parser.add_argument("--text-only", action="store_true",
                        help="Output plain text instead of JSON")
    parser.add_argument("--retries", type=int, default=3,
                        help="Retry attempts after a rate limit (default 3)")
    parser.add_argument("--backoff", type=float, default=5.0,
                        help="Base delay in seconds; delay = base * 3**attempt "
                             "(default 5 -> 5s, 15s, 45s)")
    args = parser.parse_args()

    video_id = extract_video_id(args.url)
    languages = [l.strip() for l in args.language.split(",")] if args.language else None

    segments, language, api_error = fetch_via_api(
        video_id, languages, args.retries, args.backoff)
    method = "api"

    if segments is None:
        # Fallback: direct caption fetch from the watch page (different code
        # path, not rate-limited like the transcript API).
        print(f"transcript API failed ({api_error}); falling back to "
              "direct caption fetch", file=sys.stderr)
        segments, language, direct_error = fetch_direct(video_id, languages)
        method = "direct"
        if segments is None:
            last = direct_error or api_error
            error_msg = f"{type(last).__name__}: {last}"
            if "disabled" in error_msg.lower():
                print(json.dumps({"error": "Transcripts are disabled for this video."}))
            elif "no transcript" in error_msg.lower() or "no caption track" in error_msg.lower():
                print(json.dumps({"error": "No transcript found. Try specifying a language with --language."}))
            else:
                print(json.dumps({"error": error_msg}))
            sys.exit(1)

    full_text = " ".join(seg["text"] for seg in segments)
    timestamped = "\n".join(
        f"{format_timestamp(seg['start'])} {seg['text']}" for seg in segments
    )

    if args.text_only:
        print(timestamped if args.timestamps else full_text)
        return

    result = {
        "video_id": video_id,
        "method": method,
        "language": language,
        "segment_count": len(segments),
        "duration": format_timestamp(segments[-1]["start"] + segments[-1]["duration"]) if segments else "0:00",
        "full_text": full_text,
    }
    if args.timestamps:
        result["timestamped_text"] = timestamped

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
