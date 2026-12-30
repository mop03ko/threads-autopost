"""Read-only delivery, editorial quality and optional Threads Insights reports.

Production queue is never modified. Writes are opt-in and restricted to our
own marked dashboard tab. Insights observations are dated, not backfilled.
"""
from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
from statistics import median
import sys
import unicodedata
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

UB = ZoneInfo("Asia/Ulaanbaatar")
DASHBOARD_TITLE = "Threads Dashboard"
DASHBOARD_MARKER = "threads-autopost/dashboard/v1"
OBS_MARKER = "threads-autopost/insights/v1"
METRICS = ("views", "likes", "replies", "reposts", "quotes", "shares")
KNOWN_STATES = ("posted", "failed", "skipped", "needs_review", "processing", "pending", "hold")
PREFLIGHT_CODES = {"text_empty", "text_too_long", "too_many_links", "image_url_invalid",
                   "movie_poster_required", "alt_text_invalid", "topic_tag_invalid",
                   "alt_text_missing", "host_not_allowlisted", "probe_budget_exhausted",
                   "image_exceeds_8mb", "unsupported_image_format", "aspect_ratio_outside_10_to_1",
                   "bytes_verified", "image_fetch_unverified", "image_decode_unverified"}
ERROR_PHASES = {"claimed", "container_created", "publishing", "published", "preflight",
                "sync", "validation", "media_validation", "container_create", "container_status",
                "publish", "publish_checkpoint", "reconciliation", "schedule", "authorization"}
ERROR_CODES = {"network", "non_json", "unexpected_response", "meta_api", "container_timeout",
               "unexpected_published", "container_error", "container_expired", "unexpected_failure",
               "abandoned_claim", "late_grace_exceeded", "auth_blocked"}
GRAPH = "https://graph.threads.net/v1.0"
MAX_DASHBOARD_ROWS = 12000
MAX_DASHBOARD_COLS = 16
MAX_INSIGHTS_REQUESTS = 30
INSIGHTS_WINDOW_DAYS = 90
SOURCE = "Queue төлөв; Threads дээрх дүрслэл/орших эсэхийг тусад нь баталгаажуулна."
REPORT_SECTIONS = {
    "posted": "Нийтлэгдсэн",
    "failed": "Алдаатай",
    "skipped": "Алгассан",
    "needs_review": "Нягтлах шаардлагатай",
    "processing": "Нийтэлж буй",
    "pending": "Хүлээгдэж буй",
    "hold": "Түр зогсоосон",
    "unknown": "Үл танигдсан төлөв",
}
STATUS_LABEL = {
    "confirmed": "ID, цаг бүртгэгдсэн",
    "overdue": "90 минутаас хэтэрсэн pending",
    "within_grace": "90 минутын дотор pending",
}


