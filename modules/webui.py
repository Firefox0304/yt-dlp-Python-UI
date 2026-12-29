# modules/webui.py
"""v6.0 網頁介面：用 pywebview 開無邊框視窗，載入 web/index.html，並把 Python 後端開放給網頁呼叫。

網頁 → Python：Api 類別的公開方法（window.pywebview.api.xxx）。
Python → 網頁：Api._emit() 以 evaluate_js 呼叫網頁的 window.__py(事件)。
下載、設定、歷史等實際邏輯全部沿用 downloader / config_manager / history。
"""
import importlib.metadata
import json
import os
import re
import sys
import threading
import time
import webbrowser

from modules import (check, clipboard, config_manager, diagnostics, downloader, dropimport, history, i18n, logger,
                     selfupdate, update_summary, updater, utils)
from modules import engine as engine_mod
from modules.i18n import t
from modules.progress import parse_progress_line
from modules.urls import extract_url
from modules import channel
from modules.version import APP_VERSION
from modules.winshell import WindowMixin

LOG = logger.get()
THEMES = ("Light", "System", "Dark")
# yt-dlp 在每支影片開始下載時會輸出的訊息：播放清單的「第 N 支」，以及每支影片的「Downloading N format(s)」
_VIDEO_START_RE = re.compile(r"^\[(?:download\] Downloading item \d+ of \d+|info\] .+: Downloading \d+ format\(s\))")
_PLAYLIST_ITEM_RE = re.compile(r"^\[download\] Downloading item (\d+) of (\d+)")  # 播放清單的「第 N 支，共 M 支」
PROGRESS_INTERVAL = 0.1  # 進度事件最多每 0.1 秒送一次，避免塞滿網頁

def _as_bool(value):
    """設定檔可能被手動改成 "false" 之類的文字，不能直接 bool()（非空字串都是 True）。"""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "none", "null")
    return bool(value)


# 會存進 settings.json 的布林／文字設定：網頁欄位名 → (設定檔鍵, 轉換函式)
_SETTING_FIELDS = {
    "fmt": ("last_format", str),
    "quality": ("last_quality", str),
    "cookie_browser": ("cookie_browser", str),
    "number": ("number_playlist_items", bool),
    "archive": ("use_archive", bool),
    "boost": ("concurrent_download", bool),
    "frags": ("concurrent_fragments", downloader.normalize_fragments),
    "subs": ("write_subtitles", bool),
    "embed": ("embed_subtitles", bool),
    "thumb": ("write_thumbnail", bool),
    "meta": ("add_metadata", bool),
    "sub_langs": ("subtitle_langs", lambda v: str(v).strip() or downloader.DEFAULT_SUBTITLE_LANGS),
    "open_file": ("open_file_after_download", bool),
    "open_folder": ("open_folder_after_download", bool),
    "clipboard_hint": ("clipboard_hint", _as_bool),  # 設定頁面的「自動剪貼簿偵測」；重新啟動後才生效
}


def _dialog_type(webview, name):
    """pywebview 6 以後用 webview.FileDialog.XXX，舊版用 webview.XXX_DIALOG。"""
    file_dialog = getattr(webview, "FileDialog", None)
    return getattr(file_dialog, name) if file_dialog else getattr(webview, f"{name}_DIALOG")


