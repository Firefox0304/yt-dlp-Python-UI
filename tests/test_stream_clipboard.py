"""影片＋音訊合成一條進度、剪貼簿快捷貼上與其設定開關的測試（不會真的執行 yt-dlp，也不會碰真的剪貼簿）。"""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from modules import clipboard, config_manager, downloader, i18n, webui  # noqa: E402
from modules.engine import Engine  # noqa: E402


def setUpModule():
    i18n.init(ROOT)
    i18n.set_language("zh-TW")


class FakeProc:
    def __init__(self, lines, returncode=0):
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self.returncode = returncode
        self.pid = 1

    def wait(self):
        return self.returncode

    def poll(self):
        return self.returncode


def pline(pct, fid, frag="NA"):
    return f"Downloading:{pct:5.1f}% | 1.00MiB/s | ETA 00:05 | FRAG {frag} | FID {fid}"


class RunSingleStreamTests(unittest.TestCase):
    def run_single(self, lines, index=1, total=1):
        calls = []
        controller = downloader.DownloadController()
        eng = Engine("module", ["python", "-m", "yt_dlp"], "test")
        with mock.patch.object(downloader.subprocess, "Popen", return_value=FakeProc(lines)):
            ok, *_ = downloader._run_single(
                ROOT, eng, downloader.DownloadItem("https://example.com/v"), tempfile.gettempdir(),
                downloader.DownloadOptions(), controller, index, total,
                lambda fraction, text, stream: calls.append((fraction, stream)), lambda line: None)
        self.assertTrue(ok)
        return calls

    def video_audio_lines(self):
        lines = ["[info] t1: Downloading 1 format(s): v+a"]
        lines += [pline(p, "v") for p in (0, 50, 100)] + [pline(p, "a") for p in (0, 50, 100)]
        return lines

    def test_video_and_audio_fill_one_bar_without_resetting(self):
        calls = self.run_single(self.video_audio_lines())
        self.assertEqual([round(f, 3) for f, _ in calls], [0, 0.25, 0.5, 0.5, 0.75, 1.0])
        self.assertEqual([s.slot for _, s in calls], [0, 0, 0, 1, 1, 1])
        self.assertTrue(all(s.planned == 2 for _, s in calls))

    def test_batch_position_is_folded_in(self):
        calls = self.run_single(self.video_audio_lines(), index=2, total=4)
        self.assertEqual([round(f, 4) for f, _ in calls], [0.25, 0.3125, 0.375, 0.375, 0.4375, 0.5])

    def test_subtitle_lines_do_not_move_the_bar(self):
        lines = ["[info] t1: Downloading 1 format(s): v+a",
                 "Downloading:100.0% | 1.00MiB/s | ETA NA | FRAG NA | FID NA",  # 字幕：沒有格式代號
                 pline(0, "v")]
        calls = self.run_single(lines)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 0)

    def test_single_stream_is_unchanged(self):
        calls = self.run_single(["[info] t1: Downloading 1 format(s): 18", pline(0, "18"), pline(50, "18"), pline(100, "18")])
        self.assertEqual([round(f, 3) for f, _ in calls], [0, 0.5, 1.0])
        self.assertTrue(all(s.planned == 1 for _, s in calls))

    def test_each_video_of_a_playlist_starts_over(self):
        lines = (["[download] Downloading item 1 of 2", "[info] t1: Downloading 1 format(s): v+a"]
                 + [pline(100, "v"), pline(100, "a")]
                 + ["[download] Downloading item 2 of 2", "[info] t2: Downloading 1 format(s): v2+a2"]
                 + [pline(0, "v2"), pline(100, "v2")])
        fractions = [round(f, 3) for f, _ in self.run_single(lines)]
        self.assertEqual(fractions, [0.5, 1.0, 0.0, 0.5])


