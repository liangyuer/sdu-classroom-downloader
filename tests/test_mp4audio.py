"""Synthetic structural MP4 tests; real recordings are verified separately via FFmpeg."""
import json
from pathlib import Path
import struct
import tempfile
from threading import Event
import unittest

from sdu_vod.api import PermissionDenied,SchemaChanged
from sdu_vod.mp4audio import atom,boxes,child,LocalSource,read_movie,audio_plan,extract,NoAudioTrack,DownloadCancelled


def movie():
    ftyp=atom(b"ftyp",b"M4A \0\0\0\0isom")
    samples=[b"AAA",b"BBBB",b"CCCCC"]
    payload=bytearray()
    offsets=[]
    for sample in samples:
        offsets.append(len(ftyp)+8+len(payload))
        payload.extend(sample)
        payload.extend(b"V"*(33*1024))
    stsd=atom(b"stsd",b"\0"*4+struct.pack(">I",1)+atom(b"mp4a",b"\0"*28))
    stsz=atom(b"stsz",b"\0"*4+struct.pack(">II3I",0,3,3,4,5))
    stsc=atom(b"stsc",b"\0"*4+struct.pack(">IIII",1,1,1,1))
    stco=atom(b"stco",b"\0"*4+struct.pack(">I3I",3,*offsets))
    stbl=atom(b"stbl",stsd+stsz+stsc+stco)
    hdlr=atom(b"hdlr",b"\0"*8+b"soun"+b"\0"*12)
    track=atom(b"trak",atom(b"mdia",hdlr+atom(b"minf",stbl)))
    moov=atom(b"moov",atom(b"mvhd",b"\0"*32)+track)
    return ftyp+atom(b"mdat",bytes(payload))+moov,offsets,samples


class AudioStructure(unittest.TestCase):
    def test_invalid_checkpoint_is_replaced_instead_of_aborting(self):
        raw,_,samples=movie()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"source.mp4"
            path.write_bytes(raw)
            out=Path(tmp)/"out.m4a"
            for invalid in ("{", "null", '{"chunks":"broken"}'):
                out.with_suffix(".m4a.resume.json").write_text(invalid)
                out.with_suffix(".m4a.part").write_bytes(b"stale")
                extract(LocalSource(path),out)
                self.assertIn(b"".join(samples),out.read_bytes())
                self.assertNotIn(b"stale",out.read_bytes())

    def test_truncated_movie_is_a_controlled_failure(self):
        with self.assertRaises(SchemaChanged):
            audio_plan(b"",b"",0)

    def test_rebuild_preserves_audio_bytes_and_removes_video_data(self):
        raw,_,samples=movie()
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.mp4"; source.write_bytes(raw)
            out=Path(tmp)/"out.m4a"
            stats=extract(LocalSource(source),out)
            result=out.read_bytes()
            mdat=next(b for b in boxes(result) if b.kind==b"mdat")
            self.assertEqual(result[mdat.body:mdat.end],b"".join(samples))
            self.assertEqual(stats["audio_bytes"],12)
            self.assertLess(len(result),len(raw)//10)
            # Re-parse our result: the rewritten chunk offsets must find exactly the same samples.
            ftyp,moov=read_movie(LocalSource(out))
            _,chunks,_=audio_plan(ftyp,moov,len(result))
            self.assertEqual([result[p:p+n] for p,n in chunks],samples)

    def test_resume_truncates_uncheckpointed_bytes(self):
        raw,offsets,samples=movie()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"source.mp4"; path.write_bytes(raw)
            class Failing(LocalSource):
                def read(self,start,length):
                    if start==offsets[1]:
                        raise OSError("simulated interruption")
                    return super().read(start,length)
            out=Path(tmp)/"out.m4a"
            with self.assertRaises(OSError):
                extract(Failing(path),out)
            checkpoint=out.with_suffix(".m4a.resume.json")
            self.assertEqual(json.loads(checkpoint.read_text())["chunks"],1)
            with out.with_suffix(".m4a.part").open("ab") as f:
                f.write(b"uncheckpointed")
            extract(LocalSource(path),out)
            self.assertFalse(checkpoint.exists())
            result=out.read_bytes()
            mdat=next(b for b in boxes(result) if b.kind==b"mdat")
            self.assertEqual(result[mdat.body:mdat.end],b"".join(samples))

    def test_drm_marker_refused_and_bad_sizes_rejected(self):
        raw,_,_=movie()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"source.mp4"; path.write_bytes(raw)
            ftyp,moov=read_movie(LocalSource(path))
            bad=atom(b"moov",moov[8:]+atom(b"pssh",b"example"))
            with self.assertRaises(PermissionDenied):
                audio_plan(ftyp,bad,len(raw))
        with self.assertRaises(SchemaChanged):
            list(boxes(b"\0\0\0\x04moov"))

    def test_no_audio_and_cancellation(self):
        raw,_,_=movie()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"source.mp4"; path.write_bytes(raw)
            ftyp,moov=read_movie(LocalSource(path))
            with self.assertRaises(NoAudioTrack):
                audio_plan(ftyp,moov.replace(b"soun",b"vide"),len(raw))
            cancel=Event(); cancel.set()
            with self.assertRaises(DownloadCancelled):
                extract(LocalSource(path),Path(tmp)/"cancelled.m4a",cancel=cancel)
