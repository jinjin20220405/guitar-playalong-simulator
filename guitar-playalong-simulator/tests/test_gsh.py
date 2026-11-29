"""校验与展开逻辑的自动测试：python3 tests/test_gsh.py"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import gsh  # noqa: E402

BASE = json.loads((ROOT / "examples" / "selftest.score.json").read_text(encoding="utf-8"))


def mutate(fn):
    s = copy.deepcopy(BASE)
    fn(s)
    return gsh.compile_score(s)


def errors_of(fn):
    payload, rep = mutate(fn)
    return payload, "\n".join(rep.errors)


def bar(s, n):
    return s["bars"][n - 1]


def simple_score(bars):
    return {"format": "guitar-score", "version": 1, "meta": {"title": "t"}, "tempo": [{"bar": 1, "bpm": 60}],
            "parts": [{"id": "v", "kind": "melody"}], "shapes": {}, "bars": bars}


def mbar(n, **kw):
    b = {"n": n, "voices": {"v": [{"dur": "1", "jp": "1"}]}}
    if n == 1:
        b["time"] = "4/4"
    b.update(kw)
    return b


class Valid(unittest.TestCase):
    def test_selftest_passes(self):
        payload, rep = gsh.compile_score(copy.deepcopy(BASE))
        self.assertIsNotNone(payload, rep.errors)
        order = [(s["bar"], s["pass"]) for s in payload["seq"]]
        self.assertEqual(order, [(1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (2, 2), (3, 2), (4, 2), (6, 1),
                                 (7, 1), (8, 1), (9, 1), (10, 1), (11, 1)])

    def test_bar_lengths_and_tempo(self):
        payload, _ = gsh.compile_score(copy.deepcopy(BASE))
        b = payload["bars"]
        self.assertEqual(b[1]["len"], 0.25)       # 弱起
        self.assertEqual(b[8]["len"], 0.75)       # 3/4 沿用
        self.assertEqual(b[9]["len"], 0.5)        # 2/4
        self.assertEqual(b[10]["bpm"], 72)        # 中途变速
        seq = payload["seq"]
        self.assertAlmostEqual(seq[12]["dur"], 4 * 60 / 72)
        # 起始秒数由精确分数累计，最后一项 = 各小节之和
        self.assertAlmostEqual(payload["total"], sum(s["dur"] for s in seq), places=9)

    def test_strum_order_and_shape_lookup(self):
        payload, _ = gsh.compile_score(copy.deepcopy(BASE))
        ev = [e for e in payload["bars"][4]["events"] if e["o"] == 0] if "events" in payload["bars"][4] else \
            [e for e in payload["bars"][4]["ev"] if e["o"] == 0]
        self.assertEqual([e["s"] for e in ev if e["part"] == "g1"], [6, 5, 4, 3, 2, 1])  # F 下扫 6→1
        up = [e for e in payload["bars"][4]["ev"] if e["part"] == "g1" and e["o"] == 0.375]
        self.assertEqual([e["s"] for e in up], [1, 2, 3])                                  # 上扫 1→3
        g = [e for e in payload["bars"][4]["ev"] if e["part"] == "g1" and e["o"] == 0.5]
        self.assertEqual({e["s"]: e["f"] for e in g}, {6: 3, 5: 2, 4: 0, 3: 0, 2: 0, 1: 3})  # 小节中途换 G

    def test_tie_across_bar(self):
        payload, _ = gsh.compile_score(copy.deepcopy(BASE))
        mi = [e for e in payload["bars"][8]["ev"] if e["part"] == "vox"][-1]
        self.assertEqual(mi["lab"], "3")
        self.assertAlmostEqual(mi["d"], 0.5)   # 第8小节 1/4 + 第9小节延音 1/4
        self.assertFalse([e for e in payload["bars"][9]["ev"] if e["part"] == "vox"])

    def test_triplet_exact(self):
        payload, _ = gsh.compile_score(copy.deepcopy(BASE))
        v = [e["o"] for e in payload["bars"][7]["ev"] if e["part"] == "vox"]
        self.assertAlmostEqual(v[3], 0.25)


class Invalid(unittest.TestCase):
    def assertErr(self, fn, needle):
        payload, msg = errors_of(fn)
        self.assertIsNone(payload)
        self.assertIn(needle, msg)

    def test_bar_too_short(self):
        self.assertErr(lambda s: bar(s, 3)["voices"]["vox"].pop(), "总时值为 1/2，小节长度应为 1")

    def test_decimal_duration(self):
        self.assertErr(lambda s: bar(s, 3)["voices"]["vox"][0].update(dur=0.375), "分数字符串")

    def test_pos_mismatch(self):
        self.assertErr(lambda s: bar(s, 2)["voices"]["g1"][4].update(pos="3/8"), "标注拍位为 3/8")

    def test_bad_string(self):
        self.assertErr(lambda s: bar(s, 10)["voices"]["g2"][0]["notes"][0].update(s=7), "弦号应为 1–6")

    def test_bad_fret(self):
        self.assertErr(lambda s: bar(s, 10)["voices"]["g2"][0]["notes"][0].update(f=25), "品位应为 0–24")

    def test_pluck_muted_string(self):
        self.assertErr(lambda s: bar(s, 2)["voices"]["g1"][0].update(shape=[6]), "6 弦标为不弹")

    def test_unknown_shape(self):
        self.assertErr(lambda s: bar(s, 2)["chords"][0].update(shape="Cadd9"), "未在 shapes 中定义")

    def test_tie_without_previous(self):
        self.assertErr(lambda s: bar(s, 3)["voices"]["vox"][0].update(tie=True), "延音线前面没有紧邻的同音高音符")

    def test_bad_jianpu(self):
        self.assertErr(lambda s: bar(s, 3)["voices"]["vox"][0].update(jp="8"), "无法识别的音高")

    def test_melody_in_guitar(self):
        self.assertErr(lambda s: bar(s, 2)["voices"]["g1"][0].update({"jp": "1"}), "必须且只能是")

    def test_bad_time_signature(self):
        self.assertErr(lambda s: bar(s, 7).update(time="3/5"), "拍号无法识别")

    def test_bar_numbering(self):
        self.assertErr(lambda s: bar(s, 4).update(n=7), "小节号应为 4")

    def test_undefined_part(self):
        self.assertErr(lambda s: bar(s, 2)["voices"].update(bass=[{"dur": "1", "rest": True}]), "声部 'bass' 未在 parts 中定义")

    def test_bad_play_order(self):
        self.assertErr(lambda s: s.update(playOrder=[[1, 5], [9, 30]]), "playOrder[1]")

    def test_issue_refers_missing_bar(self):
        self.assertErr(lambda s: s["issues"][0].update(bar=99), "不存在的小节 99")

    def test_json_syntax_error(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
            fh.write('{"format": "guitar-score",\n "version": 1,,}')
        with self.assertRaises(gsh.ScoreError) as cm:
            gsh.load(fh.name)
        self.assertIn("第 2 行", str(cm.exception))

    def test_draft_flag(self):
        def f(s):
            s["issues"].append({"id": "Q9", "bar": 3, "level": "key", "status": "open", "desc": "x"})
        payload, rep = mutate(f)
        self.assertTrue(payload["draft"])


class Repeats(unittest.TestCase):
    def order(self, bars, **extra):
        s = simple_score(bars)
        s.update(extra)
        payload, rep = gsh.compile_score(s)
        self.assertIsNotNone(payload, rep.errors)
        return [(x["bar"], x["pass"]) for x in payload["seq"]]

    def test_repeat_without_start_goes_to_bar1(self):
        o = self.order([mbar(1), mbar(2, repeatEnd=2), mbar(3)])
        self.assertEqual([b for b, _ in o], [1, 2, 1, 2, 3])

    def test_three_times_with_endings(self):
        o = self.order([mbar(1), mbar(2, repeatStart=True), mbar(3, ending=[1, 2], repeatEnd=3),
                        mbar(4, ending=[3]), mbar(5)])
        self.assertEqual([b for b, _ in o], [1, 2, 3, 2, 3, 2, 4, 5])

    def test_two_repeat_sections(self):
        o = self.order([mbar(1, repeatStart=True), mbar(2, repeatEnd=2), mbar(3, repeatStart=True),
                        mbar(4, ending=[1], repeatEnd=2), mbar(5, ending=[2]), mbar(6)])
        self.assertEqual([b for b, _ in o], [1, 2, 1, 2, 3, 4, 3, 5, 6])

    def test_play_order_override(self):
        o = self.order([mbar(1), mbar(2), mbar(3), mbar(4)], playOrder=[[1, 3], [2, 2], [4, 4]])
        self.assertEqual(o, [(1, 1), (2, 1), (3, 1), (2, 2), (4, 1)])

    def test_pickup_bar_zero(self):
        pick = {"n": 0, "time": "4/4", "partial": "1/4", "voices": {"v": [{"dur": "1/4", "jp": "5"}]}}
        b1 = mbar(1)
        del b1["time"]
        o = self.order([pick, b1, mbar(2, repeatStart=True), mbar(3, repeatEnd=2)])
        self.assertEqual([b for b, _ in o], [0, 1, 2, 3, 2, 3])

    def test_bar_zero_needs_partial(self):
        b0 = mbar(1)
        b0["n"] = 0
        s = simple_score([b0, mbar(2)])
        payload, rep = gsh.compile_score(s)
        self.assertIn("小节号应为 1", "\n".join(rep.errors))

    def test_first_ending_without_repeat_end(self):
        s = simple_score([mbar(1), mbar(2, ending=[1]), mbar(3)])
        payload, rep = gsh.compile_score(s)
        self.assertIsNone(payload)
        self.assertIn("第一房后面没有反复结束记号", "\n".join(rep.errors))


class Sections(unittest.TestCase):
    def test_resolve_with_pass(self):
        # 自编谱展开为 1 2 3 4 5 2 3 4 6 ...
        payload, rep = mutate(lambda s: s.update(sections=[{"name": "第1遍", "from": 2, "to": 4},
                                                            {"name": "第2遍", "from": 2, "to": 6, "pass": 2}]))
        self.assertIsNotNone(payload, rep.errors)
        self.assertEqual(payload["sections"], [{"name": "第1遍", "a": 1, "b": 3}, {"name": "第2遍", "a": 5, "b": 8}])

    def test_missing_pass(self):
        _, errs = errors_of(lambda s: s.update(sections=[{"name": "x", "from": 2, "to": 4, "pass": 3}]))
        self.assertIn("第2小节的第3遍", errs)

    def test_to_not_after_from(self):
        _, errs = errors_of(lambda s: s.update(sections=[{"name": "x", "from": 6, "to": 2}]))
        self.assertIn("没有第2小节", errs)

    def test_absent_is_empty(self):
        payload, _ = mutate(lambda s: s.pop("sections"))
        self.assertEqual(payload["sections"], [])

    def test_selftest_sections(self):
        payload, _ = gsh.compile_score(copy.deepcopy(BASE))
        self.assertEqual([(x["a"], x["b"]) for x in payload["sections"]], [(0, 0), (1, 4), (5, 7), (8, 13)])


class Leaps(unittest.TestCase):
    def leaps(self, spec, status="draft"):
        bars = []
        for i, notes in enumerate(spec, 1):
            b = mbar(i, status=status)
            b["voices"]["v"] = [{"dur": "1/4", "jp": x} if x != "0" else {"dur": "1/4", "rest": True} for x in notes]
            bars.append(b)
        payload, rep = gsh.compile_score(simple_score(bars))
        self.assertIsNotNone(payload, rep.errors)
        return payload["leaps"]

    def test_octave_slip_found(self):
        # 4 3 2 读成中音，后面接高音 3：上跳 14 个半音
        got = self.leaps([["4", "3", "2", "3'"]])
        self.assertEqual(len(got), 1)
        self.assertIn("2 → 第1小节 3'", got[0])

    def test_real_leap_and_rest_not_reported(self):
        self.assertEqual(self.leaps([["1", "5", "1'", "5"], ["2", "0", "3'", "2'"]]), [])

    def test_leap_ok_on_resolved_issue(self):
        bars = [mbar(1)]
        bars[0]["voices"]["v"] = [{"dur": "1/4", "jp": x} for x in ("4", "3", "2", "3'")]
        sc = simple_score(bars)
        sc["issues"] = [{"id": "Q1", "bar": 1, "level": "key", "status": "open", "leapOk": [1]}]
        self.assertEqual(len(gsh.compile_score(sc)[0]["leaps"]), 1)      # 未解决时照报
        sc["issues"][0]["status"] = "resolved"
        self.assertEqual(gsh.compile_score(sc)[0]["leaps"], [])

    def test_confirmed_bars_skipped(self):
        self.assertEqual(self.leaps([["4", "3", "2", "3'"]], status="confirmed"), [])


class Verses(unittest.TestCase):
    def test_lyric_list_kept(self):
        b = mbar(1)
        b["voices"]["v"] = [{"dur": "1/2", "jp": "1", "lyric": ["我", "送"]}, {"dur": "1/2", "jp": "2", "lyric": "要"}]
        payload, rep = gsh.compile_score(simple_score([b]))
        self.assertIsNotNone(payload, rep.errors)
        dv = [e for e in payload["bars"][1]["dv"] if e.get("ly")]
        self.assertEqual([e["ly"] for e in dv], [["我", "送"], ["要"]])

    def test_empty_list_dropped(self):
        b = mbar(1)
        b["voices"]["v"] = [{"dur": "1", "jp": "1", "lyric": ["", None]}]
        payload, _ = gsh.compile_score(simple_score([b]))
        self.assertFalse(any(e.get("ly") for e in payload["bars"][1]["dv"]))


class Build(unittest.TestCase):
    def test_build_embeds_full_source(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "x.html"
            rc = gsh.main(["build", str(ROOT / "examples" / "selftest.score.json"), "-o", str(out)])
            self.assertEqual(rc, 0)
            html = out.read_text(encoding="utf-8")
            start = html.index("const DATA=") + len("const DATA=")
            end = html.index(";\nconst P=DATA.play")
            blob = json.loads(html[start:end])
            self.assertEqual(blob["source"], BASE)   # 重新打开后内嵌的工程数据与原文件完全一致
            self.assertNotIn("http://", html.replace("http://www.w3.org/2000/svg", ""))
            self.assertNotIn("https://", html)


class PitchCheck(unittest.TestCase):
    def score(self, fret):
        return {"format": "guitar-score", "version": 1, "meta": {"title": "t"}, "tempo": [{"bar": 1, "bpm": 60}],
                "parts": [{"id": "g", "kind": "guitar"}, {"id": "v", "kind": "melody"}], "shapes": {},
                "bars": [{"n": 1, "time": "4/4", "voices": {
                    "g": [{"dur": "1/2", "notes": [{"s": 2, "f": 8}]}, {"dur": "1/2", "notes": [{"s": 1, "f": fret}]}],
                    "v": [{"dur": "1/2", "jp": "5'"}, {"dur": "1/4", "jp": "5'"}, {"dur": "1/4", "rest": True}]}}]}

    def test_octave_and_mismatch(self):
        payload, _ = gsh.compile_score(self.score(12))
        mismatch, octave = gsh.pitch_check(payload, "g", "v")
        self.assertEqual(len(octave), 1)            # 2弦8品 = G4，简谱 5' = G5：只差八度
        self.assertIn("1弦12品=E5", mismatch[0])    # 读错品位：音名不同

    def test_all_match(self):
        payload, _ = gsh.compile_score(self.score(15))
        mismatch, octave = gsh.pitch_check(payload, "g", "v")
        self.assertEqual((len(mismatch), len(octave)), (0, 1))


class Display(unittest.TestCase):
    def test_display_keeps_written_durations(self):
        payload, _ = gsh.compile_score(copy.deepcopy(BASE))
        dv = [e for e in payload["bars"][8]["dv"] if e["part"] == "vox"]
        self.assertEqual([e["d"] for e in dv], [0.5, 0.25])   # 延音线不改变显示时值
        b9 = [e for e in payload["bars"][9]["dv"] if e["part"] == "vox"]
        self.assertTrue(b9[0]["tie"])
        self.assertEqual(b9[1]["k"], "rest")
        self.assertIn("G", payload["shapes"])


class TwoGuitars(unittest.TestCase):
    def score(self, g2_fret):
        return {"format": "guitar-score", "version": 1, "meta": {"title": "t"}, "tempo": [{"bar": 1, "bpm": 60}],
                "parts": [{"id": "g1", "kind": "guitar"}, {"id": "g2", "kind": "guitar"}], "shapes": {},
                "bars": [{"n": 1, "time": "4/4", "voices": {
                    "g1": [{"dur": "1", "notes": [{"s": 1, "f": 3}]}],
                    "g2": [{"dur": "1", "notes": [{"s": 1, "f": g2_fret}]}]}}]}

    def test_identical_bar_warned(self):
        _, rep = gsh.compile_score(self.score(3))
        self.assertIn("完全相同", "\n".join(rep.warnings))

    def test_different_bar_quiet(self):
        _, rep = gsh.compile_score(self.score(5))
        self.assertNotIn("完全相同", "\n".join(rep.warnings))


class Staves(unittest.TestCase):
    """合成一张有两行、每行两组六线谱的图，略微倾斜，检验扶正与分组。"""
    def make(self, path, tilt):
        w, h, sp = 1200, 1400, 12
        rows = [bytearray([255] * w) for _ in range(h)]
        for top in (200, 360, 800, 960):
            for k in range(6):
                for x in range(100, 1100):
                    y = top + k * sp + round((x - 600) * tilt)
                    rows[y][x] = rows[y + 1][x] = 0
            for x in (100, 400, 700, 1099):                 # 小节线
                for y in range(top + round((x - 600) * tilt), top + 5 * sp + round((x - 600) * tilt) + 2):
                    rows[y][x] = rows[y][x - 1] = 0
        for top in (200, 800):                              # 每行左端竖线把两组连起来
            for y in range(top, top + 160 + 5 * sp):
                rows[y + round((100 - 600) * tilt)][100] = 0
        gsh.write_png_gray(path, w, rows)

    def test_two_staves_per_system(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.png"
            self.make(p, 0)
            w, h, systems = gsh.find_staves(p)
            self.assertEqual([len(s) for s in systems], [2, 2])
            tops = [st["top"] for s in systems for st in s]
            for got, want in zip(tops, [200, 360, 800, 960]):
                self.assertLessEqual(abs(got - want), 3)
            self.assertEqual(len(systems[0][0]["barlines"]), 4)

    def test_skew_estimated(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.png"
            self.make(p, -0.015)                            # 右端偏高约 0.86°
            w, h, rows = gsh.read_png_gray(p)
            self.assertAlmostEqual(gsh.estimate_skew(w, h, rows), 0.86, delta=0.2)

    def test_digital_gray_lines_and_chord_grids(self):
        """电子谱：谱线浅灰，上方一排和弦图网格（也是细横线）不能当成谱线。"""
        w, h, sp = 1200, 600, 14
        rows = [bytearray([255] * w) for _ in range(h)]
        for k in range(6):                                  # 浅灰六线谱
            for x in range(80, 1120):
                rows[300 + k * sp][x] = 190
        for k in range(6):                                  # 一排 8 个和弦图，每个 6 条短横线
            for g in range(8):
                for x in range(100 + g * 130, 160 + g * 130):
                    rows[150 + k * 10][x] = 30
        for x in range(80, 1120, 7):                        # 深色数字若干，让深色像素少于浅灰
            rows[302][x] = 20
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.png"
            gsh.write_png_gray(p, w, rows)
            _, _, systems = gsh.find_staves(p)
            tops = [st["top"] for s in systems for st in s]
            self.assertEqual(len(tops), 1)
            self.assertLessEqual(abs(tops[0] - 300), 3)


class Texts(unittest.TestCase):
    def test_every_used_key_in_all_languages(self):
        import re
        html = (ROOT / "template" / "player.html").read_text(encoding="utf-8")
        texts = json.loads((ROOT / "template" / "i18n.json").read_text(encoding="utf-8"))
        used = set(re.findall(r'data-i18n(?:-title|-aria|-ph)?="(\w+)"', html))
        used |= set(re.findall(r"\bt\('(\w+)'", html))
        self.assertIn("gtOnly", used)
        for lang, table in texts.items():
            missing = sorted(k for k in used if k not in table)
            self.assertEqual(missing, [], lang)


class ShorthandAndPrep(unittest.TestCase):
    def test_shorthand_shapes_chords_patterns_and_voices(self):
        score = {
            "format": "guitar-score",
            "version": 1,
            "meta": {"title": "简写测试"},
            "key": "G",
            "capo": 2,
            "tempo": [{"bar": 1, "bpm": 72}],
            "parts": [
                {"id": "g1", "name": "吉他", "kind": "guitar"},
                {"id": "vox", "name": "唱", "kind": "melody"},
            ],
            "shapes": {
                "G": "320003",
                "D/F#": {"name": "D/#F", "frets": "2x0232"},
            },
            "patterns": {
                "p1": "8:x61 16:x3 16:x2 | ~16:x2 16:x1 16:x3 16:x2 | 8:x61 16:x3 16:x2 | 16:x4 16:x1 16:x3 16:x2",
            },
            "bars": [
                {
                    "n": 1,
                    "time": "4/4",
                    "chords": "1:G 3:D/F#",
                    "voices": {
                        "g1": "@p1",
                        "vox": "8.:3[外] 16:2[面] | 8:1[的] ~8:1 | 8:1[世] 8:5,[界] | ~4:5,",
                    },
                },
                {
                    "n": 2,
                    "chords": "",
                    "voices": {
                        "g1": "@p1[4=16:2f1h+4f2h 16:2f0+4f0 8:v]",
                        "vox": "4:5[很/无] 4:3[彩/奈] | 2:0",
                    },
                },
            ],
        }
        payload, rep = gsh.compile_score(score)
        self.assertEqual(rep.errors, [])
        self.assertIsNotNone(payload)
        self.assertEqual(payload["shapes"]["D/F#"]["name"], "D/#F")
        self.assertEqual(payload["bars"][1]["chords"][1][:3], [0.5, "D/#F", "D/F#"])
        self.assertEqual(payload["bars"][2]["dv"][-3]["ly"], ["很", "无"])

    def test_beat_separator_catches_rhythm_drift(self):
        score = {
            "format": "guitar-score",
            "version": 1,
            "meta": {"title": "拍内校验"},
            "tempo": [{"bar": 1, "bpm": 80}],
            "parts": [{"id": "g1", "kind": "guitar"}],
            "shapes": {"G": "320003"},
            "bars": [{
                "n": 1, "time": "4/4", "chords": "1:G",
                "voices": {"g1": "4:x61 | 16:x3 16:x2 16:x1 | 4:x61 | 4:0"},
            }],
        }
        payload, rep = gsh.compile_score(score)
        self.assertIsNone(payload)
        self.assertTrue(any("第2拍" in e and "3/16" in e for e in rep.errors), rep.errors)

    def test_placeholder_rejected_by_check(self):
        score = {
            "format": "guitar-score",
            "version": 1,
            "meta": {"title": "占位符校验"},
            "tempo": [{"bar": 1, "bpm": 80}],
            "parts": [{"id": "g1", "kind": "guitar"}, {"id": "vox", "kind": "melody"}],
            "shapes": {"G": "320003"},
            "bars": [{
                "n": 1, "time": "4/4", "chords": "1:G",
                "voices": {"g1": "4:3f? 4:x3 2:0", "vox": "TODO_VOX"},
            }],
        }
        payload, rep = gsh.compile_score(score)
        self.assertIsNone(payload)
        self.assertEqual(len(rep.errors), 2)

    def test_two_column_staves_and_prep(self):
        w, h, sp = 1600, 900, 14
        rows = [bytearray([255] * w) for _ in range(h)]
        for col_x0, col_x1 in ((80, 720), (880, 1520)):
            for top in (200, 520):
                for k in range(6):
                    for x in range(col_x0, col_x1):
                        rows[top + k * sp][x] = 0
                for bx in (col_x0, (col_x0 + col_x1) // 2, col_x1 - 1):
                    for y in range(top, top + 5 * sp + 1):
                        rows[y][bx] = rows[y][bx - 1] = 0
        with tempfile.TemporaryDirectory() as d:
            img = Path(d) / "two_col.png"
            out_dir = Path(d) / "prep_out"
            gsh.write_png_gray(img, w, rows)
            _, _, systems = gsh.find_staves(img)
            self.assertEqual(len(systems), 4)
            rc = gsh.main(["prep", str(img), "-o", str(out_dir), "--no-vox"])
            self.assertEqual(rc, 0)
            draft = json.loads((out_dir / "draft.score.json").read_text(encoding="utf-8"))
            self.assertEqual(len(draft["bars"]), 8)
            self.assertTrue((out_dir / "crops" / "row_01.png").exists())


def staff_page(w, h, sp, staves, barlines, hooks=()):
    """画一张合成谱页：staves 为 [(top, x0, x1)]，barlines 为 {stave 序号: [x...]}，
    hooks 为 [(stave 序号, x)]：在该小节线上方画房子记号（括号线 + 竖钩）。"""
    rows = [bytearray([255] * w) for _ in range(h)]
    for si, (top, x0, x1) in enumerate(staves):
        for k in range(6):
            for x in range(x0, x1):
                rows[top + k * sp][x] = 0
        for bx in barlines[si]:
            for y in range(top, top + 5 * sp + 1):
                rows[y][bx] = rows[y][bx - 1] = 0
    for si, bx in hooks:
        top = staves[si][0]
        yb = top - 3 * sp
        for x in range(bx, bx + 6 * sp):
            rows[yb][x] = rows[yb + 1][x] = 0
        for y in range(yb, top - 2):
            rows[y][bx] = rows[y][bx - 1] = 0
    return rows


class PrepFixes(unittest.TestCase):
    """v2.3 预处理修订：播放顺序、拍号、缩图、找不到谱线、短末行、房子记号。"""

    def run_prep(self, rows, w, *extra):
        d = tempfile.mkdtemp()
        img = Path(d) / "page.png"
        gsh.write_png_gray(img, w, rows)
        out_dir = Path(d) / "out"
        rc = gsh.main(["prep", str(img), "-o", str(out_dir), "--no-vox", *extra])
        draft_path = out_dir / "draft.score.json"
        draft = json.loads(draft_path.read_text(encoding="utf-8")) if draft_path.exists() else None
        return rc, draft, out_dir

    def simple_page(self):
        w, h, sp = 1200, 700, 14
        return w, staff_page(w, h, sp, [(150, 80, 1120), (420, 80, 1120)],
                             {0: [80, 430, 780, 1119], 1: [80, 600, 1119]})

    def test_draft_play_order_left_empty_so_repeats_work(self):
        w, rows = self.simple_page()
        rc, draft, out_dir = self.run_prep(rows, w)
        self.assertEqual(rc, 0)
        self.assertIsNone(draft["playOrder"])
        draft["bars"][0]["chords"] = ""
        draft["bars"][1]["repeatStart"] = True
        draft["bars"][2]["repeatEnd"] = 2
        p = out_dir / "filled.score.json"
        p.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
        payload, rep = gsh.compile_score(gsh.load(p))
        self.assertEqual(rep.errors, [])
        self.assertEqual([s["bar"] for s in payload["seq"]], [1, 2, 3, 2, 3, 4, 5])

    def test_time_signature_option(self):
        w, rows = self.simple_page()
        rc, draft, _ = self.run_prep(rows, w, "--time", "2/4")
        self.assertEqual(rc, 0)
        self.assertEqual(draft["bars"][0]["time"], "2/4")
        self.assertEqual(draft["bars"][0]["voices"]["g1"], "2:0")
        rc, _, _ = self.run_prep(rows, w, "--time", "4拍")
        self.assertEqual(rc, 1)

    def test_shrink_keeps_portrait_width(self):
        d = Path(tempfile.mkdtemp())
        src = d / "p.png"
        gsh.write_png_gray(src, 300, [bytes([255] * 300)] * 900)
        gsh.main(["shrink", str(src), "-o", str(d / "a.png"), "--width", "4000"])
        self.assertEqual(gsh.image_size(d / "a.png"), (300, 900))
        gsh.main(["shrink", str(src), "-o", str(d / "b.png"), "--width", "150"])
        self.assertEqual(gsh.image_size(d / "b.png"), (150, 450))

    def test_no_staves_is_an_error_not_success(self):
        rows = [bytearray([255] * 600) for _ in range(400)]
        rc, draft, _ = self.run_prep(rows, 600)
        self.assertEqual(rc, 1)
        self.assertIsNone(draft)

    def test_short_last_row_is_found(self):
        w, h, sp = 1600, 900, 14
        staves = [(150, 80, 1520), (420, 80, 1520), (690, 80, 420)]
        rows = staff_page(w, h, sp, staves, {0: [80, 800, 1519], 1: [80, 800, 1519], 2: [80, 250, 419]})
        for x in range(150, 400, 40):   # 末行谱线被几个 × 切断
            for y in range(690 - 4, 690 + 5 * sp + 4):
                rows[y][x:x + 6] = bytes([255] * 6)
            for k in range(6):
                rows[690 + k * sp][x + 2] = 0
        rc, draft, _ = self.run_prep(rows, w)
        self.assertEqual(rc, 0)
        self.assertEqual(len(draft["bars"]), 6)

    def test_volta_bracket_keeps_barline(self):
        w, h, sp = 1200, 500, 14
        rows = staff_page(w, h, sp, [(200, 80, 1120)], {0: [80, 600, 1119]}, hooks=[(0, 600)])
        rc, draft, _ = self.run_prep(rows, w)
        self.assertEqual(rc, 0)
        self.assertEqual(len(draft["bars"]), 2)


class V24Upgrades(unittest.TestCase):
    """v2.4.0 回归与新特性测试：P0 修复、琶音/技巧、复调分层、重复乐句八度核查。"""

    def base_short(self, bars, **extra):
        s = {
            "format": "guitar-score",
            "version": 1,
            "meta": {"title": "v24测试"},
            "key": "C",
            "capo": 0,
            "tempo": [{"bar": 1, "bpm": 80}],
            "parts": [
                {"id": "g1", "name": "吉他", "kind": "guitar"},
                {"id": "vox", "name": "唱", "kind": "melody"},
            ],
            "shapes": {"G": "320003", "C": "x32010"},
            "bars": bars,
        }
        s.update(extra)
        return s

    def test_shape_tie_merges_duration(self):
        s = self.base_short([
            {"n": 1, "time": "4/4", "chords": "1:G", "voices": {"g1": "4:x2 ~4:x2 2:0", "vox": "1:0"}}
        ])
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        evs = [e for e in payload["bars"][1]["ev"] if e["part"] == "g1"]
        self.assertEqual(len(evs), 1)
        self.assertAlmostEqual(evs[0]["d"], 0.5)
        dvs = [e for e in payload["bars"][1]["dv"] if e["part"] == "g1"]
        self.assertTrue(dvs[1].get("tie"))

    def test_mute_strum_vx_and_prefix_m(self):
        s = self.base_short([
            {"n": 1, "time": "4/4", "chords": "1:G", "voices": {"g1": "8:vx 8:v4321x m8:u 8:v 2:0", "vox": "1:0"}}
        ])
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        ev = [e for e in payload["bars"][1]["ev"] if e["part"] == "g1"]
        self.assertTrue(all(e["t"] == "x" for e in ev if e["o"] < 0.375))
        self.assertTrue(all(e["t"] == "n" for e in ev if abs(e["o"] - 0.375) < 1e-6))

    def test_omitted_duration_inheritance(self):
        s = self.base_short([
            {
                "n": 1, "time": "4/4", "chords": "1:G",
                "voices": {"g1": "4:x6 x3 x2 x1", "vox": "4:1[你] 2[好] 3[吗] 5[啊]"},
            }
        ])
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        self.assertEqual(len([e for e in payload["bars"][1]["ev"] if e["part"] == "g1"]), 4)
        self.assertEqual([e["lab"] for e in payload["bars"][1]["ev"] if e["part"] == "vox"], ["1", "2", "3", "5"])

    def test_compile_and_build_preserve_shorthand_source(self):
        s = self.base_short(
            [{"n": 1, "time": "4/4", "chords": "1:G", "voices": {"g1": "@p1", "vox": "1:0"}}],
            patterns={"p1": "4:x6 4:x3 4:x2 4:x1"},
        )
        orig = copy.deepcopy(s)
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        self.assertEqual(s, orig)
        with tempfile.TemporaryDirectory() as d:
            sp = Path(d) / "short.score.json"
            hp = Path(d) / "short.html"
            sp.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")
            rc = gsh.main(["build", str(sp), "-o", str(hp)])
            self.assertEqual(rc, 0)
            html = hp.read_text(encoding="utf-8")
            start = html.index("const DATA=") + len("const DATA=")
            end = html.index(";\nconst P=DATA.play")
            blob = json.loads(html[start:end])
            self.assertEqual(blob["source"]["patterns"], {"p1": "4:x6 4:x3 4:x2 4:x1"})
            self.assertEqual(blob["source"]["bars"][0]["voices"]["g1"], "@p1")

    def test_beat_check_not_silenced_by_prior_bar_error(self):
        s = self.base_short([
            {"n": 1, "time": "4/4", "chords": "1:?", "voices": {"g1": "1:0", "vox": "1:0"}},
            {"n": 2, "chords": "1:G", "voices": {"g1": "4:x6 | 8:x3 | 4:x2 | 4:x1", "vox": "1:0"}},
        ])
        payload, rep = gsh.compile_score(s)
        self.assertIsNone(payload)
        self.assertTrue(any("第2小节" in e and "第2拍" in e for e in rep.errors), rep.errors)

    def test_arpeggio_and_techniques_compiled(self):
        s = self.base_short([
            {
                "n": 1, "time": "4/4", "chords": "1:C",
                "voices": {"g1": "4:a54321 8:1f5s 8:1f7h 8:1f5p 8:1f12n 4:au4321", "vox": "1:0"},
            }
        ])
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        evs = [e for e in payload["bars"][1]["ev"] if e["part"] == "g1"]
        self.assertTrue(any(e.get("arp") == 1 and e.get("dir") == "d" for e in evs))
        self.assertTrue(any(e.get("arp") == 1 and e.get("dir") == "u" for e in evs))
        techs = {e.get("tech") for e in evs if e.get("tech")}
        self.assertEqual(techs, {"s", "h", "p", "harm"})

    def test_polyphonic_guitar_layers(self):
        s = self.base_short([
            {
                "n": 1, "time": "4/4", "chords": "1:G",
                "voices": {
                    "g1": "2:6f3 2:6f0 && 8:1f3 8:2f0 8:1f2 8:2f0 | 8:1f0 8:2f3 8:1f0 8:2f0",
                    "vox": "1:0",
                },
            }
        ])
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        evs = [e for e in payload["bars"][1]["ev"] if e["part"] == "g1"]
        self.assertEqual(len(evs), 10)  # 2 低音 + 8 高音
        layers = {e.get("layer") for e in payload["bars"][1]["dv"] if e["part"] == "g1"}
        self.assertEqual(layers, {0, 1})

    def test_repeat_jump_tie_warning(self):
        s = self.base_short([
            {"n": 1, "time": "4/4", "chords": "1:G", "voices": {"g1": "1:0", "vox": "2:0 2:1"}},
            {"n": 2, "repeatStart": True, "voices": {"g1": "1:0", "vox": "~4:1 4:2 4:3 4:5"}},
            {"n": 3, "repeatEnd": 2, "voices": {"g1": "1:0", "vox": "1:5"}},
        ])
        payload, rep = gsh.compile_score(s)
        self.assertIsNotNone(payload)
        self.assertTrue(any("跨小节延音" in w and "第3小节" in w for w in rep.warnings), rep.warnings)

    def test_octave_audit_phrase_drift_and_outlier(self):
        s = self.base_short([
            {"n": 1, "time": "4/4", "voices": {"g1": "1:0", "vox": "4:1 4:2 4:3 4:5"}},
            {"n": 2, "voices": {"g1": "1:0", "vox": "4:1, 4:2, 4:3, 4:5,"}},
            {"n": 3, "voices": {"g1": "1:0", "vox": "4:3 4:2 4:1 4:5,,"}},
        ])
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        audit = payload["octaveAudit"]
        self.assertTrue(any("重复乐句八度漂移" in x for x in audit), audit)
        self.assertTrue(any("音域离群预警" in x for x in audit), audit)

    def test_notes_arpeggio_without_chord(self):
        s = self.base_short([
            {
                "n": 1, "time": "4/4", "chords": "",
                "voices": {"g1": "4:a6f1+4f3+3f2 4:au3f2+2f0 4:2f1 4:2f3s", "vox": "1:0"},
            }
        ])
        payload, rep = gsh.compile_score(s)
        self.assertEqual(rep.errors, [])
        evs = [e for e in payload["bars"][1]["ev"] if e["part"] == "g1"]
        b1 = [e for e in evs if e["o"] == 0]
        self.assertEqual([(e["s"], e.get("sd"), e.get("arp")) for e in b1], [(6, 0, 1), (4, 1, 1), (3, 2, 1)])
        b2 = [e for e in evs if abs(e["o"] - 0.25) < 1e-6]
        self.assertEqual([(e["s"], e.get("sd"), e.get("arp")) for e in b2], [(2, 0, 1), (3, 1, 1)])
        dvs = [d for d in payload["bars"][1]["dv"] if d["part"] == "g1"]
        self.assertTrue(dvs[0].get("arp"))
        self.assertEqual(dvs[1].get("arpDir"), "up")

    def test_detect_bars_no_vertical_overlap_across_beams(self):
        import gsh_vision as gv
        # 构造两行六线谱，第一行底部有延伸至 +2.7*sp 的符杠，验证切分线落在空白缝隙且无纵向重叠
        w, h = 900, 620
        rows = [bytearray([255] * w) for _ in range(h)]
        sp = 20
        for top in (100, 340):
            for k in range(6):
                y = top + k * sp
                for x in range(80, 820):
                    rows[y][x] = 0
            for bx in (80, 450, 820):
                for y in range(top, top + 5 * sp + 1):
                    rows[y][bx] = 0
            # 画符干与双符杠（延伸到 bottom + 2.7*sp = top + 154）
            bot = top + 5 * sp
            for sx in (150, 220, 300, 520, 600, 700):
                for y in range(bot + 4, bot + 54):
                    rows[y][sx] = 0
            for y in range(bot + 46, bot + 54):
                for x in range(150, 301):
                    rows[y][x] = 0
                for x in range(520, 701):
                    rows[y][x] = 0
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "beams.png"
            gv.write_png_gray(str(p), w, rows)
            iw, ih, systems = gv.find_staves(str(p), keep_meta=True)
            _, _, rgray = gv.read_png_gray(str(p))
            bars = gv.detect_all_bars(iw, ih, rgray, systems)
        self.assertEqual(len(bars), 4)
        r1_y1 = bars[0]["box"][1] + bars[0]["box"][3]
        r2_y0 = bars[2]["box"][1]
        self.assertLessEqual(r1_y1, r2_y0)          # 相邻两行零重叠
        self.assertGreaterEqual(r1_y1, 200 + 54)    # 第一行底部符杠完整保留
        self.assertLessEqual(r2_y0, 340 - 10)       # 第二行顶部留白保留
        # 窄空白缝（<4px）边界不应抛 ValueError
        narrow = [bytearray([0] * 100) for _ in range(30)]
        narrow[14] = bytearray([255] * 100)
        narrow[15] = bytearray([255] * 100)
        self.assertIn(gv._find_row_gutter(narrow, 0, 100, 5, 25, 15), (14, 15))


if __name__ == "__main__":
    unittest.main(verbosity=1)
