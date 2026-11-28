"""進度範本、進度行解析與 FRAG（分片）偵測。"""
import unittest

from modules import progress
from modules.progress import PROGRESS_TEMPLATE, parse_progress_line


class TemplateTests(unittest.TestCase):
    def test_template_has_the_five_fields_in_order(self):
        # 解析靠欄位順序：百分比 | 速度 | ETA | FRAG | FID；改範本時這個測試會提醒你同步改解析
        fields = [part.strip() for part in PROGRESS_TEMPLATE.split("|")]
        self.assertEqual(len(fields), 5)
        self.assertTrue(fields[0].startswith("Downloading:") and "_percent_str" in fields[0])
        self.assertIn("_speed_str", fields[1])
        self.assertTrue(fields[2].startswith("ETA") and "_eta_str" in fields[2])
        self.assertTrue(fields[3].startswith("FRAG") and "fragment_count" in fields[3])
        self.assertTrue(fields[4].startswith("FID") and "info.format_id" in fields[4])

    def test_downloader_uses_the_same_template(self):
        from modules import downloader
        self.assertIs(downloader.PROGRESS_TEMPLATE, progress.PROGRESS_TEMPLATE)


class ParseTests(unittest.TestCase):
    def test_normal_line(self):
        info = parse_progress_line("Downloading:12.3% | 1.50MiB/s | ETA 00:10 | FRAG NA")
        self.assertEqual((info.percent, info.speed, info.eta, info.fragmented), (12.3, "1.50MiB/s", "00:10", False))

    def test_padded_percent_from_ytdlp(self):
        info = parse_progress_line("Downloading:  45.0% | 2.00MiB/s | ETA 00:05 | FRAG NA")
        self.assertEqual(info.percent, 45.0)

    def test_comma_decimal(self):
        self.assertEqual(parse_progress_line("Downloading:12,5% | 1MiB/s | ETA 00:01 | FRAG NA").percent, 12.5)

    def test_percent_is_clamped(self):
        self.assertEqual(parse_progress_line("Downloading:250% | 1MiB/s | ETA 00:01 | FRAG NA").percent, 100.0)
        self.assertEqual(parse_progress_line("Downloading:100% | 1MiB/s | ETA 00:00 | FRAG NA").percent, 100.0)

    def test_na_percent_is_still_a_progress_line(self):
        info = parse_progress_line("Downloading:N/A% | N/A | ETA Unknown | FRAG NA")
        self.assertIsNotNone(info)
        self.assertIsNone(info.percent)
        self.assertEqual((info.speed, info.eta), ("N/A", "Unknown"))

    def test_default_ytdlp_line_has_only_percent(self):
        info = parse_progress_line("[download]  45.0% of 10.00MiB at 1.00MiB/s ETA 00:10")
        self.assertEqual(info.percent, 45.0)
        self.assertFalse(info.fragmented)
        self.assertEqual((info.speed, info.eta), ("", ""))

    def test_default_final_line(self):  # yt-dlp 預設格式的收尾行也是進度行
        self.assertEqual(parse_progress_line("[download] 100% of 10.00MiB in 00:01").percent, 100.0)

    def test_item_prefix_is_ignored(self):
        info = parse_progress_line("[2/5] Downloading:50.0% | 3MiB/s | ETA 00:02 | FRAG 8")
        self.assertEqual((info.percent, info.speed, info.eta, info.fragmented), (50.0, "3MiB/s", "00:02", True))

    def test_non_progress_lines_return_none(self):
        for line in ("", None, "random text", "[download] Destination: x.mp4", "[Merger] Merging formats into \"a.mp4\"",
                     "Downloading item 2 of 5", "[download] Downloading item 2 of 5"):
            self.assertIsNone(parse_progress_line(line), line)


class FragmentDetectionTests(unittest.TestCase):
    def test_numeric_fragment_count_means_fragmented(self):
        for count in ("1", "8", "16", "300"):
            self.assertTrue(parse_progress_line(f"Downloading:1.0% | 1MiB/s | ETA 00:01 | FRAG {count}").fragmented, count)

    def test_missing_fragment_values_mean_not_fragmented(self):
        for count in ("NA", "N/A", "None", ""):
            self.assertFalse(parse_progress_line(f"Downloading:1.0% | 1MiB/s | ETA 00:01 | FRAG {count}").fragmented, count)

    def test_line_without_frag_field_is_not_fragmented(self):
        self.assertFalse(parse_progress_line("Downloading:1.0% | 1MiB/s | ETA 00:01").fragmented)


if __name__ == "__main__":
    unittest.main()