def stamp(value):
    """The queue stores Ulaanbaatar-local minute strings; accept offsets too."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        val = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return val.replace(tzinfo=UB) if val.tzinfo is None else val.astimezone(UB)
    except ValueError:
        return None


def iso(value):
    return value.astimezone(UB).isoformat(timespec="seconds")


def valid_threads_id(value):
    # Meta IDs are opaque decimal strings. Preserve precision in Sheets.
    return isinstance(value, (str, int)) and not isinstance(value, bool) and bool(re.fullmatch(r"[0-9]{1,40}", str(value)))


def normalize(text):
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return " ".join(re.findall(r"[^\W_]+", value, flags=re.UNICODE))


def short_text(text, limit=120):
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit-1] + "…"


def media_host(url):
    if not url:
        return "Текст"
    try:
        host = urlsplit(url).hostname
        return host or "Буруу URL"
    except (ValueError, TypeError):
        return "Буруу URL"


def read_queue(path):
    with open(path, encoding="utf-8") as file:
        queue = json.load(file)
    if not isinstance(queue, list) or any(
        not isinstance(post, dict) or type(post.get("id")) is not int or post["id"] <= 0
        for post in queue
    ):
        raise ValueError("Queue нь эерэг бүхэл ID бүхий мөрийн жагсаалт байх ёстой.")
    if len({post["id"] for post in queue}) != len(queue):
        raise ValueError("Queue ID давхардсан; тайлан гаргаж болохгүй.")
    return queue


def numeric_code(value):
    if type(value) is int and 0 <= value <= 999999999:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value):
        return value
    return None


def safe_preflight_code(value):
    return value if isinstance(value, str) and (
        value in PREFLIGHT_CODES or re.fullmatch(r"http_[0-9]{3}", value)
    ) else None


def safe_error(post):
    raw_phase = post.get("error_phase") or post.get("publication_phase")
    phase = raw_phase if isinstance(raw_phase, str) and raw_phase in ERROR_PHASES else None
    raw_code = post.get("error_code")
    code = raw_code if isinstance(raw_code, str) and raw_code in ERROR_CODES else numeric_code(raw_code)
    http, meta, subcode = (numeric_code(post.get(k)) for k in (
        "error_http_status", "error_meta_code", "error_meta_subcode"))
    return ":".join(x for x in (phase, code, "http_"+http if http else None,
                                "meta_"+meta if meta else None, "sub_"+subcode if subcode else None) if x)


def issue_key(post, current, grace):
    state = post.get("status")
    due = stamp(post.get("scheduled_at"))
    posted = stamp(post.get("posted_at"))
    if due is None:
        return "invalid_scheduled_at"
    if state == "posted" and (not posted or not valid_threads_id(post.get("threads_id"))):
        return "posted_missing_id_or_time"
    if state == "posted" and posted > current:
        return "posted_time_in_future"
    if state == "pending" and due <= current - timedelta(minutes=grace):
        return "pending_overdue"
    if state in ("failed", "needs_review", "skipped"):
        return ":".join(x for x in (state, safe_error(post)) if x)
    if state == "pending" and safe_preflight_code(post.get("preflight_issue")):
        return "recorded_preflight:" + safe_preflight_code(post["preflight_issue"])
    if state not in KNOWN_STATES:
        return "unknown_status"
    if state == "processing":
        attempted = stamp(post.get("attempted_at") or post.get("processing_at"))
        if not attempted or current - attempted > timedelta(minutes=20):
            return "processing_needs_review"
    return None


def detail(post, current, grace=90):
    due, posted = stamp(post.get("scheduled_at")), stamp(post.get("posted_at"))
    state = post.get("status") if post.get("status") in KNOWN_STATES else "unknown"
    confirmed = state == "posted" and posted is not None and posted <= current and valid_threads_id(post.get("threads_id"))
    delay = round((posted - due).total_seconds() / 60, 1) if confirmed and due else None
    return {
        "id": post["id"],
        "planned_at": iso(due) if due else None,
        "status": state,
        "confirmed": confirmed,
        "threads_id": str(post["threads_id"]) if valid_threads_id(post.get("threads_id")) else None,
        "posted_at": iso(posted) if posted else None,
        "delay_minutes": delay,
        "image_host": media_host(post.get("image_url")),
        "issue": issue_key(post, current, grace),
        "recorded_preflight": safe_preflight_code(post.get("preflight_issue")),
        "recorded_preflight_alert_at": iso(stamp(post["preflight_alerted_at"])) if stamp(post.get("preflight_alerted_at")) else None,
        "error_classification": safe_error(post),
        "metadata_sent": [field for field in ("topic_tag", "alt_text") if field in post.get("metadata_sent", [])] if isinstance(post.get("metadata_sent"), list) else [],
        "caption": short_text(post.get("text")),
    }


def percentile90(numbers):
    if not numbers:
        return None
    values = sorted(numbers)
    # Nearest-rank percentile (n can be small).
    return values[max(0, math.ceil(len(values) * .9) - 1)]


def cohort(rows):
    """Intended denominator = due queue rows, including holds; eligible excludes holds."""
    c = Counter(r["status"] for r in rows)
    confirmed = [r for r in rows if r["confirmed"]]
    delayed = [r["delay_minutes"] for r in confirmed if r["delay_minutes"] is not None]
    counts = dict((s, c[s]) for s in (*KNOWN_STATES, "unknown"))
    counts["pending_overdue"] = sum(r["issue"] == "pending_overdue" for r in rows)
    eligible = len(rows) - c["hold"]
    return {
        "intended": len(rows), "eligible_excluding_holds": eligible, **counts,
        "confirmed": len(confirmed),
        "delivery_pct": round(100 * len(confirmed) / len(rows), 2) if rows else None,
        "eligible_delivery_pct": round(100 * len(confirmed) / eligible, 2) if eligible else None,
        "delay_samples": len(delayed),
        "delay_median_min": median(delayed) if delayed else None,
        "delay_p90_min": percentile90(delayed),
        "early": sum(n < 0 for n in delayed),
        "within_5min": sum(0 <= n <= 5 for n in delayed),
        "within_15min": sum(0 <= n <= 15 for n in delayed),
        "within_90min": sum(0 <= n <= 90 for n in delayed),
        "late_over_90min": sum(n > 90 for n in delayed),
    }


def grouped_issues(rows):
    groups = defaultdict(set)
    for row in rows:
        if row["issue"]:
            groups[row["issue"]].add(row["id"])
    return [{"issue": key, "count": len(ids), "ids": sorted(ids)}
            for key, ids in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))]


def first_last_sentences(text):
    # Newlines separate paragraphs; punctuation permits Mongolian and common
    # Latin sentence boundaries. Ignore tiny fragments.
    segments = [normalize(s) for s in re.split(r"(?<=[.!?…])\s+|\n+", str(text or ""))]
    segments = [s for s in segments if len(s.split()) >= 3]
    if not segments:
        return "", ""
    return segments[0], segments[-1]


def topic_hint(post):
    """Only explicit topic/term hints, never claim semantic AI classification."""
    # A topic tag is often a broad series label, not a duplicate subject.
    text = str(post.get("text") or "")
    # A lead technical term in parentheses is the editorial convention.
    # Require a Latin token and keep only early text, not an incidental example.
    for match in re.finditer(r"\(([^()\n]{3,55})\)", text[:190]):
        term = match.group(1)
        if re.search(r"[a-zA-Z]{2,}", term):
            return normalize(term)
    line = text.split("\n", 1)[0]
    # Headings featuring a colon (movie titles etc.) are explicit topic hints.
    if ":" in line and len(line.split()) <= 13:
        return normalize(line)
    return ""


CASE_MARKERS = re.compile(
    r"(?:\bби\b|\bбид\b|\bминий\b|\bманай\b|\bнадад\b|\bбидний\b|\bөөрийн\b)"
    r"[^.!?\n]{0,180}(?:хийсэн|хэрэгжүүлсэн|туршсан|ажилласан|бүтээсэн|хийж байсан|"
    r"судалсан|авч байсан|хэрэглэгчтэй|гүйцэтгэсэн|захиалагч|"
    r"нэмэгдсэн|буурсан|сурсан|анзаарсан|хэмжсэн|үзсэн)",
    flags=re.I,
)


def review_quality(queue, current):
    pending = [p for p in queue if p.get("status") == "pending"
               and stamp(p.get("scheduled_at")) is not None
               and stamp(p.get("scheduled_at")) > current]
    topics, captions, openings, closings, literal_captions = (defaultdict(set) for _ in range(5))
    cases, missing_text = [], []
    for p in pending:
        text = str(p.get("text") or "")
        key = normalize(text)
        if not key:
            missing_text.append(p["id"])
        else:
            captions[key].add(p["id"])
            literal_captions[text].add(p["id"])
        first, last = first_last_sentences(text)
        if first:
            openings[first].add(p["id"])
        if last:
            closings[last].add(p["id"])
        topic = topic_hint(p)
        if topic:
            topics[topic].add(p["id"])
        if CASE_MARKERS.search(text):
            cases.append(p["id"])

    groups = []
    for kind, mapping, minimum in [
        ("caption", captions, 2), ("opening", openings, 3),
        ("closing", closings, 3), ("topic", topics, 3)
    ]:
        for key, ids in mapping.items():
            if len(ids) >= minimum:
                groups.append({"kind": kind, "label": short_text(key, 100), "count": len(ids),
                               "ids": sorted(ids)})
    groups.sort(key=lambda r: (-r["count"], r["kind"], r["label"]))
    return {
        "pending_future": len(pending),
        "duplicate_caption_posts": len({i for r in groups if r["kind"] == "caption" for i in r["ids"]}),
        "literal_duplicate_caption_posts": len({i for ids in literal_captions.values() if len(ids)>1 for i in ids}),
        "repeated_opening_posts": len({i for r in groups if r["kind"] == "opening" for i in r["ids"]}),
        "repeated_closing_posts": len({i for r in groups if r["kind"] == "closing" for i in r["ids"]}),
        "repeated_topic_hint_posts": len({i for r in groups if r["kind"] == "topic" for i in r["ids"]}),
        "groups": groups,
        "real_case_review_ids": sorted(cases),
        "missing_caption_ids": sorted(missing_text),
        "note": "Давталтыг үгийн тэмдэгтээр ойролцоолно (том/жижиг үсэг, зай, цэг тэмдэг үл тооцно); ижил утга гэсэн үг биш. Бодит кейсийн баримт, зөвшөөрлийг хүн нягтална. Эх бичвэр өөрчлөхгүй.",
    }


def valid_tag(value):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 50
            and not any(c in value for c in (".", "&", "\n", "\r"))
            and not value.startswith("#"))


def valid_alt(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 500


def metadata_coverage(queue, by_id, now):
    future = [p for p in queue if p.get("status") == "pending"
              and stamp(p.get("scheduled_at")) and stamp(p["scheduled_at"]) > now]
    n_images = sum(bool(p.get("image_url")) for p in future)
    topic_count = alt_count = stale = 0
    tags = Counter()
    for p in future:
        extra = by_id.get(str(p["id"]))
        text = p.get("text")
        thash = hashlib.sha256(text.encode("utf-8")).hexdigest() if isinstance(text, str) else None
        media_match = isinstance(extra, dict) and "image_url" in extra and extra["image_url"] == p.get("image_url")
        caption_match = media_match and extra.get("text_sha256") == thash
        if isinstance(extra, dict) and (not media_match or not caption_match):
            stale += 1
        tag = p.get("topic_tag") if "topic_tag" in p else (extra.get("topic_tag") if caption_match else None)
        alt = p.get("alt_text") if "alt_text" in p else (extra.get("alt_text") if media_match else None)
        if valid_tag(tag):
            tags[tag.strip()] += 1
            topic_count += 1
        if p.get("image_url") and valid_alt(alt):
            alt_count += 1
    published = [p for p in queue if p.get("status") == "posted"]
    evidence = [p for p in published if isinstance(p.get("metadata_sent"), list)]
    return {"future_pending": len(future), "future_images": n_images,
            "configured_topic_tags": topic_count, "configured_alt_images": alt_count,
            "missing_alt_images": n_images-alt_count,
            "potential_stale_sidecar_binding": stale, "configured_tags": dict(tags),
            "posted_with_metadata_evidence": len(evidence),
            "posted_requested_topic_tag_sent": sum("topic_tag" in p["metadata_sent"] for p in evidence),
            "posted_requested_alt_text_sent": sum("alt_text" in p["metadata_sent"] for p in evidence),
            "posted_metadata_fallback_count": sum(p.get("metadata_fallback_code") == "optional_metadata_rejected" for p in evidence),
            "note": "Тохируулсан tag/alt нь нийтлэгдсэн гэсэн үг биш. Хүлээн авсан хүсэлтэд илгээсэн талбар бодитоор харагдсаныг батлахгүй."}


def sanitize_preflight(data, now):
    """Do not embed arbitrary report strings or raw provider exceptions."""
    if not isinstance(data, dict):
        return {"state": "not_requested", "posts": []}
    timestamp = stamp(data.get("checked_at"))
    raw = data.get("posts")
    if not timestamp or timestamp > now + timedelta(minutes=1) or not isinstance(raw, list):
        return {"state": "invalid", "posts": []}
    rows = []
    seen = set()
    for row in raw[:1000]:
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen:
            continue
        seen.add(row["id"])
        when = stamp(row.get("scheduled_at"))
        if when is None:
            continue
        issues = []
        if isinstance(row.get("issues"), list):
            for detail in row["issues"]:
                if not isinstance(detail, dict):
                    continue
                code = safe_preflight_code(detail.get("code"))
                severity = detail.get("severity")
                if code and severity in ("error", "warning", "info"):
                    issues.append({"code": code, "severity": severity})
        image = row.get("image_probe")
        probe = image.get("state") if isinstance(image, dict) else None
        rows.append({"id": row["id"], "scheduled_at": iso(when), "issues": issues,
                     "image_probe": probe if probe in ("verified", "unverified", "warning") else None,
                     "has_alt_text": row.get("has_alt_text") is True,
                     "has_topic_tag": row.get("has_topic_tag") is True})
    return {"state": "checked" if now - timestamp <= timedelta(hours=1) else "stale",
            "checked_at": iso(timestamp), "posts": rows, "checked_posts": len(rows),
            "blocked_posts": sum(any(i["severity"] == "error" for i in row["issues"]) for row in rows),
            "image_warning_posts": sum(any(i["severity"] == "warning" for i in row["issues"]) for row in rows),
            "verified_images": sum(row["image_probe"] == "verified" for row in rows),
            "missing_alt": sum(any(i["code"] == "alt_text_missing" for i in row["issues"]) for row in rows)}


def parse_metrics(response):
    output = dict.fromkeys(METRICS)
    if not isinstance(response, dict) or not isinstance(response.get("data"), list):
        return output
    for item in response["data"]:
        if not isinstance(item, dict) or item.get("name") not in output or item.get("period") != "lifetime":
            continue
        values = item.get("values")
        if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
            continue
        value = values[0].get("value")
        if type(value) is int and value >= 0:
            output[item["name"]] = value
    return output


def clean_observations(rows, current):
    observations = {}
    cutoff = current - timedelta(days=INSIGHTS_WINDOW_DAYS)
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int or not valid_threads_id(row.get("threads_id")):
            continue
        observed, posted = stamp(row.get("observed_at")), stamp(row.get("posted_at"))
        if not observed or not posted or not cutoff <= observed <= current or posted > observed:
            continue
        values = row.get("metrics")
        if not isinstance(values, dict):
            continue
        values = {key: values[key] if type(values.get(key)) is int and values[key] >= 0 else None for key in METRICS}
        # Deduplicate exact (Threads ID, timestamp). Values missing ≠ zero.
        clean = {"id": row["id"], "threads_id": str(row["threads_id"]), "posted_at": iso(posted),
                 "observed_at": iso(observed), "age_hours": round((observed-posted).total_seconds()/3600, 3),
                 "metrics": values}
        key = (clean["threads_id"], clean["observed_at"])
        previous = observations.get(key)
        if previous is None or sum(v is not None for v in values.values()) > sum(v is not None for v in previous["metrics"].values()):
            observations[key] = clean
    return sorted(observations.values(), key=lambda r: (r["observed_at"], r["threads_id"]))


def insights_candidates(queue, observations, now, target_age, tolerance):
    minimum, maximum = target_age - tolerance, target_age + tolerance
    # Don't burn repeated requests for a post once any metrics were captured
    # in the target band. Missing columns remain missing, not fabricated.
    seen = {r["threads_id"] for r in observations
            if minimum <= r["age_hours"] <= maximum and any(v is not None for v in r["metrics"].values())}
    candidates = []
    for p in queue:
        posted = stamp(p.get("posted_at"))
        if p.get("status") != "posted" or posted is None or not valid_threads_id(p.get("threads_id")):
            continue
        tid = str(p["threads_id"])
        age = (now - posted).total_seconds() / 3600
        if tid not in seen and minimum <= age <= maximum:
            candidates.append((age, p))
    # Oldest eligible first; dedup IDs even for corrupted duplicate thread ids.
    candidates.sort(key=lambda tup: (-tup[0], tup[1]["id"]))
    unique = []
    for _, p in candidates:
        tid = str(p["threads_id"])
        if tid not in seen:
            seen.add(tid)
            unique.append(p)
    return unique


def collect_insights(queue, observations, now, target_age, tolerance, token, session, *,
                     request_limit=MAX_INSIGHTS_REQUESTS, clock=None):
    """Only optional GET requests to Meta's fixed media insights endpoint."""
    clock = clock or (lambda: datetime.now(UB))
    candidates = insights_candidates(queue, observations, now, target_age, tolerance)
    report = {"state": "no_eligible_posts", "eligible": len(candidates), "requested": 0, "captured": 0,
              "errors": {}}
    if not token:
        report["state"] = "token_unavailable"
        return observations, report
    errors = Counter()
    result = list(observations)
    for p in candidates[:min(request_limit, MAX_INSIGHTS_REQUESTS)]:
        report["requested"] += 1
        try:
            response = session.get(
                f"{GRAPH}/{p['threads_id']}/insights",
                params={"metric": ",".join(METRICS)},
                headers={"Authorization": f"Bearer {token}"},
                timeout=(5, 15),
                allow_redirects=False,
            )
            status = response.status_code
            if status != 200:
                # Meta permission failures may be HTTP 400; only inspect small
                # numeric codes, never include response bodies or token URLs.
                try:
                    data = response.json()
                    err = data.get("error") if isinstance(data, dict) else None
                    code = err.get("code") if isinstance(err, dict) else None
                except (ValueError, TypeError):
                    code = None
                if status in (401, 403) or code in (10, 190, 200):
                    errors["permission_or_token_unavailable"] += 1
                    break
                if status == 429 or code in (4, 17, 32, 613):
                    errors["rate_limited"] += 1
                    break
                errors[f"http_{status}"] += 1
                continue
            metrics = parse_metrics(response.json())
        except Exception:
            # Reporting must never log provider exceptions (may include secrets).
            errors["network_or_invalid_response"] += 1
            # Stop on outage rather than creating a storm of identical requests.
            break
        if all(v is None for v in metrics.values()):
            errors["metrics_unavailable"] += 1
            continue
        observed = clock().astimezone(UB)
        posted = stamp(p["posted_at"])
        result.append({"id": p["id"], "threads_id": str(p["threads_id"]), "posted_at": iso(posted),
                       "observed_at": iso(observed), "metrics": metrics})
        report["captured"] += 1
    report["errors"] = dict(errors)
    if report["requested"]:
        report["state"] = "captured" if report["captured"] else "unavailable"
        if errors and report["captured"]:
            report["state"] = "partial"
    return clean_observations(result, max(now, clock().astimezone(UB))), report


