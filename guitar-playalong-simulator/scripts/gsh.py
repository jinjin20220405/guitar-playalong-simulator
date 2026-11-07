#!/usr/bin/env python3
"""吉他曲谱工程数据：校验、展开、生成离线 HTML 播放器。

用法：
  python3 gsh.py check  score.json
  python3 gsh.py build  score.json [-i 原谱1.png -i 原谱2.png] [-o 输出.html]
  python3 gsh.py order  score.json        # 列出展开后的播放顺序
  python3 gsh.py pitchcheck score.json --part g2 [--melody vox]   # 吉他旋律与简谱逐音互校
  python3 gsh.py crop   原谱.png 左 上 宽 高 -o 裁图.png [--ref 2000]  # 裁图放大，供逐小节识读
  python3 gsh.py shrink 原谱.png -o 缩小.png [--width 4000]           # 缩小原谱，供嵌入播放器
  python3 gsh.py prep   原谱.png [第2页.png ...] -o 曲名_转录/ [--time 2/4] [--expect 2]  # 一键预处理

只依赖 Python 3.8+ 标准库。数据格式见 ../references/format.md。
"""
import argparse
import base64
import json
import mimetypes
import re
import shutil
import sys
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "template" / "player.html"
FORMAT_VERSION = 1
STD_TUNING = {"6": "E2", "5": "A2", "4": "D3", "3": "G3", "2": "B3", "1": "E4"}
MAX_EXPANDED = 5000

NOTE_BASE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
JP_STEP = {1: 0, 2: 2, 3: 4, 4: 5, 5: 7, 6: 9, 7: 11}


class ScoreError(Exception):
    pass


class Report:
    def __init__(self):
        self.errors, self.warnings = [], []

    def err(self, where, msg):
        self.errors.append(f"{where}：{msg}")

    def warn(self, where, msg):
        self.warnings.append(f"{where}：{msg}")


def frac(v, where, rep):
    """把 "3/8"、"0"、"1" 之类转成精确分数；拒绝小数，避免误差。"""
    if isinstance(v, int) and not isinstance(v, bool):
        return Fraction(v)
    if isinstance(v, str) and re.fullmatch(r"\s*\d+\s*(/\s*\d+\s*)?", v):
        a, _, b = v.partition("/")
        if b and int(b) == 0:
            rep.err(where, f"分母为 0：{v!r}")
            return None
        return Fraction(int(a), int(b) if b else 1)
    rep.err(where, f"时值或拍位应写成分数字符串，如 \"1/8\"，实际为 {v!r}")
    return None


def pitch_to_midi(name):
    m = re.fullmatch(r"([A-Ga-g])([#b]?)(-?\d)", str(name).strip())
    if not m:
        return None
    n = NOTE_BASE[m.group(1).upper()] + {"#": 1, "b": -1, "": 0}[m.group(2)]
    return 12 * (int(m.group(3)) + 1) + n


def key_to_midi(key):
    """简谱 1 的音高，落在 C4 所在八度。"""
    m = re.fullmatch(r"([#b]?)([A-Ga-g])", str(key).strip())
    if not m:
        return None
    return 60 + NOTE_BASE[m.group(2).upper()] + {"#": 1, "b": -1, "": 0}[m.group(1)]


def jp_to_midi(jp, tonic):
    m = re.fullmatch(r"([#b]?)([1-7])([',]*)", str(jp).strip())
    if not m:
        return None
    v = tonic + JP_STEP[int(m.group(2))] + {"#": 1, "b": -1, "": 0}[m.group(1)]
    v += 12 * m.group(3).count("'") - 12 * m.group(3).count(",")
    return v


def parse_time(sig):
    m = re.fullmatch(r"(\d+)/(\d+)", str(sig))
    if not m or int(m.group(1)) == 0 or int(m.group(2)) not in (1, 2, 4, 8, 16):
        return None
    return int(m.group(1)), int(m.group(2))


# ---------------------------------------------------------------- 校验与编译

def lyric_list(ev):
    """lyric 可写一个字，也可写列表（多段歌词，第 n 项为第 n 段，没有的写空串）。统一返回列表或 None。"""
    v = ev.get("lyric")
    if isinstance(v, list):
        out = ["" if x is None else str(x) for x in v]
        return out if any(out) else None
    return [str(v)] if v else None



# ---------------------------------------------------------------- 简写与固定音型（Pattern）展开

DUR_SHORTHAND = {
    "1": "1",
    "2": "1/2", "2.": "3/4",
    "4": "1/4", "4.": "3/8",
    "8": "1/8", "8.": "3/16",
    "16": "1/16", "16.": "3/32",
    "32": "1/32", "32.": "3/64",
}

TECH_SHORTHAND = {
    "h": "h", "p": "p", "s": "s", "sl": "sl",
    "b": "b", "v": "v", "n": "harm", "harm": "harm",
}


def parse_shorthand_dur(d_str, where, rep):
    d_str = d_str.strip()
    if d_str in DUR_SHORTHAND:
        return DUR_SHORTHAND[d_str]
    if "/" in d_str:
        f = frac(d_str, where, rep)
        return f"{f.numerator}/{f.denominator}" if f is not None else None
    rep.err(where, f"无法识别的简写时值：{d_str!r}（常用写法：1、2、2.、4、4.、8、8.、16、16.）")
    return None


def parse_shorthand_frets_str(s, key, rep):
    s = s.strip()
    if "," in s or " " in s:
        parts = [p.strip() for p in re.split(r"[,\s]+", s) if p.strip()]
    else:
        parts = list(s)
    if len(parts) != 6:
        rep.err(f"shapes.{key}", f"指型简写应有 6 根弦（从 6 弦到 1 弦，如 '320003' 或 'x32010'），实际为 {s!r}")
        return None
    frets = {}
    for idx, ch in enumerate(parts):
        st_num = str(6 - idx)
        if ch.lower() == "x":
            frets[st_num] = "x"
        elif ch.isdigit() and 0 <= int(ch) <= 24:
            frets[st_num] = int(ch)
        else:
            rep.err(f"shapes.{key}", f"{st_num} 弦品位无法识别：{ch!r}")
            frets[st_num] = "x"
    return frets


def parse_shorthand_shapes(shapes_dict, rep):
    """支持 shapes 简写：'G': '320003' 或 {'name': 'D/#F', 'frets': '2x0232'}（从 6 弦到 1 弦）。"""
    if not isinstance(shapes_dict, dict):
        return shapes_dict
    for key, val in list(shapes_dict.items()):
        if isinstance(val, str):
            frets = parse_shorthand_frets_str(val, key, rep)
            if frets is not None:
                shapes_dict[key] = {"name": key, "frets": frets}
        elif isinstance(val, dict) and isinstance(val.get("frets"), str):
            frets = parse_shorthand_frets_str(val["frets"], key, rep)
            if frets is not None:
                val["frets"] = frets
    return shapes_dict


def parse_shorthand_chords(chords_val, where, rep, time_sig=(4, 4)):
    """支持 chords 简写：'1:G 3:D/F#'（1-based 拍号:和弦名），自动换算为 {'pos': ..., 'shape': ...}。"""
    if not isinstance(chords_val, str):
        return chords_val
    s = chords_val.strip()
    if not s or s == "-":
        return []
    out = []
    beat_unit = Fraction(1, time_sig[1])
    for tok in s.split():
        if ":" not in tok:
            if tok == "?":
                rep.err(where, "和弦占位符 '?' 尚未填入（若本小节换和弦请写如 '1:G'，沿用上一小节和弦请写 ''）")
            else:
                out.append({"pos": "0", "shape": tok})
            continue
        b_str, _, sh = tok.partition(":")
        sh = sh.strip()
        if not sh or "?" in sh:
            rep.err(where, f"和弦占位符 {tok!r} 尚未填入具体和弦名（请对照原谱填入，如 '1:G'；沿用上一小节请清空）")
            continue
        try:
            beat_num = Fraction(b_str.strip())
        except (ValueError, ZeroDivisionError):
            rep.err(where, f"和弦拍位无法识别：{tok!r}（应写第几拍，如 '1:G 3:D/F#'）")
            continue
        if beat_num < 1:
            rep.err(where, f"简写和弦拍位从第 1 拍起算（1 表示小节开头），实际为 {tok!r}")
            continue
        pos = (beat_num - 1) * beat_unit
        pos_str = str(pos.numerator) if pos.denominator == 1 else f"{pos.numerator}/{pos.denominator}"
        out.append({"pos": pos_str, "shape": sh})
    return out


def parse_guitar_token(tok, where, rep):
    """解析单个吉他简写 token：
    - 8:x52        -> {'dur': '1/8', 'shape': [2, 5]}
    - ~16:x3       -> {'dur': '1/16', 'shape': [3], 'tie': True}
    - 16:5f3+2f1   -> {'dur': '1/16', 'notes': [{'s': 5, 'f': 3}, {'s': 2, 'f': 1}]}
    - 16:2f1h+4f2h -> {'dur': '1/16', 'notes': [{'s': 2, 'f': 1, 'tech': 'h'}, {'s': 4, 'f': 2, 'tech': 'h'}]}
    - 8:d / 8:v    -> {'dur': '1/8', 'strum': 'down'}
    - 16:u4321     -> {'dur': '1/16', 'strum': 'up', 'strings': [4, 3, 2, 1]}
    - 4:0 / 4:r    -> {'dur': '1/4', 'rest': True}
    """
    orig = tok
    if "?" in tok:
        rep.err(where, f"占位符 {orig!r} 尚未填入具体品位或弦号（请对照 crops/ 裁图把 '?' 改成实际数字）")
        return None
    tie_all = False
    accent = False
    mute = False
    while tok and tok[0] in "~>!m":
        if tok[0] == "~":
            tie_all = True
        elif tok[0] in ">!":
            accent = True
        elif tok[0] == "m":
            mute = True
        tok = tok[1:]
    if ":" not in tok:
        rep.err(where, f"吉他简写缺少 ':'（应为 '时值:内容'，如 '8:x52' 或 '16:3f2'）：{orig!r}")
        return None
    d_str, _, body = tok.partition(":")
    dur = parse_shorthand_dur(d_str, where, rep)
    if dur is None:
        return None
    body = body.strip()
    ev = {"dur": dur}
    if accent:
        ev["accent"] = True
    if mute:
        ev["mute"] = True
    if tie_all:
        ev["tie"] = True

    if body in ("0", "r", "rest", "-"):
        ev["rest"] = True
        return ev

    m_strum = re.fullmatch(r"(down|up|[duv^])([1-6]*)", body, re.I)
    if m_strum:
        d_ch = m_strum.group(1).lower()
        ev["strum"] = "down" if d_ch in ("d", "v", "down") else "up"
        s_digits = m_strum.group(2)
        if s_digits:
            ev["strings"] = [int(c) for c in s_digits]
        return ev

    m_shape = re.fullmatch(r"[xX]([1-6]+)", body)
    if m_shape:
        ev["shape"] = sorted({int(c) for c in m_shape.group(1)})
        return ev

    notes = []
    for item in body.split("+"):
        item = item.strip()
        n_tie = tie_all
        if item.startswith("~"):
            n_tie = True
            item = item[1:]
        if item.endswith("~"):
            n_tie = True
            item = item[:-1]
        m_nt = re.fullmatch(r"([1-6])[fF:](\d+|x|X)(sl|harm|[hpsbvn])?", item)
        if not m_nt:
            rep.err(where, f"无法识别的吉他音符简写：{item!r}（在 {orig!r} 中；示例：'8:x52'、'16:3f2'、'16:5f3+2f1'、'8:v'、'4:0'）")
            return None
        s_num = int(m_nt.group(1))
        f_raw = m_nt.group(2).lower()
        tech_raw = m_nt.group(3)
        nt = {"s": s_num}
        if f_raw == "x":
            nt["x"] = True
        else:
            nt["f"] = int(f_raw)
        if tech_raw:
            nt["tech"] = TECH_SHORTHAND[tech_raw]
        if n_tie:
            nt["tie"] = True
        notes.append(nt)
    ev["notes"] = notes
    return ev


def parse_melody_token(tok, where, rep):
    """解析单个旋律（简谱/音名）简写 token：
    - 8.:3[外]    -> {'dur': '3/16', 'jp': '3', 'lyric': '外'}
    - ~8:1        -> {'dur': '1/8', 'jp': '1', 'tie': True}
    - 8:5,[界]    -> {'dur': '1/8', 'jp': '5,', 'lyric': '界'}
    - 8:5[很/无]  -> {'dur': '1/8', 'jp': '5', 'lyric': ['很', '无']}
    - 2:0 / 4:r   -> {'dur': '1/2', 'rest': True}
    """
    orig = tok
    if tok == "TODO_VOX" or "?" in tok:
        rep.err(where, f"简谱/歌词占位符 {orig!r} 尚未转录（请对照 crops/ 裁图填入简谱与歌词，如 '8.:3[外] 16:2[面]'；无旋律小节填 '1:0'）")
        return None
    tie = False
    accent = False
    while tok and tok[0] in "~>!":
        if tok[0] == "~":
            tie = True
        elif tok[0] in ">!":
            accent = True
        tok = tok[1:]
    if ":" not in tok:
        rep.err(where, f"简谱简写缺少 ':'（应为 '时值:音高[歌词]'，如 '4:3[外]' 或 '8:0'）：{orig!r}")
        return None
    d_str, _, body = tok.partition(":")
    dur = parse_shorthand_dur(d_str, where, rep)
    if dur is None:
        return None
    ev = {"dur": dur}
    if tie:
        ev["tie"] = True
    if accent:
        ev["accent"] = True

    lyric = None
    if "[" in body and body.endswith("]"):
        idx = body.index("[")
        ly_raw = body[idx + 1:-1]
        body = body[:idx]
        if "/" in ly_raw:
            lyric = [x for x in ly_raw.split("/")]
        elif "|" in ly_raw:
            lyric = [x for x in ly_raw.split("|")]
        elif ly_raw != "":
            lyric = ly_raw

    body = body.strip()
    if body in ("0", "r", "rest", "-"):
        ev["rest"] = True
        return ev

    if re.fullmatch(r"[#b]?[1-7][',]*", body):
        ev["jp"] = body
    elif re.fullmatch(r"[A-Ga-g][#b]?-?\d", body):
        ev["pitch"] = body
    else:
        rep.err(where, f"无法识别的简谱简写：{body!r}（在 {orig!r} 中；示例：'4:3[外]'、'8:5,[界]'、'~4:2'、'4:0'）")
        return None
    if lyric is not None:
        ev["lyric"] = lyric
    return ev


