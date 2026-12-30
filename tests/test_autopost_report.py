"""Offline report tests: no real tokens, Sheets or Threads mutations."""
from datetime import datetime, timedelta
import json
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import autopost_report as app


NOW = app.stamp("2027-01-08 11:00")


def row(i, when="2027-01-07 19:00", **extra):
    item = dict(id=i, scheduled_at=when, text="Туршилтын бичвэр", status="pending", image_url=None)
    item.update(extra)
    return item


class DeliveryTests(unittest.TestCase):
    def test_due_denominator_and_missing_not_confirmed(self):
        queue = [
            row(1,status="posted",threads_id="18112345678901234",posted_at="2027-01-07 19:04"),
            row(2,status="posted",posted_at="2027-01-07 19:02"),
            row(3,status="skipped"),
            row(4,status="failed", publication_phase="container_created", error_code="MEDIA_NOT_READY",
                error="secret=abc"),
            row(5,status="needs_review"),
            row(6,status="hold"),
            row(7,status="pending"),
            row(8,when="2027-01-08 10:45",status="pending"),
            row(9,when="2027-01-08 13:00"),
            row(10,when="bad"),
            row(11,when="2027-01-07 20:30",status="posted",threads_id="123",posted_at="2027-01-09 09:00"),
        ]
        report = app.make_report(queue, NOW)
        totals = report["totals"]
        self.assertEqual(totals["intended"], 9)
        self.assertEqual(totals["confirmed"], 1)
        self.assertEqual(totals["posted"], 3)
        self.assertEqual(totals["pending_overdue"], 1)
        self.assertEqual(totals["eligible_excluding_holds"], 8)
        self.assertEqual(totals["delay_median_min"], 4)
        self.assertEqual(totals["within_5min"], 1)
        self.assertEqual([r["id"] for r in report["upcoming"]], [9])
        self.assertTrue(any(r["issue"] == "invalid_scheduled_at" for r in report["issues"]))
        self.assertNotIn("secret=abc", json.dumps(report))
        self.assertEqual(app.cohort([])["delivery_pct"], None)

    def test_early_and_late_not_counted_as_same_slot(self):
        data = [
            row(1,status="posted", threads_id="1", posted_at="2027-01-07 18:59"),
            row(2,status="posted", threads_id="2", posted_at="2027-01-07 19:00"),
            row(3,status="posted", threads_id="3", posted_at="2027-01-07 19:15"),
            row(4,status="posted", threads_id="4", posted_at="2027-01-07 20:31"),
        ]
        result = app.make_report(data, NOW)["totals"]
        self.assertEqual(result["early"], 1)
        self.assertEqual(result["within_5min"], 1)
        self.assertEqual(result["within_15min"], 2)
        self.assertEqual(result["late_over_90min"], 1)
        self.assertEqual(result["delay_p90_min"], 91)

    def test_quality_and_case_are_only_proposals(self):
        text = "Би шинэ зураг хийсэн.\nҮйлдлийн хариу (Feedback state) сайн.\nЭнэ зөвлөгөөг хэрэгжүүлээрэй."
        queue = [row(i,when="2027-01-09 09:00",text=text) for i in range(1,4)]
        queue += [row(4,when="2027-01-09 09:00",text="Өөр агуулга (Different subject)")]
        before = json.dumps(queue)
        q = app.review_quality(queue,NOW)
        self.assertEqual(q["duplicate_caption_posts"],3)
        self.assertEqual(q["repeated_opening_posts"],3)
        self.assertEqual(q["repeated_closing_posts"],3)
        self.assertEqual(q["repeated_topic_hint_posts"],3)
        self.assertEqual(q["real_case_review_ids"], [1,2,3])
        self.assertEqual(json.dumps(queue), before)

    def test_metadata_coverage_bound_content_and_separate_publication_evidence(self):
        a=row(1,when="2027-01-09 09:00",text="abc",image_url="https://images.test/1.jpg")
        b=row(2,when="2027-01-09 10:00",text="abc",image_url="https://images.test/2.jpg")
        c=row(3,when="2027-01-09 13:00",text="abc",image_url="https://images.test/3.jpg",
              topic_tag="",alt_text="")
        posted=row(4,status="posted",metadata_sent=["alt_text"],metadata_requested=["topic_tag","alt_text"])
        sidecar={str(i):{"image_url":f"https://images.test/{i}.jpg","text_sha256":hashlib.sha256(b"abc").hexdigest(),
                         "topic_tag":"Дизайн","alt_text":"Зураг"} for i in (1,2,3)}
        sidecar["2"]["text_sha256"]="different"
        coverage=app.metadata_coverage([a,b,c,posted],sidecar,NOW)
        self.assertEqual(coverage["configured_topic_tags"],1)
        self.assertEqual(coverage["configured_alt_images"],2)
        self.assertEqual(coverage["missing_alt_images"],1)
        self.assertEqual(coverage["potential_stale_sidecar_binding"],1)
        self.assertEqual(coverage["posted_with_metadata_evidence"],1)
        self.assertEqual(coverage["posted_requested_alt_text_sent"],1)
        self.assertEqual(coverage["posted_requested_topic_tag_sent"],0)

    def test_preflight_sanitizes_warnings_and_recorded_fields(self):
        data={"checked_at":app.iso(NOW),"posts":[
            {"id":9,"scheduled_at":"2027-01-08 13:00","issues":[
                {"code":"movie_poster_required","severity":"error"},
                {"code":"alt_text_missing","severity":"info"},
                {"code":"http_403","severity":"warning"},
                {"code":"token secret","severity":"error"}],
             "image_probe":{"state":"unverified"},"has_alt_text":False,"has_topic_tag":True}]}
        queue=[row(9,when="2027-01-08 13:00",preflight_issue="movie_poster_required",preflight_alerted_at=app.iso(NOW)),
               row(10,status="failed",error_code="meta_api",error_phase="container_create",
                   error_http_status=400,error_meta_code=100,error_meta_subcode=123)]
        result=app.make_report(queue,NOW,preflight=data)
        self.assertEqual(result["preflight"]["blocked_posts"],1)
        self.assertEqual(result["preflight"]["image_warning_posts"],1)
        self.assertEqual(result["preflight"]["missing_alt"],1)
        self.assertNotIn("token secret",json.dumps(result))
        self.assertEqual(result["upcoming_recorded_issues"][0]["issue"],"recorded_preflight:movie_poster_required")
        self.assertIn("meta_api:http_400:meta_100:sub_123",result["detail"][0]["issue"])