def compare_insights(queue, observations, target_age=24, tolerance=1):
    """Directional age-window summaries; no attribution claim, no missing-as-zero."""
    queue_by_id = {p["id"]: p for p in queue}
    best = {}
    for row in observations:
        p = queue_by_id.get(row["id"])
        if not p or p.get("status") != "posted" or str(p.get("threads_id")) != row["threads_id"]:
            continue
        if abs(row["age_hours"] - target_age) > tolerance:
            continue
        k = row["threads_id"]
        if k not in best or abs(row["age_hours"] - target_age) < abs(best[k]["age_hours"] - target_age):
            best[k] = row
    groups, topics = defaultdict(list), defaultdict(list)
    for r in best.values():
        p = queue_by_id[r["id"]]
        planned = stamp(p.get("scheduled_at"))
        if planned is None:
            continue
        host = media_host(p.get("image_url"))
        week = (planned.date() - timedelta(days=planned.weekday())).isoformat()
        groups[(week, planned.strftime("%H:%M"), host)].append(r)
        # A sent topic label is known; otherwise a caption-derived term is only
        # an editorial subject hint and kept separately.
        if isinstance(p.get("metadata_sent"), list) and "topic_tag" in p["metadata_sent"] and valid_tag(p.get("topic_tag")):
            topic = "Tag: " + p["topic_tag"].strip()
        else:
            hint = topic_hint(p)
            topic = "Нэр томьёо: " + hint if hint else "Ангилаагүй"
        topics[(week, topic, host)].append(r)

    def summarise(rows):
        metrics = {}
        for key in METRICS:
            numbers = [r["metrics"][key] for r in rows if r["metrics"][key] is not None]
            metrics[key] = {"n": len(numbers), "mean": round(sum(numbers)/len(numbers), 2) if numbers else None}
        components = ("likes", "replies", "reposts", "quotes", "shares")
        interactions = [sum(r["metrics"][m] for m in components) for r in rows
                        if all(r["metrics"][m] is not None for m in components)]
        return {"observations": len(rows), "age_min": min(r["age_hours"] for r in rows),
                "age_max": max(r["age_hours"] for r in rows), "metrics": metrics,
                "complete_interaction_n": len(interactions),
                "complete_interaction_mean": round(sum(interactions)/len(interactions), 2) if interactions else None}

    out = [{"week_start": week, "slot": slot, "host": host, **summarise(rows)}
           for (week, slot, host), rows in sorted(groups.items())]
    by_topic = [{"week_start": week, "topic": topic, "host": host, **summarise(rows)}
                for (week, topic, host), rows in sorted(topics.items())]
    # Explicit post-level observations retain scheduled weekday and exact time
    # for pairing, rather than inferring Monday–Sunday matches from averages.
    matched_slots = [{"id": r["id"], "week_start": (stamp(queue_by_id[r["id"]]["scheduled_at"]).date() - timedelta(
                        days=stamp(queue_by_id[r["id"]]["scheduled_at"]).weekday())).isoformat(),
                     "weekday": stamp(queue_by_id[r["id"]]["scheduled_at"]).isoweekday(),
                     "slot": stamp(queue_by_id[r["id"]]["scheduled_at"]).strftime("%H:%M"),
                     "host": media_host(queue_by_id[r["id"]].get("image_url")),
                     "age_hours": r["age_hours"], "metrics": r["metrics"]}
                    for r in best.values() if stamp(queue_by_id[r["id"]].get("scheduled_at"))]
    return {"age_band_hours": [target_age-tolerance, target_age+tolerance], "groups": out,
            "by_topic": by_topic, "matched_slots": sorted(matched_slots, key=lambda r: (r["week_start"],r["weekday"],r["slot"])),
            "comparable_n": len(best),
            "note": "Зөвхөн ижил насны цонх: lifetime ажиглалт; хугацаа/сэдэв/host ялгаатай тул шалтгаан-хамаарал нотлохгүй."}