class Api(WindowMixin):
    # 注意：pywebview 會把公開屬性都曝露給網頁，所以內部狀態一律用底線開頭，只留要給網頁呼叫的方法公開。
    def __init__(self, base_dir, cfg, config_path):
        self._base_dir = base_dir
        self._file_drop_ok = False
        self._cfg = cfg
        self._config_path = config_path
        self._window = None
        self._controller = None
        self._last_progress = 0.0
        self._lock = threading.Lock()
        self._job = {}
        self._prompt = None            # 啟動檢查找到的待處理項目（網頁剛載入時也能補領）
        self._check_started = False
        self._installing = False
        self._install_lock = threading.Lock()
        self._updating = False         # 程式自動更新：下載驗證中或套用中（見 modules/selfupdate.py）
        self._pending_update = None    # 已下載並驗證完、等使用者確認套用的更新
        self._update_lock = threading.Lock()
        self._init_window_state()  # 視窗控制用的內部狀態（見 modules/winshell.py）

    # ----------------------------------------------------------- Python → 網頁
    def _emit(self, **event):
        if self._window is None:
            return
        try:
            self._window.evaluate_js(f"window.__py && window.__py({json.dumps(event)})")
        except Exception as exc:  # noqa: BLE001 — 視窗關閉中時送事件會失敗，忽略即可
            LOG.debug("emit failed: %s", exc)

    # ----------------------------------------------------------- 設定
    def _stored_path(self, path):
        """在程式資料夾內就存相對路徑，搬動整個資料夾時設定仍有效。"""
        try:
            rel = os.path.relpath(path, self._base_dir)
            if not rel.startswith(".."):
                return rel
        except ValueError:  # 不同磁碟機
            pass
        return path

    def _resolve_dir(self, stored):
        stored = (stored or config_manager.DEFAULT_DOWNLOAD_DIR).strip()
        return stored if os.path.isabs(stored) else os.path.normpath(os.path.join(self._base_dir, stored))

    def _paths(self):
        """download_path 的 [預設資料夾, 變更值]（讀設定檔時已整理過，這裡再保險一次）。"""
        paths = config_manager.normalize_download_path(self._cfg.get("download_path"))
        self._cfg["download_path"] = paths
        return paths

    def _default_dir(self):
        return self._resolve_dir(self._paths()[0])

    def _current_dir(self):
        return self._resolve_dir(self._paths()[1])

    def get_state(self):
        cfg = self._cfg
        appearance = cfg.get("appearance")
        state = {
            "version": APP_VERSION,
            "beta": channel.is_beta(),
            "appearance": appearance if appearance in THEMES else "System",
            "language": i18n.normalize_setting(cfg.get("language")),
            "lang": i18n.current(),
            "strings": i18n.bundle(),
            "outdir": self._current_dir(),
            "default_dir": self._default_dir(),
            "file_drop": self._file_drop_ok,  # 這個 pywebview 版本能不能取得拖進來的檔案路徑
        }
        defaults = config_manager.DEFAULT_CONFIG
        for field, (key, convert) in _SETTING_FIELDS.items():
            state[field] = convert(cfg.get(key, defaults.get(key)))
        return state

    def set_language(self, setting):
        """切換介面語言：setting 是 'auto' 或語言代號。存進設定檔、讓 Python 端訊息改用新語言，並回傳整包文字給網頁。"""
        setting = i18n.normalize_setting(setting)
        self._cfg["language"] = setting
        i18n.set_language(i18n.resolve(setting))
        try:
            config_manager.save(self._config_path, self._cfg)
        except OSError as exc:
            LOG.warning("Failed saving config: %s", exc)
        return {"lang": i18n.current(), "strings": i18n.bundle()}

    def save_settings(self, data):
        for key, value in (data or {}).items():
            if key == "appearance":
                self._cfg["appearance"] = value if value in THEMES else "System"
            elif key == "outdir":  # 變更值：主畫面目前記住的資料夾
                self._cfg["download_path"] = [self._paths()[0], self._stored_path(str(value))]
            elif key == "default_dir":  # 預設值：設定頁面的「預設下載資料夾」
                self._cfg["download_path"] = [self._stored_path(str(value)), self._paths()[1]]
            elif key in _SETTING_FIELDS:
                cfg_key, convert = _SETTING_FIELDS[key]
                self._cfg[cfg_key] = convert(value)
        try:
            config_manager.save(self._config_path, self._cfg)
        except OSError as exc:
            LOG.warning("Failed saving config: %s", exc)
        return True

    # ----------------------------------------------------------- 檔案對話框
    def choose_folder(self, which="current"):
        """選資料夾。which="default" 從預設資料夾開始找（設定頁面用），其他從目前的資料夾開始找。"""
        import webview
        start = self._default_dir() if which == "default" else self._current_dir()
        result = self._window.create_file_dialog(_dialog_type(webview, "FOLDER"), directory=start)
        return result[0] if result else None

    def set_default_dir(self, path):
        """設定頁面選好預設下載資料夾後呼叫：存進 download_path 的第 1 個值，回傳解析後的完整路徑。"""
        self.save_settings({"default_dir": str(path)})
        return self._default_dir()

    def reset_default_dir(self):
        """設定頁面的「還原」：預設資料夾回到寫死的 Download。"""
        self.save_settings({"default_dir": config_manager.DEFAULT_DOWNLOAD_DIR})
        return self._default_dir()

    def pick_cookie_file(self):
        import webview
        result = self._window.create_file_dialog(
            _dialog_type(webview, "OPEN"), file_types=(t("dialog.cookie"), t("dialog.all")))
        return result[0] if result else None

    def pick_batch_file(self):
        """選批次清單並先讀一次，確認可用；網址欄位會填成 file:<路徑>，開始下載時才真正展開。"""
        import webview
        result = self._window.create_file_dialog(
            _dialog_type(webview, "OPEN"), file_types=(t("dialog.text"), t("dialog.all")))
        if not result:
            return {"ok": False, "cancelled": True}
        return self._check_batch(result[0])

    def load_example(self):
        path = os.path.join(self._base_dir, "example", "example.txt")
        if not os.path.exists(path):
            return {"ok": False, "missing": True,
                    "error": t("err.example_missing")}
        return self._check_batch(path)

    @staticmethod
    def _check_batch(path):
        try:
            urls, ignored = downloader.read_batch(path)
        except OSError as exc:
            return {"ok": False, "error": t("err.list_read", error=exc)}
        if not urls:
            return {"ok": False, "error": t("err.list_empty")}
        return {"ok": True, "path": path, "count": len(urls), "ignored": ignored}

    # ----------------------------------------------------------- 剪貼簿快捷貼上
    def _clipboard_enabled(self):
        return _as_bool(self._cfg.get("clipboard_hint", config_manager.DEFAULT_CONFIG["clipboard_hint"]))

    def clipboard_hint(self):
        """網頁詢問：剪貼簿裡有沒有可以快捷貼上的網址或 Cookies 檔路徑。設定關閉時一律回傳空的。"""
        if not self._clipboard_enabled():
            return {"url": "", "cookie": ""}
        return clipboard.classify(clipboard.read_text_cached())

    def paste_clipboard(self, kind):
        """按下剪貼簿圖標：重新讀一次剪貼簿再貼上（圖標顯示之後，剪貼簿可能又變了）。kind 是 "url" 或 "cookie"。"""
        if kind not in ("url", "cookie") or not self._clipboard_enabled():
            return {"ok": False}
        value = clipboard.classify(clipboard.read_text()).get(kind, "")
        if not value:
            return {"ok": False}
        return {"ok": True, "value": value, "name": os.path.basename(value) if kind == "cookie" else ""}

    def _import_dropped_file(self, path):
        """判斷拖進來的檔案是什麼，批次清單順便做一次可用性檢查（和「匯入批次下載」同一套）。"""
        result = dropimport.classify(path)
        if result["kind"] == "batch":
            result["result"] = self._check_batch(result["path"])
        return result

    def _on_dom_drop(self, event):
        """pywebview 的 drop 事件：取出拖進來的檔案路徑（只處理第一個），判斷後通知網頁。
        下載中或有彈窗開著時由網頁決定要不要忽略。"""
        try:
            files = (event.get("dataTransfer") or {}).get("files") or []
            paths = [f.get("pywebviewFullPath") for f in files if isinstance(f, dict) and f.get("pywebviewFullPath")]
            if paths:
                self._emit(type="dropped", **self._import_dropped_file(paths[0]))
        except Exception:  # noqa: BLE001 — 拖放失敗不該影響其他功能
            LOG.exception("Failed handling dropped file")

    # ----------------------------------------------------------- 下載
    def prepare_download(self, payload):
        """開始前先分析網址：含播放清單時，回傳需要詢問使用者的內容。"""
        outdir = self._resolve_dir(payload.get("outdir"))
        target = (payload.get("url") or "").strip()
        try:
            urls = downloader.expand_target(target)
        except OSError as exc:
            return {"ok": False, "error": t("err.list_read", error=exc)}
        if not target:
            return {"ok": False, "error": t("err.no_url")}
        if not urls:
            return {"ok": False, "error": t("err.list_empty" if target.startswith("file:") else "err.invalid_url")}
        kinds = [downloader.classify_playlist_url(url) for url in urls]
        if not target.startswith("file:"):
            if kinds[0] == "none":
                return {"ok": True, "ask": None, "url": urls[0]}  # url：整理後的網址，網頁會據此更新網址欄
            return {"ok": True, "ask": "single", "kind": kinds[0], "url": urls[0],
                    "default_name": downloader.next_playlist_folder(outdir)}
        playlist_kinds = [k for k in kinds if k != "none"]
        if not playlist_kinds:
            return {"ok": True, "ask": None}
        return {"ok": True, "ask": "batch", "total": len(playlist_kinds), "pure": kinds.count("playlist")}

    def _plan_items(self, target, urls, outdir, decision):
        kinds = [downloader.classify_playlist_url(url) for url in urls]
        mode = (decision or {}).get("mode", "single")
        if not target.startswith("file:"):  # 單一網址
            url, kind = urls[0], kinds[0]
            if kind == "none" or mode != "playlist":
                return [downloader.DownloadItem(url)]
            name = downloader.sanitize_folder_name((decision or {}).get("name", "")) \
                or downloader.next_playlist_folder(outdir)
            return [downloader.DownloadItem(url, playlist=True, folder=name)]
        items, reserved = [], set()  # 批次清單：資料夾到開始下載才建立，先預留名稱避免同一批次撞名
        for url, kind in zip(urls, kinds):
            if kind == "none":
                items.append(downloader.DownloadItem(url))
            elif mode == "playlist":
                name = downloader.next_playlist_folder(outdir, reserved)
                reserved.add(name)
                items.append(downloader.DownloadItem(url, playlist=True, folder=name))
            elif kind == "mixed":  # 只下載單一影片：影片加清單 → 只取該影片；純清單 → 略過
                items.append(downloader.DownloadItem(url))
        return items

    def _prepare_outdir(self, outdir):
        """按下開始時才建立資料夾：在根目錄之內（例如預設的 Download）就建立；
        在根目錄之外是使用者自己選的資料夾，直接使用、不另外建立。失敗回傳錯誤文字，成功回傳 None。"""
        if not utils.is_inside(self._base_dir, outdir):
            return None
        try:
            os.makedirs(outdir, exist_ok=True)
        except OSError as exc:
            return t("dl.msg.mkdir", error=exc)
        return None

    def start_download(self, payload, decision=None):
        with self._lock:
            if self._controller is not None:
                return {"ok": False, "error": t("err.busy")}
            outdir = self._resolve_dir(payload.get("outdir"))
            target = (payload.get("url") or "").strip()
            try:
                urls = downloader.expand_target(target)
            except OSError as exc:
                return {"ok": False, "error": t("err.batch_read", error=exc)}
            if not urls:
                key = "err.no_url" if not target else ("err.list_empty" if target.startswith("file:") else "err.invalid_url")
                return {"ok": False, "error": t(key)}
            items = self._plan_items(target, urls, outdir, decision)
            if not items:
                return {"ok": False, "error": t("err.only_playlists_skipped")}
            mkdir_error = self._prepare_outdir(outdir)
            if mkdir_error:
                return {"ok": False, "error": mkdir_error}
            cfg = self._cfg
            opts = downloader.DownloadOptions(
                fmt=(payload.get("fmt") or "mp4").strip(),
                quality=(payload.get("quality") or "預設").strip(),
                cookie_browser=payload.get("cookie_browser", "無"),
                cookie_file=(payload.get("cookie_file") or "").strip(),  # 路徑刻意不存進設定檔
                write_subtitles=bool(payload.get("subs")),
                embed_subtitles=bool(payload.get("embed")),
                subtitle_langs=(payload.get("sub_langs") or "").strip() or downloader.DEFAULT_SUBTITLE_LANGS,
                write_thumbnail=bool(payload.get("thumb")),
                add_metadata=bool(payload.get("meta")),
                number_playlist_items=bool(payload.get("number")),
                use_archive=bool(payload.get("archive")),
                concurrent_download=bool(payload.get("boost")),
                concurrent_fragments=downloader.normalize_fragments(payload.get("frags")),
                filename_template=cfg.get("filename_template") or downloader.DEFAULT_FILENAME_TEMPLATE,
            )
            settings = {k: payload.get(k) for k in _SETTING_FIELDS if k in payload}
            self.save_settings({**settings, "outdir": outdir})
            playlist_items = [item for item in items if item.playlist]
            open_dir = playlist_items[0].target_dir(outdir) if len(items) == 1 and playlist_items else outdir
            self._job = {"outdir": outdir, "open_dir": open_dir, "fmt": opts.fmt, "quality": opts.quality,
                         "open_file": bool(payload.get("open_file")),
                         "open_folder": bool(payload.get("open_folder"))}
            # 在背景執行緒啟動「之前」就記下 controller 並通知網頁進入下載中：工作若很快失敗
            # （例如輸出資料夾無法建立），_on_finished 會比這裡更早執行，先記下才不會把已結束的工作
            # 當成仍在進行（介面卡在下載中、之後一直回報忙碌）。
            controller = downloader.DownloadController()
            self._controller = controller
        self._emit(type="state", busy=True)
        self._emit(type="log", text=t("log.start", target=target, fmt=opts.fmt, quality=opts.quality, outdir=outdir),
                   cls="hl")
        try:
            downloader.run_download(
                self._base_dir, items, outdir, opts, controller=controller,
                progress_callback=self._on_progress, log_callback=self._on_log,
                item_started=self._on_item_started, item_finished=self._on_item_finished,
                finished_callback=self._on_finished)
        except Exception as exc:  # noqa: BLE001 — 例如無法建立執行緒：要讓介面恢復可操作
            LOG.exception("Failed to start download")
            self._controller = None
            self._emit(type="state", busy=False)
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def cancel_download(self):
        controller = self._controller
        if controller is not None:
            self._emit(type="log", text=t("log.cancelling"))
            controller.cancel()
        return True

    def _on_progress(self, fraction, text, stream=None):
        now = time.monotonic()
        if now - self._last_progress < PROGRESS_INTERVAL and (fraction is None or fraction < 1):
            return
        self._last_progress = now
        info = parse_progress_line(text)  # 有分片數才表示這是分片下載，-N 才有作用
        if info is not None and info.percent is not None and info.percent >= 100:
            frag = None  # 每條串流最後那行 100% 的 FRAG 一律是 NA（實測），不可靠：不拿來判斷能不能分片
        else:
            frag = info.fragmented if info else False
        extra = {}
        if stream is not None:  # 影片＋音訊兩條串流：網頁用來畫「影片｜音訊」兩半（見 progress.StreamTracker）
            extra = {"slot": stream.slot, "planned": stream.planned, "spct": round(stream.percent, 1)}
        self._emit(type="progress", pct=None if fraction is None else round(fraction * 100, 1),
                   speed=info.speed if info else "", eta=info.eta if info else "", frag=frag, **extra)

    def _on_log(self, text):
        if _VIDEO_START_RE.match(text):
            self._emit(type="video_start")  # 通知網頁：新的一支影片開始，下一筆進度要重新判斷能不能分片
        position = _PLAYLIST_ITEM_RE.match(text)
        if position:  # 播放清單：狀態文字顯示「第 N / 共 M 支」
            self._emit(type="video_index", index=int(position.group(1)), total=int(position.group(2)))
        self._emit(type="log", text=text)

    def _on_item_started(self, index, total, item):
        self._emit(type="video_start")  # 備援：有些網站不會輸出上面那種訊息
        # 狀態文字的「第幾支 / 共幾支」：多個網址的批次就用項目順序；單支影片沒有意義，不顯示；
        # 播放清單項目要等 yt-dlp 輸出「Downloading item N of M」才有數字（見 _on_log），這之前先清掉上一個項目的數字
        if total > 1 and not item.playlist:
            self._emit(type="video_index", index=index, total=total)
        else:
            self._emit(type="video_index", index=None, total=None)
        if total > 1:
            self._emit(type="log", text=t("log.item_start", index=index, total=total, url=item.url))
        if item.playlist:
            self._emit(type="log", text=t("log.item_playlist", folder=item.folder))

    def _on_item_finished(self, index, total, item, success, message, files, code=""):
        if total > 1:
            status = t("hist.ok") if success else t("hist.fail")
            self._emit(type="log", text=t("log.item_result", index=index, total=total, status=status, message=message),
                       cls="ok" if success else "")
        if code == "cancelled":
            return  # 使用者主動取消的項目不計入歷史（用結果代碼判斷：訊息是翻譯文字，下載途中切換語言就對不上）
        job = self._job
        try:
            history.add(self._base_dir, item.url, job.get("outdir", ""), job.get("fmt", ""),
                        job.get("quality", ""), success, message, files,
                        title=downloader.derive_title(item, files))
        except Exception as exc:  # noqa: BLE001 — 歷史紀錄失敗不該影響下載
            LOG.warning("Failed writing history: %s", exc)

    def _on_finished(self, result):
        job = self._job
        self._controller = None
        failures = [{"url": url, "message": msg} for url, msg in result.failures[:3]]
        self._emit(type="state", busy=False)
        self._emit(type="done", ok=result.success, cancelled=result.cancelled, message=result.message,
                   code=result.code, failures=failures, more=max(0, len(result.failures) - 3),
                   ffmpeg_url=downloader.FFMPEG_DOWNLOAD_URL if result.code == "ffmpeg" else "")
        if not result.cancelled:
            self._flash_taskbar()  # 視窗在背景時閃爍工作列提醒；使用者自己按取消就不用
        if result.succeeded:
            if job.get("open_folder"):
                utils.open_path(job.get("open_dir") or job.get("outdir", ""))
            if job.get("open_file"):
                self._open_result_file(result.files)

    def _open_file_safely(self, path):
        """用系統預設程式開啟下載結果；可執行檔、腳本等類型一律不開（見 utils.is_safe_to_open）。"""
        if not utils.is_safe_to_open(path):
            LOG.warning("Refused to open file of unsafe type: %s", path)
            self._emit(type="log", text=t("log.open_blocked", name=os.path.basename(path)))
            return
        utils.open_path(path)

    def _open_result_file(self, files):
        for path in reversed(files):
            if os.path.isfile(path):
                self._open_file_safely(path)
                return
        latest = utils.latest_media_file(self._job.get("outdir", ""))  # 後備：輸出資料夾中最新的媒體檔
        if latest:
            self._open_file_safely(latest)

    def open_file_location(self, outdir=""):
        """快速操作「開啟檔案位置」：在檔案總管選取最近一次下載完成的檔案。
        找法：歷史紀錄中最近一筆成功且檔案還在的 → 輸出資料夾裡最新的媒體檔 → 直接開輸出資料夾。
        回傳 {"ok": bool, "mode": "file"|"folder"}；什麼都找不到時 {"ok": False, "missing": True}。"""
        folder = self._resolve_dir(outdir) if outdir else self._current_dir()
        path = history.latest_existing_file(history.load(self._base_dir)) or utils.latest_media_file(folder)
        if path:
            return {"ok": utils.reveal_in_file_manager(path), "mode": "file"}
        if os.path.isdir(folder):
            return {"ok": utils.open_path(folder), "mode": "folder"}
        return {"ok": False, "missing": True}

    def open_ffmpeg_page(self):
        webbrowser.open(downloader.FFMPEG_DOWNLOAD_URL)
        return True

    # ----------------------------------------------------------- 影片資訊
    def fetch_info(self, url, cookie_browser="無", cookie_file=""):
        url = (url or "").strip()
        if not url:
            return {"ok": False, "error": t("err.no_url")}
        if url.startswith("file:"):
            return {"ok": False, "error": t("err.batch_info")}
        url = extract_url(url)  # 整理成實際要讀取的網址（見 modules/urls.py）
        if url is None:
            return {"ok": False, "error": t("err.invalid_url")}

        def work():
            try:
                opts = downloader.DownloadOptions(cookie_browser=cookie_browser, cookie_file=cookie_file or "")
                info = downloader.fetch_info(self._base_dir, url, opts)
                length = ""
                if info["duration"]:
                    minutes, seconds = divmod(int(info["duration"]), 60)
                    hours, minutes = divmod(minutes, 60)
                    length = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
                lines = [t("info.title", title=info["title"])]
                if info["uploader"]:
                    lines.append(t("info.uploader", uploader=info["uploader"]))
                if info["is_playlist"]:
                    lines.append(t("info.playlist", count=info["entry_count"]))
                if length:
                    lines.append(t("info.length", length=length))
                if info["heights"]:
                    lines.append(t("info.heights", list=t("info.sep").join(f"{h}P" for h in info["heights"])))
                for line in lines:
                    self._emit(type="log", text=line, cls="hl")
            except RuntimeError as exc:
                self._emit(type="log", text=str(exc))
            finally:
                self._emit(type="info_done")

        threading.Thread(target=work, daemon=True).start()
        return {"ok": True, "url": url}

    # ----------------------------------------------------------- 歷史、說明、診斷、檢查更新
    @staticmethod
    def _history_dir(item):
        """這筆紀錄的檔案所在的資料夾：有檔案就用第一個存在的檔案的資料夾（播放清單是它的子資料夾），
        沒有就用當時的輸出資料夾；資料夾已經不存在就回傳空字串。"""
        out = str(item.get("output_dir") or "")
        for path in item.get("files") or []:
            path = str(path)
            if out and not os.path.isabs(path):
                path = os.path.join(out, path)
            folder = os.path.dirname(path)
            if folder and os.path.isdir(folder):
                return folder
        return out if out and os.path.isdir(out) else ""

    def get_history(self):
        rows = []
        for item in history.load(self._base_dir)[::-1]:  # 最新的在最上面，全部都給網頁（檔案最多保存 MAX_ITEMS 筆）
            rows.append({
                "id": str(item.get("time", "")),
                "time": str(item.get("time", "")).replace("T", "_"),
                "ok": bool(item.get("success")),
                "fmt": str(item.get("format") or "").upper() or "-",
                "quality": str(item.get("quality") or "-"),
                "fmt_raw": str(item.get("format") or ""),  # 「重新下載」把格式、畫質填回主畫面用
                "quality_raw": str(item.get("quality") or ""),
                "title": history.display_title(item),
                "url": str(item.get("url", "")),
                "has_dir": bool(self._history_dir(item)),
            })
        return rows

    def open_history_folder(self, record_id, url):
        """開啟某筆歷史紀錄的資料夾。網頁只能傳「紀錄的識別」（時間與網址），路徑一律由後端依紀錄決定，
        所以不能藉此開啟任意位置。"""
        record_id, url = str(record_id or ""), str(url or "")
        for item in reversed(history.load(self._base_dir)):
            if str(item.get("time", "")) == record_id and str(item.get("url", "")) == url:
                folder = self._history_dir(item)
                return bool(folder and utils.open_path(folder))
        return False

    def clear_history(self):
        history.clear(self._base_dir)
        return True

    def open_target(self, target):
        """歷史紀錄的標題連結：http(s) 網址用瀏覽器開，file: 只開存在且類型安全的本機檔案；其他一律不處理。"""
        target = str(target or "").strip()
        if target.lower().startswith(("http://", "https://")):
            if not utils.is_safe_web_url(target):
                LOG.warning("Refused to open malformed URL: %r", target[:200])
                return False
            webbrowser.open(target)
            return True
        if target.lower().startswith("file:"):
            path = target[5:]
            if not os.path.isfile(path) or not utils.is_safe_to_open(path):
                LOG.warning("Refused to open file target: %s", path)
                return False
            return bool(utils.open_path(path))
        return False

    def get_help(self):
        return {"text": t("help.text"), "credit": t("credit")}

    def run_diagnostics(self):
        def work():
            try:
                self._emit(type="diag", text=self._diagnostics_text())
            except Exception as exc:  # noqa: BLE001 — 診斷本身出錯也要讓按鈕恢復
                LOG.exception("Diagnostics failed")
                self._emit(type="diag", text=t("diag.fail", error=exc))

        threading.Thread(target=work, daemon=True).start()
        return True

    def export_diagnostics(self, report_text=""):
        """把診斷報告、日誌、設定打包成 zip（路徑中的使用者名稱會遮蔽，不含 Cookie 與歷史）。
        回傳 {"ok": True, "path": ...}，使用者取消存檔時 {"ok": False, "cancelled": True}。"""
        import webview
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            result = self._window.create_file_dialog(
                _dialog_type(webview, "SAVE"), save_filename=f"yt-dlp-ui-diagnostics-{stamp}.zip",
                file_types=(t("dialog.zip"),))
            if not result:
                return {"ok": False, "cancelled": True}
            path = str(result[0] if isinstance(result, (list, tuple)) else result)
            if not path.lower().endswith(".zip"):
                path += ".zip"
            report = str(report_text or "").strip() or self._diagnostics_text()
            diagnostics.build_package(path, self._base_dir, report, self._cfg)
            LOG.info("Diagnostics package exported: %s", path)
            return {"ok": True, "path": path}
        except Exception as exc:  # noqa: BLE001 — 匯出失敗要讓網頁顯示原因，而不是整個卡住
            LOG.exception("Diagnostics export failed")
            return {"ok": False, "error": str(exc)}

    def _diagnostics_text(self):
        eng = engine_mod.resolve_engine(self._base_dir)
        version = engine_mod.get_version(eng) if eng else None
        js = engine_mod.find_js_runtimes()
        try:
            webview_version = importlib.metadata.version("pywebview")
        except importlib.metadata.PackageNotFoundError:
            webview_version = t("diag.unknown")
        return t("diag.report",
                 platform=utils.describe_platform(),
                 python=sys.version.split()[0],
                 ytdlp_version=version or t("diag.not_installed"),
                 ytdlp_source=engine_mod.describe(eng) if eng else t("diag.not_found"),
                 ffmpeg=downloader.find_ffmpeg(self._base_dir) or t("diag.not_found"),
                 webview=webview_version,
                 js=", ".join(js) if js else t("diag.js_none"),
                 outdir=self._current_dir(),
                 config=self._config_path)

    def check_update(self):
        if self._controller is not None:
            return {"ok": False, "error": t("err.update_busy")}

        def work():
            try:
                eng = engine_mod.resolve_engine(self._base_dir)
                results = updater.check_all(eng, log=lambda text: self._emit(type="log", text=text),
                                            base_dir=self._base_dir, auto_update=False)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("Update check failed")
                failed = {"status": "error", "message": str(exc)}
                results = {"ytdlp": failed, "python": failed, "ffmpeg": failed, "deno": failed}
            self._announce_beta()  # 這次查到的 UI 版本狀態：更新頭標題與視窗標題
            text, problem, suggest_python = update_summary.summarize_update(results)
            ffmpeg_missing = (results.get("ffmpeg") or {}).get("status") == "missing"
            command = None  # (按鈕文字, 命令, 種類)
            if suggest_python:
                winget = (results.get("python") or {}).get("winget_command")  # 只有 Windows 且 winget 可用才有
                if winget:
                    label = "update.copy_upgrade" if "upgrade" in winget[1] else "update.copy_install"
                    command = {"label": t(label), "text": winget[1], "kind": "python"}
            if command:
                title_key, note_key = update_summary.COMMAND_NOTES[command["kind"]]
                command["title"], command["note"] = t(title_key), t(note_key)
            self._emit(type="update_done", text=text, problem=problem,
                       items=check.items_from_results(results),  # 有新版的項目：網頁接上同一組安裝彈窗
                       python_url=updater.PYTHON_DOWNLOADS_URL if suggest_python else "",
                       project_url=updater.RELEASE_URL if (results.get("ui") or {}).get("status") == "update_available" else "",
                       ffmpeg_url=downloader.FFMPEG_DOWNLOAD_URL if ffmpeg_missing else "",
                       command=command)

        threading.Thread(target=work, daemon=True).start()
        return {"ok": True}

    def open_python_page(self):
        webbrowser.open(updater.PYTHON_DOWNLOADS_URL)
        return True

    def open_project_page(self):
        """UI 有新版時的「yt-dlp-Python-UI」按鈕：開專案庫的最新 Release 頁（網址固定寫在後端，網頁不能指定）。"""
        webbrowser.open(updater.RELEASE_URL)
        return True

    # ----------------------------------------------------------- 啟動檢查與自動安裝（邏輯在 modules/check.py）
    def _start_check(self, *_):
        """視窗顯示後呼叫一次：在背景檢查缺少的程式與 yt-dlp 新版。"""
        if self._check_started:
            return
        self._check_started = True
        threading.Thread(target=check.run_startup_check, args=(self._base_dir, self._deliver_prompt, self._announce_beta),
                         daemon=True).start()

    def _announce_beta(self, beta=None):
        """UI 版本狀態（是否為 Beta）確定後：通知網頁更新頭標題的膠囊，並更新視窗（工作列）標題。"""
        beta = channel.is_beta() if beta is None else bool(beta)
        self._emit(type="ui_beta", beta=beta)
        try:
            if self._window is not None:
                self._window.set_title(channel.title())
        except Exception as exc:  # noqa: BLE001 — 標題更新是錦上添花，失敗不影響功能
            LOG.debug("set_title failed: %s", exc)

    def _deliver_prompt(self, items, ui=None):
        """items：要安裝／更新的項目；ui：UI（本程式）有新版時是 {"current", "latest"}，否則 None。"""
        self._prompt = {"items": items, "ui": ui}
        self._emit(type="install_prompt", items=items, ui=ui)

    def get_install_prompt(self):
        """網頁載入完成後補領：避免檢查比網頁先做完時事件落空。同一組項目網頁只會顯示一次。"""
        return self._prompt

    def confirm_install(self, items):
        """使用者在彈窗按「確認」：開始安裝（項目只認白名單，指令都由 check.py 組裝）。"""
        if self._controller is not None:
            return {"ok": False, "error": t("check.err.download_busy")}
        clean = check.sanitize_items(items)
        if not clean:
            return {"ok": False, "error": t("check.err.no_items")}
        with self._install_lock:
            if self._installing:
                return {"ok": False, "error": t("check.err.installing")}
            self._installing = True
        threading.Thread(target=self._install_worker, args=(clean,), daemon=True).start()
        return {"ok": True}

    def _install_worker(self, items):
        try:
            check.run_install(self._base_dir, items, self._emit)
            self._emit(type="install_done", ok=True)
            time.sleep(1.0)  # 讓網頁顯示「完成」一下
            check.restart(self._base_dir)
        except check.InstallError as exc:
            self._fail_install(exc.item, str(exc), exc.pages)
            return
        except Exception as exc:  # noqa: BLE001 — 任何意外都要讓網頁顯示原因，並恢復可操作
            LOG.exception("Install failed")
            self._fail_install(None, str(exc), ())
            return
        self.win_close(animate=False)  # 新程序已啟動，關閉目前視窗

    def _fail_install(self, item, message, pages):
        with self._install_lock:
            self._installing = False
        self._emit(type="install_fail", item=item, message=message, pages=list(pages))

    def open_download_page(self, item):
        """安裝失敗時的下載頁（只開白名單內的網址）。"""
        url = check.DOWNLOAD_PAGES.get(item)
        if url:
            webbrowser.open(url)
        return bool(url)

    # ----------------------------------------------------------- 程式本身的自動更新（邏輯在 modules/selfupdate.py）
    def _self_update_busy(self):
        if self._controller is not None or self._installing:
            return t("selfupdate.err.busy")
        return ""

    def start_self_update(self):
        """新版彈窗按「立即更新」：背景下載並驗證更新包；完成後請網頁讓使用者確認，不會自己套用。"""
        busy = self._self_update_busy()
        if busy:
            return {"ok": False, "error": busy}
        with self._update_lock:
            if self._updating:
                return {"ok": False, "error": t("selfupdate.err.busy")}
            self._updating = True
        self.cancel_self_update()  # 重新開始：先丟掉上一次沒用掉的暫存
        threading.Thread(target=self._self_update_prepare, daemon=True).start()
        return {"ok": True}

    def _self_update_prepare(self):
        try:
            pending = selfupdate.prepare_update(
                APP_VERSION, on_progress=lambda stage, pct: self._emit(type="selfupdate_progress", stage=stage, pct=pct))
        except selfupdate.UpdateError as exc:
            self._self_update_failed(exc)
            return
        except Exception as exc:  # noqa: BLE001 — 任何意外都要讓網頁顯示原因，並恢復可操作
            LOG.exception("Self-update preparation failed")
            self._self_update_failed(selfupdate.UpdateError("unexpected", exc))
            return
        with self._update_lock:
            self._pending_update = pending
            self._updating = False
        LOG.info("Self-update to v%s downloaded and verified", pending["version"])
        self._emit(type="selfupdate_ready", current=APP_VERSION, latest=pending["version"], notes=pending["notes"])

    def confirm_self_update(self):
        """使用者確認後才套用已驗證的更新：備份 → 替換 → 重新啟動。"""
        busy = self._self_update_busy()
        if busy:
            return {"ok": False, "error": busy}
        with self._update_lock:
            if self._updating:
                return {"ok": False, "error": t("selfupdate.err.busy")}
            pending = self._pending_update
            if pending is None:
                return {"ok": False, "error": t("selfupdate.err.no_pending")}
            self._updating = True
        threading.Thread(target=self._self_update_apply, args=(pending,), daemon=True).start()
        return {"ok": True}

    def _self_update_apply(self, pending):
        try:
            self._emit(type="selfupdate_progress", stage="applying", pct=None)
            result = selfupdate.apply_update(self._base_dir, pending["staging"], pending["manifest"], APP_VERSION)
        except selfupdate.UpdateError as exc:
            self.cancel_self_update()
            self._self_update_failed(exc)
            return
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Self-update apply failed")
            self.cancel_self_update()
            self._self_update_failed(selfupdate.UpdateError("unexpected", exc))
            return
        LOG.info("Self-update to v%s applied: %s", pending["version"], result)
        self.cancel_self_update()  # 暫存已經用完
        self._emit(type="selfupdate_done")
        time.sleep(1.0)  # 讓網頁顯示「完成」一下
        try:
            check.restart(self._base_dir)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Restart after self-update failed")
            self._self_update_failed(selfupdate.UpdateError("restart_failed", exc))
            return
        self.win_close(animate=False)  # 新程序已啟動，關閉目前視窗

    def _self_update_failed(self, exc):
        LOG.warning("Self-update failed: %s", exc)
        with self._update_lock:
            self._updating = False
        if exc.code == "requires_exe":  # 這版要換新 exe：不能自動更新，引導到下載頁
            self._emit(type="selfupdate_manual", latest=exc.detail)
            return
        state = {"rollback_failed": "broken", "apply_failed": "restored", "restart_failed": "updated"}.get(exc.code, "untouched")
        message = t("selfupdate.err." + exc.code, detail=exc.detail) + "\n\n" + t("selfupdate.state." + state)
        self._emit(type="selfupdate_fail", message=message)

    def cancel_self_update(self):
        """使用者按「稍後再說」，或更新用完／失敗後：丟掉已準備好的更新並清掉暫存資料夾。"""
        with self._update_lock:
            pending, self._pending_update = self._pending_update, None
        if pending:
            selfupdate.cleanup(pending["work_dir"])
        return True

    # ----------------------------------------------------------- 視窗事件
    def on_closing(self):
        downloader.terminate_all_downloads()
        if not self._updating:  # 正在套用更新時不要清掉暫存
            self.cancel_self_update()


