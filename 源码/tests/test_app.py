import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app


class FakeIndex:
    def __init__(self, _path):
        self.rebuilt = threading.Event()
        self.indexed_tools = None

    def rebuild(self, *, progress_callback, cancel_event, tools):
        self.indexed_tools = tools
        self.rebuilt.set()
        return {}

    def stats(self, *, summary_only=False):
        return {"sources": [{"tool": "WorkBuddy", "files": 2, "sessions": 1, "messages": 5}],
                "indexed_files": 2, "sessions": 1, "messages": 5, "source_bytes": 200,
                "last_updated": "2026-10-29"}

    def search(self, query, **options):
        return {"results": [], "total": 0, "elapsed_ms": 1, "received_query": query,
                "received_tools": options["tools"]}

    def get_session(self, tool, session_id, **_options):
        return {"tool": tool, "session_id": session_id, "messages": [], "paths": []}


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        with patch.object(app, "SearchIndex", FakeIndex):
            self.application = app.Application(Path(self.temp.name))
        self.application.selected_tools = ["WorkBuddy"]
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.server.app = self.application
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def get_json(self, path, headers=None):
        request = Request(self.base + path, headers=headers or {"X-Session-Token": self.application.token})
        with urlopen(request) as response:
            return json.load(response)

    def post_json(self, path, payload=None):
        request = Request(self.base + path, method="POST", data=json.dumps(payload).encode() if payload is not None else b"",
                          headers={"X-Session-Token": self.application.token, "Content-Type": "application/json"})
        with urlopen(request) as response:
            return json.load(response)

    def test_source_selection_read_scope_and_restart(self):
        self.application.selected_tools = None
        self.assertFalse(self.application.start_index())
        self.assertFalse(self.get_json("/api/status")["sources_configured"])
        self.assertEqual(self.get_json("/api/search?q=test")["received_tools"], [])
        candidates = [SimpleNamespace(tool="WorkBuddy"), SimpleNamespace(tool="OpenCode")]
        with patch.object(app.sources, "discover_sources", return_value=(candidates, [])) as discover:
            scan = self.post_json("/api/discover")
        discover.assert_called_once_with()
        self.assertEqual([x["tool"] for x in scan["candidates"]], ["OpenCode", "WorkBuddy"])
        self.assertFalse(self.application.index.rebuilt.is_set())
        self.assertFalse(self.application.settings_path.exists())
        with self.assertRaises(HTTPError) as err:
            self.post_json("/api/sources", {"scan_id": scan["scan_id"], "tools": ["Codex"]})
        self.assertEqual(err.exception.code, 400)
        err.exception.close()
        result = self.post_json("/api/sources", {"scan_id": scan["scan_id"], "tools": ["OpenCode"]})
        self.assertTrue(result["started"])
        self.assertTrue(self.application.index.rebuilt.wait(2))
        self.assertEqual(self.application.index.indexed_tools, {"OpenCode"})
        self.assertEqual(self.get_json("/api/search?q=test")["received_tools"], ["OpenCode"])
        self.assertEqual(self.get_json("/api/status")["stats"]["by_tool"], [])
        with self.assertRaises(HTTPError) as err:
            self.get_json("/api/session?tool=WorkBuddy&id=old")
        self.assertEqual(err.exception.code, 400)
        err.exception.close()
        with patch.object(app, "SearchIndex", FakeIndex), patch.object(app.sources, "discover_sources") as discover:
            reopened = app.Application(Path(self.temp.name))
            self.assertEqual(reopened.status()["selected_tools"], ["OpenCode"])
            discover.assert_not_called()

    def test_only_disabled_index_can_be_removed(self):
        with patch.object(self.application.index,"clear_disabled",create=True,return_value=1) as purge:
            with self.assertRaises(HTTPError) as error:
                self.post_json("/api/clear-disabled",{"tool":"WorkBuddy"})
            error.exception.close()
            purge.assert_not_called()
            self.assertEqual(self.post_json("/api/clear-disabled",{"tool":"DSH"})["removed"],1)
            purge.assert_called_once_with("DSH")

    def test_private_api_needs_session(self):
        with self.assertRaises(HTTPError) as error:
            self.get_json("/api/status", {"X-Session-Token": "wrong"})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_other_websites_cannot_read_local_records(self):
        with self.assertRaises(HTTPError) as error:
            self.get_json("/api/status", {"X-Session-Token": self.application.token,
                                          "Origin": "https://example.com"})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_host_header_is_checked(self):
        with self.assertRaises(HTTPError) as error:
            self.get_json("/api/status", {"X-Session-Token": self.application.token,
                                          "Host": "example.com"})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_stats_are_normalized_for_ui(self):
        stats = self.get_json("/api/status")["stats"]
        self.assertEqual(stats["sources"], 2)
        self.assertEqual(stats["by_tool"][0]["sources"], 2)
        self.assertEqual(stats["messages"], 5)

    def test_source_filters_are_checked(self):
        result = self.get_json("/api/search?q=test&tools=WorkBuddy,invalid")
        self.assertEqual(result["received_tools"], ["WorkBuddy"])

    def test_no_arbitrary_local_file_route(self):
        with self.assertRaises(HTTPError) as error:
            self.get_json("/C:/Users/Demo/.codex/config.toml")
        self.assertEqual(error.exception.code, 404)
        error.exception.close()


if __name__ == "__main__":
    unittest.main()