def make_report(queue, now, *, lookback_days=28, grace=90, upcoming_hours=48,
                observations=(), insight_state=None, target_age=24, tolerance=1, provenance=None,
                metadata=None, preflight=None):
    since = now - timedelta(days=lookback_days)
    recent, upcoming, invalid = [], [], []
    for post in queue:
        d = stamp(post.get("scheduled_at"))
        row = detail(post, now, grace)
        if d is None:
            invalid.append(row)
        elif since <= d <= now:
            recent.append(row)
        elif now < d <= now + timedelta(hours=upcoming_hours):
            upcoming.append(row)
    recent.sort(key=lambda row: (row["planned_at"], row["id"]))
    upcoming.sort(key=lambda row: (row["planned_at"], row["id"]))
    # Daily rows use the intended local scheduled date, not posted date.
    days, slots = defaultdict(list), defaultdict(list)
    for row in recent:
        date_time = stamp(row["planned_at"])
        days[date_time.strftime("%Y-%m-%d")].append(row)
        slots[(date_time.strftime("%H:%M"), row["image_host"])].append(row)
    return {
        "as_of": iso(now), "source": SOURCE, "provenance": provenance,
        "lookback_start": iso(since), "lookback_days": lookback_days, "grace_minutes": grace,
        "queue_count": len(queue), "totals": cohort(recent),
        "by_day": [{"date": key, **cohort(rows)} for key, rows in sorted(days.items())],
        "by_slot_media": [{"slot": key[0], "host": key[1], **cohort(rows)} for key, rows in sorted(slots.items())],
        "issues": grouped_issues(recent + invalid),
        "upcoming_recorded_issues": grouped_issues(upcoming),
        "preflight": sanitize_preflight(preflight, now),
        "metadata_coverage": metadata_coverage(queue, metadata or {}, now),
        "detail": recent + invalid, "upcoming": upcoming,
        "quality": review_quality(queue, now),
        "insights_state": insight_state or {"state": "not_requested"},
        "insights": compare_insights(queue, observations, target_age, tolerance),
        "observations": list(observations),
    }


