# modules/progress.py
"""yt-dlp 進度行的範本與解析。

下載時用 --progress-template 讓 yt-dlp 輸出固定格式的進度行：

    Downloading:12.3% | 1.50MiB/s | ETA 00:10 | FRAG 8 | FID 137

FRAG 欄位只有「分片下載」（例如 HLS／DASH）才有數字，其他是 NA；網頁靠它判斷
「下載加速（-N）」對這支影片有沒有作用。FID 是這條串流的格式代號（137、140…）：
影片與音訊是兩條分開下載的串流，靠它知道現在是哪一條，進度條才能畫成「影片 50%＋音訊 50%」。
進度行的格式與解析全部集中在這個檔案，改範本時只需要動這裡（測試在 tests/test_progress.py）。
"""
import re
from dataclasses import dataclass
from typing import Optional

PROGRESS_TEMPLATE = ("Downloading:%(progress._percent_str)s | "
                     "%(progress._speed_str)s | ETA %(progress._eta_str)s | "
                     "FRAG %(progress.fragment_count)s | "  # 分片下載才有數字，其他是 NA
                     "FID %(info.format_id)s")  # 這條串流的格式代號

# 自己的範本（Downloading:）與 yt-dlp 預設格式（[download]）都認得
_PERCENT_RE = re.compile(r"^(?:Downloading:|\[download\])\s*(\d+(?:[.,]\d+)?)\s*%")
_ITEM_PREFIX_RE = re.compile(r"^\[\d+/\d+\]\s*")  # 多個項目時，呼叫端會在行首加上「[2/5] 」
_NO_VALUE = frozenset(("", "NA", "N/A", "None"))  # 沒有分片數時 yt-dlp 印出的內容


@dataclass(frozen=True)
class ProgressInfo:
    percent: Optional[float]  # 0~100；範本行但百分比是 N/A 時為 None
    speed: str                # 原樣的速度文字（可能是 N/A）；沒有時為 ""
    eta: str                  # 去掉 "ETA" 前綴後的文字；沒有時為 ""
    fragmented: bool          # True 表示這是分片下載，-N 才有作用
    format_id: str = ""       # 這條串流的格式代號；沒有（字幕、縮圖、舊格式的行）時為 ""


def _field(parts, index, label=""):
    value = parts[index].strip() if len(parts) > index else ""
    if label and value.startswith(label):
        value = value[len(label):].strip()
    return value


def parse_progress_line(line):
    """解析一行輸出；不是進度行就回傳 None。允許行首有「[i/n] 」前綴。"""
    text = _ITEM_PREFIX_RE.sub("", (line or "").strip())
    match = _PERCENT_RE.match(text)
    if not match and not text.startswith("Downloading:"):
        return None

    percent = None
    if match:
        percent = max(0.0, min(100.0, float(match.group(1).replace(",", "."))))

    parts = [p.strip() for p in text.split("|")]
    speed = _field(parts, 1) if len(parts) >= 3 else ""
    eta = _field(parts, 2, "ETA") if len(parts) >= 3 else ""
    frag = _field(parts, 3, "FRAG") if len(parts) >= 4 else ""
    fid = _field(parts, 4, "FID") if len(parts) >= 5 else ""
    return ProgressInfo(percent=percent, speed=speed, eta=eta, fragmented=frag not in _NO_VALUE,
                        format_id="" if fid in _NO_VALUE else fid)


# --------------------------------------------------------------------------- #
# 影片＋音訊：兩條串流合成一條進度
# --------------------------------------------------------------------------- #
# yt-dlp 選到「影片＋音訊」時，會先下載影片串流、再下載音訊串流，最後才合併。每條串流的百分比都是 0 到 100，
# 直接拿來畫的話，進度條會跑一次、歸零、再跑一次。這裡把它們合成一條：影片佔前 50%、音訊佔後 50%。
#
# 一支影片有幾條串流，要看這行（注意：「N format(s)」的 N 是「選到幾組格式」，影片加音訊合併選取時 N 是 1）：
#     [info] ID: Downloading 1 format(s): 137+140
_FORMATS_LINE_RE = re.compile(r"^\[info\] .+?: Downloading \d+ format\(s\):\s*(\S+)")
_PLAYLIST_ITEM_RE = re.compile(r"^\[download\] Downloading item \d+ of \d+")
MAX_STREAMS = 2  # 畫面只有「影片｜音訊」兩半；超過兩條（例如多音軌）就退回單一串流的畫法


@dataclass(frozen=True)
class StreamState:
    fraction: float  # 0~1：這支影片的整體進度
    slot: int        # 目前是第幾條串流（0 是影片、1 是音訊）
    planned: int     # 這支影片預計有幾條串流（1 或 2）
    percent: float   # 目前這條串流自己的 0~100


class StreamTracker:
    """追蹤「一支影片」的串流計畫；每支新影片開始時要重設（feed_log 會自動處理）。"""

    def __init__(self):
        self._expected = []  # 預計下載的格式代號，依序（影片在前、音訊在後）；空的表示不知道

    def feed_log(self, line):
        """傳入「不是進度行」的輸出。回傳 True 表示一支新影片開始了。"""
        text = _ITEM_PREFIX_RE.sub("", (line or "").strip())
        match = _FORMATS_LINE_RE.match(text)
        if match:
            plan = match.group(1)
            parts = plan.split("+")
            self._expected = parts if 1 < len(parts) <= MAX_STREAMS else []
            return True
        if _PLAYLIST_ITEM_RE.match(text):
            self._expected = []
            return True
        return False

    def update(self, info):
        """依進度行算出整體進度。這行不是預計下載的串流（例如字幕、縮圖）時回傳 None，呼叫端就不要動進度條；
        沒有「影片＋音訊」的計畫時，維持單一串流的算法（整條就是這條串流的百分比）。"""
        if info.percent is None:
            return None
        if not self._expected:
            return StreamState(info.percent / 100.0, 0, 1, info.percent)
        if info.format_id not in self._expected:
            return None
        slot = self._expected.index(info.format_id)
        planned = len(self._expected)
        return StreamState((slot + info.percent / 100.0) / planned, slot, planned, info.percent)
