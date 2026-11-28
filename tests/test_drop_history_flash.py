"""拖放檔案分流、歷史紀錄 API、下載完成時閃爍工作列的測試（不需要 Windows，也不會真的開啟任何東西）。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from modules import downloader, dropimport, history, i18n, webui, winshell  # noqa: E402


def setUpModule():
    i18n.init(ROOT)
    i18n.set_language("zh-TW")


class DropClassifyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def make(self, name, content=b"", sub=None):
        folder = os.path.join(self.dir, sub) if sub else self.dir
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode("utf-8"))
        return path

    def kind(self, path):
        return dropimport.classify(path)["kind"]

    def test_name_with_cookie_is_cookie_file(self):
        for name in ("cookies.txt", "cookie.txt", "MyCookies.TXT", "www.youtube.com_cookies.txt", "COOKIE-backup.Txt"):
            path = self.make(name, "https://example.com/not-a-cookie-header")  # 檔名優先於內容
            result = dropimport.classify(path)
            self.assertEqual(result["kind"], "cookie", name)
            self.assertEqual(result["path"], path)
            self.assertEqual(result["name"], name)

    def test_cookie_name_but_not_txt_is_rejected_with_reason(self):
        for name in ("cookies.json", "cookies.sqlite", "cookies"):
            result = dropimport.classify(self.make(name, "x"))
            self.assertEqual(result["kind"], "cookie_bad_ext", name)
            self.assertEqual(result["name"], name)

    def test_netscape_header_marks_cookie_even_without_name(self):
        header = "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t0\tk\tv\n"
        self.assertEqual(self.kind(self.make("export.txt", header)), "cookie")
        self.assertEqual(self.kind(self.make("export2.txt", "\n\n" + header)), "cookie")  # 前面有空行
        self.assertEqual(self.kind(self.make("export3.txt", b"\xef\xbb\xbf" + header.encode())), "cookie")  # BOM
        self.assertEqual(self.kind(self.make("export4.txt", "# HTTP Cookie File\n")), "cookie")

    def test_plain_txt_is_batch_list(self):
        result = dropimport.classify(self.make("urls.txt", "https://a.example/1\nhttps://a.example/2\n"))
        self.assertEqual(result["kind"], "batch")
        self.assertEqual(result["name"], "urls.txt")

    def test_only_the_file_name_counts_not_the_folder(self):
        path = self.make("urls.txt", "https://a.example/1\n", sub="cookies")
        self.assertEqual(self.kind(path), "batch")

    def test_internet_shortcut_gives_url(self):
        path = self.make("video.url", "[InternetShortcut]\r\nURL=https://youtu.be/abc\r\n")
        result = dropimport.classify(path)
        self.assertEqual((result["kind"], result["url"]), ("url", "https://youtu.be/abc"))

    def test_unsafe_or_empty_shortcut_is_unsupported(self):
        self.assertEqual(self.kind(self.make("bad.url", "[InternetShortcut]\nURL=javascript:alert(1)\n")), "unsupported")
        self.assertEqual(self.kind(self.make("empty.url", "[InternetShortcut]\n")), "unsupported")

    def test_other_files_folders_and_missing_paths_are_unsupported(self):
        self.assertEqual(self.kind(self.make("photo.png", b"\x89PNG")), "unsupported")
        self.assertEqual(self.kind(self.dir), "unsupported")
        self.assertEqual(self.kind(os.path.join(self.dir, "missing.txt")), "unsupported")
        self.assertEqual(self.kind(""), "unsupported")
        self.assertEqual(self.kind(None), "unsupported")


class DropEventTests(unittest.TestCase):
    def make_api(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = self._tmp.name
        api = webui.Api(base, dict(webui.config_manager.DEFAULT_CONFIG), os.path.join(base, "s.json"))
        api.events = []
        api._emit = lambda **event: api.events.append(event)
        return api, base

    def write(self, base, name, content):
        path = os.path.join(base, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def test_batch_file_is_checked_like_the_import_button(self):
        api, base = self.make_api()
        path = self.write(base, "list.txt", "https://a.example/1\nhttps://a.example/2\n# note\n")
        result = api._import_dropped_file(path)
        self.assertEqual(result["kind"], "batch")
        self.assertTrue(result["result"]["ok"])
        self.assertEqual(result["result"]["count"], 2)

    def test_empty_batch_file_reports_the_list_error(self):
        api, base = self.make_api()
        result = api._import_dropped_file(self.write(base, "empty.txt", "# nothing here\n"))
        self.assertEqual(result["kind"], "batch")
        self.assertFalse(result["result"]["ok"])

    def test_dom_drop_emits_event_for_first_file_only(self):
        api, base = self.make_api()
        first = self.write(base, "cookies.txt", "x")
        second = self.write(base, "other.txt", "https://a.example/1")
        api._on_dom_drop({"dataTransfer": {"files": [
            {"name": "cookies.txt", "pywebviewFullPath": first}, {"name": "other.txt", "pywebviewFullPath": second}]}})
        self.assertEqual(len(api.events), 1)
        self.assertEqual(api.events[0]["type"], "dropped")
        self.assertEqual((api.events[0]["kind"], api.events[0]["path"]), ("cookie", first))

    def test_dom_drop_without_paths_or_with_bad_data_does_nothing(self):
        api, _ = self.make_api()
        api._on_dom_drop({"dataTransfer": {"files": [{"name": "x"}]}})  # 沒有完整路徑
        api._on_dom_drop({"dataTransfer": {}})
        api._on_dom_drop({})
        api._on_dom_drop(None)  # 不能丟出例外
        self.assertEqual(api.events, [])

    def test_state_reports_file_drop_support(self):
        api, _ = self.make_api()
        self.assertFalse(api.get_state()["file_drop"])
        api._file_drop_ok = True
        self.assertTrue(api.get_state()["file_drop"])


class HistoryApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = self._tmp.name
        self.api = webui.Api(self.base, dict(webui.config_manager.DEFAULT_CONFIG), os.path.join(self.base, "s.json"))
        self.out = os.path.join(self.base, "Download")
        os.makedirs(self.out)

    def add(self, url, success=True, files=(), title=None, fmt="mp4", quality="720P"):
        history.add(self.base, url, self.out, fmt, quality, success, "msg", list(files), title=title)

    def test_returns_all_rows_newest_first_with_refill_fields(self):
        for i in range(60):  # 超過舊版只顯示的 50 筆
            self.add(f"https://example.com/{i}", success=(i % 2 == 0), title=f"title {i}")
        rows = self.api.get_history()
        self.assertEqual(len(rows), 60)
        self.assertEqual(rows[0]["url"], "https://example.com/59")
        first = rows[-1]
        self.assertEqual((first["fmt_raw"], first["quality_raw"], first["fmt"]), ("mp4", "720P", "MP4"))
        self.assertTrue(first["ok"])
        self.assertFalse(rows[0]["ok"])
        self.assertTrue(first["id"])
        self.assertNotIn("T", first["time"])

    def test_long_titles_are_kept_whole_for_searching(self):
        self.add("https://example.com/x", title="很長的標題" * 30)
        self.assertEqual(self.api.get_history()[0]["title"], "很長的標題" * 30)

    def test_has_dir_follows_whether_the_folder_still_exists(self):
        folder = os.path.join(self.out, "播放清單1")
        os.makedirs(folder)
        self.add("https://example.com/a", files=[os.path.join(folder, "a.mp4")])
        self.add("https://example.com/b", files=[os.path.join(self.base, "gone", "b.mp4")])
        rows = {r["url"]: r for r in self.api.get_history()}
        self.assertTrue(rows["https://example.com/a"]["has_dir"])
        # 檔案所在資料夾不在了，但當時的輸出資料夾還在：改開輸出資料夾
        self.assertTrue(rows["https://example.com/b"]["has_dir"])

    def test_history_dir_prefers_the_folder_of_the_file(self):
        folder = os.path.join(self.out, "播放清單2")
        os.makedirs(folder)
        item = {"output_dir": self.out, "files": [os.path.join(folder, "x.mp4")]}
        self.assertEqual(self.api._history_dir(item), folder)

    def test_history_dir_joins_relative_files_with_output_dir_and_handles_missing(self):
        os.makedirs(os.path.join(self.out, "sub"))
        self.assertEqual(self.api._history_dir({"output_dir": self.out, "files": ["sub/x.mp4"]}),
                         os.path.join(self.out, "sub"))
        self.assertEqual(self.api._history_dir({"output_dir": os.path.join(self.base, "nope"), "files": []}), "")
        self.assertEqual(self.api._history_dir({}), "")

    def test_open_folder_only_opens_the_folder_of_a_matching_record(self):
        self.add("https://example.com/a")
        row = self.api.get_history()[0]
        with mock.patch.object(webui.utils, "open_path", return_value=True) as opener:
            self.assertTrue(self.api.open_history_folder(row["id"], row["url"]))
            opener.assert_called_once_with(self.out)

    def test_open_folder_rejects_unknown_records_and_arbitrary_paths(self):
        self.add("https://example.com/a")
        row = self.api.get_history()[0]
        with mock.patch.object(webui.utils, "open_path", return_value=True) as opener:
            self.assertFalse(self.api.open_history_folder(row["id"], "https://example.com/other"))  # 網址對不上
            self.assertFalse(self.api.open_history_folder("2000-01-01T00:00:00", row["url"]))  # 時間對不上
            self.assertFalse(self.api.open_history_folder("C:\\Windows", "C:\\Windows"))  # 網頁不能指定路徑
            self.assertFalse(self.api.open_history_folder(None, None))
            opener.assert_not_called()

    def test_open_folder_fails_when_folder_is_gone(self):
        self.add("https://example.com/a")
        row = self.api.get_history()[0]
        os.rmdir(self.out)
        with mock.patch.object(webui.utils, "open_path", return_value=True) as opener:
            self.assertFalse(self.api.open_history_folder(row["id"], row["url"]))
            opener.assert_not_called()


class FakeUser32:
    def __init__(self, foreground=0, iconic=False, fail=False):
        self.foreground, self.iconic, self.fail, self.flashes = foreground, iconic, fail, []

    def GetForegroundWindow(self):
        return self.foreground

    def IsIconic(self, hwnd):
        return self.iconic

    def FlashWindowEx(self, ref):
        if self.fail:
            raise OSError("boom")
        info = ref._obj
        self.flashes.append((info.hwnd, info.dwFlags, info.uCount, info.cbSize))
        return True


class FlashTaskbarTests(unittest.TestCase):
    HWND = 4242

    def make_api(self, hwnd=HWND):
        api = webui.Api(tempfile.gettempdir(), dict(webui.config_manager.DEFAULT_CONFIG), "unused.json")
        api._hwnd = lambda: hwnd
        return api

    def flash(self, user32, hwnd=HWND):
        api = self.make_api(hwnd)
        with mock.patch.object(winshell, "_user32", return_value=user32):
            return api._flash_taskbar()

    def test_flashes_until_foreground_when_window_is_in_background(self):
        user32 = FakeUser32(foreground=1)
        self.assertTrue(self.flash(user32))
        hwnd, flags, count, size = user32.flashes[0]
        self.assertEqual(hwnd, self.HWND)
        self.assertEqual(flags, winshell._FLASHW_TRAY | winshell._FLASHW_TIMERNOFG)
        self.assertEqual(count, 0)
        self.assertEqual(size, winshell.ctypes.sizeof(winshell._FlashInfo))

    def test_no_flash_when_user_is_looking_at_the_window(self):
        user32 = FakeUser32(foreground=self.HWND)
        self.assertFalse(self.flash(user32))
        self.assertEqual(user32.flashes, [])

    def test_flashes_when_window_is_minimized_even_if_it_is_foreground_handle(self):
        user32 = FakeUser32(foreground=self.HWND, iconic=True)
        self.assertTrue(self.flash(user32))

    def test_no_window_handle_means_no_flash(self):
        user32 = FakeUser32(foreground=1)
        self.assertFalse(self.flash(user32, hwnd=0))
        self.assertEqual(user32.flashes, [])

    def test_failure_is_swallowed(self):
        self.assertFalse(self.flash(FakeUser32(foreground=1, fail=True)))

    def test_on_other_platforms_missing_user32_is_swallowed(self):
        api = self.make_api()
        with mock.patch.object(winshell, "_user32", side_effect=AttributeError("no windll")):
            self.assertFalse(api._flash_taskbar())


class FlashOnFinishTests(unittest.TestCase):
    def make_api(self):
        api = webui.Api(tempfile.gettempdir(), dict(webui.config_manager.DEFAULT_CONFIG), "unused.json")
        api._emit = lambda **event: None
        api._flash_taskbar = mock.Mock()
        return api

    def test_flashes_when_download_finishes_or_fails(self):
        for result in (downloader.DownloadResult(success=True, code="ok"),
                       downloader.DownloadResult(success=False, code="login", message="x")):
            api = self.make_api()
            api._on_finished(result)
            api._flash_taskbar.assert_called_once_with()

    def test_does_not_flash_when_user_cancelled(self):
        api = self.make_api()
        api._on_finished(downloader.DownloadResult(cancelled=True, code="cancelled"))
        api._flash_taskbar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
