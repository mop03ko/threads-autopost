"""Offline behavior tests: no real Meta, GitHub, or Sheets side effects."""
import contextlib
import copy
import io
import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
import requests

import preflight
import publishing
import threads_post as app
from api_errors import ThreadsAPIError
from test_reliability import CURRENT, HEADERS, MemoryStore, post, row

URL = "https://images.pexels.com/photo.jpg"


class PreflightTests(unittest.TestCase):
    def test_isolate_content_not_identity_time_state(self):
        rows = app.parse_sheet_rows(HEADERS, [
            row(id="1", бичвэр=""), row(id="2", бичвэр="а"*501),
            row(id="3", зургийн_холбоос="http://example.test/x"),
            row(id="4", бичвэр="Хэвийн"),
        ], isolate_content=True)
        self.assertEqual([preflight.content_issue(p) for p in rows],
                         ["text_empty", "text_too_long", "image_url_invalid", None])
        for item in [row(id="1.0"), row(id="1.2"), row(id="NaN"), row(id="2", төлөв="bad"),
                     row(id="2", огноо_цаг="2026-02-30 22:00")]:
            with self.subTest(item=item), self.assertRaises(RuntimeError):
                app.parse_sheet_rows(HEADERS, [row(), item], isolate_content=True)

    def test_bound_metadata_and_explicit_blank(self):
        p = post(image_url=URL)
        mapping = {"1": {"image_url": URL, "text_sha256": preflight.text_hash(p["text"]),
                         "alt_text": "Зургийн бодит тайлбар", "topic_tag": "Дизайн"}}
        effective = preflight.effective_post(p, mapping)
        self.assertEqual(effective["alt_text"], "Зургийн бодит тайлбар")
        self.assertEqual(effective["topic_tag"], "Дизайн")
        self.assertNotIn("alt_text", preflight.effective_post(dict(p, image_url=URL+"2"), mapping))
        self.assertNotIn("topic_tag", preflight.effective_post(dict(p, text="Changed"), mapping))
        self.assertIsNone(preflight.effective_post(dict(p, alt_text=None), mapping)["alt_text"])
        self.assertNotIn("alt_text", p)

    def test_metadata_sheet_columns_and_old_metadata_removed(self):
        headers = HEADERS + ["alt_text", "topic_tag"]
        rows = app.parse_sheet_rows(headers, [dict(row(), alt_text="Зураг", topic_tag="Дизайн")])
        self.assertEqual(rows[0]["topic_tag"], "Дизайн")
        saved = publishing.merge_snapshot([post(alt_text="Old", topic_tag="Old")], [post()], CURRENT.isoformat())
        self.assertNotIn("alt_text", saved[0])
        self.assertNotIn("topic_tag", saved[0])

    def test_metadata_constraints_and_links(self):
        self.assertEqual(preflight.content_issue(post(image_url=URL, alt_text="a"*501)), "alt_text_invalid")
        self.assertEqual(preflight.content_issue(post(alt_text="Description")), "alt_text_invalid")
        self.assertEqual(preflight.content_issue(post(topic_tag="AI.Design")), "topic_tag_invalid")
        self.assertEqual(preflight.content_issue(post(topic_tag="AI & Design")), "topic_tag_invalid")
        self.assertEqual(preflight.content_issue(post(topic_tag="Өнгөний зохицол")), None)
        self.assertEqual(preflight.content_issue(post(text=" ".join(f"https://example.test/{i}" for i in range(6)))), "too_many_links")
        self.assertIsNone(preflight.content_issue(post(text=" ".join(["https://example.test"]*6))))

    def test_parenthetical_year_movie(self):
        import movie_posters
        self.assertEqual(movie_posters.movie_key(post(text="Киноны график дизайн: Barbie (2023)")), "barbie-2023")
        self.assertIsNone(movie_posters.movie_key(post(text="Киноны график дизайн: Barbie (2022)")))

    def test_probe_requires_allowlisted_host_and_handles_403(self):
        with patch.object(preflight.requests, "get") as get:
            state = preflight.probe_image("https://127.0.0.1/a.jpg", time.monotonic()+5)
            self.assertEqual(state["code"], "host_not_allowlisted")
            get.assert_not_called()
            response = get.return_value.__enter__.return_value
            response.status_code = 403
            self.assertEqual(preflight.probe_image(URL, time.monotonic()+5),
                             {"state":"unverified","code":"http_403"})
            self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_probe_checks_image_bytes(self):
        stream = io.BytesIO()
        Image.new("RGB", (1080, 1350)).save(stream, "JPEG")
        with patch.object(preflight.requests, "get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [stream.getvalue()]
            result = preflight.probe_image(URL, time.monotonic()+5)
            self.assertEqual(result, {"state":"verified","code":"bytes_verified",
                                      "width":1080,"height":1350})
            response.iter_content.return_value = [b"not an image"]
            self.assertEqual(preflight.probe_image(URL,time.monotonic()+5)["code"],
                             "image_decode_unverified")

    def test_report_window_read_only_and_advisory_host(self):
        queue = [post(1, image_url=URL), post(2,text="", scheduled_at="2026-10-21 08:30"),
                 post(3, scheduled_at="2026-10-24 08:30"), post(4,status="posted")]
        before = copy.deepcopy(queue)
        with patch.object(preflight, "probe_image", return_value={"state":"unverified","code":"http_403"}):
            report = preflight.report(queue,CURRENT,app,check_images=True,metadata={})
        self.assertEqual(report["summary"], {"checked_posts":2,"blocked_posts":1,"image_warnings":1,
                                             "missing_alt":1,"verified_images":0})
        self.assertEqual(queue,before)

    def test_cli_read_only_and_json_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"queue.json"
            app.save_json(path,[post()])
            original=path.read_bytes()
            with patch.object(app,"QUEUE_FILE",path), patch.object(app,"now",return_value=CURRENT), \
                 patch.object(app,"load_dotenv"), patch.object(app,"fetch_sheet_rows",return_value=[post(text="")]), \
                 patch.object(app,"remote_store",side_effect=AssertionError("remote write")), \
                 patch.object(app,"api",side_effect=AssertionError("Meta call")), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                app.cmd_preflight(SimpleNamespace(sync=True,hours=48,check_images=False,json=True))
            self.assertEqual(json.loads(out.getvalue())["summary"]["blocked_posts"],1)
            self.assertEqual(path.read_bytes(),original)

    def test_api_error_sanitized_numeric_fields_only(self):
        response=Mock(status_code=400,headers={"Retry-After":"2"})
        response.json.return_value={"error":{"code":100,"error_subcode":2207001,
                                               "message":"secret access token in URL"}}
        with patch.object(app.requests,"request",return_value=response), self.assertRaises(ThreadsAPIError) as error:
            app.api("POST","https://graph.example/secret",data={"access_token":"secret"})
        self.assertEqual(error.exception.fields(),{"error_code":"meta_api","error_http_status":400,
                         "error_meta_code":100,"error_meta_subcode":2207001})
        self.assertNotIn("secret",str(error.exception))


class PublisherChangesTests(unittest.TestCase):
    def setUp(self):
        self.stack=contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        tmp=self.stack.enter_context(tempfile.TemporaryDirectory())
        self.store=MemoryStore([post()])
        for target,name,value in [(app,"QUEUE_FILE",Path(tmp)/"queue.json"),
                                  (app,"now",lambda:CURRENT), (app,"load_dotenv",Mock()),
                                  (publishing,"remote_store",lambda:self.store),
                                  (publishing,"load_metadata",lambda **_:{}),
                                  (app,"ensure_fresh_token",Mock(return_value={"access_token":"test","user_id":"u"}))]:
            self.stack.enter_context(patch.object(target,name,value))
        self.api=self.stack.enter_context(patch.object(app,"api"))
        self.sleep=self.stack.enter_context(patch.object(publishing.time,"sleep"))
        self.args=SimpleNamespace(live=True,sync=False,id=None,force=False)
    def run_pub(self):
        publishing.run(self.args,app)
    def test_bad_due_row_skips_only_row_and_no_alert_spam(self):
        self.store.queue=[post(1,text=""),post(2)]
        self.api.side_effect=[{"id":"container"},{"status":"FINISHED"},{"id":"published"}]
        self.run_pub()
        bad, good=self.store.queue
        self.assertEqual(bad["status"],"pending")
        self.assertEqual(bad["preflight_issue"],"text_empty")
        self.assertEqual(good["status"],"posted")
        fingerprint=bad["preflight_alert_key"]
        self.run_pub()
        self.assertEqual(self.api.call_count,3)
        self.assertEqual(self.store.queue[0]["preflight_alert_key"],fingerprint)
        self.assertEqual(self.store.queue[0]["preflight_alerted_at"],bad["preflight_alerted_at"])

    def test_new_post_after_valid_correction_and_stale_fails_closed(self):
        self.store.queue=[post(1,text=""),post(2,text="bad",scheduled_at="2026-10-21 22:00")]
        self.run_pub()
        self.api.assert_not_called()
        self.store.queue[0]["text"]="Зассан"
        self.store.queue[0]["synced_at"]=(CURRENT-timedelta(hours=1)).isoformat()
        with self.assertRaises(RuntimeError):
            self.run_pub()
        self.api.assert_not_called()
        self.store.queue[0]["synced_at"]=CURRENT.isoformat()
        self.api.side_effect=[{"id":"container"},{"status":"FINISHED"},{"id":"published"}]
        self.run_pub()
        self.assertEqual(self.store.queue[0]["status"],"posted")
        self.assertNotIn("preflight_issue",self.store.queue[0])

    def test_bounded_safe_status_retry(self):
        self.api.side_effect=[{"id":"container"},ThreadsAPIError("meta_api",503),
                              {"status":"FINISHED"},{"id":"published"}]
        self.run_pub()
        self.assertEqual(self.store.queue[0]["status"],"posted")
        self.assertEqual(self.api.call_count,4)

    def test_never_retry_ambiguous_create_or_publish(self):
        for during_publish in (False, True):
            self.store.queue=[post()]
            self.api.reset_mock(side_effect=True)
            self.api.side_effect=([{"id":"container"},{"status":"FINISHED"}] if during_publish else []) + [
                ThreadsAPIError("network")]
            with self.assertRaises(RuntimeError):
                self.run_pub()
            self.assertEqual(self.api.call_count,3 if during_publish else 1)
            self.assertEqual(self.store.queue[0]["status"],"needs_review" if during_publish else "failed")

    def test_optional_metadata_fallback_only_definitive_400_100(self):
        self.store.queue=[post(image_url=URL, alt_text="Зураг", topic_tag="Дизайн")]
        self.api.side_effect=[ThreadsAPIError("meta_api",400,100),{"id":"container"},
                              {"status":"FINISHED"},{"id":"published"}]
        self.run_pub()
        first,second=self.api.call_args_list[:2]
        self.assertEqual(first.kwargs["data"]["alt_text"],"Зураг")
        self.assertEqual(first.kwargs["data"]["topic_tag"],"Дизайн")
        self.assertNotIn("alt_text",second.kwargs["data"])
        self.assertNotIn("topic_tag",second.kwargs["data"])
        self.assertEqual(first.kwargs["data"]["image_url"],second.kwargs["data"]["image_url"])
        self.assertEqual(self.store.queue[0]["metadata_fallback_code"],"optional_metadata_rejected")
        self.assertEqual(self.store.queue[0]["metadata_sent"],[])

    def test_authorization_fails_closed_releases_untouched(self):
        self.store.queue=[post(1),post(2)]
        self.api.side_effect=ThreadsAPIError("meta_api",401,190)
        with self.assertRaises(RuntimeError):
            self.run_pub()
        self.assertEqual(self.api.call_count,1)
        self.assertEqual([p["status"] for p in self.store.queue],["failed","pending"])
        self.assertEqual(self.store.queue[1]["publication_phase"],"not_attempted")

    def test_no_optional_metadata_for_old_posts(self):
        self.api.side_effect=[{"id":"container"},{"status":"FINISHED"},{"id":"published"}]
        self.run_pub()
        self.assertNotIn("topic_tag",self.api.call_args_list[0].kwargs["data"])
        self.assertNotIn("alt_text",self.api.call_args_list[0].kwargs["data"])


if __name__ == "__main__":
    unittest.main()