class InsightsTests(unittest.TestCase):
    def test_only_lifetime_values_and_true_zero(self):
        data = {"data": [
            {"name":"views","period":"lifetime","values":[{"value":0}]},
            {"name":"likes","period":"lifetime","values":[{"value":3}]},
            {"name":"quotes","period":"day","values":[{"value":10}]},
            {"name":"shares","period":"lifetime","values":[{"value":True}]},
        ]}
        result = app.parse_metrics(data)
        self.assertEqual(result["views"],0)
        self.assertEqual(result["likes"],3)
        self.assertIsNone(result["quotes"])
        self.assertIsNone(result["shares"])
        self.assertIsNone(result["reposts"])

    def test_candidates_skip_unpublished_malformed_expired_and_duplicate(self):
        due = "2027-01-07 11:00"
        queue = [
            row(1,due,status="posted",threads_id="111",posted_at=due),
            row(2,due,status="posted",threads_id="111",posted_at=due),
            row(3,due,status="posted",threads_id="bad/path",posted_at=due),
            row(4,due,status="pending",threads_id="444",posted_at=due),
            row(5,due,status="posted",threads_id="555",posted_at="2027-01-07 08:00"),
            row(6,due,status="posted",threads_id="666",posted_at=due),
        ]
        observed = dict(id=6,threads_id="666",posted_at=due,observed_at=app.iso(NOW),
                        metrics={"likes":0})
        previous = app.clean_observations([observed],NOW)
        candidates = app.insights_candidates(queue, previous, NOW, 24, 1)
        self.assertEqual([p["id"] for p in candidates], [1])
        response=Mock(status_code=200)
        response.json.return_value={"data":[{"name":"views","period":"lifetime","values":[{"value":12}]}]}
        session=Mock()
        session.get.return_value=response
        actual, report=app.collect_insights(queue, previous, NOW,24,1,"example-token",session,
                                            clock=lambda:NOW+timedelta(seconds=10))
        self.assertEqual(report["captured"],1)
        session.get.assert_called_once()
        self.assertIn("/111/insights",session.get.call_args.args[0])
        self.assertNotIn("example-token",json.dumps(actual))
        self.assertEqual(actual[-1]["age_hours"],24.003)
        comparison = app.compare_insights(queue,actual,24,1)
        self.assertEqual(comparison["comparable_n"],2)
        self.assertEqual(comparison["groups"][0]["metrics"]["views"], {"n":1,"mean":12})
        self.assertEqual(comparison["groups"][0]["metrics"]["likes"], {"n":1,"mean":0})
        self.assertEqual(comparison["groups"][0]["metrics"]["shares"], {"n":0,"mean":None})
        self.assertEqual(comparison["groups"][0]["complete_interaction_n"],0)
        self.assertEqual(app.compare_insights(queue,actual,48,1)["comparable_n"],0)

    def test_permission_denial_stops_and_does_not_leak(self):
        posts=[row(i,status="posted",threads_id=str(i),posted_at="2027-01-07 11:00") for i in (1,2)]
        s=Mock()
        s.get.return_value=Mock(status_code=400)
        s.get.return_value.json.return_value={"error":{"code":190,"message":"token=secret"}}
        result, report=app.collect_insights(posts, [], NOW,24,1,"secret",s,clock=lambda:NOW)
        self.assertEqual(s.get.call_count,1)
        self.assertEqual(result,[])
        self.assertEqual(report["errors"],{"permission_or_token_unavailable":1})
        self.assertNotIn("secret",json.dumps(report))

    def test_missing_token_is_no_network(self):
        s=Mock()
        _, report=app.collect_insights([],[],NOW,24,1,"",s,clock=lambda:NOW)
        s.get.assert_not_called()
        self.assertEqual(report["state"],"token_unavailable")


