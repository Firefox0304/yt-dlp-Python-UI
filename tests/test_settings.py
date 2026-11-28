"""設定頁面相關：download_path 的雙值格式、下載資料夾判斷、更新說明截斷與 Markdown 轉換。"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from modules import config_manager, selfupdate, utils, webui

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


class NormalizeDownloadPathTests(unittest.TestCase):
    def test_default_config_has_two_values(self):
        self.assertEqual(config_manager.DEFAULT_CONFIG["download_path"], ["Download", "Download"])

    def test_old_string_becomes_the_remembered_value(self):
        self.assertEqual(config_manager.normalize_download_path("D:\\Videos"), ["Download", "D:\\Videos"])

    def test_list_is_kept(self):
        self.assertEqual(config_manager.normalize_download_path(["E:\\A", "E:\\B"]), ["E:\\A", "E:\\B"])

    def test_broken_values_fall_back(self):
        for bad in (None, "", [], ["a"], ["a", "b", "c"], [1, 2], 5, {"x": 1}):
            self.assertEqual(config_manager.normalize_download_path(bad), ["Download", "Download"], bad)
        self.assertEqual(config_manager.normalize_download_path(["E:\\A", ""]), ["E:\\A", "E:\\A"])

    def test_load_migrates_old_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"download_path": "Videos"}, f)
            self.assertEqual(config_manager.load_or_init(path)["download_path"], ["Download", "Videos"])


class IsInsideTests(unittest.TestCase):
    def test_inside_and_outside(self):
        with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as other:
            self.assertTrue(utils.is_inside(base, base))
            self.assertTrue(utils.is_inside(base, os.path.join(base, "Download")))
            self.assertFalse(utils.is_inside(base, other))
            self.assertFalse(utils.is_inside(base, os.path.join(base, "..")))


class ApiDownloadPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outside = tempfile.TemporaryDirectory()
        self.addCleanup(self.outside.cleanup)
        self.base = self.tmp.name
        self.api = webui.Api(self.base, dict(config_manager.DEFAULT_CONFIG), os.path.join(self.base, "s.json"))

    def test_state_shows_current_and_default(self):
        state = self.api.get_state()
        self.assertEqual(state["outdir"], os.path.join(self.base, "Download"))
        self.assertEqual(state["default_dir"], os.path.join(self.base, "Download"))

    def test_outdir_only_changes_the_second_value(self):
        self.api.save_settings({"outdir": self.outside.name})
        self.assertEqual(self.api._cfg["download_path"], ["Download", self.outside.name])
        self.assertEqual(self.api.get_state()["outdir"], self.outside.name)

    def test_default_dir_only_changes_the_first_value_and_reset_is_hardcoded(self):
        self.api.save_settings({"outdir": self.outside.name})
        self.assertEqual(self.api.set_default_dir(self.outside.name), self.outside.name)
        self.assertEqual(self.api._cfg["download_path"], [self.outside.name, self.outside.name])
        self.assertEqual(self.api.reset_default_dir(), os.path.join(self.base, "Download"))
        self.assertEqual(self.api._cfg["download_path"], ["Download", self.outside.name])

    def test_default_dir_inside_base_is_stored_relative(self):
        self.api.set_default_dir(os.path.join(self.base, "Videos"))
        self.assertEqual(self.api._cfg["download_path"][0], "Videos")

    def test_clipboard_switch_is_saved(self):
        self.api.save_settings({"clipboard_hint": True})
        self.assertIs(self.api.get_state()["clipboard_hint"], True)

    def test_default_config_is_not_mutated(self):
        self.api.save_settings({"outdir": self.outside.name, "default_dir": self.outside.name})
        self.assertEqual(config_manager.DEFAULT_CONFIG["download_path"], ["Download", "Download"])


class DownloadFolderCreationTests(unittest.TestCase):
    """資料夾在按下開始時才建立；在根目錄之外的資料夾直接使用。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.other = tempfile.TemporaryDirectory()
        self.addCleanup(self.other.cleanup)
        self.base = self.tmp.name
        self.api = webui.Api(self.base, dict(config_manager.DEFAULT_CONFIG), os.path.join(self.base, "s.json"))

    def start(self, outdir):
        with mock.patch.object(webui.downloader, "run_download"), \
                mock.patch.object(webui.downloader, "expand_target", return_value=["https://youtu.be/x"]):
            return self.api.start_download({"url": "https://youtu.be/x", "outdir": outdir})

    def test_nothing_is_created_by_reading_state(self):
        self.api.get_state()
        self.assertFalse(os.path.exists(os.path.join(self.base, "Download")))

    def test_inside_base_is_created_on_start(self):
        target = os.path.join(self.base, "Download")
        self.assertTrue(self.start(target)["ok"])
        self.assertTrue(os.path.isdir(target))

    def test_outside_base_is_not_created(self):
        target = os.path.join(self.other.name, "NotThereYet")
        self.assertTrue(self.start(target)["ok"])
        self.assertFalse(os.path.exists(target))
        self.assertFalse(os.path.exists(os.path.join(self.base, "Download")))

    def test_mkdir_failure_is_reported_before_downloading(self):
        blocker = os.path.join(self.base, "Download")
        with open(blocker, "w", encoding="utf-8") as f:  # 同名檔案擋住，資料夾建不起來
            f.write("x")
        result = self.start(blocker)
        self.assertFalse(result["ok"])
        self.assertIsNone(self.api._controller)