def csv_safe(value):
    # CSV can be opened in Excel; guard text that may be interpreted as a formula.
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def dashboard_rows(report):
    t, q = report["totals"], report["quality"]
    rows = [
        [DASHBOARD_MARKER, "Threads автомат нийтлэлийн хяналт"],
        ["Шалгасан цаг (УБ)", report["as_of"], "Эхэлсэн цонх", report["lookback_start"]],
        ["Эх сурвалж", report["source"], "Queue SHA-256", report.get("provenance")],
        ["Тайлбар", "Төлөвлөсөн хугацаа болсон бүх мөр denominator-д орно; hold-ыг тусад нь харуулна."],
        ["Төлөвлөсөн", t["intended"], "Баталгаажсан ID + цаг", t["confirmed"], "Нийтлэлт %", t["delivery_pct"]],
        ["Hold-аас бусад", t["eligible_excluding_holds"], "Нийтлэлт % (hold хассан)", t["eligible_delivery_pct"]],
        ["Нийтлэгдсэн төлөв", t["posted"], "Алдаа", t["failed"], "Алгассан", t["skipped"],
         "Нягтлах", t["needs_review"], "Processing", t["processing"]],
        ["Pending", t["pending"], "90 минутаас хэтэрсэн pending", t["pending_overdue"],
         "Hold", t["hold"], "Үл танигдсан", t["unknown"]],
        ["Хоцролтын медиан (мин)", t["delay_median_min"], "P90 (мин)", t["delay_p90_min"], "Түүвэр", t["delay_samples"]],
        ["5 мин дотор", t["within_5min"], "15 мин дотор", t["within_15min"], "90 мин дотор",
         t["within_90min"], "90 мин давсан", t["late_over_90min"], "Түрүүлсэн", t["early"]],
        ["Өдөр тус бүр (товлосон УБ огноогоор)"],
        ["Огноо", "Төлөвлөсөн", "ID+цаг", "Нийтлэлт %", "Алдаа", "Алгассан", "Нягтлах", "Pending", "Hold", "Медиан мин"],
    ]
    for row in report["by_day"]:
        rows.append([row["date"], row["intended"], row["confirmed"], row["delivery_pct"], row["failed"],
                     row["skipped"], row["needs_review"], row["pending"], row["hold"], row["delay_median_min"]])
    rows += [["Цаг/зургийн host"], ["Цаг", "Зургийн эх", "Төлөвлөсөн", "ID+цаг", "Нийтлэлт %", "Медиан (мин)"]]
    for row in report["by_slot_media"]:
        rows.append([row["slot"], row["host"], row["intended"], row["confirmed"], row["delivery_pct"], row["delay_median_min"]])
    rows += [["Алдааны нэгтгэл (давхар ID-гүй)"], ["Алдааны код", "Постын тоо", "Жишээ ID"]]
    for issue in report["issues"]:
        rows.append([issue["issue"], issue["count"], ", ".join(map(str, issue["ids"][:40]))])
    pre = report["preflight"]
    rows += [["48 цагийн урьдчилсан шалгалт", pre["state"], pre.get("checked_at")],
             ["Шалгасан", pre.get("checked_posts"), "Блоклосон", pre.get("blocked_posts"),
              "Зургийн анхааруулга", pre.get("image_warning_posts"), "Байт шалгасан зураг", pre.get("verified_images"),
              "Alt байхгүй", pre.get("missing_alt")],
             ["Тайлбар", "Зураг fetch unverified нь Meta зураг татаж чадахгүй гэсэн нотолгоо биш. Alt байхгүй нь зөвлөгөө."],
             ["ID", "Товлосон", "Алдаа/анхааруулга", "Зургийн шалгалт", "Alt тохируулсан", "Tag тохируулсан"]]
    for item in pre["posts"]:
        rows.append([item["id"], item["scheduled_at"],
                     ", ".join(i["severity"]+":"+i["code"] for i in item["issues"]), item["image_probe"],
                     item["has_alt_text"], item["has_topic_tag"]])
    coverage = report["metadata_coverage"]
    rows += [["Сэдэв, зургийн тайлбар (тохируулсан)", coverage["note"]],
             ["Ирээдүйн pending", coverage["future_pending"], "Tag тохируулсан", coverage["configured_topic_tags"],
              "Зурагтай", coverage["future_images"], "Alt тохируулсан", coverage["configured_alt_images"],
              "Alt дутуу", coverage["missing_alt_images"]],
             ["Sidecar өөр байж болох мөр", coverage["potential_stale_sidecar_binding"]],
             ["Meta талбарын илгээсэн бүртгэлтэй нийтлэл", coverage["posted_with_metadata_evidence"],
              "Tag", coverage["posted_requested_topic_tag_sent"], "Alt", coverage["posted_requested_alt_text_sent"],
              "Нэмэлт талбаргүй fallback", coverage["posted_metadata_fallback_count"]],
             ["Тохируулсан цуврал", "Постын тоо"]]
    rows.extend([[name, count] for name, count in sorted(coverage["configured_tags"].items())])
    headers = ["ID", "Товлосон", "Төлөв", "Threads ID", "Нийтэлсэн цаг", "Хоцролт (мин)", "Зургийн эх", "Алдааны код", "Бичвэрийн эхлэл",
               "Бүртгэгдсэн preflight", "Мэдэгдсэн цаг", "Алдааны ангилал", "Илгээсэн Meta талбар"]
    def detail_cells(row):
        return [row["id"], row["planned_at"], REPORT_SECTIONS[row["status"]], row["threads_id"], row["posted_at"],
                row["delay_minutes"], row["image_host"], row["issue"], row["caption"], row["recorded_preflight"],
                row["recorded_preflight_alert_at"], row["error_classification"], ", ".join(row["metadata_sent"])]

    rows += [["Дараагийн 48 цаг"], headers]
    for row in report["upcoming"]:
        rows.append(detail_cells(row))
    rows += [["Тайлангийн цонхны дэлгэрэнгүй"], headers]
    for row in report["detail"]:
        rows.append(detail_cells(row))
    rows += [
        ["Ирээдүйн бичвэрийн чанарын шинжилгээ", q["pending_future"]],
        ["Ижил утга биш, нормчлосон давталт", q["duplicate_caption_posts"], "Бүтнээр ижил", q["literal_duplicate_caption_posts"], "Ижил эхлэл (3+)", q["repeated_opening_posts"],
         "Ижил төгсгөл (3+)", q["repeated_closing_posts"], "Ижил нэр томьёо (3+)", q["repeated_topic_hint_posts"]],
        ["Бодит кейсийг нягтлах", len(q["real_case_review_ids"]), "Хоосон бичвэр", len(q["missing_caption_ids"])],
        ["Тайлбар", q["note"]], ["Төрөл", "Давталт", "Постын тоо", "Бүлгийн ID (эхний 40)"],
    ]
    for r in q["groups"]:
        rows.append([r["kind"], r["label"], r["count"], ", ".join(map(str, r["ids"][:40]))])
    for i in range(0, len(q["real_case_review_ids"]), 40):
        rows.append(["Бодит жишээ: баримтыг нягтлах", ", ".join(map(str, q["real_case_review_ids"][i:i+40]))])
    if q["missing_caption_ids"]:
        rows.append(["Хоосон бичвэрийн ID", ", ".join(map(str, q["missing_caption_ids"][:40]))])
    rows += [
        ["Threads Insights (зөвшөөрөлтэй үед зөвхөн уншина)", report["insights_state"]["state"]],
        ["Алдааны ангилал", json.dumps(report["insights_state"].get("errors", {}), ensure_ascii=False)],
        ["Цагийн цонх (нас, цаг)", str(report["insights"]["age_band_hours"]), "Түүвэр", report["insights"]["comparable_n"]],
        ["Тайлбар", report["insights"]["note"]],
        ["Долоо хоног (Даваа)", "Товлосон цаг", "Зургийн эх", "Түүвэр", "Насны min", "Насны max",
         *[key + " avg / n" for key in METRICS], "Бүрэн interactions avg / n"],
    ]
    def metric_cells(g):
        def display(key):
            metric = g["metrics"][key]
            return f"{metric['mean']} / {metric['n']}" if metric["n"] else ""
        return [g["host"], g["observations"], g["age_min"], g["age_max"],
                *[display(key) for key in METRICS],
                f"{g['complete_interaction_mean']} / {g['complete_interaction_n']}" if g["complete_interaction_n"] else ""]
    for g in report["insights"]["groups"]:
        rows.append([g["week_start"], g["slot"], *metric_cells(g)])
    rows += [["Сэдвийн ажиглалт (ижил насны цонх)"],
             ["Долоо хоног", "Tag эсвэл нэр томьёоны hint", "Зургийн эх", "Түүвэр", "Насны min", "Насны max",
              *[key+" avg / n" for key in METRICS], "Бүрэн interactions avg / n"]]
    for g in report["insights"]["by_topic"]:
        rows.append([g["week_start"], g["topic"], *metric_cells(g)])
    rows += [["Ижил өдрийн, ижил цагийн постоор харьцуулах ажиглалт"],
             ["ID", "Долоо хоног", "Өдөр (1=Даваа)", "Товлосон цаг", "Зургийн эх", "Нас (цаг)", *METRICS]]
    for g in report["insights"]["matched_slots"]:
        rows.append([g["id"],g["week_start"],g["weekday"],g["slot"],g["host"],g["age_hours"],
                     *[g["metrics"][key] for key in METRICS]])
    rows.append([OBS_MARKER, "Бодит хэмжилтийн мөрүүд; нас нь posted_at-аас тооцсон."])
    rows.append(["ID", "Threads ID", "Нийтэлсэн цаг", "Хэмжсэн цаг", "Нас (цаг)", *METRICS])
    for obs in report["observations"]:
        rows.append([obs["id"], obs["threads_id"], obs["posted_at"], obs["observed_at"], obs["age_hours"],
                     *[obs["metrics"].get(k) for k in METRICS]])
    if len(rows) > MAX_DASHBOARD_ROWS or any(len(row) > MAX_DASHBOARD_COLS for row in rows):
        raise ValueError("Тайлан хамгаалалтын мөр/баганын хязгаараас давсан.")
    return rows