def expand_pattern_ref(expr, patterns, where, rep):
    """展开 '@p1' 或带单拍替换的 '@p1[3=4:x52, 4=4:0]'。"""
    expr = expr.strip()
    if not expr.startswith("@"):
        return expr
    m = re.fullmatch(r"@([A-Za-z0-9_\-]+)(?:\[(.*)\])?", expr)
    if not m:
        rep.err(where, f"无法识别的固定音型引用：{expr!r}（示例：'@p1' 或 '@p1[4=4:x61]'）")
        return ""
    pname, overrides_raw = m.group(1), m.group(2)
    if not isinstance(patterns, dict) or pname not in patterns:
        rep.err(where, f"引用了未在 patterns 中定义的固定音型 '@{pname}'")
        return ""
    base_str = patterns[pname]
    if not isinstance(base_str, str):
        rep.err(where, f"patterns.{pname} 应为简写字符串")
        return ""
    if not overrides_raw:
        return base_str
    beats = [b.strip() for b in re.split(r"\|(?![^\[]*\])", base_str)]
    for item in overrides_raw.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            rep.err(where, f"固定音型局部替换格式应为 '拍号=内容'，实际为 {item!r}")
            continue
        b_idx_s, _, new_b = item.partition("=")
        if not b_idx_s.strip().isdigit():
            rep.err(where, f"拍号应为正整数：{item!r}")
            continue
        b_idx = int(b_idx_s.strip()) - 1
        if not 0 <= b_idx < len(beats):
            rep.err(where, f"@{pname} 只有 {len(beats)} 拍（用 '|' 分隔），无法替换第 {b_idx + 1} 拍")
            continue
        beats[b_idx] = new_b.strip()
    return " | ".join(beats)


def expand_score(score, rep=None):
    """若 score 中使用了简写（shapes 字符串、patterns、chords 字符串、voices 字符串），
    就地展开为标准结构，供 compile_score 和播放器使用。若已是标准结构则原样不动。"""
    if rep is None:
        rep = Report()
    if not isinstance(score, dict):
        return score, rep
    if "shapes" in score and isinstance(score["shapes"], dict):
        parse_shorthand_shapes(score["shapes"], rep)
    patterns = score.pop("patterns", None) if "patterns" in score else None
    part_kind = {p.get("id"): p.get("kind") for p in (score.get("parts") or []) if isinstance(p, dict)}
    time_sig = (4, 4)
    for bi, bar in enumerate(score.get("bars") or []):
        if not isinstance(bar, dict):
            continue
        n = bar.get("n", bi + 1)
        here = f"第{n}小节"
        if "time" in bar:
            ts = parse_time(bar["time"])
            if ts:
                time_sig = ts
        if isinstance(bar.get("chords"), str):
            bar["chords"] = parse_shorthand_chords(bar["chords"], f"{here} chords", rep, time_sig)
        voices = bar.get("voices")
        if not isinstance(voices, dict):
            continue
        for pid, evs in list(voices.items()):
            if not isinstance(evs, str):
                continue
            kind = part_kind.get(pid, "melody" if pid == "vox" else "guitar")
            expanded_str = expand_pattern_ref(evs.strip(), patterns or {}, f"{here} {pid}", rep)
            segments = [seg.strip() for seg in re.split(r"\|(?![^\[]*\])", expanded_str) if seg.strip()]
            beat_len = Fraction(1, time_sig[1])
            check_beats = (len(segments) == time_sig[0] and not bar.get("partial"))
            out_evs = []
            for si, seg in enumerate(segments):
                seg_dur = Fraction(0)
                tokens = re.findall(r"[^\s\[]+(?:\[[^\]]*\])?", seg)
                for ti, tok in enumerate(tokens):
                    w_loc = f"{here} {pid} " + (f"第{si + 1}拍 第{ti + 1}个音" if len(segments) > 1 else f"第{len(out_evs) + 1}个事件")
                    ev = parse_melody_token(tok, w_loc, rep) if kind == "melody" else parse_guitar_token(tok, w_loc, rep)
                    if ev is not None:
                        out_evs.append(ev)
                        d_f = frac(ev["dur"], w_loc, rep)
                        if d_f is not None:
                            seg_dur += d_f
                if check_beats and seg_dur != beat_len and not rep.errors:
                    rep.err(f"{here} {pid} 第{si + 1}拍", f"拍内时值之和为 {seg_dur}，应为 1 拍（{beat_len}）")
            voices[pid] = out_evs
    return score, rep


