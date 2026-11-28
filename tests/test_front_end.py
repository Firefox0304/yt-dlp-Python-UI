"""網頁（web/app.js）的行為測試：用 Node.js 載入真正的 app.js，配上假的 DOM，送事件確認畫面狀態。

沒有安裝 Node.js 時整組測試會自動略過（其他測試不受影響）。
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")

# 在 Node 的 vm 裡載入 app.js，用假的 DOM 送事件，把狀態文字與進度條樣式印成一行 JSON
HARNESS = r'''// 在 Node 的 vm 裡載入真正的 web/app.js，用假的 DOM 送事件，回報狀態文字與進度條樣式（不需要瀏覽器）
const fs = require("fs"), vm = require("vm");
const [appPath, stringsPath, enPath] = process.argv.slice(2);

const U = () => new Proxy(function () {}, {            // 萬用假物件：任何屬性、呼叫、建構都回傳自己人
  get: (t, p) => (p === Symbol.toPrimitive ? () => "" : p === "length" ? 0 : U()),
  apply: () => U(), construct: () => U(), set: () => true, has: () => true,
});
function makeEl(id) {
  const classes = new Set(), toggles = [];
  const base = {
    id, dataset: {}, style: new Proxy({}, { get: (t, p) => (p in t ? t[p] : () => {}) }), textContent: "", innerHTML: "", value: "", checked: false, disabled: false, hidden: false,
    options: [{}], children: [], _toggles: toggles, _classes: classes,
    classList: {
      add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c),
      toggle: (c, force) => { const on = force === undefined ? !classes.has(c) : !!force; on ? classes.add(c) : classes.delete(c); toggles.push([c, on]); return on; },
    },
  };
  let first = null;
  return new Proxy(base, {
    get: (t, p) => (p in t ? t[p] : p === "firstChild" ? (first = first || makeEl(id + ">b")) : typeof p === "symbol" ? undefined : U()),
    set: (t, p, v) => { t[p] = v; return true; },
  });
}
const els = {};
const document = {
  getElementById: id => (els[id] = els[id] || makeEl(id)),
  createElement: () => makeEl("new"),
  querySelectorAll: () => [], querySelector: () => U(),
  documentElement: makeEl("root"), addEventListener() {}, body: makeEl("body"), hasFocus: () => true,
};
const sandbox = {
  document, console, JSON, Math, Date, Promise, Object, Array, String, Number, parseInt, parseFloat, isNaN,
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  requestAnimationFrame: () => 0, cancelAnimationFrame() {}, ResizeObserver: function () { return U(); },
  matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }), getComputedStyle: () => U(),
  navigator: { language: "zh-TW" }, localStorage: { getItem: () => null, setItem() {} }, addEventListener() {},
  innerWidth: 1000, innerHeight: 700, Event: function (type) { this.type = type; },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(appPath, "utf8"), sandbox, { filename: "app.js" });

const run = code => vm.runInContext(code, sandbox);
const E = id => document.getElementById(id);
const loadStrings = path => run("I18N=" + fs.readFileSync(path, "utf8"));
loadStrings(stringsPath);
E("boost").checked = true; E("frag").value = "4";          // 開啟下載加速：4 條分段
const ev = e => sandbox.window.__py(e);
const state = () => E("state").textContent;
const lanesToggles = () => E("lanes")._toggles.length;
const merged = () => E("lanes")._classes.has("merged");
const out = {};

ev({ type: "video_index", index: 9, total: 9 });               // 還沒開始下載就收到：要忽略
out.ignored_when_idle = state();
ev({ type: "state", busy: true });
out.start = state();
ev({ type: "video_index", index: 3, total: 25 });
out.numbered = state();
loadStrings(enPath); run("LANG='en'; applyI18n()");            // 切換語言：數字要保留
out.numbered_en = state();
loadStrings(stringsPath); run("LANG='zh-TW'; applyI18n()");
ev({ type: "video_index", index: null, total: null });
out.cleared = state();
ev({ type: "video_index", index: 2, total: 5 });
ev({ type: "done", ok: true, message: "ok" });
out.after_done = state();

// 分片判斷：每支影片只用第一筆可靠進度；和上一支一樣就不動，不一樣才切換
ev({ type: "state", busy: true });
ev({ type: "progress", pct: 0, speed: "", eta: "", frag: null });   // 100% 行（frag 為空）：不能拿來決定
ev({ type: "video_start" });
ev({ type: "progress", pct: 1, speed: "1MiB/s", eta: "", frag: false });
out.v1_merged = merged(); out.v1_toggles = lanesToggles();
ev({ type: "progress", pct: 50, speed: "", eta: "", frag: true });  // 同一支影片之後的進度不再重新判斷
out.v1_later_line_ignored = merged();
ev({ type: "video_start" });
ev({ type: "progress", pct: 1, speed: "", eta: "", frag: false });  // 第二支一樣不分片：維持不動
out.v2_same_toggles = lanesToggles();
ev({ type: "video_start" });
ev({ type: "progress", pct: 1, speed: "", eta: "", frag: true });   // 第三支是分片下載：切回分段
out.v3_merged = merged(); out.v3_toggles = lanesToggles();

// ---- 拖放：網址文字、後端判斷好的檔案 ----
ev({ type: "state", busy: false });
const drop = (files, data) => run(`handleDrop({files:${JSON.stringify(files)},getData:k=>(${JSON.stringify(data)})[k]||""})`);
const urlValue = () => E("url").value, toastText = () => E("toast").textContent;
E("url").value = "";
drop([], { "text/plain": "  https://youtu.be/abc  \nsecond line" });
out.drop_text = urlValue();
E("url").value = ""; E("toast").textContent = "";
drop([], { "text/uri-list": "# comment\r\nhttps://example.com/v1\r\nhttps://example.com/v2", "text/plain": "ignored" });
out.drop_uri_list = urlValue(); out.drop_url_toast = toastText();
E("url").value = "keep"; drop([], {}); out.drop_empty_keeps = urlValue();         // 沒有可用的文字：不動

ev({ type: "state", busy: true });                                                  // 下載中：一律忽略
E("url").value = "keep"; E("ckf").value = "";
drop([], { "text/plain": "https://example.com/new" });
ev({ type: "dropped", kind: "cookie", path: "C:/c/cookies.txt", name: "cookies.txt" });
out.ignored_running = [urlValue(), E("ckf").value];
ev({ type: "state", busy: false });
run("modalDone=()=>{}");                                                            // 彈窗開著：一樣忽略
drop([], { "text/plain": "https://example.com/new" });
ev({ type: "dropped", kind: "cookie", path: "C:/c/cookies.txt", name: "cookies.txt" });
out.ignored_modal = [urlValue(), E("ckf").value];
run("modalDone=null");

E("toast").textContent = ""; drop([{ name: "a.txt" }], {});                         // 舊版 pywebview：提示一聲
out.files_unsupported_toast = toastText();
run("FILE_DROP=true"); E("toast").textContent = ""; E("url").value = "keep";
drop([{ name: "a.txt" }], { "text/plain": "https://example.com/x" });               // 有檔案時交給後端，網頁不動作
out.files_left_to_backend = [toastText(), urlValue()];

ev({ type: "dropped", kind: "cookie", path: "C:/x/cookies.txt", name: "cookies.txt" });
out.cookie_dropped = [E("ckf").value, E("ckf").title, toastText()];
ev({ type: "dropped", kind: "cookie_bad_ext", name: "cookies.json" }); out.bad_ext_toast = toastText();
ev({ type: "dropped", kind: "unsupported", name: "pic.png" }); out.unsupported_toast = toastText();
ev({ type: "dropped", kind: "url", url: "https://youtu.be/zzz", name: "v.url" }); out.shortcut = [urlValue(), toastText()];

// ---- 歷史：搜尋、篩選、重新下載 ----
const rows = [
  { id: "a", time: "2026-11-27_10:00:00", ok: true, fmt: "MP4", quality: "1080P", title: "Cats Compilation", url: "https://youtu.be/AAA" },
  { id: "b", time: "2026-11-27_11:00:00", ok: false, fmt: "MP3", quality: "預設", title: "貓咪影片", url: "https://example.com/b" },
  { id: "c", time: "2026-11-27_12:00:00", ok: true, fmt: "MKV", quality: "720P", title: "Dogs", url: "https://example.com/c" },
];
const hf = (q, fail) => run(`filterHistory(${JSON.stringify(rows)},${JSON.stringify(q)},${!!fail}).map(r=>r.id).join("")`);
out.f = { all: hf("", false), title_ci: hf("cats", false), title_zh: hf("貓咪", false), url: hf("EXAMPLE.COM", false),
          fmt: hf("mp3", false), quality: hf("720p", false), time: hf("11:00", false), fail: hf("", true),
          fail_query: hf("cats", true), trim: hf("  cats  ", false), nothing: hf("zzz", false) };
E("fmt").options = [{ value: "mp4" }, { value: "mp3" }]; E("qual").options = [{ value: "預設" }, { value: "1080P" }];
E("fmt").value = "mp4"; E("qual").value = "預設";
run(`refillFromHistory({url:"https://example.com/b",fmt_raw:"mp3",quality_raw:"1080P"})`);
out.refill = [urlValue(), E("fmt").value, E("qual").value];
run(`refillFromHistory({url:"https://example.com/c",fmt_raw:"ogg",quality_raw:"999P"})`);   // 選單裡沒有的值：只換網址
out.refill_unknown = [urlValue(), E("fmt").value, E("qual").value];

// ---- 進度條：影片＋音訊 ----
const widths = () => run("cells.map(c=>c.style.width).join(',')") + "|" + run("cellsA.map(c=>c.style.width).join(',')");
const isSingle = () => E("lanes")._classes.has("single");
ev({ type: "state", busy: false }); ev({ type: "state", busy: true });                 // 重新建立 4 個分段
out.lanes_built = run("cells.length+','+cellsA.length");
out.initial_single = isSingle();
ev({ type: "progress", pct: 10, speed: "", eta: "", frag: false, slot: 0, planned: 2, spct: 20 });  // 影片 20%，不分片 → 合併
out.duo_video = [widths(), isSingle(), merged()];
ev({ type: "progress", pct: 70, speed: "", eta: "", frag: false, slot: 1, planned: 2, spct: 40 });  // 音訊 40%：影片半邊已滿
out.duo_audio = widths();
ev({ type: "state", busy: false }); ev({ type: "state", busy: true });
ev({ type: "progress", pct: 5, speed: "", eta: "", frag: true, slot: 0, planned: 2, spct: 10 });    // 分片下載 → 維持分段
out.split_duo = [widths(), isSingle(), merged()];
ev({ type: "progress", pct: 50, speed: "", eta: "", frag: true, slot: 0, planned: 1, spct: 50 });   // 只有一條串流：維持原本畫法
out.single_stream = [widths(), isSingle()];
ev({ type: "state", busy: false }); ev({ type: "state", busy: true });
ev({ type: "progress", pct: 5, speed: "", eta: "", frag: false, slot: 0, planned: 2, spct: 10 });
run("paint(25)"); out.paint_25 = widths();                                                         // 只知道整體百分比（例如完成時）
run("paint(75)"); out.paint_75 = widths();
run("paint(100)"); out.paint_100 = widths(); out.pct_label = E("pct").textContent;

// ---- 剪貼簿快捷貼上 ----
(async () => {
  const calls = { poll: 0, saved: [] };
  let hint = { url: "https://youtu.be/x", cookie: "" };
  let paste = { ok: true, value: "https://youtu.be/x", name: "" };
  sandbox.pywebview = { api: {
    clipboard_hint: async () => { calls.poll++; return hint; },
    paste_clipboard: async () => paste,
    save_settings: async s => { calls.saved.push(s); return { ok: true }; },
  } };
  const on = id => E(id)._classes.has("on");
  run('ready=true;CLIPBOARD_HINT=true;clip={url:"",cookie:""};cookieFile=""');
  ev({ type: "state", busy: false });
  E("url").value = ""; E("ckf").value = ""; run("syncClear()");
  out.clip0 = [on("urlclip"), on("ckclip")];
  await run("pollClip()");
  out.clip_url = [on("urlclip"), on("ckclip"), on("urlclr")];
  E("url").value = "https://x"; run("syncClear()");
  out.clip_url_filled = [on("urlclip"), on("urlclr")];
  E("url").value = "";
  hint = { url: "", cookie: "C:/a/cookies.txt" }; await run("pollClip()");
  out.clip_cookie = [on("urlclip"), on("ckclip")];
  run('setCookieFile("C:/a/cookies.txt")');
  out.clip_cookie_filled = [on("ckclip"), on("ckclr")];
  run('cookieFile=""'); E("ckf").value = ""; run("syncClear()");

  hint = { url: "https://youtu.be/x", cookie: "" }; await run("pollClip()");
  E("toast").textContent = ""; await E("urlclip").onclick();
  out.click_url = [E("url").value, E("toast").textContent];
  E("url").value = "";
  hint = { url: "", cookie: "C:/a/cookies.txt" }; await run("pollClip()");
  paste = { ok: true, value: "C:/a/cookies.txt", name: "cookies.txt" };
  await E("ckclip").onclick();
  out.click_cookie = [E("ckf").value, E("toast").textContent];
  run('cookieFile=""'); E("ckf").value = "";
  paste = { ok: false }; E("toast").textContent = ""; await E("urlclip").onclick();
  out.click_changed = E("toast").textContent;

  hint = { url: "https://youtu.be/x", cookie: "C:/a/cookies.txt" }; E("url").value = ""; await run("pollClip()");
  ev({ type: "state", busy: true });
  out.clip_running = [on("urlclip"), on("ckclip")];
  ev({ type: "state", busy: false });
  out.clip_idle_again = [on("urlclip"), on("ckclip")];

  const before = calls.poll;
  await run("setClipboardHint(false)"); await run("pollClip()");
  out.disabled = [on("urlclip"), on("ckclip"), calls.poll === before, JSON.stringify(calls.saved)];
  await run("setClipboardHint(true)");
  await new Promise(r => setImmediate(r));  // setClipboardHint 不等待偵測完成：讓它跑完再看結果
  out.enabled = [JSON.stringify(calls.saved), on("urlclip")];
  console.log(JSON.stringify(out));
})();
'''


@unittest.skipUnless(NODE, "沒有安裝 Node.js，略過網頁行為測試")
class StatusLabelAndLanesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "harness.js")
            with open(script, "w", encoding="utf-8") as f:
                f.write(HARNESS)
            proc = subprocess.run(
                [NODE, script, os.path.join(ROOT, "web", "app.js"),
                 os.path.join(ROOT, "locales", "zh-TW", "strings.json"),
                 os.path.join(ROOT, "locales", "en", "strings.json")],
                capture_output=True, text=True, encoding="utf-8", timeout=60)
        if proc.returncode != 0:
            raise AssertionError("harness 執行失敗：" + proc.stderr)
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_status_label_shows_position(self):
        self.assertEqual(self.out["start"], "下載中")  # 一開始沒有數字
        self.assertEqual(self.out["numbered"], "下載中 3 / 25")

    def test_status_label_keeps_numbers_when_language_changes(self):
        self.assertEqual(self.out["numbered_en"], "Downloading 3 / 25")

    def test_status_label_can_be_cleared_and_is_replaced_when_finished(self):
        self.assertEqual(self.out["cleared"], "下載中")
        self.assertEqual(self.out["after_done"], "下載完成")  # 結束後不留下舊的數字

    def test_position_event_is_ignored_when_idle(self):
        self.assertNotIn("9", self.out["ignored_when_idle"])

    def test_first_reliable_line_decides_once_per_video(self):
        self.assertTrue(self.out["v1_merged"])               # 第一支：FRAG NA → 合併成一條
        self.assertEqual(self.out["v1_toggles"], 1)           # 「100% 行」（frag 為空）沒有拿來判斷
        self.assertTrue(self.out["v1_later_line_ignored"])    # 同一支影片後面的行不再重新判斷

    def test_same_result_as_previous_video_keeps_state(self):
        self.assertEqual(self.out["v2_same_toggles"], 1)      # 第二支一樣不分片：沒有再動樣式

    def test_changed_result_switches_back(self):
        self.assertFalse(self.out["v3_merged"])               # 第三支是分片下載：切回分段
        self.assertEqual(self.out["v3_toggles"], 2)


    # ---- 拖放 ----
    def test_dropped_url_text_fills_the_field(self):
        self.assertEqual(self.out["drop_text"], "https://youtu.be/abc")  # 只取第一個有內容的行、去掉前後空白
        self.assertEqual(self.out["drop_uri_list"], "https://example.com/v1")  # uri-list 優先，註解行略過
        self.assertEqual(self.out["drop_url_toast"], "已填入拖放的網址")
        self.assertEqual(self.out["drop_empty_keeps"], "keep")

    def test_drops_are_ignored_while_downloading_or_modal_open(self):
        self.assertEqual(self.out["ignored_running"], ["keep", ""])
        self.assertEqual(self.out["ignored_modal"], ["keep", ""])

    def test_dropped_files_need_backend_support(self):
        self.assertIn("pywebview", self.out["files_unsupported_toast"])  # 舊版 pywebview：提示一聲
        self.assertEqual(self.out["files_left_to_backend"], ["", "keep"])  # 有支援時交給後端，網頁不動作

    def test_dropped_cookie_file_is_imported_with_requested_message(self):
        path, title, toast = self.out["cookie_dropped"]
        self.assertEqual((path, title), ("C:/x/cookies.txt", "C:/x/cookies.txt"))
        self.assertEqual(toast, "已匯入Cookies：cookies.txt")

    def test_other_dropped_kinds_show_their_messages(self):
        self.assertIn("cookies.json", self.out["bad_ext_toast"])
        self.assertIn(".txt", self.out["bad_ext_toast"])
        self.assertIn("pic.png", self.out["unsupported_toast"])
        self.assertEqual(self.out["shortcut"], ["https://youtu.be/zzz", "已填入拖放的網址"])

    # ---- 歷史 ----
    def test_history_filter(self):
        f = self.out["f"]
        self.assertEqual(f["all"], "abc")
        self.assertEqual((f["title_ci"], f["title_zh"], f["trim"]), ("a", "b", "a"))  # 不分大小寫、中文、去掉前後空白
        self.assertEqual((f["url"], f["fmt"], f["quality"], f["time"]), ("bc", "b", "c", "b"))
        self.assertEqual(f["fail"], "b")
        self.assertEqual((f["fail_query"], f["nothing"]), ("", ""))

    def test_history_redownload_only_fills_the_form(self):
        self.assertEqual(self.out["refill"], ["https://example.com/b", "mp3", "1080P"])
        self.assertEqual(self.out["refill_unknown"], ["https://example.com/c", "mp3", "1080P"])  # 選單沒有的值不亂改


    # ---- 進度條：影片＋音訊 ----
    def test_lanes_have_a_video_half_and_an_audio_half(self):
        self.assertEqual(self.out["lanes_built"], "4,4")
        self.assertTrue(self.out["initial_single"])  # 還沒收到串流資料前維持原本的樣子

    def test_merged_bar_shows_video_then_audio(self):
        widths, single, merged = self.out["duo_video"]
        self.assertEqual(widths, "20%,20%,20%,20%|0%,0%,0%,0%")  # 各半邊同步（合併時只看得到第一個）
        self.assertFalse(single)
        self.assertTrue(merged)
        self.assertEqual(self.out["duo_audio"], "100%,100%,100%,100%|40%,40%,40%,40%")  # 影片半邊滿了才換音訊

    def test_split_lanes_fill_in_parallel(self):
        widths, single, merged = self.out["split_duo"]
        self.assertEqual(widths, "10%,10%,10%,10%|0%,0%,0%,0%")
        self.assertFalse(single)
        self.assertFalse(merged)

    def test_single_stream_keeps_the_original_look(self):
        widths, single = self.out["single_stream"]
        self.assertTrue(single)
        self.assertEqual(widths.split("|")[0], "100%,100%,0%,0%")  # 依序填滿各分段

    def test_overall_percentage_alone_splits_into_halves(self):
        self.assertEqual(self.out["paint_25"], "50%,50%,50%,50%|0%,0%,0%,0%")
        self.assertEqual(self.out["paint_75"], "100%,100%,100%,100%|50%,50%,50%,50%")
        self.assertEqual(self.out["paint_100"], "100%,100%,100%,100%|100%,100%,100%,100%")
        self.assertEqual(self.out["pct_label"], "100%")

    # ---- 剪貼簿快捷貼上 ----
    def test_clipboard_icon_replaces_clear_button_only_when_field_is_empty(self):
        self.assertEqual(self.out["clip0"], [False, False])
        self.assertEqual(self.out["clip_url"], [True, False, False])          # 網址圖標出現，X 不顯示
        self.assertEqual(self.out["clip_url_filled"], [False, True])          # 欄位有字：改顯示 X
        self.assertEqual(self.out["clip_cookie"], [False, True])
        self.assertEqual(self.out["clip_cookie_filled"], [False, True])

    def test_clicking_the_icons_pastes_with_a_message(self):
        self.assertEqual(self.out["click_url"], ["https://youtu.be/x", "已貼上網址"])
        self.assertEqual(self.out["click_cookie"], ["C:/a/cookies.txt", "已匯入Cookies：cookies.txt"])
        self.assertEqual(self.out["click_changed"], "剪貼簿內容已改變，請重新複製")

    def test_icons_hide_while_downloading_and_return_afterwards(self):
        self.assertEqual(self.out["clip_running"], [False, False])
        self.assertEqual(self.out["clip_idle_again"], [True, True])

    def test_setting_switch_interface(self):
        icon_url, icon_cookie, no_polling, saved = self.out["disabled"]
        self.assertFalse(icon_url or icon_cookie)
        self.assertTrue(no_polling)                                            # 關閉後不再詢問後端
        self.assertEqual(json.loads(saved), [{"clipboard_hint": False}])
        enabled_saved, icon_again = self.out["enabled"]
        self.assertEqual(json.loads(enabled_saved), [{"clipboard_hint": False}, {"clipboard_hint": True}])
        self.assertTrue(icon_again)                                            # 開啟後立刻重新偵測


if __name__ == "__main__":
    unittest.main()
