"""穩定性修正的測試：錯誤分類順序、下載啟動競態、取消判斷、歷史檔損壞處理（不會真的執行 yt-dlp）。"""
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from modules import downloader, history, i18n, webui  # noqa: E402
from modules.engine import Engine  # noqa: E402


def setUpModule():
    i18n.init(ROOT)
    i18n.set_language("zh-TW")


class ClassifyLoginBeforeCookieTests(unittest.TestCase):
    def code(self, *lines):
        return downloader.classify_error(list(lines), 1)[0]

    def test_bot_check_is_login_not_cookie(self):
        # yt-dlp 的機器人檢查訊息結尾會建議使用 --cookies-from-browser，不能因此被當成 Cookie 讀取失敗
        self.assertEqual(self.code(
            "ERROR: [youtube] abc: Sign in to confirm you’re not a bot. "
            "Use --cookies-from-browser or --cookies for the authentication."), "login")

    def test_login_required_with_cookie_hint_is_login(self):
        self.assertEqual(self.code(
            "ERROR: [instagram] x: Requested content is not available, rate-limit reached or login required. "
            "Use --cookies-from-browser or --cookies for the authentication."), "login")

    def test_authentication_hint_alone_is_login(self):
        self.assertEqual(self.code("ERROR: [site] x: This content needs an account. "
                                   "Use --cookies for the authentication."), "login")

    def test_real_cookie_failures_still_cookie(self):
        for line in ("ERROR: Could not copy Chrome cookie database. See https://github.com/yt-dlp/yt-dlp/issues/7271",
                     "ERROR: 'cookies.txt' does not look like a Netscape format cookies file",
                     "ERROR: could not find firefox cookies database in C:\\x"):
            self.assertEqual(self.code(line), "cookie", line)

    def test_dpapi_failure_unchanged(self):
        self.assertEqual(self.code("ERROR: Failed to decrypt with DPAPI"), "cookie_dpapi")

    def test_private_video_is_login(self):
        self.assertEqual(self.code("ERROR: [youtube] x: Private video. Sign in if you've been granted access"), "login")


class RunDownloadControllerTests(unittest.TestCase):
    def test_uses_given_controller(self):
        controller = downloader.DownloadController()
        done = threading.Event()
        seen = {}

        def finished(result):
            seen["result"] = result
            done.set()

        # outdir 放在「檔案」底下，makedirs 一定失敗 → 工作立刻結束
        with tempfile.NamedTemporaryFile() as blocker:
            returned = downloader.run_download(
                ROOT, [downloader.DownloadItem("https://example.com/v")], os.path.join(blocker.name, "sub"),
                downloader.DownloadOptions(), controller=controller, finished_callback=finished)
            self.assertTrue(done.wait(10))
        self.assertIs(returned, controller)
        self.assertEqual(seen["result"].code, "exception")

    def test_creates_controller_when_not_given(self):
        done = threading.Event()
        with tempfile.NamedTemporaryFile() as blocker:
            returned = downloader.run_download(
                ROOT, [downloader.DownloadItem("https://example.com/v")], os.path.join(blocker.name, "sub"),
                downloader.DownloadOptions(), finished_callback=lambda r: done.set())
            self.assertTrue(done.wait(10))
        self.assertIsInstance(returned, downloader.DownloadController)

    def test_item_finished_receives_result_code(self):
        calls, done = [], threading.Event()
        item = downloader.DownloadItem("https://example.com/v")
        with tempfile.TemporaryDirectory() as out:
            with mock.patch.object(downloader, "_run_single", return_value=(False, "x", "login", [])):
                with mock.patch.object(downloader.engine_mod, "resolve_engine",
                                       return_value=Engine("module", ["python", "-m", "yt_dlp"], "test")):
                    downloader.run_download(
                        ROOT, [item], out, downloader.DownloadOptions(),
                        item_finished=lambda *a: calls.append(a), finished_callback=lambda r: done.set())
                    self.assertTrue(done.wait(10))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-1], "login")


