"""Exercise the real MP4 parser, range transport, journal and FFmpeg offline."""
from pathlib import Path
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import httpx

from sdu_vod.api import Platform
from sdu_vod.audio import probe_audio, run_audio_downloads
from sdu_vod.config import Config, ORIGIN


class AudioIntegration(unittest.TestCase):
    def test_batch_relocation_view_and_transcode(self):
        cfg = Config.load(Path("config.toml"))
        if not all(shutil.which(tool) for tool in (cfg.ffmpeg,cfg.ffprobe)):
            self.skipTest("FFmpeg and ffprobe required for offline media test")
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cfg.home=root/"private"
            cfg.output=root/"first"
            cfg.concurrency=2
            cfg.retries=0
            sample=root/"sample.mp4"
            subprocess.run([cfg.ffmpeg,"-nostdin","-v","error","-f","lavfi","-i","color=size=160x90:rate=10",
                            "-f","lavfi","-i","sine=frequency=440:sample_rate=16000","-t","2",
                            "-c:v","mpeg4","-c:a","aac","-movflags","+faststart",str(sample)],check=True)
            raw=sample.read_bytes()
            reads=[]
            def serve(req):
                match=re.fullmatch(r"bytes=(\d+)-(\d+)",req.headers["range"])
                start,stop=map(int,match.groups())
                stop=min(stop,len(raw)-1)
                reads.append(req.url.path)
                return httpx.Response(206,headers={"etag":'"test"',"Content-Range":f"bytes {start}-{stop}/{len(raw)}"},content=raw[start:stop+1])
            def client(cfg):
                p=Platform(cfg,transport=httpx.MockTransport(serve),state={"storage":{}})
                p.detail=lambda vid:{"id":vid,"teclId":1,"courName":"sample","courBeginTime":"2099-01-01",
                    "subjId":1,"letiId":1,"courseVodViewList":[{"viewNum":v,"courId":vid,"vodId":v+1,
                    "url":ORIGIN+f"/sample-{v}.mp4"} for v in (1,3)]}
                return p
            items=[({"id":n,"teclId":1},"test") for n in (1,2)]
            with patch("sdu_vod.audio.Platform",side_effect=client):
                self.assertEqual(run_audio_downloads(cfg,items),0)
                self.assertEqual(len(list(cfg.output.rglob("*.m4a"))),2)
                self.assertEqual(set(reads),{"/sample-3.mp4"})
                reads.clear()
                self.assertEqual(run_audio_downloads(cfg,items),0)
                self.assertEqual(run_audio_downloads(cfg,items[:1],fmt="mp3"),0)
                self.assertEqual(reads,[])
                metadata=next(cfg.output.rglob("metadata_1.audio.json"))
                doc=json.loads(metadata.read_text(encoding="utf8"))
                self.assertEqual(set(doc["formats"]),{"mp3","m4a"})
                for item in doc["outputs"]+[v[0] for v in doc["formats"].values()]:
                    self.assertEqual(item["path"],Path(item["path"]).name)
                    self.assertTrue((metadata.parent/item["path"]).is_file())
                mp3=next(cfg.output.rglob("*.mp3"))
                self.assertAlmostEqual(float(probe_audio(mp3,cfg)["format"]["duration"]),2,delta=0.25)
                self.assertEqual(run_audio_downloads(cfg,items[:1],view=1),0)
                self.assertEqual(set(reads),{"/sample-1.mp4"})
                self.assertEqual(len(list(cfg.output.rglob("*.m4a"))),3)
                cfg.output=root/"second"
                self.assertEqual(run_audio_downloads(cfg,items[:1]),0)
                self.assertEqual(len(list(cfg.output.rglob("*.m4a"))),1)
                result=next(cfg.output.rglob("*.m4a"))
                subprocess.run([cfg.ffmpeg,"-v","error","-xerror","-i",str(result),"-f","null","-"],check=True)