class ProgressEventTests(unittest.TestCase):
    def make_api(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        api = webui.Api(self._tmp.name, dict(config_manager.DEFAULT_CONFIG), os.path.join(self._tmp.name, "s.json"))
        api.events = []
        api._emit = lambda **event: api.events.append(event)
        return api

    def test_event_carries_stream_fields(self):
        api = self.make_api()
        state = downloader.StreamTracker()
        state.feed_log("[info] t1: Downloading 1 format(s): v+a")
        stream = state.update(downloader.parse_progress_line(pline(40, "a")))
        api._on_progress(0.7, pline(40, "a"), stream)
        event = api.events[0]
        self.assertEqual((event["slot"], event["planned"], event["spct"]), (1, 2, 40.0))
        self.assertEqual(event["pct"], 70.0)

    def test_event_without_stream_has_no_stream_fields(self):
        api = self.make_api()
        api._on_progress(0.5, pline(50, "18"))
        self.assertNotIn("slot", api.events[0])


class ClipboardClassifyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def file(self, name, content="x"):
        path = os.path.join(self._tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def test_url(self):
        self.assertEqual(clipboard.classify("https://youtu.be/abc")["url"], "https://youtu.be/abc")
        self.assertEqual(clipboard.classify("  http://example.com/v  \n")["url"], "http://example.com/v")
        self.assertEqual(clipboard.classify("HTTPS://Example.com/v")["url"], "HTTPS://Example.com/v")

    def test_url_uses_first_nonempty_line(self):
        self.assertEqual(clipboard.classify("\n\nhttps://a.example/1\nhttps://a.example/2")["url"], "https://a.example/1")

    def test_not_a_url(self):
        for text in ("", None, "   ", "hello world", "ftp://example.com/x", "javascript:alert(1)", "www.example.com",
                     "see https://example.com", "https://"):
            self.assertEqual(clipboard.classify(text), {"url": "", "cookie": ""}, repr(text))

    def test_existing_txt_path_is_a_cookie_hint(self):
        path = self.file("cookies.txt")
        self.assertEqual(clipboard.classify(path)["cookie"], path)
        self.assertEqual(clipboard.classify(f'"{path}"')["cookie"], path)          # 「複製為路徑」會加引號
        self.assertEqual(clipboard.classify(f"  {path}\n")["cookie"], path)
        upper = self.file("COOKIES.TXT")
        self.assertEqual(clipboard.classify(upper)["cookie"], upper)

    def test_other_paths_are_not_cookie_hints(self):
        path = self.file("cookies.txt")
        self.assertEqual(clipboard.classify(os.path.join(self._tmp.name, "missing.txt"))["cookie"], "")  # 檔案不存在
        self.assertEqual(clipboard.classify(self.file("cookies.json"))["cookie"], "")                    # 不是 .txt
        self.assertEqual(clipboard.classify("cookies.txt")["cookie"], "")                                # 不是絕對路徑
        self.assertEqual(clipboard.classify(path + "\nsecond line")["cookie"], "")                       # 多行
        self.assertEqual(clipboard.classify(self._tmp.name)["cookie"], "")                               # 資料夾

    def test_url_wins_and_only_one_kind_is_returned(self):
        result = clipboard.classify("https://example.com/cookies.txt")
        self.assertEqual((result["url"], result["cookie"]), ("https://example.com/cookies.txt", ""))


class ClipboardReadTests(unittest.TestCase):
    def setUp(self):
        clipboard._text_cache.update(seq=0, text="")

    def test_not_windows_reads_nothing_and_never_raises(self):
        with mock.patch.object(clipboard.sys, "platform", "linux"):
            self.assertEqual(clipboard.sequence_number(), 0)
            self.assertEqual(clipboard.read_text(), "")

    def test_cached_read_skips_the_clipboard_when_nothing_changed(self):
        with mock.patch.object(clipboard, "sequence_number", side_effect=[7, 7, 8]), \
                mock.patch.object(clipboard, "read_text", side_effect=["first", "second"]) as reader:
            self.assertEqual(clipboard.read_text_cached(), "first")
            self.assertEqual(clipboard.read_text_cached(), "first")   # 序號沒變：不再讀
            self.assertEqual(clipboard.read_text_cached(), "second")  # 序號變了：重新讀
            self.assertEqual(reader.call_count, 2)

    def test_without_sequence_numbers_every_call_reads(self):
        with mock.patch.object(clipboard, "sequence_number", return_value=0), \
                mock.patch.object(clipboard, "read_text", side_effect=["a", "b"]) as reader:
            self.assertEqual((clipboard.read_text_cached(), clipboard.read_text_cached()), ("a", "b"))
            self.assertEqual(reader.call_count, 2)


class ClipboardApiAndSettingTests(unittest.TestCase):
    def make_api(self, cfg_changes=None):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = self._tmp.name
        cfg = dict(config_manager.DEFAULT_CONFIG)
        cfg.update(cfg_changes or {})
        self.config_path = os.path.join(self.base, "settings.json")
        return webui.Api(self.base, cfg, self.config_path)

    def test_default_is_on(self):
        self.assertIs(config_manager.DEFAULT_CONFIG["clipboard_hint"], True)
        api = self.make_api()
        self.assertIs(api.get_state()["clipboard_hint"], True)

    def test_hint_follows_clipboard_when_enabled(self):
        api = self.make_api()
        with mock.patch.object(webui.clipboard, "read_text_cached", return_value="https://youtu.be/abc"):
            self.assertEqual(api.clipboard_hint(), {"url": "https://youtu.be/abc", "cookie": ""})

    def test_disabled_setting_never_touches_the_clipboard(self):
        api = self.make_api({"clipboard_hint": False})
        with mock.patch.object(webui.clipboard, "read_text_cached") as cached, \
                mock.patch.object(webui.clipboard, "read_text") as fresh:
            self.assertEqual(api.clipboard_hint(), {"url": "", "cookie": ""})
            self.assertEqual(api.paste_clipboard("url"), {"ok": False})
            cached.assert_not_called()
            fresh.assert_not_called()

    def test_hand_edited_text_values_are_understood(self):
        for value, expected in (("false", False), ("False", False), ("0", False), ("off", False), ("", False),
                                ("true", True), ("yes", True), (True, True), (False, False), (1, True), (0, False)):
            api = self.make_api({"clipboard_hint": value})
            self.assertIs(api.get_state()["clipboard_hint"], expected, repr(value))

    def test_paste_url_rereads_the_clipboard(self):
        api = self.make_api()
        with mock.patch.object(webui.clipboard, "read_text", return_value="https://example.com/v"):
            self.assertEqual(api.paste_clipboard("url"), {"ok": True, "value": "https://example.com/v", "name": ""})

    def test_paste_cookie_returns_path_and_name(self):
        api = self.make_api()
        path = os.path.join(self.base, "my cookies.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("x")
        with mock.patch.object(webui.clipboard, "read_text", return_value=f'"{path}"'):
            self.assertEqual(api.paste_clipboard("cookie"), {"ok": True, "value": path, "name": "my cookies.txt"})

    def test_paste_fails_when_clipboard_changed_or_kind_is_wrong(self):
        api = self.make_api()
        with mock.patch.object(webui.clipboard, "read_text", return_value="just some text"):
            self.assertEqual(api.paste_clipboard("url"), {"ok": False})
            self.assertEqual(api.paste_clipboard("cookie"), {"ok": False})
        with mock.patch.object(webui.clipboard, "read_text", return_value="https://example.com/v"):
            self.assertEqual(api.paste_clipboard("cookie"), {"ok": False})  # 剪貼簿是網址，不是 Cookies 路徑
            self.assertEqual(api.paste_clipboard("bogus"), {"ok": False})
            self.assertEqual(api.paste_clipboard(None), {"ok": False})

    def test_setting_is_saved_and_other_saves_keep_it(self):
        api = self.make_api()
        api.save_settings({"clipboard_hint": False})
        with open(self.config_path, encoding="utf-8") as f:
            self.assertIs(json.load(f)["clipboard_hint"], False)
        api.save_settings({"fmt": "mp3", "quality": "預設"})  # 沒有帶這個欄位的儲存不能把它改回預設
        with open(self.config_path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertIs(saved["clipboard_hint"], False)
        self.assertEqual(saved["last_format"], "mp3")

    def test_new_config_file_defaults_to_on(self):
        cfg = config_manager.load_or_init(os.path.join(self._tmp.name if hasattr(self, "_tmp") else tempfile.mkdtemp(), "x.json"))
        self.assertIs(cfg["clipboard_hint"], True)


if __name__ == "__main__":
    unittest.main()
