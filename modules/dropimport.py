# modules/dropimport.py
"""拖進視窗的檔案要怎麼處理：判斷是 Cookies 檔、批次清單、網址捷徑，還是不支援的檔案。

只做「判斷」，不改任何狀態；實際填進哪個欄位由 webui 與網頁決定。
"""
import os

from modules import utils

_COOKIE_HEADERS = ("# netscape http cookie file", "# http cookie file")
_SNIFF_BYTES = 4096


def _read_head(path, limit=_SNIFF_BYTES):
    with open(path, "rb") as f:
        return f.read(limit).decode("utf-8-sig", errors="ignore")


def _has_cookie_header(path):
    """Netscape 格式的 Cookies 檔開頭會有 `# Netscape HTTP Cookie File`（前面可能有空行）。"""
    try:
        lines = [line.strip().lower() for line in _read_head(path).splitlines() if line.strip()]
    except OSError:
        return False
    return any(line.startswith(_COOKIE_HEADERS) for line in lines[:5])


def _shortcut_url(path):
    """Windows 網址捷徑（.url）是 INI 格式，網址在 `URL=` 那一行。"""
    try:
        text = _read_head(path, 8192)
    except OSError:
        return ""
    for line in text.splitlines():
        key, _, value = line.strip().partition("=")
        if key.strip().lower() == "url":
            value = value.strip()
            return value if utils.is_safe_web_url(value) else ""
    return ""


def classify(path):
    """回傳 {"kind": ...}，種類如下：

    - cookie：Cookies 檔（path、name）。檔名含 cookie（不分大小寫）的 .txt 一律算；
      檔名沒有 cookie 字樣的 .txt，開頭有 Netscape 標頭也算
    - cookie_bad_ext：檔名含 cookie、但不是 .txt（yt-dlp 的 --cookies 只吃 Netscape 格式的文字檔）
    - batch：批次清單（path、name）
    - url：網址捷徑（url、name）
    - unsupported：其他（name）
    """
    path = str(path or "")
    name = os.path.basename(path)
    if not name or not os.path.isfile(path):
        return {"kind": "unsupported", "name": name}
    ext = os.path.splitext(name)[1].lower()
    if "cookie" in name.lower():  # 檔名優先於內容：cookie、cookies 都含在內
        if ext == ".txt":
            return {"kind": "cookie", "path": path, "name": name}
        return {"kind": "cookie_bad_ext", "name": name}
    if ext == ".txt":
        if _has_cookie_header(path):
            return {"kind": "cookie", "path": path, "name": name}
        return {"kind": "batch", "path": path, "name": name}
    if ext == ".url":
        url = _shortcut_url(path)
        if url:
            return {"kind": "url", "url": url, "name": name}
    return {"kind": "unsupported", "name": name}
