"""Read-only API adapter derived from the site's public bundles, not guessed URLs.

Business response contracts are covered by synthetic examples.
All API mutations (watch-time, collections, permission edits) are deliberately absent.
"""
from datetime import datetime
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .config import API, ORIGIN, VOD_PAGE
from .security import check_private, write_json
from .crypto import encode_course_id


class VodError(Exception):
    pass


class LoginRequired(VodError):
    pass


class PermissionDenied(VodError):
    pass


class SchemaChanged(VodError):
    pass


def detail_ids(url):
    p = urlsplit(url)
    if p.scheme != "https" or p.netloc != "kdzdb.wh.sdu.edu.cn" or p.path != "/jy-application-vod-he-ui/":
        raise VodError("请输入本平台的 HTTPS 视频详情页地址")
    route, _, query = p.fragment.partition("?")
    if route != "/video-detail":
        raise VodError("只支持 video-detail 页面；id 是教学班，courseId 是单节回放")
    q = parse_qs(query)
    course = q.get("id", [""])[0]
    video = q.get("courseId", [None])[0]
    if not course.isdecimal() or (video is not None and not video.isdecimal()):
        raise VodError("详情页缺少有效 id/courseId")
    return course, video


def rows(data):
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise SchemaChanged("列表响应与前端 data.records 合约不符；请运行 diagnose")
    total = data.get("rowCount")
    if not str(total).isdecimal() or not all(isinstance(row,dict) for row in data["records"]):
        raise SchemaChanged("分页记录或 rowCount 无效，无法保证列表完整")
    return data["records"], int(total)


def course_name(row):
    return str(row.get("subjName") or row.get("courName") or row.get("teclName") or f"课程_{row.get('id', '')}")


