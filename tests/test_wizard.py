"""Workflow tests exercise selections and recovery without opening school login or downloading all."""
from datetime import date
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rich.console import Console

from sdu_vod.api import LoginRequired
from sdu_vod.cli import parser
from sdu_vod.security import private_dir
from sdu_vod.config import Config
from sdu_vod.wizard import parse_selection,read_authenticated,run_wizard,download_queue,select_replays


def videos(cid,start,count):
    return [{"id":start+i,"teclId":cid,"courBeginTime":f"2099-09-{i+1:02d} 08:00:00","subjName":"测试课程"} for i in range(count)]


class WizardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg=Config(home=Path(self.tmp.name)/"private",output=Path(self.tmp.name)/"audio")
        private_dir(self.cfg.auth)
        (self.cfg.auth/"session.json").write_text("{}")
        self.console=Console(file=StringIO(),width=110)
        self.course_rows=[{"id":10,"subjName":"课程甲","teclName":"甲班"},{"id":20,"subjName":"课程乙","teclName":"乙班"}]
        self.rows={10:videos(10,100,5),20:videos(20,200,3)}
        self.platform=Mock()
        self.platform.courses.return_value=self.course_rows
        self.platform.videos.side_effect=lambda cid:self.rows[cid]

    def run_flow(self,answers,confirms=(True,False),runner=None):
        runner=runner or Mock(return_value=0)
        with patch("sdu_vod.wizard.Platform",return_value=self.platform),patch("sdu_vod.wizard.Prompt.ask",side_effect=answers),patch("sdu_vod.wizard.Confirm.ask",side_effect=confirms),patch("sdu_vod.wizard.shutil.which",return_value="tool"),patch("sdu_vod.wizard.run_audio_downloads",runner),patch("sdu_vod.wizard.console",self.console):
            code=run_wizard(self.cfg,require_tty=False)
        return code,runner

    def test_indices_accept_ranges_all_and_reject_out_of_bounds(self):
        self.assertEqual(parse_selection("1，3-5,3",5),[0,2,3,4])
        self.assertEqual(parse_selection("a",3),[0,1,2])
        for text in ("0","1-9","3-1","-1","1,,2","x",""):
            with self.assertRaises(ValueError,msg=text):
                parse_selection(text,5)

    def test_default_command_and_old_select_are_available(self):
        self.assertEqual(parser().parse_args([]).command,"wizard")
        self.assertEqual(parser().parse_args(["select"]).command,"select")

    def test_whole_course_path(self):
        code,runner=self.run_flow(["1","1","1","1",str(self.cfg.output)])
        self.assertEqual(code,0)
        self.assertEqual([x[0]["id"] for x in runner.call_args.args[1]],[100,101,102,103,104])
        self.assertEqual(runner.call_args.kwargs["fmt"],"m4a")

    def test_partial_replays_and_mp3(self):
        code,runner=self.run_flow(["1","1","2","2,4-5","2",str(self.cfg.output)])
        self.assertEqual(code,0)
        self.assertEqual([x[0]["id"] for x in runner.call_args.args[1]],[101,103,104])
        self.assertEqual(runner.call_args.kwargs["fmt"],"mp3")

    def test_date_range_path(self):
        _,runner=self.run_flow(["1","1","3","2099-09-02","2099-09-04","1",str(self.cfg.output)])
        self.assertEqual([x[0]["id"] for x in runner.call_args.args[1]],[101,102,103])

    def test_multiple_courses_latest_n(self):
        _,runner=self.run_flow(["1","a","4","2","1",str(self.cfg.output)])
        self.assertEqual([x[0]["id"] for x in runner.call_args.args[1]],[103,104,201,202])

    def test_cancel_does_not_download(self):
        code,runner=self.run_flow(["1","q"],confirms=[])
        self.assertEqual(code,0)
        runner.assert_not_called()

    def test_decline_download_returns_to_course_choice(self):
        code,runner=self.run_flow(["1","1","1","1",str(self.cfg.output),"q"],confirms=[False])
        self.assertEqual(code,0)
        runner.assert_not_called()

    def test_initial_login_missing_and_expired_recover_once(self):
        with patch("sdu_vod.wizard.Platform",side_effect=[LoginRequired("expired"),self.platform]),patch("sdu_vod.wizard.login") as login,patch("sdu_vod.wizard.console",self.console):
            self.assertEqual(read_authenticated(self.cfg,lambda p:42),42)
            login.assert_called_once_with(self.cfg)
        self.platform.check_login.side_effect=LoginRequired("expired")
        with patch("sdu_vod.wizard.Platform",return_value=self.platform),patch("sdu_vod.wizard.login") as login,patch("sdu_vod.wizard.console",self.console):
            with self.assertRaises(LoginRequired):
                read_authenticated(self.cfg,lambda p:42)
            login.assert_called_once()

    def test_fresh_user_opens_login_and_continues_flow(self):
        (self.cfg.auth/"session.json").unlink()
        factory=Mock(side_effect=[LoginRequired("missing"),self.platform,self.platform,self.platform])
        with patch("sdu_vod.wizard.Platform",factory),patch("sdu_vod.wizard.login") as login,patch("sdu_vod.wizard.Prompt.ask",side_effect=["1","1","1",str(self.cfg.output)]),patch("sdu_vod.wizard.Confirm.ask",side_effect=[True,False]),patch("sdu_vod.wizard.shutil.which",return_value="tool"),patch("sdu_vod.wizard.run_audio_downloads",return_value=0),patch("sdu_vod.wizard.console",self.console):
            self.assertEqual(run_wizard(self.cfg,require_tty=False),0)
            login.assert_called_once_with(self.cfg)

    def test_failed_items_retry_without_reselecting(self):
        queue=[(row,"课程甲") for row in self.rows[10][:2]]
        def batch(cfg,items,*,fmt,failed_items):
            if len(items)==2:
                failed_items.append(items[1])
            return len(failed_items)
        with patch("sdu_vod.wizard.run_audio_downloads",side_effect=batch) as runner,patch("sdu_vod.wizard.Prompt.ask",return_value="1"),patch("sdu_vod.wizard.console",self.console):
            self.assertEqual(download_queue(self.cfg,queue,"m4a"),0)
            self.assertEqual(len(runner.call_args_list[0].args[1]),2)
            self.assertEqual(len(runner.call_args_list[1].args[1]),1)

    def test_login_expiry_during_download_reuses_same_queue(self):
        queue=[(self.rows[10][0],"课程甲")]
        with patch("sdu_vod.wizard.run_audio_downloads",side_effect=[LoginRequired("expired"),0]) as runner,patch("sdu_vod.wizard.login") as login,patch("sdu_vod.wizard.console",self.console):
            self.assertEqual(download_queue(self.cfg,queue,"m4a"),0)
            self.assertEqual(runner.call_count,2)
            login.assert_called_once_with(self.cfg)

    def test_broken_authentication_does_not_loop(self):
        with patch("sdu_vod.wizard.run_audio_downloads",side_effect=LoginRequired("expired")),patch("sdu_vod.wizard.login") as login,patch("sdu_vod.wizard.console",self.console):
            with self.assertRaises(LoginRequired):
                download_queue(self.cfg,[],"m4a")
            login.assert_called_once()