def compile_score(score):
    """校验整份数据，并编译成播放器用的结构。返回 (compiled, report)。"""
    rep = Report()
    if not isinstance(score, dict):
        rep.err("文件", "顶层必须是 JSON 对象")
        return None, rep
    expand_score(score, rep)
    if rep.errors:
        return None, rep
    if score.get("format") != "guitar-score":
        rep.err("format", "应为 \"guitar-score\"")
    if score.get("version") != FORMAT_VERSION:
        rep.err("version", f"本脚本只支持版本 {FORMAT_VERSION}，文件中为 {score.get('version')!r}")

    meta = score.get("meta") or {}
    if not meta.get("title"):
        rep.err("meta.title", "缺少曲名")

    # 调弦与变调夹
    tuning_src = score.get("tuning") or STD_TUNING
    tuning = {}
    for s in range(1, 7):
        name = tuning_src.get(str(s))
        midi = pitch_to_midi(name) if name is not None else None
        if midi is None:
            rep.err("tuning", f"{s} 弦的空弦音高无法识别：{name!r}")
        tuning[s] = midi
    capo = score.get("capo", 0)
    if not isinstance(capo, int) or not 0 <= capo <= 12:
        rep.err("capo", f"变调夹品位应为 0–12 的整数，实际为 {capo!r}")
        capo = 0
    tonic = key_to_midi(score.get("key", "C"))
    if tonic is None:
        rep.err("key", f"无法识别的调：{score.get('key')!r}")
        tonic = 60

    # 声部
    parts = score.get("parts") or []
    part_kind = {}
    for i, p in enumerate(parts):
        pid = p.get("id")
        if not pid or pid in part_kind:
            rep.err(f"parts[{i}]", f"声部 id 缺失或重复：{pid!r}")
            continue
        if p.get("kind") not in ("guitar", "melody"):
            rep.err(f"parts[{i}]", f"kind 只能是 guitar 或 melody，实际为 {p.get('kind')!r}")
        part_kind[pid] = p.get("kind")
    if not parts:
        rep.err("parts", "至少要有一个声部")

    # 指型
    shapes = {}
    for key, sh in (score.get("shapes") or {}).items():
        fr = (sh or {}).get("frets") or {}
        out = {}
        for s in range(1, 7):
            v = fr.get(str(s))
            if v == "x":
                out[s] = None
            elif isinstance(v, int) and 0 <= v <= 24:
                out[s] = v
            else:
                rep.err(f"shapes.{key}", f"{s} 弦应为 0–24 的品位或 \"x\"，实际为 {v!r}")
                out[s] = None
        shapes[key] = {"name": sh.get("name", key), "frets": out}

    # 速度表
    tempo = {}
    for i, t in enumerate(score.get("tempo") or []):
        bpm = t.get("bpm")
        if not isinstance(t.get("bar"), int) or not isinstance(bpm, (int, float)) or not 20 <= bpm <= 300:
            rep.err(f"tempo[{i}]", f"应为 {{\"bar\": 小节号, \"bpm\": 20–300}}，实际为 {t!r}")
            continue
        tempo[t["bar"]] = float(bpm)
    # 弱起小节：原谱不编号时可写 n=0（须写 partial），其后从第 1 小节起
    bars0 = score.get("bars") or []
    first = 0 if bars0 and isinstance(bars0[0], dict) and bars0[0].get("n") == 0 and bars0[0].get("partial") else 1
    if first not in tempo and 1 in tempo:
        tempo[first] = tempo[1]
    if first not in tempo:
        rep.err("tempo", "第 1 小节必须有速度")
        tempo.setdefault(first, 80.0)

    # 小节
    bars = score.get("bars") or []
    if not bars:
        rep.err("bars", "没有小节")
    cbars = {}
    time_sig, cur_shape, cur_bpm = None, None, tempo.get(first, 80.0)
    bar_abs = Fraction(0)  # 本小节在谱面顺序中的绝对起点，用于跨小节延音线
    last_note = {pid: {} for pid in part_kind}  # 声部 → 弦号或 "m" → (事件, 绝对结束位置)
    for bi, bar in enumerate(bars):
        n = bar.get("n")
        here = f"第{n}小节"
        if n != bi + first:
            rep.err(f"bars[{bi}]", f"小节号应为 {bi + first}（连续编号），实际为 {n!r}")
            n = bi + first
            here = f"第{n}小节"
        if n in tempo:
            cur_bpm = tempo[n]
        if "time" in bar:
            ts = parse_time(bar["time"])
            if not ts:
                rep.err(here, f"拍号无法识别：{bar['time']!r}")
            else:
                time_sig = ts
        if time_sig is None:
            rep.err(here, "缺少拍号（第一小节必须写 time）")
            time_sig = (4, 4)
        full_len = Fraction(time_sig[0], time_sig[1])
        length = full_len
        if bar.get("partial") is not None:
            pl = frac(bar["partial"], f"{here} partial", rep)
            if pl is not None:
                if not 0 < pl <= full_len:
                    rep.err(here, f"partial 应大于 0 且不超过拍号长度 {full_len}")
                else:
                    length = pl

        # 和弦生效位置
        chords = []
        last_pos = Fraction(-1)
        for ci, c in enumerate(bar.get("chords") or []):
            pos = frac(c.get("pos", "0"), f"{here} chords[{ci}]", rep)
            key = c.get("shape")
            if key not in shapes:
                rep.err(here, f"和弦指型 {key!r} 未在 shapes 中定义")
                continue
            if pos is None:
                continue
            if pos <= last_pos or pos >= length:
                rep.err(here, f"和弦 {key} 的位置 {pos} 不在小节内或未按顺序")
                continue
            chords.append((pos, key))
            last_pos = pos

        def shape_at(pos, _chords=chords, _start=cur_shape):
            k = _start
            for p, key in _chords:
                if pos >= p:
                    k = key
            return k

        bar_events, bar_disp = [], []
        voices = bar.get("voices") or {}
        for pid, evs in voices.items():
            if pid not in part_kind:
                rep.err(here, f"声部 {pid!r} 未在 parts 中定义")
                continue
            kind = part_kind[pid]
            pos = Fraction(0)
            ln = last_note[pid]
            for ei, ev in enumerate(evs):
                w = f"{here} {pid} 第{ei + 1}个事件"
                d = frac(ev.get("dur"), w, rep)
                if d is None:
                    break
                if d <= 0:
                    rep.err(w, "时值必须大于 0")
                    break
                if "pos" in ev:
                    given = frac(ev["pos"], w, rep)
                    if given is not None and given != pos:
                        rep.err(w, f"标注拍位为 {given}，但按前面时值累计应为 {pos}")
                vel = ev.get("vel", 0.8)
                if not isinstance(vel, (int, float)) or not 0 < vel <= 1:
                    rep.err(w, f"力度 vel 应在 0–1 之间，实际为 {vel!r}")
                    vel = 0.8
                if ev.get("accent"):
                    vel = min(1.0, vel + 0.2)
                kinds = [k for k in ("notes", "shape", "strum", "rest", "jp", "pitch") if k in ev]
                if len(kinds) != 1:
                    rep.err(w, f"事件必须且只能是 notes/shape/strum/rest/jp/pitch 之一，实际为 {kinds or '无'}")
                    pos += d
                    continue
                k = kinds[0]
                # 谱面显示用：按原写法记录（时值不受延音线合并影响）
                dv = {"part": pid, "o": pos, "d": d, "k": k}
                for flag in ("accent", "mute", "tie"):
                    if ev.get(flag):
                        dv[flag] = True
                if k == "notes" and isinstance(ev["notes"], list):
                    dv["notes"] = [{x: nt[x] for x in ("s", "f", "x", "tie", "tech") if x in nt}
                                   for nt in ev["notes"] if isinstance(nt, dict)]
                elif k in ("shape", "strum") and shape_at(pos) is not None:
                    fr = shapes[shape_at(pos)]["frets"]
                    if k == "shape":
                        dv["strings"] = [s for s in ev["shape"] if isinstance(s, int) and 1 <= s <= 6]
                    else:
                        dv["dir"] = "d" if ev["strum"] == "down" else "u"
                        dv["strings"] = [s for s in (ev.get("strings") or [s for s in range(1, 7) if fr[s] is not None])
                                         if isinstance(s, int) and 1 <= s <= 6]
                    dv["frets"] = {str(s): fr[s] for s in dv["strings"]}
                elif k in ("jp", "pitch"):
                    dv["lab"] = str(ev[k])
                    if lyric_list(ev):
                        dv["ly"] = lyric_list(ev)
                bar_disp.append(dv)
                if kind == "melody" and k in ("notes", "shape", "strum"):
                    rep.err(w, "旋律声部只能用 jp、pitch 或 rest")
                elif kind == "guitar" and k in ("jp", "pitch"):
                    rep.err(w, "吉他声部不能用 jp 或 pitch，应写弦号和品位")
                elif k == "rest":
                    pass
                elif k in ("jp", "pitch"):
                    midi = jp_to_midi(ev[k], tonic) if k == "jp" else pitch_to_midi(ev[k])
                    if midi is None:
                        rep.err(w, f"无法识别的音高：{ev[k]!r}")
                    elif not 36 <= midi <= 96:
                        rep.err(w, f"音高超出合理范围：{ev[k]!r}")
                    elif ev.get("tie"):
                        prev, end = ln.get("m", (None, None))
                        if prev is None or prev["midi"] != midi or end != bar_abs + pos:
                            rep.err(w, "延音线前面没有紧邻的同音高音符")
                        else:
                            prev["d"] += d
                            ln["m"] = (prev, end + d)
                    else:
                        e = {"part": pid, "o": pos, "d": d, "t": "m", "midi": midi, "v": vel, "lab": str(ev[k])}
                        if lyric_list(ev):
                            e["ly"] = lyric_list(ev)
                        bar_events.append(e)
                        ln["m"] = (e, bar_abs + pos + d)
                elif k == "notes":
                    if not ev["notes"]:
                        rep.err(w, "notes 为空")
                    seen = set()
                    for nt in ev["notes"]:
                        s, f = nt.get("s"), nt.get("f", 0 if nt.get("x") else None)
                        if not isinstance(s, int) or not 1 <= s <= 6:
                            rep.err(w, f"弦号应为 1–6，实际为 {s!r}")
                            continue
                        if s in seen:
                            rep.err(w, f"{s} 弦在同一时刻出现两次")
                        seen.add(s)
                        if not isinstance(f, int) or not 0 <= f <= 24:
                            rep.err(w, f"{s} 弦品位应为 0–24，实际为 {f!r}")
                            continue
                        if nt.get("tech"):
                            rep.warn(w, f"技巧 {nt['tech']!r} 本版只记录、不演奏")
                        midi = tuning[s] + f + capo if tuning[s] is not None else 60
                        if nt.get("tie"):
                            prev, end = ln.get(s, (None, None))
                            if prev is None or prev["midi"] != midi or end != bar_abs + pos:
                                rep.err(w, f"{s} 弦的延音线前面没有紧邻的同音")
                            else:
                                prev["d"] += d
                                ln[s] = (prev, end + d)
                            continue
                        e = {"part": pid, "o": pos, "d": d, "t": "x" if nt.get("x") else "n",
                             "s": s, "f": f, "midi": midi, "v": vel}
                        bar_events.append(e)
                        ln[s] = (e, bar_abs + pos + d)
                elif k == "shape":
                    sk = shape_at(pos)
                    if sk is None:
                        rep.err(w, "按指型拨弦，但此前没有任何和弦生效")
                    else:
                        for s in ev["shape"]:
                            if not isinstance(s, int) or not 1 <= s <= 6:
                                rep.err(w, f"弦号应为 1–6，实际为 {s!r}")
                                continue
                            f = shapes[sk]["frets"][s]
                            if f is None:
                                rep.err(w, f"当前和弦 {shapes[sk]['name']} 的 {s} 弦标为不弹，却要求拨该弦")
                                continue
                            e = {"part": pid, "o": pos, "d": d, "t": "n", "s": s, "f": f,
                                 "midi": tuning[s] + f + capo, "v": vel, "c": 1}
                            bar_events.append(e)
                            ln[s] = (e, bar_abs + pos + d)
                elif k == "strum":
                    direction = ev["strum"]
                    if direction not in ("down", "up"):
                        rep.err(w, f"strum 只能是 down 或 up，实际为 {direction!r}")
                        direction = "down"
                    sk = shape_at(pos)
                    if sk is None:
                        rep.err(w, "扫弦时没有生效的和弦")
                    else:
                        frets = shapes[sk]["frets"]
                        strings = ev.get("strings") or [s for s in range(6, 0, -1) if frets[s] is not None]
                        strings = sorted(strings, reverse=(direction == "down"))
                        playable = []
                        for s in strings:
                            if not isinstance(s, int) or not 1 <= s <= 6:
                                rep.err(w, f"弦号应为 1–6，实际为 {s!r}")
                            elif frets[s] is None and not ev.get("mute"):
                                rep.err(w, f"当前和弦 {shapes[sk]['name']} 的 {s} 弦标为不弹，却在扫弦范围内")
                            else:
                                playable.append(s)
                        for i, s in enumerate(playable):
                            f = frets[s] or 0
                            e = {"part": pid, "o": pos, "d": d, "t": "x" if ev.get("mute") else "n",
                                 "s": s, "f": f, "midi": tuning[s] + f + capo,
                                 "v": vel * (0.9 if direction == "up" else 1.0),
                                 "sd": i, "dir": direction[0]}
                            bar_events.append(e)
                            ln[s] = (e, bar_abs + pos + d)
                pos += d
            if pos != length:
                hint = "（若为弱起小节，请写 partial）" if pos < length else ""
                rep.err(here, f"声部 {pid} 总时值为 {pos}，小节长度应为 {length}{hint}")

        rs = bar.get("repeatEnd", 0) or 0
        if not isinstance(rs, int) or rs < 0 or rs == 1 or rs > 8:
            rep.err(here, f"repeatEnd 应为 0 或 2–8 的整数，实际为 {rs!r}")
            rs = 0
        ending = bar.get("ending")
        if ending is not None and (not isinstance(ending, list) or not ending
                                   or not all(isinstance(x, int) and x >= 1 for x in ending)):
            rep.err(here, f"ending 应为如 [1] 或 [1,2] 的列表，实际为 {ending!r}")
            ending = None
        if bar.get("status", "draft") not in ("draft", "doubt", "confirmed"):
            rep.err(here, f"status 只能是 draft、doubt、confirmed，实际为 {bar.get('status')!r}")
        img = bar.get("img")
        if img is not None:
            box = img.get("box") if isinstance(img, dict) else None
            if not (isinstance(box, list) and len(box) == 4 and all(isinstance(x, (int, float)) for x in box)):
                rep.err(here, "img 应为 {\"page\": 0, \"box\": [左, 上, 宽, 高]}")
                img = None

        bar_events.sort(key=lambda e: (e["o"], e.get("sd", 0)))
        # 双吉他：同一小节两把吉他写得一模一样，多半是同一行谱读了两遍
        gparts = [pid for pid in part_kind if part_kind[pid] == "guitar"]
        sig = {}
        for pid in gparts:
            items = [tuple(sorted((k, str(v)) for k, v in e.items() if k != "part")) for e in bar_disp if e["part"] == pid]
            if items:
                sig.setdefault(tuple(items), []).append(pid)
        for same in sig.values():
            if len(same) > 1:
                rep.warn(here, f"吉他声部 {'、'.join(same)} 本小节完全相同，请回原图核对是否把同一行谱读了两遍")
        # 本小节所有可能出现的指型（含沿用的），用于显示
        shown = []
        if cur_shape is not None and (not chords or chords[0][0] > 0):
            shown.append((Fraction(0), cur_shape, False))
        shown += [(p, k, True) for p, k in chords]
        cbars[n] = {
            "n": n, "time": f"{time_sig[0]}/{time_sig[1]}", "beats": time_sig[0], "unit": time_sig[1],
            "len": length, "bpm": cur_bpm, "events": bar_events, "disp": bar_disp,
            "chords": [(p, shapes[k]["name"], k, written) for p, k, written in shown],
            "repeatStart": bool(bar.get("repeatStart")), "repeatEnd": rs, "ending": ending,
            "img": img, "status": bar.get("status", "draft"),
            "showTime": "time" in bar or n == 1,
        }
        if chords:
            cur_shape = chords[-1][1]
        bar_abs += length

    for pid, kind in part_kind.items():
        if not any(e["part"] == pid for b in cbars.values() for e in b["events"]):
            rep.warn(f"声部 {pid}", "全曲没有任何发声事件")

    order = expand_order(score, cbars, rep)
    sections = resolve_sections(score, cbars, order, rep)

    issues = score.get("issues") or []
    for i, q in enumerate(issues):
        if q.get("bar") is not None and q.get("bar") not in cbars:
            rep.err(f"issues[{i}]", f"引用了不存在的小节 {q.get('bar')!r}")
        if q.get("status") not in ("open", "resolved"):
            rep.err(f"issues[{i}]", "status 只能是 open 或 resolved")
        if q.get("level") not in ("key", "minor"):
            rep.err(f"issues[{i}]", "level 只能是 key 或 minor")

    if rep.errors:
        return None, rep
    payload = build_payload(score, parts, cbars, order, capo, sections)
    payload["leaps"] = melody_leaps(payload)
    return payload, rep


def expand_order(score, cbars, rep):
    """返回 [(小节号, 第几遍)]。playOrder 优先，否则按反复记号展开。"""
    if not cbars:
        return []
    first, nbars = min(cbars), max(cbars)
    po = score.get("playOrder")
    if po:
        out, count = [], {}
        for i, seg in enumerate(po):
            if not (isinstance(seg, list) and len(seg) == 2 and all(isinstance(x, int) for x in seg)
                    and first <= seg[0] <= seg[1] <= nbars):
                rep.err(f"playOrder[{i}]", f"应为 [起始小节, 结束小节]，且在 {first}–{nbars} 之内，实际为 {seg!r}")
                return []
            for n in range(seg[0], seg[1] + 1):
                count[n] = count.get(n, 0) + 1
                out.append((n, count[n]))
        return out

    # 先检查反复记号是否配对
    open_at = None
    for n in range(first, nbars + 1):
        b = cbars[n]
        if b["repeatStart"]:
            if open_at is not None and not any(cbars[k]["repeatEnd"] for k in range(open_at, n)):
                rep.err(f"第{n}小节", f"第{open_at}小节的反复开始记号还没有对应的结束记号")
            open_at = n
        if b["repeatEnd"]:
            open_at = None
    endings = [n for n in range(first, nbars + 1) if cbars[n]["ending"]]
    for n in endings:
        if not any(cbars[k]["repeatEnd"] for k in range(n, nbars + 1)) and 1 in cbars[n]["ending"]:
            rep.err(f"第{n}小节", "第一房后面没有反复结束记号")

    out, i, start, passes, count = [], first, first, {}, {}
    while i <= nbars:
        if len(out) > MAX_EXPANDED:
            rep.err("反复结构", f"展开后超过 {MAX_EXPANDED} 个小节，反复记号可能有误")
            return []
        b = cbars[i]
        if b["repeatStart"] and start != i:
            start = i
            passes[start] = passes.get(start, 1)
        cur_pass = passes.get(start, 1)
        if b["ending"] and cur_pass not in b["ending"]:
            i += 1
            continue
        count[i] = count.get(i, 0) + 1
        out.append((i, count[i]))
        if b["repeatEnd"] and cur_pass < b["repeatEnd"]:
            passes[start] = cur_pass + 1
            i = start
            continue
        if b["repeatEnd"]:
            passes[start] = 1
            start = i + 1
        i += 1
    return out


def resolve_sections(score, cbars, order, rep):
    """段落按钮：把 [起止小节, 第几遍] 换算成播放序列中的起止位置（从 0 起，含两端）。"""
    out = []
    for i, sec in enumerate(score.get("sections") or []):
        where = f"sections[{i}]"
        if not isinstance(sec, dict) or not sec.get("name"):
            rep.err(where, "每个段落应为对象，且有 name")
            continue
        a, b, p = sec.get("from"), sec.get("to"), sec.get("pass", 1)
        if not (isinstance(a, int) and isinstance(b, int) and a in cbars and b in cbars):
            rep.err(where, f"from、to 应为存在的小节号，实际为 {a!r}、{b!r}")
            continue
        if not isinstance(p, int) or p < 1:
            rep.err(where, f"pass 应为从 1 起的整数，实际为 {p!r}")
            continue
        start = next((k for k, x in enumerate(order) if x == (a, p)), None)
        if start is None:
            rep.err(where, f"播放顺序里没有第{a}小节的第{p}遍")
            continue
        end = next((k for k in range(start, len(order)) if order[k][0] == b), None)
        if end is None:
            rep.err(where, f"从第{a}小节（第{p}遍）往后，播放顺序里没有第{b}小节")
            continue
        out.append({"name": sec["name"], "a": start, "b": end})
    return out


def fnum(x):
    return float(x)


