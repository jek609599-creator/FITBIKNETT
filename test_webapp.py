import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator


class WsgiTests(unittest.TestCase):
    def test_api(self):
        import server
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, "DB", Path(tmp) / "test.sqlite3"), patch.dict(os.environ, {"RENDER": "false"}):
            import webapp
            server.init()
            webapp._buckets.clear()
            app = validator(webapp.app)
            cookies = {}

            def request(path, data=None, player="a", status=200, origin=None):
                env = {}
                setup_testing_defaults(env)
                body = json.dumps(data).encode() if data is not None else b""
                env.update(PATH_INFO=path, REQUEST_METHOD="GET" if data is None else "POST",
                           CONTENT_TYPE="application/json", CONTENT_LENGTH=str(len(body)),
                           QUERY_STRING="", HTTP_HOST="127.0.0.1",
                           HTTP_COOKIE=cookies.get(player, ""), **{"wsgi.input": io.BytesIO(body)})
                if origin:
                    env["HTTP_ORIGIN"] = origin
                response = {}
                def start(s, headers, exc_info=None):
                    response.update(status=int(s.split()[0]), headers=dict(headers))
                output = app(env, start)
                result = b"".join(output)
                output.close()
                self.assertEqual(response["status"], status, result[:250])
                if "Set-Cookie" in response["headers"]:
                    cookies[player] = response["headers"]["Set-Cookie"].split(";", 1)[0]
                return result if path == "/" else json.loads(result)

            self.assertIn(b"<!doctype html>", request("/"))
            self.assertTrue(request("/healthz")["ok"])
            self.assertIsNone(request("/api/state")["user"])
            request("/api/register", {"login":"alpha","password":"testing-password"}, origin="https://invalid.example", status=403)
            a = request("/api/register", {"login":"alpha","password":"testing-password"})
            self.assertEqual(a["user"]["login"], "alpha")
            request("/api/register", {"login":"bravo","password":"testing-password"}, player="b")
            s = {"map":"Linear","client":"Steam","kit":"Без чита","rounds":1}
            request("/api/queue", s)
            match = request("/api/queue", s, player="b")["match"]["id"]
            request("/api/accept", {"id":match})
            request("/api/accept", {"id":match}, player="b")
            request("/api/score", {"id":match,"myScore":1,"opponentScore":0})
            request("/api/score", {"id":match,"myScore":0,"opponentScore":1}, player="b")
            self.assertEqual(request("/api/state")["ratings"][0]["elo"], 100)
            self.assertEqual(request("/api/state", player="b")["ratings"][0]["elo"], 0)


if __name__ == "__main__":
    unittest.main()