class StartDownloadRaceTests(unittest.TestCase):
    """工作一啟動就結束時，介面不能卡在「下載中」，也不能一直回報忙碌。"""

    def make_api(self, base):
        api = webui.Api(base, dict(webui.config_manager.DEFAULT_CONFIG), os.path.join(base, "config", "settings.json"))
        api.events = []
        api._emit = lambda **event: api.events.append(event)
        return api

    def test_instant_finish_leaves_api_idle_and_events_in_order(self):
        with tempfile.TemporaryDirectory() as base:
            api = self.make_api(base)

            def instant(base_dir, items, outdir, opts, controller=None, finished_callback=None, **kwargs):
                # 模擬工作在 run_download 回傳之前就已經結束（背景執行緒比呼叫端先跑完）
                self.assertIs(api._controller, controller)  # 呼叫端必須已經記下 controller
                result = downloader.DownloadResult(code="no_engine", message="x")
                finished_callback(result)
                return controller

            with mock.patch.object(webui.downloader, "run_download", side_effect=instant):
                reply = api.start_download({"url": "https://example.com/v", "outdir": base})
            self.assertTrue(reply["ok"])
            self.assertIsNone(api._controller)  # 舊版這裡會卡成非 None，之後永遠「忙碌中」
            states = [e["busy"] for e in api.events if e["type"] == "state"]
            self.assertEqual(states, [True, False])  # 先「下載中」再「結束」，順序不能反
            with mock.patch.object(webui.downloader, "run_download", side_effect=instant):
                self.assertTrue(api.start_download({"url": "https://example.com/v", "outdir": base})["ok"])

    def test_start_failure_restores_idle(self):
        with tempfile.TemporaryDirectory() as base:
            api = self.make_api(base)
            with mock.patch.object(webui.downloader, "run_download", side_effect=RuntimeError("can't start thread")):
                reply = api.start_download({"url": "https://example.com/v", "outdir": base})
            self.assertFalse(reply["ok"])
            self.assertIsNone(api._controller)
            self.assertEqual([e["busy"] for e in api.events if e["type"] == "state"], [True, False])

    def test_second_start_while_running_is_busy(self):
        with tempfile.TemporaryDirectory() as base:
            api = self.make_api(base)
            with mock.patch.object(webui.downloader, "run_download", return_value=None):
                self.assertTrue(api.start_download({"url": "https://example.com/a", "outdir": base})["ok"])
                self.assertFalse(api.start_download({"url": "https://example.com/b", "outdir": base})["ok"])