class Platform:
    def __init__(self, cfg, *, transport=None, state=None):
        self.cfg = cfg
        if state is None:
            path = cfg.auth / "session.json"
            if not path.exists():
                raise LoginRequired("请先运行 python main.py login")
            check_private(cfg.auth)
            check_private(path, directory=False)
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                raise LoginRequired("本地会话文件损坏，请重新登录") from None
            if not isinstance(state,dict) or not isinstance(state.get("storage"),dict):
                raise LoginRequired("本地会话无效，请重新登录")
        self.state = state
        headers = {k: v for k, v in state.get("headers", {}).items() if k in {"jwt-token", "tenantid"}}
        for storage in [state.get("session_storage", {}).get(ORIGIN,{})]:
            for key, value in storage.items():
                if key.endswith("_STORAGE_KEY_JWT_TOKEN") and value:
                    headers.setdefault("jwt-token", value)
                if key.endswith("_STORAGE_KEY_TENANT_ID") and value:
                    headers.setdefault("tenantid", value)
        self.auth_headers = headers
        self.client = httpx.Client(timeout=httpx.Timeout(45, connect=15), follow_redirects=False, transport=transport)
        # CookieJar enforces domain/path/secure; never put a raw Cookie header on a client.
        from http.cookiejar import Cookie
        for c in state.get("storage", {}).get("cookies", []):
            domain = c["domain"]
            expires = int(c.get("expires", -1))
            self.client.cookies.jar.set_cookie(Cookie(0, c["name"], c["value"], None, False, domain, domain.startswith("."), domain.startswith("."), c.get("path", "/"), True, c.get("secure", False), expires if expires > 0 else None, expires <= 0, None, None, {}, False))

    def close(self):
        self.client.close()

    def check_login(self):
        identity = self.get("/authority/me")
        if not isinstance(identity,dict) or not identity.get("user"):
            raise LoginRequired("尚未确认录播平台登录状态，请完成学校统一认证")
        return True

    def headers_for(self, url):
        p = urlsplit(url)
        headers = {"Referer": VOD_PAGE, "User-Agent": "SDU-VOD-Downloader/0.1"}
        if p.scheme == "https" and p.netloc == "kdzdb.wh.sdu.edu.cn" and p.path.startswith("/jy-application-vod-he/"):
            headers.update(self.auth_headers)
        return headers

    def get(self, path, params=None):
        url = API + path
        response = self.client.get(url, params=params, headers=self.headers_for(url))
        if response.status_code in {401, 302, 303}:
            raise LoginRequired("录播登录已过期；请重新运行 login")
        if response.status_code == 403:
            raise PermissionDenied("平台拒绝当前账号访问此资源")
        if response.status_code not in {200,500}:
            raise VodError(f"接口 HTTP {response.status_code}；已停止，不推测替代接口")
        try:
            result = response.json()
        except ValueError:
            raise SchemaChanged("接口返回非 JSON，可能跳转登录；请运行 login 或 diagnose") from None
        # Expired KIAF sessions can return HTTP 500 with a business error.
        if isinstance(result,dict):
            message = str(result.get("message", "")).lower()
            if (str(result.get("status")) in {"401","10013","10014"}
                    or str(result.get("code")) == "401"
                    or (str(result.get("status")) == "500" and str(result.get("code")) == "-1"
                        and any(s in message for s in ("未登录","登录已过期","登录过期","invalid token","token已失效")))):
                raise LoginRequired("平台报告会话失效，请重新登录")
            if str(result.get("status")) == "403" or str(result.get("code")) == "403":
                raise PermissionDenied("平台拒绝当前账号访问此资源")
        if response.status_code == 500:
            raise VodError("平台服务异常（HTTP 500），请稍后重试")
        # Verified live: business /v1 endpoints return unwrapped arrays/objects;
        # the KIAF authority endpoint uses {status,result}. Frontend interceptors normalize them.
        if isinstance(result, list):
            return result
        if not isinstance(result, dict):
            raise SchemaChanged("接口顶层不是对象或数组；请运行 diagnose")
        if "status" not in result:
            if "error" in result:
                raise VodError("业务接口返回错误对象；请运行 diagnose")
            return result
        status = result.get("status")
        if status != 200:
            raise VodError(f"平台未返回成功状态（status={status if isinstance(status, int) else 'unknown'}）；请运行 diagnose")
        return result.get("data", result.get("result"))

    def pages(self, path, params=None):
        found = []
        seen = set()
        for index in range(1, 10001):
            params_page = {**(params or {}), "page.pageIndex": index, "page.pageSize": 50}
            batch, total = rows(self.get(path, params_page))
            if not batch:
                if len(found) < total:
                    raise SchemaChanged("分页提前返回空列表，未完成下载队列发现")
                return found
            added = 0
            for row in batch:
                key = row.get("id", row.get("teclId"))
                if key is None:
                    raise SchemaChanged("列表记录缺少 id/teclId；请运行 diagnose")
                if str(key) not in seen:
                    seen.add(str(key))
                    found.append(row)
                    added += 1
            if len(found) >= total:
                return found
            if not added:
                raise SchemaChanged("接口重复返回同一页；停止以防无限请求")
        raise VodError("列表超过安全分页上限；请按学期筛选")

    def terms(self):
        data = self.get("/v1/list/termYear")
        if not isinstance(data, list) or any(not isinstance(x, dict) or "id" not in x for x in data):
            raise SchemaChanged("学期响应与前端数组合约不符；请运行 diagnose")
        return data

    def courses(self, term=None, catalog=True):
        if catalog:
            # Only enumerate the server-returned catalogue, never numeric ID ranges.
            params = {"page.orders[0].asc": "false", "page.orders[0].field": "courBeginTime"}
            if term:
                params["acteId"] = term
            data = self.pages("/v1/group_subject_vod_list", params)
            # Verified: catalogue row.id is the newest replay, row.teclId is the class.
            if any(not str(row.get("teclId")).isdecimal() for row in data):
                raise SchemaChanged("课程目录缺少有效教学班 ID")
            data = list({str(row["teclId"]): {**row, "source_video_id": row.get("id"), "id": row["teclId"]} for row in data}.values())
        else:
            terms = [{"id": term}] if term else self.terms()
            data, seen = [], set()
            for t in terms:
                for row in self.pages("/v1/user/teaching_class/t-1", {"acteId": t["id"]}):
                    key = str(row["id"])
                    if key not in seen:
                        data.append(row)
                        seen.add(key)
        self.cache("courses", data)
        return data

    def videos(self, course_id):
        if not str(course_id).isdecimal():
            raise VodError("教学班ID必须是平台返回的数字ID")
        data = self.pages("/v1/subject_vod_list", {"teclIds": str(course_id), "page.orders[0].asc": "true", "page.orders[0].field": "courBeginTime"})
        if any(not str(row.get("id")).isdecimal() or str(row.get("teclId",course_id)) != str(course_id) for row in data):
            raise SchemaChanged("回放列表中的教学班或回放 ID 不匹配")
        self.cache("videos_" + str(course_id), data)
        return data

    def detail(self, video_id):
        if not str(video_id).isdecimal():
            raise VodError("回放ID必须是平台返回的数字ID")
        access = self.get("/v1/course/verify", {"courId": str(video_id)})
        if not isinstance(access, dict) or access.get("verify") is not True or str(access.get("vodEnable")).lower() in {"0","false"}:
            raise PermissionDenied("平台未确认此回放的观看权限")
        # Public HJri.n -> f: encodeURIComponent(CryptoJS.AES.encrypt(id,"ivs3.0"))
        data = self.get("/v1/course_vod_urls", {"courseId": encode_course_id(video_id)})
        if not isinstance(data, dict) or str(data.get("id")) != str(video_id) or not str(data.get("teclId")).isdecimal() or not isinstance(data.get("courseVodViewList"), list):
            raise SchemaChanged("详情响应与前端 courseVodViewList 合约不符；请运行 diagnose")
        self.cache("detail_" + str(video_id), {k:data[k] for k in ("id","teclId","courName","courBeginTime","courEndTime") if k in data})
        return data

    def cache(self, key, value):
        # Cache is private and is never used as a source of stale signed URLs.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",key):
            raise SchemaChanged("缓存标识无效")
        write_json(self.cfg.home / "cache" / (key + ".json"), {"fetched_at": int(time.time()), "data": value}, private=True)

    def streams(self, detail):
        streams = []
        labels = {0: "教师", 1: "学生1", 2: "学生2", 3: "PPT"}
        for view in detail["courseVodViewList"]:
            required = {"courId", "vodId", "viewNum"}
            if (not isinstance(view, dict) or not required <= view.keys()
                    or str(view["courId"]) != str(detail.get("id"))
                    or not str(view["vodId"]).isdecimal() or not str(view["viewNum"]).isdecimal()):
                raise SchemaChanged("画面记录缺少正式下载接口所需字段；请运行 diagnose")
            view = {**view, "viewNum":int(view["viewNum"])}
            label = labels.get(view["viewNum"], "画面" + str(view["viewNum"]))
            codes = detail.get("tecCode", [])
            if not isinstance(codes, list):
                codes = [codes]
            fields = ("subjId", "teclId", "letiId", "courName")
            if any(x not in detail for x in fields):
                raise SchemaChanged("详情缺少正式下载参数；请运行 diagnose")
            params = {"courseId": view["courId"], "fileName": str(detail["courName"]) + "_" + label + "视角", "vodIds": view["vodId"], "subjectId": detail["subjId"], "teclId": detail["teclId"], "letiId": detail["letiId"], "teacCodes": ",".join(str(x) for x in codes if x is not None)}
            streams.append({"id": str(view["vodId"]), "view": view["viewNum"], "label": label, "url": API + "/v1/vod/files?" + urlencode(params), "playback_url": view.get("url")})
        if not streams:
            raise VodError("平台未提供可下载画面；不尝试替代受限资源")
        return streams


def filter_dates(videos, start=None, end=None):
    if start and end and start > end:
        raise VodError("起始日期不能晚于结束日期")
    result = []
    for row in videos:
        if not start and not end:
            result.append(row)
            continue
        value = row.get("courBeginTime")
        try:
            if isinstance(value, (int, float)):
                from datetime import timezone, timedelta
                date = datetime.fromtimestamp(value / 1000, timezone(timedelta(hours=8))).date()
            else:
                date = datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
        except (ValueError, TypeError, OverflowError, OSError):
            raise SchemaChanged("回放缺少可识别的授课日期，不能静默跳过日期筛选") from None
        if (not start or date >= start) and (not end or date <= end):
            result.append(row)
    return result
