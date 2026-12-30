"""Single publishing path; claims are persisted before any Threads side effect."""
from __future__ import annotations

import copy
import os
import time
import uuid
from datetime import datetime, timedelta
from queue_store import remote_store
from api_errors import ThreadsAPIError
from preflight import (
    ISSUES, content_issue, effective_post, fingerprint, load_metadata,
)

LOCKED = {"posted", "processing", "needs_review"}
EDITABLE = ("scheduled_at", "text", "image_url")
OPTIONAL = ("alt_text", "topic_tag")
PREFLIGHT_FIELDS = ("preflight_issue", "preflight_alert_key", "preflight_alerted_at")
ERROR_FIELDS = ("error", "error_phase", "error_code", "error_http_status", "error_meta_code", "error_meta_subcode")


def merge_snapshot(queue, rows, stamp):
    """Merge a fully validated snapshot; never reset terminal states via stale Sheets."""
    previous = {p["id"]: p for p in queue}
    merged = []
    for row in rows:
        old = previous.get(row["id"])
        if old and old.get("status") in LOCKED:
            merged.append(copy.deepcopy(old))
            continue
        post = copy.deepcopy(old) if old else {}
        post.update({k: row[k] for k in ("id", *EDITABLE, "status")})
        for field in OPTIONAL:
            if field in row:
                post[field] = row[field]
            else:
                # No authoritative Sheet field: resolve optional metadata from
                # the current, exact-bound reviewed manifest at claim time.
                post.pop(field, None)
        # A stale pending cell must not requeue failed/skipped posts every run.
        # Operators can explicitly retry these IDs with --id after inspection.
        if old and old.get("status") in {"failed", "skipped"}:
            post["status"] = old["status"]
        post["synced_at"] = stamp
        merged.append(post)
    present = {p["id"] for p in merged}
    for old in queue:
        if old["id"] in present:
            continue
        post = copy.deepcopy(old)
        if post.get("status") == "pending":
            post["status"] = "hold"
            post["note"] = "Sheet-ээс хасагдсан; автоматаар нийтлэхгүй."
        merged.append(post)
    return sorted(merged, key=lambda p: p["scheduled_at"])


def select_posts(queue, current, runtime, only_ids=(), force=False, exclude_ids=()):
    today = current.strftime("%Y-%m-%d")
    used = sum(
        1 for p in queue if (
            p.get("status") == "posted" and str(p.get("posted_at", "")).startswith(today)
        ) or (
            p.get("status") in {"processing", "needs_review"}
            and str(p.get("attempted_at", p.get("processing_at", ""))).startswith(today)
        )
    )
    budget = max(0, min(runtime.MAX_POSTS_PER_RUN, runtime.MAX_POSTS_PER_DAY - used))
    selected, stale = [], []
    requested = set(only_ids)
    if requested - {p["id"] for p in queue}:
        raise RuntimeError("Нийтлэхээр сонгосон ID ээлжинд олдсонгүй.")
    for p in queue:
        if requested and p["id"] not in requested:
            continue
        if p.get("status") in LOCKED:
            continue
        if p.get("status") != "pending" and not (requested and p.get("status") in {"hold", "failed", "skipped"}):
            continue
        when = runtime.parse_local(p["scheduled_at"])
        if not requested and when > current:
            continue
        if not requested and not force and current - when > timedelta(minutes=runtime.LATE_GRACE_MIN):
            stale.append(p)
            continue
        if p["id"] not in exclude_ids:
            selected.append(p)
    selected.sort(key=lambda p: p["scheduled_at"])
    return selected[:budget], stale


def validate_freshness(post, current):
    """A stale/absent sync is still a workflow-wide safety stop."""
    try:
        synced = datetime.fromisoformat(post["synced_at"])
        age = (current - synced).total_seconds()
    except (KeyError, ValueError, TypeError):
        raise RuntimeError("Шинэ Sheets синк шаардлагатай: run --sync ашиглана уу.") from None
    if age < -60 or age > int(os.environ.get("THREADS_SYNC_MAX_AGE", "1800")):
        raise RuntimeError("Sheets синк хуучирсан; нийтлэл түр зогслоо.")


def validate_post(post, current, runtime):
    validate_freshness(post, current)
    issue = content_issue(post, runtime.MAX_CHARS)
    if issue:
        raise RuntimeError(f"Post {post['id']}: {ISSUES[issue]}")


def scan_structural(queue, current, runtime, requested, metadata):
    """Flag row-local validation issues and alert once per ID/content fingerprint.

    Keep pending status until corrected or ordinary late grace expires. Locked
    and failed/skipped rows never auto-release. Manual requests are checked too.
    """
    blocked, alerts = set(), []
    for row in queue:
        if row.get("status") != "pending" and not (
                row["id"] in requested and row.get("status") in {"hold", "failed", "skipped"}):
            continue
        when = runtime.parse_local(row["scheduled_at"])
        if row["id"] not in requested and not (
                current - timedelta(minutes=runtime.LATE_GRACE_MIN)
                <= when <= current + timedelta(hours=48)):
            continue
        post = effective_post(row, metadata)
        issue = content_issue(post, runtime.MAX_CHARS)
        if not issue:
            for key in PREFLIGHT_FIELDS:
                row.pop(key, None)
            continue
        blocked.add(row["id"])
        alert_key = fingerprint(post, issue)
        if row.get("preflight_alert_key") != alert_key:
            row.update(preflight_issue=issue, preflight_alert_key=alert_key,
                       preflight_alerted_at=current.isoformat())
            alerts.append((row["id"], issue))
    return blocked, alerts