class StatusPositionEventTests(unittest.TestCase):
    """狀態文字的「第幾支 / 共幾支」與分片判斷所需的事件。"""

    def make_api(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        api = webui.Api(self._tmp.name, dict(webui.config_manager.DEFAULT_CONFIG), os.path.join(self._tmp.name, "s.json"))
        api.events = []
        api._emit = lambda **event: api.events.append(event)
        return api

    def types(self, api):
        return [e["type"] for e in api.events]

    def test_playlist_item_line_emits_position(self):
        api = self.make_api()
        api._on_log("[download] Downloading item 3 of 25")
        self.assertEqual(self.types(api), ["video_start", "video_index", "log"])
        self.assertEqual((api.events[1]["index"], api.events[1]["total"]), (3, 25))

    def test_format_line_starts_video_but_has_no_position(self):
        api = self.make_api()
        api._on_log("[info] abc: Downloading 2 format(s): 137+140")
        self.assertEqual(self.types(api), ["video_start", "log"])

    def test_ordinary_log_line_emits_only_log(self):
        api = self.make_api()
        api._on_log("[download] Destination: x.mp4")
        self.assertEqual(self.types(api), ["log"])

    def test_batch_items_show_their_position(self):
        api = self.make_api()
        api._on_item_started(2, 5, downloader.DownloadItem("https://example.com/v"))
        index_events = [e for e in api.events if e["type"] == "video_index"]
        self.assertEqual([(e["index"], e["total"]) for e in index_events], [(2, 5)])

    def test_single_video_has_no_position(self):
        api = self.make_api()
        api._on_item_started(1, 1, downloader.DownloadItem("https://example.com/v"))
        index_events = [e for e in api.events if e["type"] == "video_index"]
        self.assertEqual([e["index"] for e in index_events], [None])

    def test_playlist_item_clears_previous_number(self):
        api = self.make_api()
        playlist = downloader.DownloadItem("https://www.youtube.com/playlist?list=PLx", playlist=True, folder="f")
        api._on_item_started(2, 3, playlist)  # 批次裡的播放清單：等 yt-dlp 的「Downloading item」才有數字
        index_events = [e for e in api.events if e["type"] == "video_index"]
        self.assertEqual([e["index"] for e in index_events], [None])

    def frag_of(self, api, line, fraction=0.2):
        api._last_progress = 0
        api.events.clear()
        api._on_progress(fraction, line)
        return api.events[0]["frag"]

    def test_frag_is_reported_only_when_reliable(self):
        api = self.make_api()
        self.assertTrue(self.frag_of(api, "Downloading:  0.0% |  0.00B/s | ETA Unknown | FRAG 20"))
        self.assertFalse(self.frag_of(api, "Downloading:  5.0% |  1.00MiB/s | ETA 00:05 | FRAG NA"))
        # 每條串流最後那行 100% 的 FRAG 一律是 NA：不能拿來判斷，所以不回報（None）
        self.assertIsNone(self.frag_of(api, "Downloading:100.0% | 28.84MiB/s | ETA NA | FRAG NA", fraction=1.0))
        self.assertIsNone(self.frag_of(api, "[2/5] Downloading:100.0% | 1.00MiB/s | ETA NA | FRAG NA"))


class CancelledNotRecordedTests(unittest.TestCase):
    def test_cancelled_by_code_even_if_language_changed(self):
        with tempfile.TemporaryDirectory() as base:
            api = webui.Api(base, dict(webui.config_manager.DEFAULT_CONFIG), os.path.join(base, "s.json"))
            api._emit = lambda **event: None
            item = downloader.DownloadItem("https://example.com/v")
            # 訊息是舊語言的文字（下載途中切換了語言），舊版用文字比對就會漏掉
            api._on_item_finished(1, 1, item, False, "已取消 (old language)", [], "cancelled")
            self.assertEqual(history.load(base), [])

    def test_failure_is_recorded(self):
        with tempfile.TemporaryDirectory() as base:
            api = webui.Api(base, dict(webui.config_manager.DEFAULT_CONFIG), os.path.join(base, "s.json"))
            api._emit = lambda **event: None
            item = downloader.DownloadItem("https://example.com/v")
            api._on_item_finished(1, 1, item, False, "boom", [], "unknown")
            rows = history.load(base)
            self.assertEqual(len(rows), 1)
            self.assertFalse(rows[0]["success"])


class HistoryCorruptionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name
        self.path = os.path.join(self.base, "config", "history.json")
        os.makedirs(os.path.dirname(self.path))

    def tearDown(self):
        self._tmp.cleanup()

    def write_raw(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def add_one(self):
        history.add(self.base, "https://example.com/v", "out", "mp4", "720P", True, "ok")

    def test_corrupt_file_is_backed_up_before_being_replaced(self):
        self.write_raw('[{"url": "https://old.example/1"}, {"url": "https://old.exam')  # 寫到一半
        self.add_one()
        with open(self.path + ".bak", encoding="utf-8") as f:
            self.assertIn("old.example/1", f.read())
        self.assertEqual(len(history.load(self.base)), 1)

    def test_wrong_top_level_type_is_backed_up(self):
        self.write_raw('{"not": "a list"}')
        self.add_one()
        self.assertTrue(os.path.isfile(self.path + ".bak"))

    def test_valid_file_gets_no_backup_and_keeps_items(self):
        self.add_one()
        self.add_one()
        self.assertFalse(os.path.exists(self.path + ".bak"))
        self.assertEqual(len(history.load(self.base)), 2)

    def test_load_does_not_touch_corrupt_file(self):
        self.write_raw("not json")
        self.assertEqual(history.load(self.base), [])
        self.assertFalse(os.path.exists(self.path + ".bak"))
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "not json")

    def test_unreadable_file_is_not_overwritten(self):
        self.add_one()
        self.add_one()
        with open(self.path, encoding="utf-8") as f:
            before = f.read()
        # 檔案存在但暫時讀不到（例如被防毒軟體鎖住）：不能當成空的、再把原檔蓋掉
        with mock.patch("modules.history.open", side_effect=PermissionError("locked"), create=True):
            with self.assertRaises(PermissionError):
                self.add_one()
            self.assertEqual(history.load(self.base), [])  # 只是顯示時回傳空清單
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(len(history.load(self.base)), 2)

    def test_non_dict_entries_are_ignored(self):
        self.write_raw(json.dumps([1, "x", None, {"url": "https://a.example", "success": True, "files": []}]))
        rows = history.load(self.base)
        self.assertEqual(len(rows), 1)
        self.assertEqual(history.display_title(rows[0]), "https://a.example")


if __name__ == "__main__":
    unittest.main()