def read_dashboard(session, base, google_json, source_gid):
    """Identify only our explicitly marked tab. No writes, no fallback."""
    meta = google_json(session, "GET", base,
                       params={"fields": "sheets(properties(sheetId,title,gridProperties))"})
    tabs = [s.get("properties", {}) for s in meta.get("sheets", [])]
    matched = [p for p in tabs if p.get("title") == DASHBOARD_TITLE]
    if not matched:
        return None, [], {int(p["sheetId"]) for p in tabs if type(p.get("sheetId")) is int}
    if len(matched) != 1:
        raise ValueError("Dashboard таб давхардсан; өөрчлөхгүй.")
    selected = matched[0]
    if str(selected.get("sheetId")) == str(source_gid):
        raise ValueError("Үндсэн ээлжийн табтай давхацсан; өөрчлөхгүй.")
    grid = selected.get("gridProperties", {})
    # Dedicated our own tab only; no reads from any other tab.
    read_cols = min(grid.get("columnCount", 0), MAX_DASHBOARD_COLS)
    read_rows = min(grid.get("rowCount", 0), MAX_DASHBOARD_ROWS)
    if read_cols < 1 or read_rows < 1:
        raise ValueError("Dashboard табын хэмжээ баталгаажаагүй; өөрчлөхгүй.")
    letter = chr(64 + read_cols)
    result = google_json(session, "GET", f"{base}/values:batchGet",
                         params={"ranges": f"'{DASHBOARD_TITLE}'!A1:{letter}{read_rows}",
                                 "valueRenderOption": "UNFORMATTED_VALUE"})
    rows = (result.get("valueRanges") or [{}])[0].get("values", [])
    if not rows or not rows[0] or rows[0][0] != DASHBOARD_MARKER:
        raise ValueError("Ижил нэртэй таб манай тусгай тэмдэггүй байна; өөрчлөхгүй.")
    return selected, rows, {int(p["sheetId"]) for p in tabs if type(p.get("sheetId")) is int}