def build_payload(score, parts, cbars, order, capo, sections=()):
    """播放器只拿编译结果：每小节的事件按“全音符”偏移，播放序列带起始秒数（原速）。"""
    bars_out = {}
    for n, b in cbars.items():
        bars_out[n] = {
            "n": n, "time": b["time"], "showTime": b["showTime"], "beats": b["beats"], "unit": b["unit"],
            "len": fnum(b["len"]), "bpm": b["bpm"], "status": b["status"],
            "chords": [[fnum(p), name, key, written] for p, name, key, written in b["chords"]],
            "rs": b["repeatStart"], "re": b["repeatEnd"], "end": b["ending"], "img": b["img"],
            "ev": [{k: (fnum(v) if isinstance(v, Fraction) else v) for k, v in e.items()} for e in b["events"]],
            "dv": [{k: (fnum(v) if isinstance(v, Fraction) else v) for k, v in e.items()} for e in b["disp"]],
        }
    seq, t = [], Fraction(0)
    for n, p in order:
        b = cbars[n]
        dur = b["len"] * 4 * 60 / Fraction(b["bpm"]).limit_denominator(1000)
        seq.append({"bar": n, "pass": p, "t": fnum(t), "dur": fnum(dur)})
        t += dur
    open_key = [q for q in score.get("issues") or [] if q.get("level") == "key" and q.get("status") == "open"]
    return {
        "title": score["meta"].get("title", ""),
        "meta": score.get("meta", {}),
        "kind": score["meta"].get("kind", "transcription"),
        "capo": capo, "key": score.get("key", "C"),
        "parts": [{"id": p["id"], "name": p.get("name", p["id"]), "kind": p["kind"]} for p in parts],
        "shapes": {k: {"name": (v or {}).get("name", k), "frets": (v or {}).get("frets") or {}}
                   for k, v in (score.get("shapes") or {}).items()},
        "bars": bars_out, "seq": seq, "total": fnum(t), "sections": list(sections),
        "issues": score.get("issues") or [], "assumptions": score.get("assumptions") or [],
        "draft": bool(open_key),
    }


# ---------------------------------------------------------------- 命令

def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise ScoreError(f"找不到文件：{path}")
    except json.JSONDecodeError as e:
        raise ScoreError(f"JSON 语法错误：第 {e.lineno} 行第 {e.colno} 列，{e.msg}")


def print_report(rep):
    for w in rep.warnings:
        print("  提醒 · " + w)
    for e in rep.errors:
        print("  错误 · " + e)


def cmd_check(args):
    score = load(args.score)
    payload, rep = compile_score(score)
    print_report(rep)
    if payload is None:
        print(f"校验未通过：{len(rep.errors)} 处错误。")
        return 1
    leaps = payload["leaps"]
    for x in leaps:
        print("  大跳 · " + x)
    nbar = len(payload["bars"])
    print(f"校验通过：{nbar} 个小节，展开后 {len(payload['seq'])} 个播放位置，"
          f"原速时长 {payload['total']:.1f} 秒，{len(rep.warnings)} 条提醒，{len(leaps)} 处旋律大跳待核对八度。")
    if payload["draft"]:
        print("存在未解决的关键疑点：生成的播放器将标为“待校对试听版”。")
    return 0


def cmd_order(args):
    payload, rep = compile_score(load(args.score))
    print_report(rep)
    if payload is None:
        return 1
    for i, s in enumerate(payload["seq"], 1):
        print(f"{i:4d}  第{s['bar']}小节（第{s['pass']}遍）  {s['t']:7.2f}s")
    return 0


