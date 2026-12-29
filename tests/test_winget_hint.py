"""安裝失敗彈窗的「下載 winget 修復腳本」按鈕。"""
import json
import os
import unittest
from unittest import mock

from modules import check, config_manager, webui

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPAIR_URL = "https://github.com/Firefox0304/yt-dlp-Python-UI/releases/latest"


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


class WingetRepairPageTests(unittest.TestCase):
    def test_url_is_whitelisted(self):
        self.assertEqual(check.WINGET_REPAIR_URL, REPAIR_URL)
        self.assertEqual(check.DOWNLOAD_PAGES["winget_repair"], REPAIR_URL)

    def test_open_download_page_opens_only_the_whitelisted_url(self):
        api = webui.Api(ROOT, dict(config_manager.DEFAULT_CONFIG), os.path.join(ROOT, "s.json"))
        with mock.patch.object(webui.webbrowser, "open") as opened:
            self.assertTrue(api.open_download_page("winget_repair"))
            opened.assert_called_once_with(REPAIR_URL)
        with mock.patch.object(webui.webbrowser, "open") as opened:
            self.assertFalse(api.open_download_page("https://example.com"))
            opened.assert_not_called()

    def test_front_end_always_offers_the_button(self):
        js = read("web", "app.js")
        self.assertIn('"winget_repair",...(e.pages||[])', js)
        self.assertIn("check.open_winget_repair", js)
        self.assertIn("check.fail.winget_hint", js)

    def test_all_languages_have_the_new_texts(self):
        for lang in ("zh-TW", "zh-CN", "en", "ja"):
            data = json.loads(read("locales", lang, "strings.json"))
            for key in ("check.open_winget_repair", "check.fail.winget_hint"):
                self.assertTrue(data.get(key), (lang, key))


if __name__ == "__main__":
    unittest.main()
