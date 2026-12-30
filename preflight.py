"""Read-only diagnostics and local publishing safety checks.

Remote image probes are advisory; a blocked client is not proof Meta cannot fetch.
Only the two reviewed public media hosts are probed. No credentials are forwarded.
"""
from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import re
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests
from PIL import Image, UnidentifiedImageError

from movie_posters import validate_movie_poster

METADATA_PATH = Path(__file__).resolve().parent / "publication_metadata.json"
PROBE_HOSTS = {"images.pexels.com", "pub-3b83b4dbf30a4631a115cbd2336a731d.r2.dev"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PROBE_SECONDS = 45
MAX_ALT_CHARS = 500  # Conservative local editorial limit, not a documented API quota.
ISSUES = {
    "text_empty": "Бичвэр хоосон.",
    "text_too_long": "Бичвэр 500 тэмдэгтээс урт.",
    "too_many_links": "Давтагдаагүй холбоос таваас олон.",
    "image_url_invalid": "Зургийн нийтийн HTTPS холбоос буруу.",
    "movie_poster_required": "Баталгаажуулсан тухайн киноны үндсэн постер шаардлагатай.",
    "alt_text_invalid": "Зургийн тайлбар буруу эсвэл 500 тэмдэгтээс урт.",
    "topic_tag_invalid": "Сэдэв 1–50 тэмдэгттэй, цэг ба & тэмдэггүй байна.",
}


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if isinstance(text, str) else ""


def load_metadata(path=METADATA_PATH, logger=None):
    """Absence/malformed optional metadata never changes ordinary legacy payloads."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("metadata is not an object")
        return data
    except (OSError, ValueError):
        if logger:
            logger.warning("Optional publication_metadata.json уншигдсангүй; нэмэлт талбар хэрэглэхгүй.")
        return {}


def effective_post(post, metadata):
    """Add only explicitly reviewed metadata, bound to the current content.

    Sheet fields (including deliberate blank cells) override the optional file.
    A tag from the file requires an exact caption-hash and media-URL match; alt
    text requires an exact image-URL match. No guessing from captions.
    """
    effective = dict(post)
    extra = metadata.get(str(post.get("id")))
    if not isinstance(extra, dict) or "image_url" not in extra:
        return effective
    if extra["image_url"] != post.get("image_url"):
        return effective
    if "alt_text" not in post and extra.get("alt_text") and post.get("image_url"):
        effective["alt_text"] = extra["alt_text"]
    if ("topic_tag" not in post and extra.get("topic_tag")
            and extra.get("text_sha256") == text_hash(post.get("text"))):
        effective["topic_tag"] = extra["topic_tag"]
    return effective


def parsed_image_url(url):
    if not isinstance(url, str) or any(c.isspace() for c in url):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme.lower() != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.fragment):
            return None
        host = parsed.hostname.rstrip(".")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            if "." not in host or host.endswith((".local", ".localhost", ".internal")):
                return None
        else:
            if not ip.is_global:
                return None
        return parsed
    except ValueError:
        return None


def text_length(text):
    # Meta documents emoji as UTF-8 byte-counted; approximate conservatively
    # for the common emoji ranges without counting Mongolian Cyrillic as bytes.
    return sum(len(c.encode("utf-8")) if (
        0x1F000 <= ord(c) <= 0x1FAFF or 0x2600 <= ord(c) <= 0x27BF
        or ord(c) in (0xFE0F, 0x200D, 0x20E3)
    ) else 1 for c in text)


def content_issue(post, max_chars=500):
    text = post.get("text")
    if not isinstance(text, str) or not text.strip():
        return "text_empty"
    if text_length(text) > max_chars:
        return "text_too_long"
    urls = {s.rstrip(".,;:!?)]}") for s in re.findall(r"(?i)(?:https?://|www\.)[^\s<>]+", text)}
    if len(urls) > 5:
        return "too_many_links"
    url = post.get("image_url")
    if url and parsed_image_url(url) is None:
        return "image_url_invalid"
    try:
        validate_movie_poster(post)
    except RuntimeError:
        return "movie_poster_required"
    alt = post.get("alt_text")
    if alt is not None and alt != "":
        if (not url or not isinstance(alt, str) or not alt.strip()
                or len(alt) > MAX_ALT_CHARS):
            return "alt_text_invalid"
    tag = post.get("topic_tag")
    if tag is not None and tag != "":
        if (not isinstance(tag, str) or not tag.strip() or len(tag) > 50
                or "." in tag or "&" in tag or "\n" in tag or "\r" in tag
                or tag.startswith("#")):
            return "topic_tag_invalid"
    return None


def fingerprint(post, code):
    fields = [post.get(k) for k in ("id", "scheduled_at", "text", "image_url", "alt_text", "topic_tag")]
    return hashlib.sha256(json.dumps([code, *fields], ensure_ascii=False).encode("utf-8")).hexdigest()


def probe_image(url, deadline):
    """Bounded GET+format/size/dimension verification on trusted public hosts only."""
    parsed = parsed_image_url(url)
    if parsed is None or parsed.hostname not in PROBE_HOSTS:
        return {"state": "unverified", "code": "host_not_allowlisted"}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {"state": "unverified", "code": "probe_budget_exhausted"}
    try:
        with requests.get(url, timeout=(min(3, remaining), min(6, remaining)),
                          stream=True, allow_redirects=False) as response:
            status = response.status_code
            if status != 200:
                return {"state": "unverified", "code": f"http_{int(status)}"}
            chunks = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if time.monotonic() >= deadline:
                    return {"state": "unverified", "code": "probe_budget_exhausted"}
                chunks.extend(chunk)
                if len(chunks) > MAX_IMAGE_BYTES:
                    return {"state": "warning", "code": "image_exceeds_8mb"}
        with Image.open(io.BytesIO(chunks)) as image:
            width, height = image.size
            image_format = image.format
            image.verify()
        result = {"width": width, "height": height}
        if image_format not in {"JPEG", "PNG"}:
            return {"state": "warning", "code": "unsupported_image_format", **result}
        if not width or not height or max(width / height, height / width) > 10:
            return {"state": "warning", "code": "aspect_ratio_outside_10_to_1", **result}
        if width * height > 20_000_000:
            return {"state": "warning", "code": "pixel_decode_budget_exceeded", **result}
        if time.monotonic() >= deadline:
            return {"state": "unverified", "code": "probe_budget_exhausted", **result}
        # verify() does not guarantee that every JPEG pixel can be decoded.
        # Re-open safely under an explicit pixel budget before calling it tested.
        with Image.open(io.BytesIO(chunks)) as image:
            image.load()
        return {"state": "verified", "code": "bytes_verified", **result}
    except requests.RequestException:
        return {"state": "unverified", "code": "image_fetch_unverified"}
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return {"state": "warning", "code": "image_decode_unverified"}


def report(queue, current, runtime, hours=48, check_images=False, metadata=None):
    """Return structured results without any local/remote mutation or Threads API."""
    metadata = metadata if metadata is not None else load_metadata(logger=runtime.log)
    rows = []
    seen = set()
    deadline = time.monotonic() + MAX_PROBE_SECONDS
    probes = {}
    for original in queue:
        item_id = original.get("id")
        if type(item_id) is not int or item_id <= 0 or item_id in seen:
            raise RuntimeError("Queue ID давхардсан эсвэл буруу байна.")
        seen.add(item_id)
        if original.get("status") != "pending":
            continue
        scheduled = runtime.parse_local(original["scheduled_at"])
        if not current - timedelta(minutes=runtime.LATE_GRACE_MIN) <= scheduled <= current + timedelta(hours=hours):
            continue
        post = effective_post(original, metadata)
        code = content_issue(post, runtime.MAX_CHARS)
        issues = [{"code": code, "severity": "error"}] if code else []
        url = post.get("image_url")
        if url and not post.get("alt_text"):
            issues.append({"code": "alt_text_missing", "severity": "info"})
        result = {"id": item_id, "scheduled_at": original["scheduled_at"],
                  "status": original["status"], "issues": issues,
                  "has_alt_text": bool(post.get("alt_text")), "has_topic_tag": bool(post.get("topic_tag"))}
        if url and check_images and parsed_image_url(url):
            if url not in probes:
                probes[url] = probe_image(url, deadline)
            image = probes[url]
            result["image_probe"] = image
            if image["state"] != "verified":
                issues.append({"code": image["code"], "severity": "warning"})
        rows.append(result)
    rows.sort(key=lambda x: x["scheduled_at"])
    return {
        "checked_at": current.isoformat(), "hours": hours,
        "summary": {
            "checked_posts": len(rows),
            "blocked_posts": sum(any(i["severity"] == "error" for i in r["issues"]) for r in rows),
            "image_warnings": sum(any(i["severity"] == "warning" for i in r["issues"]) for r in rows),
            "missing_alt": sum(any(i["code"] == "alt_text_missing" for i in r["issues"]) for r in rows),
            "verified_images": sum(r.get("image_probe", {}).get("state") == "verified" for r in rows),
        },
        "posts": rows,
    }