def cmd_build(args):
    score = load(args.score)
    payload, rep = compile_score(score)
    print_report(rep)
    if payload is None:
        print(f"未生成：{len(rep.errors)} 处错误，请先修正。")
        return 1
    images = []
    for p in args.image or []:
        path = Path(p)
        if not path.exists():
            print(f"找不到原谱图片：{p}")
            return 1
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        images.append("data:%s;base64,%s" % (mime, base64.b64encode(path.read_bytes()).decode()))
    html = TEMPLATE.read_text(encoding="utf-8")
    blob = {"source": score, "play": payload, "images": images}
    # 防止数据里的 </script> 提前结束脚本块
    data = json.dumps(blob, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    if "/*__SCORE_DATA__*/null" not in html:
        print("播放器模板缺少数据占位符，模板文件可能已损坏。")
        return 1
    html = html.replace("/*__SCORE_DATA__*/null", data, 1)
    i18n = TEMPLATE.parent / "i18n.json"
    if "/*__I18N__*/null" not in html or not i18n.exists():
        print("播放器模板缺少界面语言文字表（template/i18n.json），模板文件可能不完整。")
        return 1
    html = html.replace("/*__I18N__*/null", i18n.read_text(encoding="utf-8").strip().replace("</", "<\\/"), 1)
    html = html.replace("__TITLE__", payload["title"].replace("<", "&lt;"), 1)
    out = Path(args.output) if args.output else Path(args.score).with_suffix(".html")
    out.write_text(html, encoding="utf-8")
    size = out.stat().st_size / 1024
    print(f"已生成：{out}（{size:.0f} KB）")
    if payload["draft"]:
        print("注意：存在未解决的关键疑点，页面已标为“待校对试听版”。")
    return 0


NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def midi_name(m):
    return f"{NOTE_NAMES[m % 12]}{m // 12 - 1}"


def pitch_check(payload, part, melody):
    """旋律每个音起点处，part 声部正在发声的音里有没有同音名的；返回 (不同音名, 只差八度) 两张清单。"""
    mismatch, octave = [], []
    for n in sorted(payload["bars"], key=int):
        ev = payload["bars"][n]["ev"]
        for m in (e for e in ev if e["part"] == melody and e["t"] == "m"):
            sounding = [e for e in ev if e["part"] == part and e["t"] == "n"
                        and e["o"] <= m["o"] + 1e-9 < e["o"] + e["d"]]
            if not sounding:
                continue
            where = f"第{n}小节 拍位 {Fraction(m['o']).limit_denominator(96)}"
            got = "、".join(f"{e['s']}弦{e['f']}品={midi_name(e['midi'])}" for e in sounding)
            want = f"简谱 {m['lab']}={midi_name(m['midi'])}"
            if not any(e["midi"] % 12 == m["midi"] % 12 for e in sounding):
                mismatch.append(f"{where}：{want}；{part} 为 {got}")
            elif not any(e["midi"] == m["midi"] for e in sounding):
                octave.append(f"{where}：{want}；{part} 为 {got}")
    return mismatch, octave


def melody_leaps(payload, big=10, near=2):
    """按播放顺序找旋律里可疑的大跳：相邻两音（中间没有休止）相差 big 个半音以上，
    而把其中一个音挪一个八度后只差 near 个半音以内，即本来像是级进。
    这种大跳多半是简谱八度点读错（点被三连音记号、连线压住，或扫描不清）。
    两个音都在已确认小节里的不报；两个音都在某条已解决疑点的 leapOk 小节里的不报；同一处反复出现只报一次。"""
    out, seen = [], set()
    ok_sets = [set(q.get("leapOk") or []) for q in payload["issues"] if q.get("status") == "resolved" and q.get("leapOk")]
    for pid in [p["id"] for p in payload["parts"] if p["kind"] == "melody"]:
        prev, base = None, 0.0
        for s in payload["seq"]:
            n, bar = s["bar"], payload["bars"][s["bar"]]
            for m in sorted((e for e in bar["ev"] if e["part"] == pid and e["t"] == "m"), key=lambda e: e["o"]):
                at = base + m["o"]
                if prev and at <= prev["end"] + 1e-6:
                    d = m["midi"] - prev["midi"]
                    key = (pid, prev["n"], prev["o"], n, m["o"])
                    both_ok = (payload["bars"][prev["n"]]["status"] == "confirmed" and bar["status"] == "confirmed") \
                        or any(prev["n"] in k and n in k for k in ok_sets)
                    alt = min(abs(d - 12), abs(d + 12))
                    if abs(d) >= big and alt <= near and not both_ok and key not in seen:
                        seen.add(key)
                        out.append(f"{pid} 第{prev['n']}小节 {prev['lab']} → 第{n}小节 {m['lab']}："
                                   f"{'上' if d > 0 else '下'}跳 {abs(d)} 个半音；其中一个音换八度后只差 {alt} 个半音。"
                                   f"请回原图核对这几个音的八度点")
                prev = {"n": n, "o": m["o"], "lab": m["lab"], "midi": m["midi"], "end": at + m["d"]}
            base += bar["len"]
    return out


def cmd_pitchcheck(args):
    payload, rep = compile_score(load(args.score))
    if payload is None:
        print_report(rep)
        return 1
    ids = {p["id"] for p in payload["parts"]}
    for pid in (args.part, args.melody):
        if pid not in ids:
            print(f"错误：声部 {pid!r} 不存在，现有声部：{'、'.join(sorted(ids))}")
            return 1
    mismatch, octave = pitch_check(payload, args.part, args.melody)
    print(f"音名不一致（需回原图复核）：{len(mismatch)} 处")
    for x in mismatch:
        print("  " + x)
    print(f"音名一致、八度不同（多为记谱习惯，记入假设即可）：{len(octave)} 处")
    for x in octave:
        print("  " + x)
    return 0


def cmd_expand(args):
    score = load(args.score)
    rep = Report()
    expand_score(score, rep)
    print_report(rep)
    if rep.errors:
        print(f"展开未通过：{len(rep.errors)} 处错误。")
        return 1
    out = Path(args.output) if args.output else Path(args.score)
    out.write_text(json.dumps(score, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已展开为标准格式：{out}")
    return 0


def _has_sips():
    import shutil
    return bool(shutil.which("sips"))


def _sips(*a):
    import subprocess
    if not _has_sips():
        raise ScoreError("找不到 sips（macOS 自带）；非 PNG 图片请先转成 PNG 格式")
    r = subprocess.run(["sips", *map(str, a)], capture_output=True, text=True)
    if r.returncode:
        raise ScoreError("sips 处理失败：" + (r.stderr or r.stdout).strip())
    return r.stdout


def image_size(path):
    """优先用 Python 标准库直接读取 PNG 头部宽高（跨平台，无需 sips）；其他格式回退到 sips。"""
    import struct
    p = Path(path)
    if not p.exists():
        raise ScoreError(f"找不到图片：{path}")
    with open(p, "rb") as fh:
        head = fh.read(24)
    if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        w, h = struct.unpack(">II", head[16:24])
        return int(w), int(h)
    out = _sips("-g", "pixelWidth", "-g", "pixelHeight", path)
    w = int(re.search(r"pixelWidth: (\d+)", out).group(1))
    h = int(re.search(r"pixelHeight: (\d+)", out).group(1))
    return w, h


def crop_rows_gray(rows, x, y, w, h):
    return [r[x:x + w] for r in rows[y:y + h]]


def resize_rows_gray(w, rows, max_dim):
    h = len(rows)
    if h == 0 or w == 0 or max(w, h) <= max_dim:
        return w, rows
    scale = max_dim / max(w, h)
    nw = max(1, round(w * scale))
    nh = max(1, round(h * scale))
    x_idx = [min(w - 1, int(x / scale)) for x in range(nw)]
    out = []
    for y in range(nh):
        sy = min(h - 1, int(y / scale))
        r = rows[sy]
        out.append(bytes(r[sx] for sx in x_idx))
    return nw, out


def scale_rows_gray(w, rows, nw, nh):
    """把灰度图缩放到 nw×nh（放大取最近点，缩小取区域平均），纯 Python，供无 sips 的系统使用。"""
    h = len(rows)
    out = []
    for y in range(nh):
        sy0 = int(y * h / nh)
        sy1 = max(sy0 + 1, int((y + 1) * h / nh))
        srcs = rows[sy0:sy1]
        row = bytearray(nw)
        for x in range(nw):
            sx0 = int(x * w / nw)
            sx1 = max(sx0 + 1, int((x + 1) * w / nw))
            tot = cnt = 0
            for r in srcs:
                seg = r[sx0:sx1]
                tot += sum(seg)
                cnt += len(seg)
            row[x] = tot // max(1, cnt)
        out.append(bytes(row))
    return out


DETECT_SP = 16.5  # 谱线间距约 16～17 像素时，谱线、小节线、符干检测最稳（用四份真实谱页实测）


def staff_spacing(path):
    """估计图上六线谱的线距（像素）；找不到谱线返回 None。"""
    try:
        _, _, systems = find_staves(path, keep_meta=True)
    except Exception:
        return None
    sps = sorted(st["sp"] for sy in systems for st in sy if st.get("sp"))
    return sps[len(sps) // 2] if sps else None


def make_detect_image(src, out_path):
    """生成检测专用图：按线距把图缩放到 DETECT_SP 附近。返回 (缩放倍数 k, 检测图路径)。
    k 为“检测图像素 / 原图像素”；检测结果的坐标除以 k 即回到原图。"""
    W, H = image_size(src)
    sp = staff_spacing(src)
    if sp is None:
        # 原尺寸找不到谱线（多见于低清晰度小图或超大图）：换几个尺寸试找
        for target_w in (2000, 2800, 4000):
            k_try = target_w / W
            _scale_png(src, out_path, round(W * k_try), round(H * k_try))
            sp2 = staff_spacing(out_path)
            if sp2:
                sp = sp2 / k_try
                break
    if sp is None:
        return 1.0, src
    k = DETECT_SP / sp
    if abs(k - 1) < 0.06:
        return 1.0, src
    _scale_png(src, out_path, max(1, round(W * k)), max(1, round(H * k)))
    return k, out_path


def _scale_png(src, out_path, nw, nh):
    if _has_sips():
        _sips("-z", nh, nw, src, "--out", out_path)
        return
    W, H, rows = read_png_gray(src)
    write_png_gray(out_path, nw, scale_rows_gray(W, rows, nw, nh))


def rotate_rows_gray(w, h, rows, ang_deg):
    import math
    rad = math.radians(ang_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    cx, cy = w / 2.0, h / 2.0
    out = []
    for y in range(h):
        dy = y - cy
        row = bytearray(255 for _ in range(w))
        for x in range(w):
            dx = x - cx
            sx = round(cx + dx * ca + dy * sa)
            sy = round(cy - dx * sa + dy * ca)
            if 0 <= sx < w and 0 <= sy < h:
                row[x] = rows[sy][sx]
        out.append(bytes(row))
    return w, h, out


def _crop_and_resize_image(src_path, x, y, w, h, out_path, max_dim=None):
    if _has_sips():
        _sips("-c", h, w, "--cropOffset", y, x, src_path, "--out", out_path)
        if max_dim:
            _sips("-Z", max_dim, out_path)
        return
    W, H, rows = read_png_gray(src_path)
    sub = crop_rows_gray(rows, x, y, w, h)
    nw = w
    if max_dim and max(w, h) > max_dim:
        nw, sub = resize_rows_gray(w, sub, max_dim)
    write_png_gray(out_path, nw, sub)


def cmd_crop(args):
    W, H = image_size(args.image)
    k = W / (args.ref or W)
    x, y, w, h = (round(v * k) for v in (args.x, args.y, args.w, args.h))
    x, y = max(0, x), max(0, y)
    w, h = min(w, W - x), min(h, H - y)
    if w <= 0 or h <= 0:
        raise ScoreError("裁剪范围在图片之外")
    _crop_and_resize_image(args.image, x, y, w, h, args.output, args.max)
    print(f"已裁出原图像素 左{x} 上{y} 宽{w} 高{h} → {args.output}")
    return 0


def cmd_shrink(args):
    W, H = image_size(args.image)
    target_w = min(args.width, W)
    if target_w >= W:
        # 不需要缩小：原样复制（sips -Z 按长边缩放，竖版页会被错误缩小，所以不调用）
        if Path(args.image).resolve() != Path(args.output).resolve():
            shutil.copyfile(args.image, args.output)
    elif _has_sips():
        # sips -Z 限定的是长边；按宽度缩放时换算成对应的长边像素
        _sips("-Z", round(max(W, H) * target_w / W), args.image, "--out", args.output)
    else:
        _, _, rows = read_png_gray(args.image)
        if target_w < W:
            max_dim = round(max(W, H) * (target_w / W))
            nw, rows = resize_rows_gray(W, rows, max_dim)
        else:
            nw = W
        write_png_gray(args.output, nw, rows)
    print(f"已生成 {args.output}（宽 {target_w} 像素；img 坐标按此图计算）")
    return 0


# ---------------------------------------------------------------- 找六线谱（多吉他谱分行裁图）

def read_png_gray(path):
    """用标准库解 8 位 PNG（灰度、RGB、带透明、调色板），返回 宽、高、每行灰度 bytes。"""
    import struct
    import zlib
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ScoreError(f"{path} 不是 PNG 图片；请先转成 PNG（PDF 用 pdftoppm -png）")
    pos, idat, plte = 8, b"", None
    w = h = bd = ct = interlace = None
    while pos < len(data):
        ln, = struct.unpack(">I", data[pos:pos + 4])
        typ, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            w, h, bd, ct, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif typ == b"PLTE":
            plte = body
        elif typ == b"IDAT":
            idat += body
        pos += 12 + ln
    if bd != 8 or interlace:
        raise ScoreError(f"{path}：只支持 8 位、非隔行的 PNG（本图位深 {bd}）；可用 pdftoppm -gray -png 重新导出")
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ct]
    raw = zlib.decompress(idat)
    stride, prev, rows, i = w * bpp, bytearray(w * bpp), [], 0
    for _ in range(h):
        f, line = raw[i], bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        if f == 2:
            line = bytearray((a + b) & 255 for a, b in zip(line, prev))
        elif f in (1, 3, 4):
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                b = prev[x]
                if f == 1:
                    line[x] = (line[x] + a) & 255
                elif f == 3:
                    line[x] = (line[x] + (a + b) // 2) & 255
                else:
                    c = prev[x - bpp] if x >= bpp else 0
                    pp = a + b - c
                    pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
                    line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        if ct == 0:
            rows.append(bytes(line))
        elif ct == 3:
            rows.append(bytes(plte[k * 3 + 1] for k in line))
        else:
            rows.append(bytes(line[1::bpp]))  # 取绿色通道作灰度
    return w, h, rows


def write_png_gray(path, w, rows):
    import struct
    import zlib

    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xffffffff)
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    Path(path).write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, len(rows), 8, 0, 0, 0, 0))
                           + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def estimate_skew(w, h, rows, dark=160):
    """比较左右两条竖带的横向投影，求谱线倾斜角（度）；正值表示右端偏高，需顺时针转正。"""
    import math
    t01 = bytes(1 if v < dark else 0 for v in range(256))
    xa, xb, xc, xd = int(w * .12), int(w * .27), int(w * .73), int(w * .88)
    L = [r[xa:xb].translate(t01).count(1) for r in rows]
    R = [r[xc:xd].translate(t01).count(1) for r in rows]
    lim = int(w * 0.04)
    best = max(range(-lim, lim + 1), key=lambda d: sum(L[y] * R[y + d] for y in range(lim, h - lim)))
    return -math.degrees(math.atan(best / ((xc + xd) / 2 - (xa + xb) / 2)))


def cmd_deskew(args):
    import tempfile
    w, h, rows = read_png_gray(args.image)
    ang = estimate_skew(w, h, rows)
    if abs(ang) < args.min:
        write_png_gray(args.output, w, rows)
        print(f"倾斜 {ang:.2f}°，小于 {args.min}°，未旋转 → {args.output}")
        return 0
    if _has_sips():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td) / "r.png"
            _sips("-r", round(ang % 360, 3), args.image, "--out", tmp)  # sips 不接受负角度
            w2, h2, rows2 = read_png_gray(tmp)
    else:
        w2, h2, rows2 = rotate_rows_gray(w, h, rows, ang)
    fixed = []
    for r in rows2:                       # 旋转补出的黑角改成白色（谱面边距本是白的）
        b = bytearray(r)
        i = 0
        while i < w2 and b[i] == 0:
            b[i] = 255
            i += 1
        j = w2 - 1
        while j >= i and b[j] == 0:
            b[j] = 255
            j -= 1
        fixed.append(b)
    write_png_gray(args.output, w2, fixed)
    print(f"倾斜 {ang:.2f}°，已{'顺' if ang > 0 else '逆'}时针转正 → {args.output}（{w2}×{h2}；以后的坐标都按这张图计）")
    return 0


def _detect_columns(w, h, rows, dark):
    """检测谱面是单栏还是左右双栏：返回 [(x0, x1), ...]。"""
    if w <= h * 1.15:
        return [(0, w)]
    mid = w // 2
    g0, g1 = int(mid - w * 0.015), int(mid + w * 0.015)
    gw = max(1, g1 - g0)
    thin_gutter = 0
    for y in range(4, h - 4):
        r, r_up, r_dn = rows[y], rows[y - 4], rows[y + 4]
        cnt = sum(1 for x in range(g0, g1) if r[x] < dark and r_up[x] >= dark and r_dn[x] >= dark)
        if cnt > gw * 0.6:
            thin_gutter += 1
    if thin_gutter < 4:
        return [(0, mid), (mid, w)]
    return [(0, w)]


def _volta_hook_above(rows, w_full, x, top, sp, dark):
    """小节线正上方是不是房子记号（“1.”“2.”括号）的左竖钩：
    竖钩从谱线上方一段距离处的水平括号线垂直落下，括号线向右延伸。是则仍按小节线处理。"""
    y_lo = max(0, round(top - 4.0 * sp))
    y_hi = max(0, round(top - 0.8 * sp))
    run_len = max(6, round(2.0 * sp))
    for xc in range(max(0, x - 3), min(w_full - run_len - 1, x + 4)):
        for y in range(y_lo, y_hi):
            if rows[y][xc] >= dark:
                continue
            horiz = sum(1 for xx in range(xc, xc + run_len) if min(rows[y][xx], rows[min(len(rows) - 1, y + 1)][xx]) < dark)
            if horiz < 0.85 * run_len:
                continue
            down = sum(1 for yy in range(y, y_hi + 1) if min(rows[yy][max(0, xc - 1):xc + 2]) < dark)
            if down < 0.85 * (y_hi - y + 1):
                continue
            # 括号线左边应是空白（房子记号从竖钩开始），右边 2 倍线距内不应再有整段竖线
            # （和弦图底边下面也挂着几条格子竖线，形状相近，靠这两条排除）
            left = sum(1 for xx in range(max(0, xc - run_len), max(0, xc - 3)) if rows[y][xx] < dark)
            if left > 0.3 * run_len:
                continue
            hook_h = y_hi - y + 1
            full_cols = [xx for xx in range(xc + 4, xc + run_len)
                         if sum(1 for yy in range(y + 2, y_hi + 1) if rows[yy][xx] < dark) >= 0.85 * max(1, hook_h - 2)]
            clusters = sum(1 for i, xx in enumerate(full_cols) if i == 0 or xx - full_cols[i - 1] > 2)
            # 和弦图在竖钩右侧 2 倍线距内至少还有两条格子竖线；房子记号最多只有“1.”“2.”的一笔
            if clusters < 2:
                return True
    return False


def _find_staves_in_slice(w_full, h, rows, x0, x1, dark, digital):
    cw = x1 - x0
    tch = bytes(49 if v < dark else 48 for v in range(256))
    B = [int(r[x0:x1].translate(tch), 2) for r in rows]
    band = [0] * h
    thin = [0] * h
    for y in range(4, h - 4):
        b3 = B[y - 1] | B[y] | B[y + 1]
        band[y] = b3.bit_count()
        v = b3 & ~(B[y - 4] & B[y - 3]) & ~(B[y + 3] & B[y + 4])
        thin[y] = v.bit_count()
    filt = [thin[y] if band[y] > 0.45 * cw else 0 for y in range(h)]
    min_sp, max_sp = max(8, int(cw * 0.006)), max(16, int(cw * 0.022))
    best_sp = max(range(min_sp, max_sp + 1), key=lambda sp_c: sum(filt[y] * filt[y + sp_c] for y in range(h - sp_c)))

    def score_top(t, sp_c):
        ys = [round(t + k * sp_c) for k in range(6)]
        if ys[-1] >= h - 4:
            return 0
        vals = [max(filt[max(0, y - 2):y + 3]) for y in ys]
        return sum(vals) if sum(1 for v in vals if v > 0.22 * cw) >= 5 else 0

    cand_ys = [y for y in range(4, h - int(5 * best_sp) - 4) if filt[y] > 0.15 * cw]
    sp = max([best_sp + d * 0.2 for d in range(-5, 6)],
             key=lambda sp_c: sum(score_top(y, sp_c) for y in cand_ys)) if cand_ys else float(best_sp)
    scores = [score_top(y, sp) if filt[y] > 0.10 * cw else 0 for y in range(h)]
    staves = []
    y = 4
    while y < h - int(5 * sp) - 4:
        if scores[y] > 0:
            hi = min(h - 1, y + int(4.5 * sp))
            by = max(range(y, hi + 1), key=lambda k: scores[k])
            staves.append({"kind": "tab", "top": by, "bottom": round(by + 5 * sp), "sp": sp, "x_min": x0, "x_max": x1})
            y = by + int(5.2 * sp)
        else:
            y += 1

    # 第二遍：补找较短的谱线组（如末行只有 1～2 小节，谱线不到栏宽的一半）。
    # 判据：6 条线在同一段横向范围内（≥10 倍线距）都基本连贯（覆盖率 ≥70%，允许被 ×、数字切断）；
    # 和弦图格子线是一段段的短线，中间隔着大段空白，覆盖率达不到，不会被误认。
    seg_min = max(6, round(3 * sp))
    span_min = round(10 * sp)
    seg_cache = {}

    def has_seg(y):
        if y in seg_cache:
            return seg_cache[y]
        ok = False
        if 1 <= y < h - 1 and band[y] >= span_min * 0.7:
            v, n = B[y - 1] | B[y] | B[y + 1], 0
            while v and n < seg_min:
                v &= v << 1
                n += 1
            ok = n >= seg_min
        seg_cache[y] = ok
        return ok

    def line_extent(y):
        """返回该行（上下合并 1 像素）由不短于 1 倍线距的暗段组成的 [左, 右] 范围与暗点标记。"""
        r = [min(rows[y - 1][x], rows[y][x], rows[y + 1][x]) < dark for x in range(x0, x1)]
        runs, start = [], None
        for i, d in enumerate(r + [False]):
            if d and start is None:
                start = i
            elif not d and start is not None:
                if i - start >= sp:
                    runs.append((start, i))
                start = None
        if not runs:
            return None
        return runs[0][0], runs[-1][1], r

    def short_staff_at(t):
        lines = []
        for k in range(6):
            cands = [round(t + k * sp) + d for d in (-2, -1, 0, 1, 2)]
            cands = [yy for yy in cands if has_seg(yy)]
            if not cands:
                return False
            best = max(cands, key=lambda yy: band[yy])
            ext = line_extent(best)
            if not ext:
                return False
            lines.append(ext)
        L = max(e[0] for e in lines)
        R = min(e[1] for e in lines)
        if R - L < span_min:
            return False
        return all(sum(e[2][L:R]) >= 0.7 * (R - L) for e in lines)

    def covered(y):
        return any(st["top"] - 2 * sp <= y <= st["bottom"] + 2 * sp for st in staves)

    extra = []
    y = 4
    while y < h - int(5 * sp) - 4:
        if not covered(y) and has_seg(y) and short_staff_at(y):
            extra.append({"kind": "tab", "top": y, "bottom": round(y + 5 * sp), "sp": sp, "x_min": x0, "x_max": x1})
            y += int(5.2 * sp)
            continue
        y += 1
    short_ids = {id(st) for st in extra}  # 短谱线组：两端也按小节线补齐
    if extra:
        staves = sorted(staves + extra, key=lambda s: s["top"])

    for st in staves:
        top, bot = st["top"], st["bottom"]
        sp_cur = st["sp"]
        # 房子记号只画在一行最上面那组谱线的上方；紧贴在另一组谱线下方的（双吉他的吉他 II），
        # 上方是吉他 I 的符杠和符干，不能当房子记号放行
        top_of_system = not any(0 < top - o["bottom"] < 10 * sp_cur for o in staves if o is not st)
        n_lines = 6 if st["kind"] == "tab" else 5
        ys = [min(h - 2, max(1, round(top + k * sp_cur))) for k in range(n_lines)]
        xs = [x for x in range(x0 + 1, x1 - 1)
              if sum(1 for y in ys if min(rows[y - 1][x], rows[y][x], rows[y + 1][x]) < dark) >= n_lines - 2]
        if not xs:
            st["barlines"] = []
            continue
        x_left, x_right = xs[0], xs[-1]
        st["staff_x_left"] = x_left
        st["staff_x_right"] = x_right
        span_h = bot - top + 1
        cands = []
        for x in range(max(x0 + 1, x_left - 4), min(x1 - 1, x_right + 5)):
            cov = sum(1 for y in range(top, bot + 1) if min(rows[y][x - 1], rows[y][x], rows[y][x + 1]) < dark)
            if cov < 0.85 * span_h:
                continue
            if x_left + int(1.8 * sp_cur) < x < x_right - int(1.8 * sp_cur):
                y_b0, y_b1 = min(h - 1, round(bot + 0.2 * sp_cur)), min(h - 1, round(bot + 1.35 * sp_cur))
                below_dark = sum(1 for y in range(y_b0, y_b1 + 1) if min(rows[y][x - 1], rows[y][x], rows[y][x + 1]) < dark)
                if below_dark >= 0.30 * max(1, y_b1 - y_b0 + 1):
                    continue
                y_a0, y_a1 = max(0, round(top - 0.45 * sp_cur)), max(0, top - 3)
                above_dark = sum(1 for y in range(y_a0, y_a1 + 1) if min(rows[y][max(0, x - 2):min(w_full, x + 3)]) < dark)
                if above_dark >= 0.35 * max(1, y_a1 - y_a0 + 1) and not (
                        top_of_system and _volta_hook_above(rows, w_full, x, top, sp_cur, dark)):
                    continue
            else:
                # 谱线两端仍排除越界竖线（test_staves 中延伸到谱线外的非小节线）
                yb_chk = min(h - 1, round(bot + 0.6 * sp_cur))
                if min(rows[yb_chk][max(0, x - 1):min(w_full, x + 2)]) < dark:
                    continue
            cands.append(x)
        groups = []
        for x in cands:
            if groups and x - groups[-1][-1] <= max(4, round(0.85 * sp_cur)):
                groups[-1].append(x)
            else:
                groups.append([x])
        bars = [round(sum(g) / len(g)) for g in groups]
        if bars and (len(xs) > cw * 0.4 or id(st) in short_ids):
            if abs(bars[0] - x_left) > 1.5 * sp_cur:
                bars.insert(0, x_left)
            if abs(bars[-1] - x_right) > 1.5 * sp_cur:
                bars.append(x_right)
        cleaned = []
        for bx in bars:
            if not cleaned:
                cleaned.append(bx)
            elif bx - cleaned[-1] < 3.2 * sp_cur:
                if bx == bars[-1]:
                    cleaned[-1] = bx
                continue
            else:
                cleaned.append(bx)
        st["barlines"] = cleaned

    systems = []
    for st in staves:
        if systems:
            a = systems[-1][-1]
            gap_h = st["top"] - a["bottom"]
            sp_cur = st["sp"]
            if gap_h < sp_cur * 4.5:
                systems[-1].append(st)
                continue
            if gap_h < sp_cur * 9.5:
                need = 0.85 * (gap_h + 1)
                lx = st.get("staff_x_left", x0 + int(cw * 0.08))
                c_lo, c_hi = max(x0, lx - 12), min(x1, lx + 15)
                has_left_conn = any(
                    sum(1 for y in range(a["bottom"], st["top"] + 1)
                        if min(rows[y][max(x0, x - 1):min(x1, x + 2)]) < dark) >= need
                    for x in range(c_lo, c_hi)
                )
                if has_left_conn:
                    systems[-1].append(st)
                    continue
        systems.append([st])

    for sysm in systems:
        if len(sysm) > 1:
            all_x = sorted(bx for s in sysm for bx in s["barlines"])
            merged = []
            for bx in all_x:
                if merged and bx - merged[-1][-1] <= 18:
                    merged[-1].append(bx)
                else:
                    merged.append([bx])
            sp_u = sysm[0]["sp"]
            u_bars = [round(sum(g) / len(g)) for g in merged]
            cleaned_u = []
            for bx in u_bars:
                if not cleaned_u or bx - cleaned_u[-1] >= 3.2 * sp_u:
                    cleaned_u.append(bx)
            for s in sysm:
                s["barlines"] = list(cleaned_u)
    return systems


def find_staves(path, dark=None, keep_meta=False):
    """找出图上的六线谱组（及五线谱组）、它们组成的“行”和各组的小节线。支持单栏与左右双栏排版。"""
    w, h, rows = read_png_gray(path)
    if dark is None:
        tb = bytes(1 if v < 100 else 0 for v in range(256))
        tg = bytes(1 if 100 <= v <= 230 else 0 for v in range(256))
        black = sum(r.translate(tb).count(1) for r in rows)
        gray = sum(r.translate(tg).count(1) for r in rows)
        dark = 215 if gray > black else 160
    digital = dark > 200
    cols = _detect_columns(w, h, rows, dark)
    all_systems = []
    for ci, (x0, x1) in enumerate(cols):
        sys_col = _find_staves_in_slice(w, h, rows, x0, x1, dark, digital)
        for sysm in sys_col:
            for st in sysm:
                st["col"] = ci
                if not keep_meta:
                    st.pop("sp", None)
                    st.pop("col", None)
                    st.pop("x_min", None)
                    st.pop("x_max", None)
                    st.pop("staff_x_left", None)
                    st.pop("staff_x_right", None)
            all_systems.append(sysm)
    return w, h, all_systems


def detect_all_bars(w, h, rows, systems, page=0, start_n=1):
    """根据 find_staves(keep_meta=True) 的结果推算全页所有小节的序号与 img.box。"""
    by_col = {}
    for sysm in systems:
        col = sysm[0].get("col", 0)
        by_col.setdefault(col, []).append(sysm)
    bars_out = []
    bar_n = start_n
    for col in sorted(by_col.keys()):
        col_sys = by_col[col]
        for si, sysm in enumerate(col_sys):
            top_st, bot_st = sysm[0], sysm[-1]
            sp = top_st.get("sp") or (top_st["bottom"] - top_st["top"]) / 5.0
            y0 = max(0, int(round(top_st["top"] - 6.1 * sp)))
            if si > 0:
                prev_bot = col_sys[si - 1][-1]["bottom"]
                y0 = max(y0, int(round(prev_bot + 2.2 * sp)))
            y1 = min(h, int(round(bot_st["bottom"] + 12.8 * sp)))
            if si + 1 < len(col_sys):
                next_top = col_sys[si + 1][0]["top"]
                y1 = min(y1, max(int(round(bot_st["bottom"] + 2.5 * sp)), int(round(next_top - 5.1 * sp))))
            bl = list(top_st["barlines"])
            if len(bl) >= 3 and (bl[1] - bl[0]) < sp * 6.5:
                x_mid = (bl[0] + bl[1]) // 2
                ys_line = [round(top_st["top"] + k * sp) for k in range(6)]
                non_line_dark = sum(
                    1 for y in range(top_st["top"] - 2, top_st["bottom"] + 3)
                    if all(abs(y - yl) > 2 for yl in ys_line)
                    for x in range(max(0, x_mid - 12), min(w, x_mid + 13))
                    if rows[y][x] < 160
                )
                if non_line_dark > 20:
                    bl.pop(0)
            for bi in range(len(bl) - 1):
                bx0, bx1 = bl[bi], bl[bi + 1]
                bars_out.append({
                    "n": bar_n,
                    "page": page,
                    "col": col,
                    "sys_idx": si,
                    "bar_in_sys": bi,
                    "x_left": bx0,
                    "x_right": bx1,
                    "box": [int(bx0), int(y0), int(bx1 - bx0), int(y1 - y0)],
                    "sysm": sysm,
                })
                bar_n += 1
    return bars_out


FONT_5X7 = {
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
    "#": ["01010", "01010", "11111", "01010", "11111", "01010", "01010"],
}


def draw_label(buf, x, y, text, scale=2, fg=0, bg=255, pad=2):
    """在灰度行数组 buf (list of bytearray) 上画带底色框的清晰文字。"""
    h = len(buf)
    w = len(buf[0]) if h else 0
    tw = len(text) * (5 * scale + scale) - scale
    th = 7 * scale
    for py in range(max(0, y - pad), min(h, y + th + pad)):
        row = buf[py]
        for px in range(max(0, x - pad), min(w, x + tw + pad)):
            row[px] = bg
    cx = x
    for ch in text:
        glyph = FONT_5X7.get(ch)
        if glyph:
            for gy, grow in enumerate(glyph):
                for gx, bit in enumerate(grow):
                    if bit == "1":
                        for dy in range(scale):
                            for dx in range(scale):
                                py, px = y + gy * scale + dy, cx + gx * scale + dx
                                if 0 <= py < h and 0 <= px < w:
                                    buf[py][px] = fg
        cx += 6 * scale


def _find_exact_strings(rows, x0, x1, top_est, sp_est):
    h = len(rows)
    ys = []
    for k in range(6):
        y_est = round(top_est + k * sp_est)
        lo, hi = max(2, y_est - 6), min(h - 2, y_est + 6)
        best_y = min(range(lo, hi + 1),
                     key=lambda y: sum(rows[y - 1][x] + rows[y][x] + rows[y + 1][x] for x in range(x0, x1)))
        ys.append(best_y)
    return ys


def extract_bar_tab_tokens(rows, st, x_left, x_right, has_clef=False, dark=180, bar_len=Fraction(1), beat_len=Fraction(1, 4), flags=None):
    """基于像素几何提取小节内六线谱的节奏、弦号、×指型拨弦、扫弦与延音线，生成简写初稿。
    bar_len 为小节长度（全音符=1），beat_len 为一拍长度；flags 收集“时值是推算出来的”等提醒。"""
    h = len(rows)
    w = len(rows[0]) if h else 0
    top_est = st["top"]
    sp_est = st.get("sp") or (st["bottom"] - st["top"]) / 5.0
    x0 = max(0, x_left + (round(3.0 * sp_est) if has_clef else 0))
    x1 = min(w - 1, x_right)
    if x1 - x0 < round(2.0 * sp_est):
        return _whole_rest(bar_len)

    ys = _find_exact_strings(rows, max(0, x_left), x1, top_est, sp_est)
    sp = (ys[5] - ys[0]) / 5.0 if ys[5] > ys[0] else sp_est
    y6 = ys[5]

    yb0 = min(h - 1, round(y6 + 0.60 * sp))
    yb1 = min(h - 1, round(y6 + 1.50 * sp))
    span_b = max(1, yb1 - yb0 + 1)
    raw_stems = [x for x in range(x0 + 10, x1 - 8)
                 if sum(1 for y in range(yb0, yb1 + 1) if rows[y][x] < dark) >= 0.75 * span_b]
    groups = []
    for x in raw_stems:
        if groups and x - groups[-1][-1] <= 4:
            groups[-1].append(x)
        else:
            groups.append([x])
    stems = [round(sum(g) / len(g)) for g in groups if len(g) <= 6]
    dedup = []
    for x in stems:
        if dedup and x - dedup[-1] < 0.55 * sp:
            continue
        dedup.append(x)
    stems = dedup
    if not stems:
        return _whole_rest(bar_len)

    dx0, dx1 = max(3, round(0.14 * sp)), max(6, round(0.42 * sp))
    dy0, dy1 = max(4, round(0.20 * sp)), max(7, round(0.42 * sp))

    def count_beams_at(px):
        if not (x0 + 4 <= px <= x1 - 4):
            return 0
        runs, in_run = 0, False
        for y in range(min(h - 1, round(y6 + 0.65 * sp)), min(h - 1, round(y6 + 1.90 * sp)) + 1):
            if rows[y][px] < dark:
                if not in_run:
                    runs += 1
                    in_run = True
            else:
                in_run = False
        return runs

    raw_evs = []
    for i, sx in enumerate(stems):
        active = []
        for s_idx in range(5, -1, -1):
            s_num = s_idx + 1
            ys_c = ys[s_idx]
            ul = sum(1 for dy in range(-dy1, -dy0 + 1) for dx in range(-dx1, -dx0 + 1)
                     if 0 <= ys_c + dy < h and 0 <= sx + dx < w and rows[ys_c + dy][sx + dx] < dark)
            ur = sum(1 for dy in range(-dy1, -dy0 + 1) for dx in range(dx0, dx1 + 1)
                     if 0 <= ys_c + dy < h and 0 <= sx + dx < w and rows[ys_c + dy][sx + dx] < dark)
            dl = sum(1 for dy in range(dy0, dy1 + 1) for dx in range(-dx1, -dx0 + 1)
                     if 0 <= ys_c + dy < h and 0 <= sx + dx < w and rows[ys_c + dy][sx + dx] < dark)
            dr = sum(1 for dy in range(dy0, dy1 + 1) for dx in range(dx0, dx1 + 1)
                     if 0 <= ys_c + dy < h and 0 <= sx + dx < w and rows[ys_c + dy][sx + dx] < dark)
            if ul >= 1 and ur >= 1 and dl >= 1 and dr >= 1 and (ul + ur) >= 3 and (dl + dr) >= 3 and (ul + ur + dl + dr) >= 8:
                active.append(s_num)

        c_up0 = sum(1 for dy in range(-dy1, -dy0 + 1) for dx in range(-3, 4)
                    if 0 <= ys[0] + dy < h and 0 <= sx + dx < w and rows[ys[0] + dy][sx + dx] < dark)
        c_dn0 = sum(1 for dy in range(dy0, dy1 + 1) for dx in range(-3, 4)
                    if 0 <= ys[0] + dy < h and 0 <= sx + dx < w and rows[ys[0] + dy][sx + dx] < dark)
        is_strum = False
        if not active and c_up0 <= 2 and c_dn0 >= 20:
            is_strum = True
        else:
            min_act = min(active) if active else 7
            for s_idx in range(min_act - 1):
                yc = ys[s_idx]
                c_up = sum(1 for dy in range(-dy1, -dy0 + 1) for dx in range(-3, 4)
                           if 0 <= yc + dy < h and 0 <= sx + dx < w and rows[yc + dy][sx + dx] < dark)
                c_dn = sum(1 for dy in range(dy0, dy1 + 1) for dx in range(-3, 4)
                           if 0 <= yc + dy < h and 0 <= sx + dx < w and rows[yc + dy][sx + dx] < dark)
                if c_up >= 14 and c_dn >= 14:
                    active.append(s_idx + 1)
                    break

        is_shape = False
        if active and not is_strum:
            top_s = min(active) - 1
            yc = ys[top_s]
            notch = sum(1 for dy in list(range(-8, -3)) + list(range(4, 9)) for dx in range(-2, 3)
                        if 0 <= yc + dy < h and 0 <= sx + dx < w and rows[yc + dy][sx + dx] < dark)
            cross = sum(1 for dy in (-3, -2, 2, 3) for dx in (-1, 0, 1)
                        if 0 <= yc + dy < h and 0 <= sx + dx < w and rows[yc + dy][sx + dx] < dark)
            is_shape = (notch <= 9 and cross >= 4)

        tie_in = False
        if i > 0 and is_shape and active and active == raw_evs[i - 1]["active"] and (sx - raw_evs[i - 1]["x"]) < 2.2 * sp:
            mx = (sx + raw_evs[i - 1]["x"]) // 2
            top_s = min(active) - 1
            yc = ys[top_s]
            for y in range(max(2, ys[0] - round(0.55 * sp)), yc - 2):
                if any(abs(y - ys[k]) <= 1 for k in range(6)):
                    continue
                if rows[y][mx] < dark:
                    tie_in = True
                    break

        bl = count_beams_at(sx - round(0.32 * sp)) if i > 0 else 0
        br = count_beams_at(sx + round(0.32 * sp)) if i + 1 < len(stems) else 0
        beams = max(bl, br)
        d = {0: Fraction(1, 4), 1: Fraction(1, 8), 2: Fraction(1, 16), 3: Fraction(1, 32)}.get(beams, Fraction(1, 16))
        raw_evs.append({"x": sx, "dur": d, "active": active, "is_shape": is_shape, "strum": is_strum, "tie": tie_in})

    # 若小节总时值不足（存在附点、二分音符或末尾休止符），自动按间距补偿或补休止符；补出来的时值要人工核对
    total = sum(e["dur"] for e in raw_evs)
    if flags is not None and total != bar_len:
        flags.append(f"符干符杠读出的时值合计 {total}，与小节长度 {bar_len} 不符，已按音符间距推算补足或截取，须对照原图核对时值")
    if total > bar_len:
        # 多读了音（污点、文字被当成符干）：保留前面的音，最后一个音截短到刚好填满
        acc, keep = Fraction(0), []
        for e in raw_evs:
            if acc >= bar_len:
                break
            e = dict(e)
            e["dur"] = min(e["dur"], bar_len - acc)
            keep.append(e)
            acc += e["dur"]
        raw_evs = keep
        total = acc
    if total < bar_len and len(raw_evs) < 16:
        # 若只有 1 个全小节扫弦/琶音
        if len(raw_evs) == 1:
            raw_evs[0]["dur"] = bar_len
        elif bar_len == Fraction(1, 1) and total == Fraction(3, 4) and len(raw_evs) >= 3:
            # 常见情形：第 3 拍为四分音符，第 4 拍为四分休止符（如前奏句尾）
            raw_evs.append({"x": x1, "dur": Fraction(1, 4), "active": [], "is_shape": False, "strum": False, "tie": False, "rest": True})
        else:
            gaps = [((raw_evs[i + 1]["x"] if i + 1 < len(raw_evs) else x1) - e["x"]) for i, e in enumerate(raw_evs)]
            while total < bar_len:
                rem = bar_len - total
                cands = [i for i, e in enumerate(raw_evs) if e["dur"] >= Fraction(1, 8)] or list(range(len(raw_evs)))
                best_i = max(cands, key=lambda i: gaps[i])
                add = min(rem, raw_evs[best_i]["dur"])
                if add <= 0:
                    break
                raw_evs[best_i]["dur"] += add
                gaps[best_i] *= 0.55
                total = sum(e["dur"] for e in raw_evs)

    dur_rev = {Fraction(int(v.split("/")[0]), int(v.split("/")[1]) if "/" in v else 1): k
               for k, v in DUR_SHORTHAND.items()}
    beats = []
    cur_beat = []
    acc = Fraction(0)
    for e in raw_evs:
        d = e["dur"]
        d_s = dur_rev.get(d, f"{d.numerator}/{d.denominator}")
        pfx = "~" if e.get("tie") else ""
        if e.get("rest"):
            tok = f"{d_s}:0"
        elif e["strum"]:
            tok = f"{pfx}{d_s}:v"
        elif not e["active"]:
            tok = f"{pfx}{d_s}:x?"
        elif e["is_shape"]:
            s_str = "".join(str(s) for s in sorted(e["active"], reverse=True))
            tok = f"{pfx}{d_s}:x{s_str}"
        else:
            parts = [f"{s}f?" for s in sorted(e["active"])]
            tok = f"{pfx}{d_s}:{'+'.join(parts)}"
        cur_beat.append(tok)
        acc += d
        if acc >= beat_len:
            beats.append(" ".join(cur_beat))
            cur_beat = []
            acc = Fraction(0)
    if cur_beat:
        beats.append(" ".join(cur_beat))
    return " | ".join(beats)


def _whole_rest(bar_len):
    """整小节休止的简写，如 4/4 为 '1:0'，2/4 为 '2:0'，3/4 为 '2.:0'。"""
    names = {Fraction(1): "1", Fraction(1, 2): "2", Fraction(3, 4): "2.", Fraction(3, 8): "4.", Fraction(1, 4): "4"}
    d = names.get(bar_len, f"{bar_len.numerator}/{bar_len.denominator}")
    return f"{d}:0"


def bar_has_melody_ink(rows, st, box):
    """检测六线谱下方是否有简谱或歌词墨迹（前奏/间奏/尾奏无简谱歌词时返回 False）。"""
    h = len(rows)
    w = len(rows[0]) if h else 0
    bx, by, bw, bh = box
    sp = st.get("sp") or (st["bottom"] - st["top"]) / 5.0
    y0 = min(h, int(round(st["bottom"] + 2.30 * sp)))
    y1 = min(h, by + bh - int(round(0.30 * sp)))
    x0 = max(0, bx + int(round(1.0 * sp)))
    x1 = min(w, bx + bw - int(round(0.8 * sp)))
    if y1 <= y0 + 10 or x1 <= x0 + 10:
        return False
    dark = sum(sum(1 for v in rows[y][x0:x1] if v < 170) for y in range(y0, y1))
    area = max(1, (y1 - y0) * (x1 - x0))
    return (dark / area) > 0.006


def cmd_prep(args):
    """一键预处理原谱图片：
    1. 生成供嵌入播放器的 *_4000.png；
    2. 自动检测单栏/双栏谱线组与全部小节框 img.box；
    3. 导出带 [#小节号] 与 1-6 弦号标注的分行高清裁图（crops/header_chords.png, crops/row_XX.png）；
    4. 基于像素提取每个小节的六线谱节奏、弦号、×指型、扫弦与延音线，把纯×重复伴奏小节提炼为 patterns (@p1)，
       生成可立即编辑的 draft.score.json 与 prep_report.txt。
    """
    from collections import Counter
    ts = parse_time(args.time)
    if not ts:
        raise ScoreError(f"--time 拍号写法不对：{args.time!r}，应写成 4/4、3/4、2/4、6/8 这样")
    bar_len, beat_len = Fraction(ts[0], ts[1]), Fraction(1, ts[1])
    out_dir = Path(args.output)
    crops_dir = out_dir / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)

    shrunk_paths = []
    all_bars = []
    bar_n = 1
    row_idx = 1
    report_lines = []
    page_warnings = []

    for pi, img_in in enumerate(args.images):
        src = Path(img_in)
        if not src.exists():
            raise ScoreError(f"找不到原谱图片：{img_in}")
        stem = src.stem
        if not stem.endswith("_4000"):
            shrunk = out_dir / f"{stem}_4000.png"
        else:
            shrunk = out_dir / src.name
        if args.deskew:
            dk_ns = argparse.Namespace(image=str(src), output=str(shrunk), min=0.1)
            cmd_deskew(dk_ns)
            W, H = image_size(shrunk)
            if W > args.width:
                sh_ns = argparse.Namespace(image=str(shrunk), output=str(shrunk), width=args.width)
                cmd_shrink(sh_ns)
        else:
            if src.resolve() == shrunk.resolve():
                pass
            else:
                sh_ns = argparse.Namespace(image=str(src), output=str(shrunk), width=args.width)
                cmd_shrink(sh_ns)
        shrunk_paths.append(shrunk)

        # 在“检测图”上找谱线、小节和音符：先按线距缩放到最稳的尺寸，结果再换算回缩小图坐标
        work_dir = out_dir / ".detect"
        work_dir.mkdir(exist_ok=True)
        k_det, det_path = make_detect_image(shrunk, work_dir / f"{shrunk.stem}_detect.png")
        w, h, rows = read_png_gray(det_path)
        _, _, systems = find_staves(det_path, keep_meta=True)
        page_bars = detect_all_bars(w, h, rows, systems, page=pi, start_n=bar_n)
        for b in page_bars:
            b["box_out"] = [round(v / k_det) for v in b["box"]]
        if not page_bars:
            page_warnings.append(f"⚠ 第{pi + 1}页（{src.name}）没有找到六线谱小节。请确认图片是六线谱页、没有严重倾斜"
                                 f"（倾斜的先运行 deskew），否则这一页改用 crop 手工裁图读谱、手工填写 img.box。")
        bar_n += len(page_bars)

        # 第 1 页顶部裁出标题、调号、速度与和弦图区域 header_chords.png
        if pi == 0 and systems:
            min_top = min(s[0]["top"] for s in systems)
            sp0 = systems[0][0].get("sp", 22.0)
            hy1 = min(h, max(int(round(min_top + 1.5 * sp0)), int(h * 0.22)))
            # 若是双栏且左栏顶部有和弦图、右栏第一行较高，取左栏第一行上方
            col0_sys = [s for s in systems if s[0].get("col", 0) == 0]
            if col0_sys:
                hy1 = min(h, int(round(col0_sys[0][0]["top"] - 0.5 * sp0)))
            if hy1 > 60:
                h_crop = crop_rows_gray(rows, 0, 0, w, hy1)
                write_png_gray(crops_dir / "header_chords.png", w, h_crop)

        # 按栏、按行导出带标注的 row_XX.png，并提取每小节六线谱简写
        by_col_sys = {}
        for b in page_bars:
            key = (b["col"], b["sys_idx"])
            by_col_sys.setdefault(key, []).append(b)

        for (col, si), sbars in sorted(by_col_sys.items()):
            sysm = sbars[0]["sysm"]
            x_min = sysm[0].get("x_min", 0)
            x_max = sysm[0].get("x_max", w)
            ry0 = max(0, min(b["box"][1] for b in sbars) - 12)
            ry1 = min(h, max(b["box"][1] + b["box"][3] for b in sbars) + 12)
            rw = x_max - x_min
            pad_top = 26
            ruler = [bytearray([242] * rw) for _ in range(pad_top - 1)] + [bytearray([180] * rw)]
            buf = ruler + [bytearray(r[x_min:x_max]) for r in rows[ry0:ry1]]

            for b in sbars:
                bn = b["n"]
                bx_rel = max(0, min(rw - 1, b["x_left"] - x_min))
                # 在顶部专用标尺栏标注 [#n] 与小节分界短竖线，不遮挡任何和弦名或谱面
                for py in range(pad_top):
                    buf[py][bx_rel] = 60
                draw_label(buf, max(2, bx_rel + 5), 5, f"#{bn}", scale=2, fg=255, bg=30, pad=2)
                # 在每组六线谱左端标注 1..6 弦号
                for st in sysm:
                    sp = st.get("sp") or (st["bottom"] - st["top"]) / 5.0
                    for k in range(6):
                        yk_rel = pad_top + round(st["top"] + k * sp) - ry0
                        draw_label(buf, max(1, bx_rel - 10), yk_rel - 4, str(k + 1), scale=1, fg=0, bg=255, pad=1)
                # 像素级提取本小节吉他谱简写
                b["flags"] = []
                b["g_tokens"] = [extract_bar_tab_tokens(rows, st, b["x_left"], b["x_right"], has_clef=(b["bar_in_sys"] == 0 and abs(b["x_left"] - st.get("staff_x_left", b["x_left"])) < 35),
                                                        bar_len=bar_len, beat_len=beat_len, flags=b["flags"]) for st in sysm]
                b["has_vox"] = bar_has_melody_ink(rows, sysm[-1], b["box"])
                b["row_crop"] = f"crops/row_{row_idx:02d}.png"

            r_path = crops_dir / f"row_{row_idx:02d}.png"
            write_png_gray(r_path, rw, buf)
            if len(sysm) > 1:
                cuts = [pad_top] + [pad_top + ((a["bottom"] + b["top"]) // 2) - ry0 for a, b in zip(sysm, sysm[1:])] + [len(buf)]
                for gi in range(len(sysm)):
                    cy0, cy1 = max(pad_top, cuts[gi]), min(len(buf), cuts[gi + 1])
                    if cy1 > cy0:
                        g_buf = [bytearray(r) for r in buf[:pad_top]] + buf[cy0:cy1]
                        write_png_gray(crops_dir / f"row_{row_idx:02d}_g{gi + 1}.png", rw, g_buf)
            n_first, n_last = sbars[0]["n"], sbars[-1]["n"]
            report_lines.append(
                f"  row_{row_idx:02d}.png（第{pi + 1}页 第{col + 1}栏 第{si + 1}行）："
                f"第 {n_first}–{n_last} 小节（共 {len(sbars)} 小节，{len(sysm)} 组六线谱）"
            )
            row_idx += 1
        all_bars.extend(page_bars)

    # 检测吉他声部数量（单吉他还是双吉他）
    max_guitars = max((len(b["sysm"]) for b in all_bars), default=1)
    if args.expect:
        max_guitars = args.expect
    parts = []
    if max_guitars == 1:
        parts.append({"id": "g1", "name": "吉他", "kind": "guitar"})
    else:
        for gi in range(max_guitars):
            parts.append({"id": f"g{gi + 1}", "name": f"吉他 {gi + 1}", "kind": "guitar"})
    if not args.no_vox:
        parts.append({"id": "vox", "name": "唱（简谱）", "kind": "melody"})

    # 仅将不含 '?' 的纯指型/扫弦重复小节自动归并为 @p1, @p2...，含 f? 的小节保留在原位强制核对数字
    patterns = {}
    pat_rev = {}
    if max_guitars == 1:
        counts = Counter(b["g_tokens"][0] for b in all_bars if b["g_tokens"] and not b["flags"]
                         and "?" not in b["g_tokens"][0] and b["g_tokens"][0] != _whole_rest(bar_len))
        p_idx = 1
        for g_str, cnt in counts.most_common():
            if cnt >= 2:
                pname = f"p{p_idx}"
                patterns[pname] = g_str
                pat_rev[g_str] = f"@{pname}"
                p_idx += 1

    bars_json = []
    dur_doubt_bars = []
    draft_issues = []
    need_fret_bars = []
    need_vox_bars = []
    for i, b in enumerate(all_bars):
        bn = b["n"]
        voices = {}
        for gi in range(max_guitars):
            pid = f"g{gi + 1}"
            g_str = b["g_tokens"][gi] if gi < len(b["g_tokens"]) else _whole_rest(bar_len)
            if gi == 0 and g_str in pat_rev:
                voices[pid] = pat_rev[g_str]
            else:
                voices[pid] = g_str
            if "?" in g_str and (bn, b["row_crop"]) not in need_fret_bars:
                need_fret_bars.append((bn, b["row_crop"]))
        if not args.no_vox:
            if b["has_vox"]:
                voices["vox"] = "TODO_VOX"
                need_vox_bars.append((bn, b["row_crop"]))
            else:
                voices["vox"] = _whole_rest(bar_len)
        if b["flags"]:
            dur_doubt_bars.append(bn)
            draft_issues.append({"id": f"prep-{bn}", "bar": bn, "level": "key", "status": "open",
                                 "desc": "预处理自动读谱：" + "；".join(dict.fromkeys(b["flags"]))})
        bar_obj = {
            "n": bn,
            "status": "doubt" if b["flags"] else "draft",
            "img": {"page": b["page"], "box": b["box_out"]},
            "chords": "1:?" if i == 0 else "",
            "voices": voices,
        }
        if i == 0:
            bar_obj["time"] = f"{ts[0]}/{ts[1]}"
        bars_json.append(bar_obj)

    draft = {
        "format": "guitar-score",
        "version": FORMAT_VERSION,
        "meta": {
            "title": "待填曲名",
            "subtitle": "",
            "artist": "",
            "transcriber": "逐小节识谱转录",
            "kind": "transcription",
        },
        "tuning": dict(STD_TUNING),
        "capo": 0,
        "key": "C",
        "tempo": [{"bar": 1, "bpm": 80}],
        "parts": parts,
        "sections": [{"name": "全曲", "from": 1, "to": len(bars_json)}],
        "shapes": {},
        "patterns": patterns,
        "playOrder": None,  # 留空：按 repeatStart / repeatEnd / ending 自动展开；只有 D.S.、Coda 才手写
        "bars": bars_json,
        "assumptions": [],
        "issues": draft_issues,
        "edits": [],
    }
    if not bars_json:
        raise ScoreError("预处理没有找到任何六线谱小节，没有生成 draft.score.json。\n" + "\n".join(page_warnings)
                         + "\n可以先运行 deskew 扶正，或改用 crop 手工裁图读谱（见 references/transcription.md 第1节）。")
    draft_path = out_dir / "draft.score.json"
    draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = [
        *page_warnings,
        f"预处理完成：共检测到 {len(bars_json)} 个小节（拍号按 {ts[0]}/{ts[1]}），已生成 {draft_path}",
        "⚠ 小节数是按谱面印出的小节线数的；原谱若有重复排版的行、或小节线漏检/多检，要对照原图删改并重排小节号。",
        f"缩小图：{', '.join(str(p) for p in shrunk_paths)}",
        "分行标注裁图（每小节左上角已标 [#小节号]，每组六线谱左端已标 1–6 弦号）：",
        *report_lines,
        f"自动提炼纯指型重复音型（patterns）：{len(patterns)} 个（已自动填入对应小节的 @p1、@p2...）",
        f"需对照裁图把 'f?' 改成品位数字的小节（共 {len(need_fret_bars)} 小节）："
        + (", ".join(f"第{bn}小节({rc})" for bn, rc in need_fret_bars) if need_fret_bars else "无"),
        f"六线谱时值是推算出来的、已标 doubt 并写入 issues 的小节（共 {len(dur_doubt_bars)} 小节）："
        + (", ".join(f"第{n}小节" for n in dur_doubt_bars) if dur_doubt_bars else "无"),
        f"需对照裁图填入简谱与歌词（TODO_VOX）的小节（共 {len(need_vox_bars)} 小节）："
        + (", ".join(f"第{bn}小节" for bn, _ in need_vox_bars) if need_vox_bars else "无"),
        "下一步：",
        "  1. 查看 crops/header_chords.png，填好 meta、key、capo、tempo 及 shapes（可用 6 位简写如 'G': '320003'）；",
        "  2. 依次查看 crops/row_XX.png，填入每小节的 chords（如 '1:G 3:D/F#'，不换和弦留空 ''），把含 '?' 的品位改成实际数字，把 TODO_VOX 改成简谱简写；",
        "  3. 运行 python3 scripts/gsh.py check draft.score.json 校验（如有未填完的 '?' 或拍数不对会精确报错），通过后运行 build 生成 HTML。",
    ]
    rep_txt = "\n".join(summary) + "\n"
    (out_dir / "prep_report.txt").write_text(rep_txt, encoding="utf-8")
    print(rep_txt, end="")
    return 0


def cmd_staves(args):
    out_all = []
    for pi, img in enumerate(args.images):
        w, h, systems = find_staves(img)
        out_all.append({"page": pi, "image": img, "width": w, "height": h, "systems": systems})
        print(f"第{pi + 1}页（{img}）：{len(systems)} 行")
        for si, sysm in enumerate(systems):
            desc = "，".join(f"{'六线谱' if s['kind'] == 'tab' else '五线谱'} y{s['top']}–{s['bottom']}"
                            f"（小节线 {len(s['barlines'])} 条）" for s in sysm)
            flag = "" if not args.expect or len(sysm) == args.expect else f"　⚠ 应有 {args.expect} 组，请人工核对"
            print(f"  第{si + 1}行：{len(sysm)} 组 — {desc}{flag}")
        if args.crop:
            Path(args.crop).mkdir(parents=True, exist_ok=True)
            for si, sysm in enumerate(systems):
                ht = sysm[0]["bottom"] - sysm[0]["top"]
                top = (systems[si - 1][-1]["bottom"] + sysm[0]["top"]) // 2 if si else max(0, sysm[0]["top"] - round(2.2 * ht))
                bot = (sysm[-1]["bottom"] + systems[si + 1][0]["top"]) // 2 if si + 1 < len(systems) else min(h, sysm[-1]["bottom"] + round(2.5 * ht))
                cuts = [top] + [(a["bottom"] + b["top"]) // 2 for a, b in zip(sysm, sysm[1:])] + [bot]
                stem = f"p{pi + 1}_r{si + 1}"
                pieces = [("all", top, bot)] + [(f"g{k + 1}", cuts[k], cuts[k + 1]) for k in range(len(sysm))]
                for name, y0, y1 in pieces:
                    o = Path(args.crop) / f"{stem}_{name}.png"
                    _crop_and_resize_image(img, 0, y0, w, y1 - y0, o, args.max)
                    print(f"    {o.name}：y{y0}–{y1}")
    if args.json:
        Path(args.json).write_text(json.dumps(out_all, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"坐标已写入 {args.json}")
    bad = [1 for p in out_all for sy in p["systems"] if args.expect and len(sy) != args.expect]
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="吉他曲谱工程数据：校验与生成离线播放器")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="校验 score.json")
    c.add_argument("score")
    o = sub.add_parser("order", help="列出展开后的播放顺序")
    o.add_argument("score")
    b = sub.add_parser("build", help="生成 HTML 播放器")
    b.add_argument("score")
    b.add_argument("-i", "--image", action="append", help="原谱图片，可多次指定，按页序")
    b.add_argument("-o", "--output")
    pc = sub.add_parser("pitchcheck", help="吉他旋律声部与简谱逐音互校")
    pc.add_argument("score")
    pc.add_argument("--part", required=True, help="吉他声部 id，如 g2")
    pc.add_argument("--melody", default="vox", help="简谱声部 id，默认 vox")
    cr = sub.add_parser("crop", help="裁剪并放大原谱局部")
    cr.add_argument("image")
    for k in ("x", "y", "w", "h"):
        cr.add_argument(k, type=float)
    cr.add_argument("-o", "--output", required=True)
    cr.add_argument("--ref", type=float, help="坐标所依据的图宽（例如看图时显示的宽度）；默认为原图宽")
    cr.add_argument("--max", type=int, default=1900, help="输出长边像素，默认 1900")
    sh = sub.add_parser("shrink", help="缩小原谱供嵌入（按宽度）")
    sh.add_argument("image")
    sh.add_argument("-o", "--output", required=True)
    sh.add_argument("--width", type=int, default=4000)
    dk = sub.add_parser("deskew", help="扶正倾斜的扫描页，输出灰度 PNG")
    dk.add_argument("image")
    dk.add_argument("-o", "--output", required=True)
    dk.add_argument("--min", type=float, default=0.1, help="小于此角度（度）不旋转，默认 0.1")
    sv = sub.add_parser("staves", help="找出每行的六线谱组和小节线，可按组分别裁图（多吉他谱防读串行）")
    sv.add_argument("images", nargs="+", help="每页一张 PNG，按页序")
    sv.add_argument("--expect", type=int, help="每行应有几组谱线（双吉他填 2）；不符时报警")
    sv.add_argument("--crop", help="裁图输出文件夹：每行一张全图 _all，另按组各一张 _g1、_g2……")
    sv.add_argument("--max", type=int, default=2600, help="裁图长边像素，默认 2600")
    sv.add_argument("--json", help="把坐标写入 JSON 文件")
    pr = sub.add_parser("prep", help="一键预处理原谱：缩图、找单/双栏小节框、输出带弦号与小节号的分行裁图、提取六线谱初稿 draft.score.json")
    pr.add_argument("images", nargs="+", help="原谱图片（按页序，一页或多页 PNG）")
    pr.add_argument("-o", "--output", required=True, help="输出工程文件夹路径，如 曲名_转录/")
    pr.add_argument("--width", type=int, default=4000, help="缩小图最大宽度，默认 4000")
    pr.add_argument("--expect", type=int, help="每行应有几组六线谱（单吉他填 1，双吉他填 2）")
    pr.add_argument("--no-vox", action="store_true", help="纯指弹/器乐谱（不含简谱与歌唱声部 vox）")
    pr.add_argument("--time", default="4/4", help="拍号，如 4/4、3/4、2/4、6/8（默认 4/4）；决定每小节长度和按拍分隔")
    pr.add_argument("--deskew", action="store_true", help="扫描件先自动纠偏扶正")
    ex = sub.add_parser("expand", help="把使用简写与固定音型（patterns/@p1）的 score.json 展开为标准完整 JSON")
    ex.add_argument("score", help="输入的 score.json")
    ex.add_argument("-o", "--output", help="输出文件路径（默认原地覆盖）")
    args = ap.parse_args(argv)
    try:
        return {"check": cmd_check, "order": cmd_order, "build": cmd_build, "pitchcheck": cmd_pitchcheck,
                "crop": cmd_crop, "shrink": cmd_shrink, "staves": cmd_staves, "deskew": cmd_deskew,
                "prep": cmd_prep, "expand": cmd_expand}[args.cmd](args)
    except ScoreError as e:
        print(f"错误：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
