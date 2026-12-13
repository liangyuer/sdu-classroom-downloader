"""Real anonymous-response fixtures + explicitly synthetic source-contract tests."""
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from sdu_vod.api import Platform, LoginRequired, PermissionDenied, SchemaChanged, VodError, detail_ids, filter_dates
from sdu_vod.config import API, Config
from sdu_vod.download import fetch_file, Journal, _open_stream
from sdu_vod.security import filename, shape, safe_url

ROOT = Path(__file__).resolve().parents[1]
EMPTY = {"storage": {"cookies": []}, "headers": {}, "session_storage": {}}


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(home=Path(self.tmp.name) / "private")

    def tearDown(self):
        self.tmp.cleanup()

    def platform(self, fn, state=None):
        p = Platform(self.cfg, transport=httpx.MockTransport(fn), state=state or EMPTY)
        self.addCleanup(p.close)
        return p

    def test_synthetic_anonymous_401(self):
        body = json.loads((ROOT / "tests/fixtures/anonymous.json").read_text(encoding="utf-8"))["data"]
        p = self.platform(lambda r: httpx.Response(401, json=body))
        with self.assertRaises(LoginRequired):
            p.terms()

    def test_url_id_is_teaching_class(self):
        base = "https://kdzdb.wh.sdu.edu.cn/jy-application-vod-he-ui/#/video-detail?id=801"
        self.assertEqual(detail_ids(base), ("801", None))
        self.assertEqual(detail_ids(base + "&courseId=42"), ("801", "42"))
        with self.assertRaises(VodError):
            detail_ids(base.replace("kdzdb.wh.sdu.edu.cn", "example.com"))

    def test_source_contract_pagination_and_duplicate_page_guard(self):
        # Synthetic responses: field names and parameters come from shipped Vue code.
        calls = []
        def handler(r):
            calls.append(dict(r.url.params))
            index = int(r.url.params["page.pageIndex"])
            return httpx.Response(200, json={"status":200,"data":{"records":[{"id":index}],"rowCount":2}})
        self.assertEqual([r["id"] for r in self.platform(handler).videos("801")], [1,2])
        self.assertEqual(calls[0]["teclIds"], "801")
        p = self.platform(lambda r: httpx.Response(200, json={"status":200,"data":{"records":[{"id":1}],"rowCount":3}}))
        with self.assertRaises(SchemaChanged):
            p.videos("801")

    def test_permission_refusal_no_detail_fetch(self):
        calls = []
        def handler(r):
            calls.append(r.url.path)
            return httpx.Response(200, json={"status":200,"data":{"verify":False}})
        with self.assertRaises(PermissionDenied):
            self.platform(handler).detail("10")
        self.assertEqual(len(calls), 1)

    def test_vod_disable_and_invalid_ids_stop_before_download(self):
        calls = []
        def handler(r):
            calls.append(r.url.path)
            return httpx.Response(200,json={"verify":True,"vodEnable":0})
        p = self.platform(handler)
        with self.assertRaises(PermissionDenied):
            p.detail("10")
        with self.assertRaises(VodError):
            p.detail("../secret")
        with self.assertRaises(VodError):
            p.videos("../secret")
        self.assertEqual(len(calls),1)

    def test_official_download_url_contract_multiview(self):
        d = {"id":10, "courName":"课程 & ?", "teclId":801,"subjId":8,"letiId":2,"tecCode":["example"], "courseVodViewList":[{"courId":10,"vodId":100,"viewNum":0},{"courId":10,"vodId":103,"viewNum":3}]}
        streams = self.platform(lambda r: httpx.Response(500)).streams(d)
        self.assertEqual([x["label"] for x in streams], ["教师", "PPT"])
        u = httpx.URL(streams[0]["url"])
        self.assertEqual(u.path, "/jy-application-vod-he/v1/vod/files")
        self.assertEqual(u.params["fileName"], "课程 & ?_教师视角")
        self.assertEqual(u.params["teacCodes"], "example")

    def test_scoped_credentials_after_redirect(self):
        state = {**EMPTY, "headers":{"jwt-token":"DO_NOT_LEAK"}, "storage":{"cookies":[{"name":"CAS","value":"SENSITIVE","domain":"pass.sdu.edu.cn","path":"/","secure":True,"expires":-1}]}}
        calls = []
        def handler(r):
            calls.append(r)
            if len(calls) == 1:
                return httpx.Response(302, headers={"location":"https://media.example.edu/a.mp4"})
            return httpx.Response(200, content=b"video")
        response = _open_stream(self.platform(handler, state), API + "/v1/vod/files", {})
        response.close()
        self.assertEqual(calls[0].headers["jwt-token"], "DO_NOT_LEAK")
        self.assertNotIn("jwt-token", calls[1].headers)
        self.assertNotIn("cookie", calls[1].headers)

    def test_resume_and_range_ignored_restart(self):
        output = Path(self.tmp.name) / "lecture.payload"
        output.with_suffix(".part").write_bytes(b"abcdef")
        output.with_suffix(".resume.json").write_text(json.dumps({"etag":'"one"'}))
        def handler(r):
            self.assertTrue(r.headers["range"].startswith("bytes=6-"))
            return httpx.Response(206, headers={"etag":'"one"',"content-range":"bytes 6-9/10","content-length":"4"}, content=b"ghij")
        fetch_file(self.platform(handler), "https://media.example.edu/a", output)
        self.assertEqual(output.read_bytes(), b"abcdefghij")
        output.with_suffix(".part").write_bytes(b"old")
        output.with_suffix(".resume.json").write_text(json.dumps({"etag":'"old"'}))
        fetch_file(self.platform(lambda r: httpx.Response(200, content=b"NEW", headers={"etag":'"new"'})), "https://media.example.edu/a", output)
        self.assertEqual(output.read_bytes(), b"NEW")

    def test_etag_mismatch_cannot_corrupt_file(self):
        output = Path(self.tmp.name) / "lecture.payload"
        output.with_suffix(".part").write_bytes(b"old")
        output.with_suffix(".resume.json").write_text(json.dumps({"etag":'"old"'}))
        p = self.platform(lambda r: httpx.Response(206, headers={"etag":'"new"',"content-range":"bytes 3-5/6"}, content=b"new"))
        with self.assertRaises(VodError):
            fetch_file(p, "https://media.example.edu/a", output)
        self.assertFalse(output.exists())
        self.assertFalse(output.with_suffix(".part").exists())

    def test_html_and_forbidden_not_saved_as_video(self):
        output = Path(self.tmp.name) / "bad.payload"
        for response, error in [(httpx.Response(200, content=b"<html>", headers={"content-type":"text/html"}), SchemaChanged), (httpx.Response(403), PermissionDenied)]:
            with self.assertRaises(error):
                fetch_file(self.platform(lambda r: response), API + "/v1/vod/files", output)
            self.assertFalse(output.exists())

    def test_auth_pii_media_urls_absent_in_diagnostic(self):
        example = {"token":"SECRET_A", "data":{"jwt_token":"SECRET_B", "url":"https://media.test/SECRET_C.mp4?sig=SECRET_D", "teacherName":"SECRET_E", "message":"SECRET_F", "unknown":{"SECRET_G":"SECRET_H"}}}
        result = json.dumps(shape(example))
        for suffix in "ABCDEFGH":
            self.assertNotIn("SECRET_"+suffix, result)
        url = safe_url("https://pass.sdu.edu.cn/cas/login?ticket=SECRET&service=SECRET")
        self.assertNotIn("SECRET", url)
        self.assertNotIn("access", safe_url("https://media.test/access.mp4?abc=def"))

    def test_dates_and_filename(self):
        self.assertEqual(filename("CON.txt"), "_CON.txt")
        self.assertNotIn("/",filename("a/b"))
        items = [{"id":1,"courBeginTime":"2099-09-10 08:00:00"},{"id":2,"courBeginTime":"2099-10-10 08:00:00"}]
        self.assertEqual([x["id"] for x in filter_dates(items, date(2099,9,1),date(2099,9,30))],[1])
        with self.assertRaises(SchemaChanged):
            filter_dates([{"id":3}],date(2099,9,1))


if __name__ == "__main__":
    unittest.main()
