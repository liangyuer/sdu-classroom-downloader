"""Privacy boundaries using only temporary directories and synthetic data."""
import asyncio
from contextlib import chdir
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from sdu_vod.api import Platform
from sdu_vod.browser import browse, logout, save_session, Recorder, auth_lock
from sdu_vod.cli import parser
from sdu_vod.config import API, Config
from sdu_vod.security import private_dir, safe_url, shape, write_json


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = Config(home=self.root / "local", output=self.root / "output")

    def test_all_fixtures_are_synthetic(self):
        fixtures = list(Path(__file__).with_name("fixtures").glob("*.json"))
        self.assertTrue(fixtures)
        for path in fixtures:
            self.assertIs(json.loads(path.read_text(encoding="utf8"))["synthetic"], True)

    def test_no_values_or_stable_identifiers_in_shape(self):
        def body(n):
            return {"records": [{"id": n, "teclId": n, "vodId": n, "viewNum": n,
                                  "verify": bool(n), "courBeginTime": str(n), str(n): n}] * (n+1),
                    "timestamp": n, "token": {"id": n}}
        self.assertEqual(shape(body(0)), shape(body(7)))
        self.assertEqual(shape(body(7))["records"][0]["id"], "<number>")
        for url in ["https://a.example.invalid/x", API + "/v1/random/1234",
                    API + "-ui/static/js/name.js"]:
            self.assertEqual(safe_url(url), "<other>")
        route = API + "/v1/subject_vod_list"
        self.assertEqual(safe_url(route+"?teclIds=456&courBeginTime=2099-12-22&private=hi"),
                         safe_url(route+"?courBeginTime=2099-01-01&teclIds=884"))

    def test_recorder_exports_only_known_schema(self):
        rec = Recorder()
        resp = Mock(url=API+"/v1/courseInfo?courseId=726&secret=xyz", status=200)
        resp.request.method = "GET"
        resp.request.resource_type = "xhr"
        resp.request.all_headers = AsyncMock(return_value={"jwt-token": "secret"})
        resp.headers = {"content-type": "application/json; xyz"}
        resp.body = AsyncMock(return_value=b'{"id":726, "courName":"xyz", "dynamic726":42}')
        asyncio.run(rec.record(resp))
        asyncio.run(rec.record(resp))
        self.assertEqual(len(rec.events), 1)
        self.assertEqual(rec.events[0]["response_shape"], {"id": "<number>", "courName": "<string>"})
        for secret in ["726", "xyz", "secret", "dynamic"]:
            self.assertNotIn(secret, json.dumps(rec.events))

    def test_default_and_legacy_config_keep_auth_outside_project(self):
        with chdir(self.root):
            self.assertTrue(Config().home.is_absolute())
            old = Config(home=Path(".sdu-vod"))
            self.assertEqual(old.auth, Config().auth)
            self.assertFalse(old.auth.is_relative_to(self.root))
        self.assertTrue(self.cfg.auth.is_relative_to(self.cfg.home))

    def test_existing_overpermissive_directory_rejected(self):
        home = self.cfg.home
        private_dir(home)
        if os.name == "nt":
            import win32security as sec
            import ntsecuritycon
            acl = sec.ACL()
            acl.AddAccessAllowedAce(sec.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS,
                                    sec.CreateWellKnownSid(sec.WinWorldSid))
            sec.SetNamedSecurityInfo(str(home), sec.SE_FILE_OBJECT,
                                     sec.DACL_SECURITY_INFORMATION, None, None, acl, None)
        else:
            home.chmod(0o755)
        with self.assertRaises(ValueError):
            private_dir(home)

    def test_session_round_trip_and_logout_preserve_other_files(self):
        cfg = self.cfg
        rec = Recorder()
        rec.headers = {"jwt-token": "fake", "ignored": "secret"}
        context = Mock()
        context.cookies = AsyncMock(return_value=[])
        before = os.environ.get("TMPDIR")
        with patch("sdu_vod.browser._browse", new_callable=AsyncMock):
            asyncio.run(browse(cfg))
        self.assertEqual(before, os.environ.get("TMPDIR"))
        asyncio.run(save_session(context, rec, cfg))
        context.storage_state.assert_not_called()
        session = cfg.auth / "session.json"
        data = json.loads(session.read_text(encoding="utf8"))
        self.assertEqual(data, {"storage": {"cookies": []}, "headers": {"jwt-token": "fake"}})
        def handle(request):
            self.assertEqual(request.headers["jwt-token"], "fake")
            return httpx.Response(200, json={"status":200,"result":{"user":True}})
        p = Platform(cfg, transport=httpx.MockTransport(handle))
        self.addCleanup(p.close)
        self.assertTrue(p.check_login())
        for part in ["browser", "tmp"]:
            (cfg.auth / part / "state").write_text("test")
        cfg.output.mkdir()
        keep = [cfg.home / "jobs.sqlite3", cfg.output / "record.m4a", cfg.home / "session.json"]
        for path in keep:
            path.touch()
        with auth_lock(cfg.home), self.assertRaises(ValueError):
            logout(cfg)
        self.assertTrue(session.exists())
        logout(cfg)
        logout(cfg)
        self.assertTrue(all(path.exists() for path in keep))
        for item in ("browser", "session.json", "tmp"):
            self.assertFalse((cfg.auth / item).exists())

    def test_no_deletion_without_application_marker(self):
        private_dir(self.cfg.auth)
        path = self.cfg.auth / "session.json"
        path.touch()
        with self.assertRaises(ValueError):
            logout(self.cfg)
        self.assertTrue(path.exists())

    def test_legacy_cleanup_only_by_explicit_selection(self):
        self.assertFalse(parser().parse_args(["logout"]).legacy)
        with chdir(self.root):
            old = Path(".sdu-vod")
            private_dir(old)
            private_dir(old / "browser")
            (old / "browser" / "Local State").touch()
            (old / "jobs.sqlite3").touch()
            write_json(old / "session.json", {"storage": {}, "session_storage": {}, "saved_at": 0}, private=True)
            logout(self.cfg)
            self.assertTrue((old / "session.json").exists())
            logout(self.cfg, legacy=True)
            self.assertTrue((old / "jobs.sqlite3").exists())
            self.assertFalse((old / "session.json").exists())
            self.assertFalse((old / "browser").exists())
