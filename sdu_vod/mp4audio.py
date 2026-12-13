"""Extract an unencrypted, non-fragmented MP4 audio track using bounded HTTP ranges.

Rebuild only chunk offsets; retain original sample tables, timestamps and edit lists.
No keys, decryption, ID enumeration or guessed media URLs are involved.
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import struct

from .api import VodError, LoginRequired, PermissionDenied, SchemaChanged
from .download import _open_stream
from .security import write_json


class DownloadCancelled(VodError):
    pass


class NoAudioTrack(VodError):
    pass


@dataclass
class Box:
    start: int
    size: int
    kind: bytes
    header: int

    @property
    def body(self):
        return self.start + self.header

    @property
    def end(self):
        return self.start + self.size


def boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    pos = start
    while pos < end:
        if end - pos < 8:
            raise SchemaChanged("MP4 box 头截断")
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            if end - pos < 16:
                raise SchemaChanged("MP4 64位box头截断")
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise SchemaChanged("MP4 box 长度无效")
        yield Box(pos, size, kind, header)
        pos += size


def child(data, parent, kind):
    found = [b for b in boxes(data, parent.body, parent.end) if b.kind == kind]
    if len(found) != 1:
        raise SchemaChanged("MP4 缺少唯一的 " + kind.decode("ascii", errors="replace"))
    return found[0]


def atom(kind, body):
    size = len(body) + 8
    if size > 0xFFFFFFFF:
        return struct.pack(">I4sQ", 1, kind, len(body)+16) + body
    return struct.pack(">I4s", size, kind) + body


class RangeSource:
    def __init__(self, platform, url):
        self.platform, self.url = platform, url
        self.total = None
        self.validator = None
        self.network_bytes = 0

    def read(self, start, length):
        import re
        if length <= 0 or length > 64 * 1024**2:
            raise SchemaChanged("MP4 读取范围超过安全上限")
        headers = {"Range": f"bytes={start}-{start+length-1}", "Accept-Encoding": "identity"}
        if self.validator:
            headers["If-Range"] = self.validator
        r = _open_stream(self.platform, self.url, headers)
        try:
            if r.status_code == 401:
                raise LoginRequired("音频源登录已失效，请重新 login")
            if r.status_code == 403:
                raise PermissionDenied("平台拒绝访问音频源，未尝试绕过")
            if r.status_code != 206:
                raise VodError(f"音频提取需要有效 Range 响应，实际 HTTP {r.status_code}")
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("content-range", ""))
            if not match or int(match[1]) != start or int(match[2]) != min(start+length-1,int(match[3])-1):
                raise VodError("音频源 Content-Range 不匹配")
            total = int(match[3])
            tag = r.headers.get("etag")
            if tag and tag.startswith("W/"):
                tag = None
            tag = tag or r.headers.get("last-modified")
            if not tag:
                raise VodError("音频源缺少 ETag/Last-Modified，不能安全拼接")
            if self.total is not None and (total != self.total or tag != self.validator):
                raise VodError("音频提取过程中远端文件已改变")
            self.total, self.validator = total, tag
            data = bytearray()
            for block in r.iter_bytes(64*1024):
                data.extend(block)
                if len(data) > length:
                    raise VodError("音频范围响应超出请求长度")
            if len(data) != min(length,total-start):
                raise VodError("音频范围响应不完整，已保留检查点")
            self.network_bytes += len(data)
            return bytes(data)
        finally:
            r.close()


class LocalSource:
    def __init__(self, path):
        self.path = path
        self.total = path.stat().st_size
        self.validator = f"local:{self.total}:{path.stat().st_mtime_ns}"
        self.network_bytes = 0

    def read(self, start, length):
        with self.path.open("rb") as f:
            f.seek(start)
            return f.read(length)


def read_movie(source):
    if hasattr(source,"_movie"):
        return source._movie
    ftyp = None
    moov = None
    pos = 0
    # Top-level sizes let us seek over mdat without downloading any video samples.
    for _ in range(1000):
        head = source.read(pos, 16)
        if len(head) < 8:
            break
        size, kind = struct.unpack_from(">I4s", head)
        header = 8
        if size == 1:
            size = struct.unpack_from(">Q", head, 8)[0]
            header = 16
        elif size == 0:
            size = source.total - pos
        if size < header or pos + size > source.total:
            raise SchemaChanged("MP4 顶层box无效")
        if kind in {b"moof", b"pssh"}:
            raise SchemaChanged("发现分片MP4或DRM标记，当前音频引擎不处理")
        if kind in {b"ftyp",b"moov"}:
            if size > 64*1024**2:
                raise SchemaChanged("MP4 索引超过安全大小")
            data = source.read(pos,size)
            if kind == b"ftyp":
                ftyp = data
            else:
                moov = data
        pos += size
        if pos >= source.total:
            break
    if not ftyp or not moov:
        raise SchemaChanged("未找到 MP4 ftyp/moov 索引")
    source._movie = ftyp,moov
    return source._movie


def audio_plan(ftyp, moov, source_size):
    try:
        return _audio_plan(ftyp, moov, source_size)
    except (StopIteration, struct.error, IndexError):
        raise SchemaChanged("音轨索引缺失或截断") from None


def _audio_plan(ftyp, moov, source_size):
    root = next(boxes(moov))
    if root.kind != b"moov" or root.size != len(moov):
        raise SchemaChanged("MP4 moov 索引无效")
    if any(marker in moov for marker in (b"pssh", b"sinf", b"enca", b"mvex")):
        raise PermissionDenied("发现加密/分片标记；不处理 DRM 或加密音频")
    mvhd = child(moov,root,b"mvhd")
    candidates = []
    for track in boxes(moov,root.body,root.end):
        if track.kind != b"trak":
            continue
        mdia = child(moov,track,b"mdia")
        hdlr = child(moov,mdia,b"hdlr")
        if moov[hdlr.body+8:hdlr.body+12] == b"soun":
            candidates.append((track,mdia))
    if not candidates:
        raise NoAudioTrack("这路画面不含音轨")
    track, mdia = candidates[0]
    stbl = child(moov,child(moov,mdia,b"minf"),b"stbl")
    stsd = child(moov,stbl,b"stsd")
    if moov[stsd.body+4:stsd.body+8] != struct.pack(">I",1):
        raise SchemaChanged("当前仅处理单一音频编码描述")
    entry = next(boxes(moov,stsd.body+8,stsd.end))
    if entry.kind not in {b"mp4a",b"alac"}:
        raise SchemaChanged("音轨编码尚未适配，保留边界而不转为错误音频")
    stsz = child(moov,stbl,b"stsz")
    uniform, count = struct.unpack_from(">II",moov,stsz.body+4)
    if count > 10_000_000 or (not uniform and stsz.end-stsz.body != 12+4*count):
        raise SchemaChanged("音轨样本表异常")
    sizes = [uniform]*count if uniform else list(struct.unpack_from(f">{count}I",moov,stsz.body+12))
    stsc = child(moov,stbl,b"stsc")
    nsc = struct.unpack_from(">I",moov,stsc.body+4)[0]
    if nsc > 1_000_000 or stsc.end-stsc.body != 8+12*nsc or not nsc:
        raise SchemaChanged("音轨分块表异常")
    mapping = [struct.unpack_from(">III",moov,stsc.body+8+i*12) for i in range(nsc)]
    if mapping[0][0] != 1 or any(x[1] == 0 or x[2] != 1 for x in mapping) or any(mapping[i][0] >= mapping[i+1][0] for i in range(nsc-1)):
        raise SchemaChanged("不支持的音轨样本映射")
    offsets = [b for b in boxes(moov,stbl.body,stbl.end) if b.kind in {b"stco",b"co64"}]
    if len(offsets) != 1:
        raise SchemaChanged("音轨缺少唯一分块偏移表")
    table = offsets[0]
    nc = struct.unpack_from(">I",moov,table.body+4)[0]
    width, fmt = (4,"I") if table.kind == b"stco" else (8,"Q")
    if nc > 1_000_000 or table.end-table.body != 8+width*nc:
        raise SchemaChanged("音轨偏移表异常")
    positions = struct.unpack_from(f">{nc}{fmt}",moov,table.body+8)
    chunks, sample, group = [],0,0
    for index, offset in enumerate(positions,1):
        while group+1 < len(mapping) and mapping[group+1][0] <= index:
            group += 1
        number = mapping[group][1]
        if sample + number > count:
            raise SchemaChanged("音轨样本数量不匹配")
        length = sum(sizes[sample:sample+number])
        if offset + length > source_size or not length:
            raise SchemaChanged("音轨数据范围超出源文件")
        chunks.append((offset,length))
        sample += number
    if sample != count or any(chunks[i][0]+chunks[i][1] > chunks[i+1][0] for i in range(len(chunks)-1)):
        raise SchemaChanged("音轨数据重叠/样本不完整")
    audio_size = sum(x[1] for x in chunks)
    mdat_header = struct.pack(">I4s",audio_size+8,b"mdat") if audio_size+8 <= 0xFFFFFFFF else struct.pack(">I4sQ",1,b"mdat",audio_size+16)
    new_positions, cursor = [],len(ftyp)+len(mdat_header)
    for _,length in chunks:
        new_positions.append(cursor)
        cursor += length
    if width == 4 and any(x > 0xFFFFFFFF for x in new_positions):
        raise SchemaChanged("音频大于32位分块偏移表容量")
    patched = bytearray(moov[track.start:track.end])
    start = table.body+8-track.start
    struct.pack_into(f">{nc}{fmt}",patched,start,*new_positions)
    final_moov = atom(b"moov",moov[mvhd.start:mvhd.end]+bytes(patched))
    return ftyp+mdat_header, chunks, final_moov


def extract(source, target, progress=None, task=None, cancel=None):
    ftyp, moov = read_movie(source)
    prefix, chunks, ending = audio_plan(ftyp,moov,source.total)
    part = target.with_suffix(target.suffix+".part")
    checkpoint = target.with_suffix(target.suffix+".resume.json")
    fingerprint = hashlib.sha256(moov).hexdigest()
    try:
        state = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {}
    except ValueError:
        state = {}
    if not isinstance(state,dict) or type(state.get("chunks")) is not int:
        state = {}
    completed = state.get("chunks",0)
    expected = len(prefix)+sum(length for _,length in chunks[:completed])
    resumable = 0 <= completed <= len(chunks) and part.exists() and part.stat().st_size >= expected and state.get("moov")==fingerprint and state.get("validator")==source.validator
    if resumable:
        # A crash may leave data written after the last durable checkpoint.
        with part.open("r+b") as f:
            f.truncate(expected)
    else:
        completed = 0
        checkpoint.unlink(missing_ok=True)
        part.parent.mkdir(parents=True,exist_ok=True)
        part.write_bytes(prefix)
    total = sum(length for _,length in chunks)
    done = sum(length for _,length in chunks[:completed])
    if progress:
        progress.update(task,total=total,completed=done)
    # Merge nearby audio chunks, but never request more than 1 MiB in one response.
    with part.open("ab") as out:
        while completed < len(chunks):
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled("音频下载已中断，分块检查点已保留")
            first = completed
            begin, length = chunks[first]
            end = begin+length
            completed += 1
            while completed < len(chunks):
                next_begin,next_length = chunks[completed]
                if next_begin-end > 32*1024 or next_begin+next_length-begin > 1024**2:
                    break
                end = next_begin+next_length
                completed += 1
            data = source.read(begin,end-begin)
            for offset,length in chunks[first:completed]:
                block = data[offset-begin:offset-begin+length]
                if len(block) != length:
                    raise VodError("音轨数据截断")
                out.write(block)
                done += length
            out.flush()
            write_json(checkpoint,{"moov":fingerprint,"validator":source.validator,"chunks":completed})
            if progress:
                progress.update(task,completed=done)
        out.write(ending)
    part.replace(target)
    checkpoint.unlink(missing_ok=True)
    return {"source_bytes":source.total,"network_bytes":source.network_bytes,"audio_bytes":total,"audio_chunks":len(chunks)}