class FormatIdTests(unittest.TestCase):
    def test_parses_format_id(self):
        info = parse_progress_line("Downloading: 12.3% | 1.50MiB/s | ETA 00:10 | FRAG NA | FID 137")
        self.assertEqual(info.format_id, "137")
        self.assertFalse(info.fragmented)

    def test_missing_or_na_format_id_is_empty(self):
        self.assertEqual(parse_progress_line("Downloading:12.3% | 1MiB/s | ETA 00:10 | FRAG NA").format_id, "")
        self.assertEqual(parse_progress_line("Downloading:12.3% | 1MiB/s | ETA 00:10 | FRAG NA | FID NA").format_id, "")
        self.assertEqual(parse_progress_line("[download]  50.0% of 10MiB").format_id, "")

    def test_prefix_and_fragments_still_parse_with_format_id(self):
        info = parse_progress_line("[2/5] Downloading: 5.0% | 2MiB/s | ETA 00:30 | FRAG 20 | FID hls-720p")
        self.assertEqual((info.percent, info.fragmented, info.format_id), (5.0, True, "hls-720p"))


def info_line(percent, fid, frag="NA"):
    return parse_progress_line(f"Downloading:{percent:5.1f}% | 1.00MiB/s | ETA 00:05 | FRAG {frag} | FID {fid}")


class StreamTrackerTests(unittest.TestCase):
    def tracker(self, plan="[info] abc: Downloading 1 format(s): 137+140"):
        tracker = progress.StreamTracker()
        self.assertTrue(tracker.feed_log(plan))
        return tracker

    def test_video_then_audio_make_one_continuous_bar(self):
        tracker = self.tracker()
        seen = []
        for fid in ("137", "140"):
            for pct in (0, 50, 100):
                state = tracker.update(info_line(pct, fid))
                seen.append((state.fraction, state.slot, state.planned, state.percent))
        self.assertEqual([round(f, 3) for f, *_ in seen], [0, 0.25, 0.5, 0.5, 0.75, 1.0])
        self.assertEqual([slot for _, slot, *_ in seen], [0, 0, 0, 1, 1, 1])
        self.assertTrue(all(planned == 2 for *_, planned, _ in seen))
        self.assertEqual([pct for *_, pct in seen], [0, 50, 100, 0, 50, 100])

    def test_the_n_in_format_count_is_not_the_stream_count(self):
        # 影片加音訊合併選取時，yt-dlp 印的是「Downloading 1 format(s): 137+140」
        tracker = self.tracker("[info] abc: Downloading 1 format(s): 137+140")
        self.assertEqual(tracker.update(info_line(100, "137")).fraction, 0.5)

    def test_single_stream_keeps_plain_percentage(self):
        tracker = self.tracker("[info] abc: Downloading 1 format(s): 18")
        state = tracker.update(info_line(40, "18"))
        self.assertEqual((state.fraction, state.slot, state.planned), (0.4, 0, 1))

    def test_no_plan_keeps_plain_percentage(self):
        state = progress.StreamTracker().update(info_line(40, "137"))
        self.assertEqual((state.fraction, state.planned), (0.4, 1))

    def test_more_than_two_streams_falls_back_to_single(self):
        tracker = self.tracker("[info] abc: Downloading 1 format(s): 137+140+141")
        self.assertEqual(tracker.update(info_line(40, "137")).planned, 1)

    def test_lines_of_other_streams_are_ignored(self):
        tracker = self.tracker()
        self.assertIsNone(tracker.update(info_line(100, "NA")))   # 字幕、縮圖：沒有格式代號
        self.assertIsNone(tracker.update(parse_progress_line("[download] 100% of 5KiB")))
        self.assertIsNone(tracker.update(info_line(100, "vtt")))  # 不是預計的格式
        self.assertEqual(tracker.update(info_line(100, "137")).fraction, 0.5)

    def test_na_percent_gives_no_state(self):
        self.assertIsNone(self.tracker().update(parse_progress_line("Downloading:N/A% | 1MiB/s | ETA NA | FRAG NA | FID 137")))

    def test_new_video_resets_the_plan(self):
        tracker = self.tracker()
        self.assertTrue(tracker.feed_log("[download] Downloading item 2 of 25"))
        self.assertEqual(tracker.update(info_line(100, "137")).planned, 1)  # 新影片的計畫還沒出現
        self.assertTrue(tracker.feed_log("[info] def: Downloading 1 format(s): 247+251"))
        self.assertEqual(tracker.update(info_line(100, "247")).fraction, 0.5)

    def test_other_log_lines_do_not_start_a_video(self):
        tracker = self.tracker()
        self.assertFalse(tracker.feed_log("[download] Destination: x.f137.mp4"))
        self.assertFalse(tracker.feed_log("[youtube] abc: Downloading webpage"))
        self.assertEqual(tracker.update(info_line(100, "137")).planned, 2)

    def test_item_prefix_on_log_lines_is_accepted(self):
        tracker = progress.StreamTracker()
        self.assertTrue(tracker.feed_log("[2/5] [info] abc: Downloading 1 format(s): 137+140"))