class TrimNotesTests(unittest.TestCase):
    def test_short_notes_are_untouched(self):
        self.assertEqual(selfupdate.trim_notes("## 新增\n- a"), "## 新增\n- a")

    def test_cuts_at_a_line_break(self):
        text = "\n".join(f"- 第 {i} 行" for i in range(400))
        out = selfupdate.trim_notes(text, 100)
        self.assertLessEqual(len(out), 100)
        self.assertTrue(text.startswith(out))
        self.assertTrue(out.endswith("行"))
        self.assertEqual(out.rsplit("\n", 1)[-1], text.split("\n")[out.count("\n")])

    def test_unclosed_code_block_is_closed(self):
        out = selfupdate.trim_notes("```\n" + "x = 1\n" * 100, 60)
        self.assertEqual(out.count("```") % 2, 0)


@unittest.skipUnless(NODE, "沒有安裝 Node.js")
class MarkdownRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        src = read("web", "app.js")
        start = src.index("/* ---------- Markdown")
        end = src.index('$("mmd").addEventListener')
        cls.code = src[start:end]

    def render(self, text):
        script = self.code + "\nconsole.log(JSON.stringify(renderMarkdown(" + json.dumps(text) + ")));"
        out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True, timeout=20).stdout
        return json.loads(out)

    def test_headings_lists_and_inline(self):
        html = self.render("## 新增\n- **粗體** 與 `code`\n- 第二項\n\n1. 一\n2. 二")
        self.assertIn("<h2>新增</h2>", html)
        self.assertIn("<ul><li><strong>粗體</strong> 與 <code>code</code></li><li>第二項</li></ul>", html)
        self.assertIn("<ol><li>一</li><li>二</li></ol>", html)

    def test_nested_list(self):
        html = self.render("- a\n  - b\n- c")
        self.assertEqual(html, "<ul><li>a<ul><li>b</li></ul></li><li>c</li></ul>")

    def test_code_block_is_escaped(self):
        html = self.render("```\n<b>x</b>\n```")
        self.assertEqual(html, "<pre><code>&lt;b&gt;x&lt;/b&gt;</code></pre>")

    def test_html_is_escaped(self):
        html = self.render('<img src=x onerror="alert(1)"> <script>x</script>')
        self.assertNotIn("<img", html)
        self.assertNotIn("<script", html)

    def test_only_http_links_become_links(self):
        html = self.render("[好](https://example.com/a?b=1&c=2) [壞](javascript:alert(1))")
        self.assertIn('data-href="https://example.com/a?b=1&amp;c=2"', html)
        self.assertEqual(html.count("<a "), 1)
        self.assertNotIn('href="javascript', html)

    def test_inline_code_is_not_formatted_further(self):
        self.assertIn("<code>**x**</code>", self.render("`**x**`"))


class FrontEndWiringTests(unittest.TestCase):
    def test_gear_sits_left_of_the_language_box(self):
        html = read("web", "index.html")
        self.assertLess(html.index('id="gear"'), html.index('class="langbox"'))

    def test_markdown_failure_falls_back_to_plain_text(self):
        js = read("web", "app.js")
        self.assertIn("function showMarkdown(md)", js)
        self.assertIn("showMarkdown(md);", js)

    def test_update_dialog_uses_markdown(self):
        js = read("web", "app.js")
        self.assertIn("md:e.notes", js)


if __name__ == "__main__":
    unittest.main()
