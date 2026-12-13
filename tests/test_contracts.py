"""Synthetic fixtures reproduce only the business response schemas."""
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from sdu_vod.api import Platform
from sdu_vod.config import Config
from sdu_vod.crypto import encode_course_id

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return json.loads((FIXTURES/(name+".json")).read_text(encoding="utf-8"))["data"]


class SyntheticContracts(unittest.TestCase):
    def test_synthetic_unwrapped_business_responses(self):
        routes = {"/v1/list/termYear":fixture("terms"),"/v1/subject_vod_list":fixture("videos"),"/v1/course/verify":fixture("verify"),"/v1/course_vod_urls":fixture("detail")}
        seen = []
        def handler(request):
            path = request.url.path.removeprefix("/jy-application-vod-he")
            seen.append((path,dict(request.url.params)))
            return httpx.Response(200,json=routes[path])
        with tempfile.TemporaryDirectory() as temp:
            p=Platform(Config(home=Path(temp)),transport=httpx.MockTransport(handler),state={"storage":{"cookies":[]}})
            self.addCleanup(p.close)
            self.assertEqual(p.terms()[0]["id"],701)
            videos=p.videos("801")
            self.assertEqual(len(videos),2)
            self.assertEqual(videos[-1]["id"],902)
            detail=p.detail("902")
            self.assertEqual([v["viewNum"] for v in detail["courseVodViewList"]],[1,3,5])
            encrypted=[q["courseId"] for path,q in seen if path=="/v1/course_vod_urls"][0]
            self.assertTrue(encrypted.startswith("U2FsdGVkX1"))
            self.assertNotEqual(encrypted,"902")

    def test_cryptojs_request_vector(self):
        # Independent Node.js crypto EVP_BytesToKey/AES-CBC reference, fixed public salt.
        self.assertEqual(encode_course_id("902",bytes(range(8))),"U2FsdGVkX18AAQIDBAUGB0Qw7Xd8qyUvKQ2mchmiIvE%3D")