class SheetTests(unittest.TestCase):
    def test_insights_dashboard_requires_separate_confirmed_destination(self):
        base={"THREADS_SHEET_ID":"source-X","THREADS_SHEET_GID":"123"}
        self.assertEqual(app.dashboard_destination(base),("source-X","123",False))
        for extra in ({},{"THREADS_DASHBOARD_PRIVATE_CONFIRMED":"true"},
                      {"THREADS_DASHBOARD_SHEET_ID":"private-X"},
                      {"THREADS_DASHBOARD_SHEET_ID":"source-X","THREADS_DASHBOARD_PRIVATE_CONFIRMED":"true"}):
            with self.assertRaises(ValueError):
                app.dashboard_destination({**base,**extra},requires_private=True)
        confirmed={**base,"THREADS_DASHBOARD_SHEET_ID":"private-X","THREADS_DASHBOARD_PRIVATE_CONFIRMED":"true"}
        self.assertEqual(app.dashboard_destination(confirmed,requires_private=True),("private-X",None,True))

    def test_cli_insights_dashboard_without_gate_calls_no_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"q.json"
            path.write_text(json.dumps([row(1)]))
            with patch.dict(os.environ,{"THREADS_SHEET_ID":"source-X","THREADS_SHEET_GID":"123"},clear=True), \
                 patch("threads_post.google_sheet_session",side_effect=AssertionError("remote write")), \
                 patch("requests.Session",side_effect=AssertionError("remote read")):
                self.assertEqual(app.main(["--queue",str(path),"--write-dashboard","--collect-insights"]),1)

    def test_tab_collision_rejected_before_write(self):
        google=Mock(side_effect=[
            {"sheets":[{"properties":{"title":app.DASHBOARD_TITLE,"sheetId":100,
                                       "gridProperties":{"columnCount":26,"rowCount":1000}}}]},
            {"valueRanges":[{"values":[["user content"]]}]},
        ])
        with self.assertRaises(ValueError):
            app.read_dashboard(None,"example",google,"123")
        self.assertTrue(all(call.args[1]=="GET" for call in google.call_args_list))

    def test_publication_source_gid_rejected(self):
        google=Mock(return_value={"sheets":[{"properties":{"title":app.DASHBOARD_TITLE,"sheetId":100}}]})
        with self.assertRaises(ValueError):
            app.read_dashboard(None,"example",google,"100")
        google.assert_called_once()

    def test_existing_tab_atomic_range_and_ids_are_strings(self):
        r = [[app.DASHBOARD_MARKER, "Title"], [1,"18112345678901234","=1+2"]]
        original=[[app.DASHBOARD_MARKER], ["old"], ["stale"]]
        meta={"sheetId":55,"gridProperties":{"rowCount":1000,"columnCount":26}}
        google=Mock()
        gid=app.write_dashboard(None,"example",google,meta,original,set(),r)
        self.assertEqual(gid,55)
        google.assert_called_once()
        requests=google.call_args.kwargs["json"]["requests"]
        self.assertEqual(len(requests),1)
        payload=requests[0]["updateCells"]
        self.assertEqual(payload["range"]["sheetId"],55)
        self.assertEqual(payload["range"]["endRowIndex"],3)
        self.assertEqual(payload["fields"],"userEnteredValue")
        self.assertEqual(payload["rows"][1]["values"][1]["userEnteredValue"]["stringValue"],"18112345678901234")
        self.assertEqual(payload["rows"][1]["values"][2]["userEnteredValue"]["stringValue"],"=1+2")

    def test_new_tab_created_and_populated_atomically(self):
        google=Mock()
        gid=app.write_dashboard(None,"example",google,None,[], {1,2},[[app.DASHBOARD_MARKER]])
        req=google.call_args.kwargs["json"]["requests"]
        self.assertEqual(req[0]["addSheet"]["properties"]["title"],app.DASHBOARD_TITLE)
        self.assertEqual(req[0]["addSheet"]["properties"]["sheetId"],gid)
        self.assertEqual(req[1]["updateCells"]["range"]["sheetId"],gid)
        google.assert_called_once()

    def test_dashboard_observations_roundtrip(self):
        vals={"views":0,"likes":3,"reposts":None}
        obs=app.clean_observations([dict(id=1,threads_id="18112345678901234",posted_at="2027-01-07 11:00",
                                    observed_at=app.iso(NOW),metrics=vals)],NOW)
        data=app.make_report([],NOW,observations=obs)
        dashboard=app.dashboard_rows(data)
        previous=app.clean_observations(app.observations_from_dashboard(dashboard),NOW)
        self.assertEqual(previous,obs)

    def test_cli_default_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"q.json"
            out=Path(tmp)/"report.csv"
            path.write_text(json.dumps([row(1,status="posted",threads_id="1",posted_at="2027-01-07 19:04")]))
            with patch("threads_post.google_sheet_session",side_effect=AssertionError("remote write")), \
                 patch("requests.Session",side_effect=AssertionError("remote read")):
                self.assertEqual(app.main(["--queue",str(path),"--as-of",app.iso(NOW),"--output-csv",str(out)]),0)
            self.assertIn(app.DASHBOARD_MARKER,out.read_text(encoding="utf-8-sig"))
            self.assertEqual(len(app.read_queue(path)),1)

if __name__ == "__main__":
    unittest.main()