def observations_from_dashboard(rows):
    found = next((i for i, row in enumerate(rows) if row and row[0] == OBS_MARKER), None)
    if found is None:
        return []
    observations = []
    for row in rows[found+2:]:
        if len(row) < 4 or type(row[0]) is not int:
            continue
        fields = list(row) + [None] * (5 + len(METRICS) - len(row))
        observations.append({"id": fields[0], "threads_id": fields[1], "posted_at": fields[2],
                             "observed_at": fields[3], "metrics": dict(zip(METRICS, fields[5:]))})
    return observations


def cell(value):
    if value is None or value == "":
        return {}
    if type(value) in (int, float):
        data = {"numberValue": value}
    elif type(value) is bool:
        data = {"boolValue": value}
    else:
        # Explicit stringValue avoids formula injection and preserves big IDs.
        data = {"stringValue": str(value)}
    return {"userEnteredValue": data}


def write_dashboard(session, base, google_json, selected, old_rows, used_ids, rows):
    """Atomically update only the managed tab, including stale generated cells."""
    if not rows or rows[0][0] != DASHBOARD_MARKER:
        raise ValueError("Dashboard marker дутуу.")
    nrows = max(len(rows), len(old_rows))
    ncols = max(max(map(len, rows)), max(map(len, old_rows), default=0))
    if not (0 < nrows <= MAX_DASHBOARD_ROWS and 0 < ncols <= MAX_DASHBOARD_COLS):
        raise ValueError("Dashboard хэт том; өөрчлөхгүй.")
    requests = []
    if selected is None:
        gid = secrets.randbelow(2_000_000_000) + 1
        while gid in used_ids:
            gid = secrets.randbelow(2_000_000_000) + 1
        requests.append({"addSheet": {"properties": {"sheetId": gid, "title": DASHBOARD_TITLE,
            "gridProperties": {"rowCount": max(1000, nrows), "columnCount": MAX_DASHBOARD_COLS, "frozenRowCount": 1}}}})
    else:
        if not old_rows or not old_rows[0] or old_rows[0][0] != DASHBOARD_MARKER:
            raise ValueError("Dashboard ownership баталгаажаагүй; өөрчлөхгүй.")
        gid = selected["sheetId"]
        grid = selected.get("gridProperties", {})
        new_rows = max(grid.get("rowCount", 0), nrows)
        new_cols = max(grid.get("columnCount", 0), ncols)
        if new_rows > grid.get("rowCount", 0) or new_cols > grid.get("columnCount", 0):
            # Never shrink grid/delete records.
            requests.append({"updateSheetProperties": {"properties": {"sheetId": gid, "gridProperties": {
                "rowCount": new_rows, "columnCount": new_cols}},
                "fields": "gridProperties.rowCount,gridProperties.columnCount"}})
    requests.append({"updateCells": {
        "range": {"sheetId": gid, "startRowIndex": 0, "endRowIndex": nrows,
                  "startColumnIndex": 0, "endColumnIndex": ncols},
        "rows": [{"values": [cell(v) for v in row]} for row in rows],
        "fields": "userEnteredValue"
    }})
    # Only one atomic request; old generated area is cleared where not supplied.
    google_json(session, "POST", f"{base}:batchUpdate", json={"requests": requests})
    return gid


