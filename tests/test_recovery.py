"""Regression tests for authentication, output selection, and batch isolation."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

import httpx

from sdu_vod.api import Platform, LoginRequired, PermissionDenied, VodError
from sdu_vod.audio import initial_detail, run_audio_downloads
from sdu_vod.config import Config
from sdu_vod.download import Journal
from sdu_vod.security import file_hash, private_dir, write_json


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        workspace=TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root=Path(workspace.name)
        self.cfg=Config(home=root/"private",output=root/"out",retries=0)

    def test_expired_identity_500_is_not_a_generic_server_error(self):
        for message,exception in [("用户未登录或登录已过期",LoginRequired),("服务器繁忙",VodError)]:
            transport=httpx.MockTransport(lambda req:httpx.Response(500,json={"status":500,"code":"-1","message":message}))
            p=Platform(self.cfg,transport=transport,state={"storage":{}})
            self.addCleanup(p.close)
            with self.assertRaises(VodError) as caught:
                p.check_login()
            self.assertIs(type(caught.exception),exception)

    def test_corrupt_session_can_be_reauthenticated(self):
        private_dir(self.cfg.auth)
        for body in ["{","[]","null"]:
            write_json(self.cfg.auth/"session.json", None, private=True)
            (self.cfg.auth/"session.json").write_text(body)
            with self.assertRaises(LoginRequired):
                Platform(self.cfg)

    def test_previous_destination_does_not_suppress_new_one(self):
        j=Journal(self.cfg.home)
        base="audio:1:2:m4a"
        first=self.cfg.home/"one.m4a"
        second=self.cfg.home/"two.m4a"
        first.write_bytes(b"audio")
        j.mark(base,"complete",[{"path":str(first.resolve()),"size":5,"sha256":file_hash(first)}])
        self.assertFalse(j.complete(base,second))
        alternate=j.destination_key(base,second)
        self.assertNotEqual(base,alternate)
        second.write_bytes(b"audio")
        j.mark(alternate,"complete",[{"path":str(second.resolve()),"size":5,"sha256":file_hash(second)}])
        self.assertTrue(j.complete(j.destination_key(base,first),first))
        self.assertTrue(j.complete(j.destination_key(base,second),second))
        second.write_bytes(b"other")
        self.assertFalse(j.complete(alternate,second))

    def test_transient_detail_failure_retries_but_permission_does_not(self):
        cancel=Mock()
        cancel.wait.return_value=False
        p=Mock()
        p.detail.side_effect=[httpx.ReadTimeout("timeout"),{"id":1},PermissionDenied("denied")]
        self.assertEqual(initial_detail(p,1,1,cancel),{"id":1})
        with self.assertRaises(PermissionDenied):
            initial_detail(p,1,3,cancel)
        self.assertEqual(p.detail.call_count,3)

    def test_sqlite_handles_are_closed_after_each_transaction(self):
        import sqlite3
        j=Journal(self.cfg.home)
        with j.connect() as db:
            db.execute("SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")

    def test_network_failure_before_journal_record_does_not_abort_batch(self):
        rows=[({"id":1},"A"),({"id":2},"B")]
        failures=[]
        with patch("sdu_vod.audio.shutil.which",return_value="ok"),patch("sdu_vod.audio.audio_job",side_effect=[httpx.ReadTimeout("secret"),{"status":"complete"}]),patch("sdu_vod.audio.console") as output:
            self.assertEqual(run_audio_downloads(self.cfg,rows,failed_items=failures),1)
        self.assertEqual(failures,rows[:1])
        self.assertNotIn("secret",str(output.print.call_args_list))
        self.assertFalse((self.cfg.home/"download.lock").exists())
