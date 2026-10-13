import unittest

from lizard.delta_client import DeltaClient


class ProductPaginationTests(unittest.TestCase):
    def _client(self, pages):
        c = DeltaClient("http://localhost")
        calls: list[dict] = []

        def fake_request(method, path, params=None, body=None, signed=False, raw=False):
            calls.append(dict(params or {}))
            return pages[len(calls) - 1]

        c._request = fake_request
        return c, calls

    def test_follows_cursor_until_exhausted(self):
        pages = [
            {"success": True, "result": [{"symbol": "A"}], "meta": {"after": "c1"}},
            {"success": True, "result": [{"symbol": "B"}], "meta": {"after": "c2"}},
            {"success": True, "result": [{"symbol": "C"}], "meta": {"after": None}},
        ]
        c, calls = self._client(pages)
        try:
            out = c.products_all(page_size=50)
        finally:
            c.close()
        self.assertEqual([p["symbol"] for p in out], ["A", "B", "C"])
        self.assertEqual(calls[0]["page_size"], 50)
        self.assertNotIn("after", calls[0])
        self.assertEqual(calls[1]["after"], "c1")
        self.assertEqual(calls[2]["after"], "c2")

    def test_stops_on_non_advancing_cursor(self):
        pages = [
            {"success": True, "result": [{"symbol": "A"}], "meta": {"after": "same"}},
            {"success": True, "result": [{"symbol": "B"}], "meta": {"after": "same"}},
        ]
        c, calls = self._client(pages)
        try:
            out = c.products_all()
        finally:
            c.close()
        self.assertEqual([p["symbol"] for p in out], ["A", "B"])
        self.assertEqual(len(calls), 2)  # loop guard fired, no third request

    def test_stops_on_empty_result(self):
        pages = [{"success": True, "result": [], "meta": {"after": "c1"}}]
        c, calls = self._client(pages)
        try:
            out = c.products_all()
        finally:
            c.close()
        self.assertEqual(out, [])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