def main(base_dir):
    import webview

    logger.setup_logging(os.path.join(base_dir, "logs"))
    config_path = os.path.join(base_dir, "config", "settings.json")
    cfg = config_manager.load_or_init(config_path)
    config_manager.ensure_example(base_dir, config_path, cfg)

    i18n.init(base_dir)
    i18n.set_language(i18n.resolve(cfg.get("language")))
    api = Api(base_dir, cfg, config_path)
    window = webview.create_window(
        channel.title(), os.path.join(base_dir, "web", "index.html"),
        js_api=api, width=1120, height=1040, min_size=(900, 680),
        frameless=True, easy_drag=False, resizable=True)  # 標題列由網頁自己畫；拖曳移動由 win_start_drag 處理
    api._window = window
    before_show = getattr(window.events, "before_show", None)
    if before_show is not None:
        before_show += lambda *_: api._enable_app_region()
    window.events.closing += api.on_closing
    try:  # 拖放檔案需要 pywebview 的 DOM 事件；沒有的舊版就不啟用（網址文字拖放由網頁自己處理，不受影響）
        from webview.dom import DOMEventHandler
        api._file_drop_ok = True
    except Exception:  # noqa: BLE001
        LOG.warning("This pywebview has no DOM events; dropping files is disabled")
    loaded = getattr(window.events, "loaded", None)
    if api._file_drop_ok and loaded is not None:
        def register_drop(*_):
            try:
                window.dom.document.events.drop += DOMEventHandler(lambda e: api._on_dom_drop(e), True, True)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Failed registering drop handler: %s", exc)
        loaded += register_drop
    for name in ("shown", "moved"):  # 視窗顯示與移到別的螢幕（或工作列位置變了）時，更新最大化範圍
        event = getattr(window.events, name, None)
        if event is not None:
            event += (lambda *_: api._apply_work_area_throttled())
    shown = getattr(window.events, "shown", None)
    if shown is not None:  # 視窗建立後補上最小化框，Win+M 才會處理這個無邊框視窗
        shown += (lambda *_: (api._install_minimize_hook(), api._enable_minimize_box(), api._start_minimize_watcher()))
    # 視窗顯示後才開始檢查缺少的程式與更新（沒有 shown 事件的舊版 pywebview 改用 loaded）
    trigger = shown if shown is not None else getattr(window.events, "loaded", None)
    if trigger is not None:
        trigger += api._start_check
    for name, value in (("maximized", True), ("restored", False)):
        event = getattr(window.events, name, None)
        if event is not None:
            event += (lambda *_, v=value: api._set_maximized(v))
    webview.start()
    downloader.terminate_all_downloads()