def safe_api(runtime, method, url, *, deadline=None, create=False, **kwargs):
    """One bounded retry of safe operations; never call for threads_publish.

    The create call explicitly omits auto_publish_text. Retry only explicit
    429 rejections, not ambiguous create timeouts. GET is read-only.
    """
    for attempt in range(2):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ThreadsAPIError("container_timeout")
            kwargs["timeout"] = min(40 if method == "POST" else 15, remaining)
        try:
            return runtime.api(method, url, **kwargs)
        except ThreadsAPIError as exc:
            retryable = (method == "GET" and exc.transient) or (
                create and method == "POST" and exc.http_status == 429 and not exc.auth_error)
            pause = exc.retry_after if exc.retry_after is not None else 2
            if (attempt or not retryable or pause > 5
                    or (deadline is not None and time.monotonic() + pause >= deadline)):
                raise
            runtime.log.warning("Threads API түр алдаа (%s); аюулгүй дахин оролдоно.", exc.code)
            time.sleep(pause)


def run(args, runtime):
    runtime.load_dotenv()
    live = bool(args.live)
    metadata = load_metadata(logger=runtime.log)
    if not live:
        queue = runtime.load_json(runtime.QUEUE_FILE, [])
        if getattr(args, "sync", False):
            queue = merge_snapshot(queue, runtime.fetch_sheet_rows(), runtime.now().isoformat())
        current = runtime.now()
        requested = set(getattr(args, "id", None) or ())
        blocked, alerts = scan_structural(queue, current, runtime, requested, metadata)
        selected, stale = select_posts(queue, current, runtime, requested,
                                       bool(args.force), exclude_ids=blocked)
        for item_id, issue in alerts:
            runtime.log.warning("[ТУРШИЛТ] Post %s: %s", item_id, issue)
        for post in selected:
            runtime.log.info("[ТУРШИЛТ] id=%s, %s, %d тэмдэгт", post["id"], post["scheduled_at"], len(post["text"]))
        runtime.log.info("[ТУРШИЛТ] Нийтлэх %d, хоцорсон %d, шалгалтад %d. Файл, төлөв өөрчлөгдөөгүй.",
                         len(selected), len(stale), len(blocked))
        return

    store = remote_store()  # Fail closed: every live runner uses the same queue.
    if getattr(args, "sync", False):
        runtime.cmd_sync(args)
    tok = runtime.ensure_fresh_token()
    if not tok.get("user_id"):
        raise RuntimeError("Threads user_id тохируулаагүй байна.")
    current = runtime.now()
    claim_token = str(uuid.uuid4())
    requested = set(getattr(args, "id", None) or ())

    def claim(queue):
        # Never automatically replay a request whose publish outcome is unknown.
        for post in queue:
            if post.get("status") != "processing":
                continue
            try:
                age = current - runtime.parse_local(post["processing_at"])
            except (KeyError, SystemExit, ValueError):
                age = timedelta(days=1)
            if age > timedelta(minutes=20):
                post.update(status="needs_review", error_phase="reconciliation",
                            error_code="abandoned_claim",
                            error="Тасарсан ажиллагаа: Threads дээр нийтлэгдсэн эсэхийг гараар шалгана.")
        blocked, alerts = scan_structural(queue, current, runtime, requested, metadata)
        selected, stale = select_posts(queue, current, runtime, requested,
                                       bool(args.force), exclude_ids=blocked)
        for post in selected:
            validate_freshness(post, current)
        for post in stale:
            post.update(status="skipped", note="Хоцорсон пост: дахин товлох эсвэл гараар сонгоно.",
                        error_phase="schedule", error_code="late_grace_exceeded")
        claims = []
        for post in selected:
            original_status = post["status"]
            effective = effective_post(post, metadata)
            for field in OPTIONAL:
                if field in effective:
                    post[field] = effective[field]
            post.update(status="processing", processing_token=claim_token,
                        processing_at=current.strftime("%Y-%m-%d %H:%M"),
                        attempted_at=current.strftime("%Y-%m-%d %H:%M"), publication_phase="claimed")
            for field in (*ERROR_FIELDS, "note", "container_id", *PREFLIGHT_FIELDS,
                          "metadata_sent", "metadata_fallback_code", "metadata_requested"):
                post.pop(field, None)
            claimed = copy.deepcopy(post)
            claimed["_original_status"] = original_status
            claims.append(claimed)
        return claims, alerts

    (claims, alerts), queue = store.update(claim, "Threads post claimed [skip ci]")
    runtime.save_json(runtime.QUEUE_FILE, queue)
    for item_id, issue in alerts:
        message = f"Post {item_id}: {ISSUES[issue]} ({issue})"
        runtime.log.warning("%s", message)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # Workflow commands need a clean line, not a timestamped logger.
            print("::warning::" + message)

    def checkpoint(post, **fields):
        def mutate(queue):
            target = next((p for p in queue if p["id"] == post["id"]), None)
            if not target or target.get("processing_token") != claim_token or target.get("status") != "processing":
                raise RuntimeError("Нийтлэлийн түгжээ алдагдсан; ажиллагааг зогсоов.")
            target.update(fields)
        _, saved = store.update(mutate, f"Threads post checkpoint: {post['id']} [skip ci]")
        runtime.save_json(runtime.QUEUE_FILE, saved)

    failures = 0
    for index, post in enumerate(claims):
        publish_started = False
        phase = "container_create"
        try:
            params = {"access_token": tok["access_token"], "text": post["text"],
                      "media_type": "IMAGE" if post.get("image_url") else "TEXT"}
            if post.get("image_url"):
                params["image_url"] = post["image_url"]
                if post.get("alt_text"):
                    params["alt_text"] = post["alt_text"]
            if post.get("topic_tag"):
                params["topic_tag"] = post["topic_tag"]
            optional = [field for field in OPTIONAL if field in params]
            create_url = f"{runtime.GRAPH}/{tok['user_id']}/threads"
            create_deadline = time.monotonic() + 40
            fallback = None
            try:
                container = safe_api(runtime, "POST", create_url, data=params,
                                     create=True, deadline=create_deadline)
            except ThreadsAPIError as exc:
                if not (optional and exc.http_status == 400 and exc.meta_code == 100):
                    raise
                # Only a definitive invalid-parameter rejection before any
                # media container ID is returned permits one legacy fallback.
                # Keep the original approved text/image intact, and record that
                # optional metadata was NOT sent in the accepted request.
                fallback = "optional_metadata_rejected"
                runtime.log.warning("::warning::Post %s: нэмэлт мета талбар татгалзсан; үндсэн пост хэвээр.", post["id"])
                params = {k: v for k, v in params.items() if k not in OPTIONAL}
                container = safe_api(runtime, "POST", create_url, data=params,
                                     create=True, deadline=create_deadline)
            container_id = container["id"]
            checkpoint(post, container_id=container_id, publication_phase="container_created",
                       metadata_requested=optional, metadata_sent=[f for f in optional if f in params],
                       metadata_fallback_code=fallback)
            phase = "container_status"
            deadline = time.monotonic() + 90
            while True:
                status = safe_api(runtime, "GET", f"{runtime.GRAPH}/{container_id}",
                                  params={"access_token": tok["access_token"],
                                          "fields": "id,status,error_message"}, deadline=deadline)
                if status.get("status") == "FINISHED":
                    break
                if status.get("status") == "PUBLISHED":
                    publish_started = True  # Unexpected published status: reconcile manually.
                    raise ThreadsAPIError("unexpected_published")
                if status.get("status") in {"ERROR", "EXPIRED"}:
                    raise ThreadsAPIError("container_" + status["status"].lower())
                if time.monotonic() >= deadline:
                    raise ThreadsAPIError("container_timeout")
                time.sleep(3)
            checkpoint(post, publication_phase="publishing")
            phase = "publish"
            publish_started = True
            # Never retry this side-effecting call automatically.
            result = runtime.api("POST", f"{runtime.GRAPH}/{tok['user_id']}/threads_publish", data={
                "access_token": tok["access_token"], "creation_id": container_id})
            phase = "publish_checkpoint"
            checkpoint(post, status="posted", threads_id=result["id"],
                       posted_at=runtime.now().strftime("%Y-%m-%d %H:%M"), publication_phase="published")
            runtime.log.info("Нийтэллээ: id %s -> %s", post["id"], result["id"])
        except Exception as exc:
            failures += 1
            # Error strings/URLs can contain credentials. Save only typed safe fields.
            state = "needs_review" if publish_started else "failed"
            detail = exc.fields() if isinstance(exc, ThreadsAPIError) else {"error_code": "unexpected_failure"}
            checkpoint(post, status=state, error_phase=phase, **detail, error=(
                "Нийтлэлийн хариу тодорхойгүй; Threads дээр шалгана."
                if publish_started else "Нийтлэхээс өмнөх алхам амжилтгүй; тохиргоо, контейнерийг шалгана."))
            runtime.log.error("Post %s: %s (%s/%s)", post["id"], state, phase, detail["error_code"])
            if isinstance(exc, ThreadsAPIError) and exc.auth_error:
                # No further Meta writes after a confirmed auth failure. Remaining
                # claims have made no requests; restore each original state.
                for untouched in claims[index + 1:]:
                    checkpoint(untouched, status=untouched["_original_status"],
                               publication_phase="not_attempted", error_phase="authorization",
                               error_code="auth_blocked")
                break
    if failures:
        raise RuntimeError(f"{failures} пост амжилтгүй. Дахин нийтлэхээс өмнө төлөвийг шалгана уу.")