def dashboard_destination(env, *, requires_private=False):
    source = env.get("THREADS_SHEET_ID", "").strip()
    source_gid = env.get("THREADS_SHEET_GID", "").strip()
    destination = env.get("THREADS_DASHBOARD_SHEET_ID", "").strip() or source
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value) for value in (source, destination)) or not source_gid.isdigit():
        raise ValueError("THREADS_SHEET_ID, THREADS_SHEET_GID, dashboard destination invalid.")
    is_private = destination != source and env.get("THREADS_DASHBOARD_PRIVATE_CONFIRMED", "").strip().lower() == "true"
    # Separate private destination and explicit operator-confirmed access are
    # both required; this script does not guess Google Drive sharing settings.
    if requires_private and not is_private:
        raise ValueError("Private Insights requires separate confirmed-private dashboard spreadsheet.")
    return destination, source_gid if destination == source else None, is_private


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, default=Path("queue.json"))
    parser.add_argument("--as-of", help="ISO 8601 timestamp, local UB if no offset (offline analysis only)")
    parser.add_argument("--lookback-days", type=int, default=28)
    parser.add_argument("--output-json", type=Path)
    parser.add_argument("--preflight-input", type=Path)
    parser.add_argument("--metadata", type=Path, default=Path(__file__).resolve().parent / "publication_metadata.json")
    parser.add_argument("--output-csv", type=Path)
    parser.add_argument("--write-dashboard", action="store_true")
    parser.add_argument("--collect-insights", action="store_true")
    parser.add_argument("--insights-input", type=Path)
    parser.add_argument("--insights-output", type=Path)
    parser.add_argument("--insights-age-hours", type=float, default=24)
    parser.add_argument("--insights-tolerance-hours", type=float, default=1)
    args = parser.parse_args(argv)
    if not 1 <= args.lookback_days <= 90:
        parser.error("--lookback-days must be between 1 and 90.")
    if not (1 <= args.insights_age_hours <= 168 and 0 < args.insights_tolerance_hours <= 6
            and args.insights_tolerance_hours < args.insights_age_hours):
        parser.error("Insights observation age/tolerance out of bounds.")
    if args.as_of and (args.collect_insights or args.write_dashboard):
        parser.error("--as-of is for offline reports only; live reads/writes use actual time.")
    protected_paths = {path.resolve() for path in (args.queue, args.metadata, args.preflight_input) if path}
    outputs = [path.resolve() for path in (args.output_json, args.output_csv, args.insights_output) if path]
    if len(outputs) != len(set(outputs)) or protected_paths.intersection(outputs):
        parser.error("Report output must not overwrite queue, metadata, preflight or another output.")
    try:
        now = stamp(args.as_of) if args.as_of else datetime.now(UB)
        if now is None:
            raise ValueError("Invalid --as-of.")
        queue = read_queue(args.queue)
        provenance = hashlib.sha256(args.queue.read_bytes()).hexdigest()
        preflight = json.loads(args.preflight_input.read_text(encoding="utf-8")) if args.preflight_input else None
        metadata = json.loads(args.metadata.read_text(encoding="utf-8")) if args.metadata.is_file() else {}
        if not isinstance(metadata, dict):
            raise ValueError("Publication metadata must be an object.")
        previous = []
        if args.insights_input:
            data = json.loads(args.insights_input.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("Insights snapshot file must be a list.")
            previous += data
        session = base = google_json = None
        selected = None
        old_rows, used_ids = [], set()
        if args.write_dashboard:
            sid, source_gid, private_confirmed = dashboard_destination(
                os.environ, requires_private=bool(args.collect_insights or args.insights_input))
            from threads_post import google_sheet_session, google_json
            session = google_sheet_session()
            if session is None:
                raise ValueError("Google үйлчилгээний бүртгэл байхгүй; Dashboard-г шинэчлэхгүй.")
            base = f"https://sheets.googleapis.com/v4/spreadsheets/{sid}"
            selected, old_rows, used_ids = read_dashboard(session, base, google_json, source_gid)
            previous += observations_from_dashboard(old_rows)
            if previous and not private_confirmed:
                # Prevent every route by which an old/private observation
                # could be rewritten to a shared/public source spreadsheet.
                raise ValueError("Existing observations require a confirmed-private dashboard destination.")
        observations = clean_observations(previous, now)
        insight_state = {"state": "not_requested"}
        if args.collect_insights:
            import requests
            observations, insight_state = collect_insights(
                queue, observations, now, args.insights_age_hours, args.insights_tolerance_hours,
                os.environ.get("THREADS_ACCESS_TOKEN", "").strip(), requests.Session())
            now = datetime.now(UB)
        report = make_report(queue, now, lookback_days=args.lookback_days,
                             observations=observations, insight_state=insight_state,
                             target_age=args.insights_age_hours, tolerance=args.insights_tolerance_hours,
                             provenance=provenance, metadata=metadata, preflight=preflight)
        rows = dashboard_rows(report)
        if args.output_json:
            args.output_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.output_csv:
            with args.output_csv.open("w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.writer(handle)
                writer.writerows([[csv_safe(v) for v in row] for row in rows])
        if args.insights_output:
            args.insights_output.write_text(json.dumps(observations, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.write_dashboard:
            write_dashboard(session, base, google_json, selected, old_rows, used_ids, rows)
        print(json.dumps({"as_of": report["as_of"], "totals": report["totals"],
                          "quality": {key: val for key, val in report["quality"].items()
                                      if key not in ("groups", "real_case_review_ids", "missing_caption_ids", "note")},
                          "real_case_review_count": len(report["quality"]["real_case_review_ids"]),
                          "insights_state": insight_state,
                          "preflight_state": report["preflight"]["state"],
                          "metadata_coverage": {key: val for key,val in report["metadata_coverage"].items()
                                                if key not in ("configured_tags","note")},
                          "dashboard_written": args.write_dashboard}, ensure_ascii=False))
        return 0
    except (ValueError, RuntimeError, OSError, TypeError, KeyError):
        # Even exceptions from filesystem/provider may expose credentials or paths.
        print("Тайлан амжилтгүй: өгөгдөл, dashboard ownership, эсвэл API тохиргоог шалгана уу.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
