"""简写语法与固定音型（Pattern / 多声部复调 / 琶音）展开引擎。"""
import copy
import re
from fractions import Fraction

from gsh_core import (
    DUR_SHORTHAND,
    TECH_SHORTHAND,
    Report,
    frac,
    parse_time,
)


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


def _split_dur_body(tok, last_dur, where, rep, err_hint):
    """切分 '[时值:]内容'；若省略时值且存在 last_dur，则沿用 last_dur。"""
    if ":" in tok:
        d_str, _, body = tok.partition(":")
        dur = parse_shorthand_dur(d_str, where, rep)
        return dur, body.strip()
    if last_dur is not None:
        return last_dur, tok.strip()
    rep.err(where, f"{err_hint}：{tok!r}")
    return None, ""


def parse_guitar_token(tok, where, rep, last_dur=None):
    """解析单个吉他简写 token：
    - 8:x52        -> {'dur': '1/8', 'shape': [2, 5]}
    - ~16:x3       -> {'dur': '1/16', 'shape': [3], 'tie': True}
    - x4           -> 若有 last_dur 则沿用上一音符时值
    - 16:5f3+2f1   -> {'dur': '1/16', 'notes': [{'s': 5, 'f': 3}, {'s': 2, 'f': 1}]}
    - 16:2f1h+4f2h -> 带技巧标记 h/p/s/sl/b/v/n/harm
    - 8:v / 8:d / 8:u / 16:v4321 / 8:vx / m8:v -> 扫弦与切音扫弦
    - 4:a / 4:ad / 4:au / 4:a54321 -> 琶音（波浪线慢速下扫/上扫）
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

    # 兼容省略时值时把 '3:2' 之类不含 ':' 的体直接交给 _split_dur_body
    # 注意：如果写成 3f2（无冒号），且有 last_dur，则沿用 last_dur；如果写 3:2（把品位当冒号）也会按普通时值解析报错
    dur, body = _split_dur_body(
        tok, last_dur, where, rep,
        "吉他简写缺少 ':' 且前面没有可沿用的时值（应为 '时值:内容'，如 '8:x52' 或 '16:3f2'）",
    )
    if dur is None:
        return None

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

    # 琶音（波浪线）：a / ad / au / a54321 / ad54321 / au1234 / arp
    m_arp = re.fullmatch(r"(?:arp|a)([duv^])?([1-6]*)([xX])?", body, re.I)
    if m_arp:
        dir_ch = (m_arp.group(1) or "d").lower()
        ev["strum"] = "up" if dir_ch in ("u", "^") else "down"
        ev["arp"] = True
        if m_arp.group(2):
            ev["strings"] = [int(c) for c in m_arp.group(2)]
        if m_arp.group(3):
            ev["mute"] = True
        return ev

    # 扫弦与切音扫弦：v / d / u / ^ / down / up，后可跟指定弦号与切音后缀 x（如 8:vx、16:v4321x）
    m_strum = re.fullmatch(r"(down|up|[duv^])([1-6]*)([xX])?", body, re.I)
    if m_strum:
        d_ch = m_strum.group(1).lower()
        ev["strum"] = "down" if d_ch in ("d", "v", "down") else "up"
        s_digits = m_strum.group(2)
        if s_digits:
            ev["strings"] = [int(c) for c in s_digits]
        if m_strum.group(3):
            ev["mute"] = True
        return ev

    m_shape = re.fullmatch(r"[xX]([1-6]+)", body)
    if m_shape:
        ev["shape"] = sorted({int(c) for c in m_shape.group(1)})
        return ev

    # 明示品位和弦的波浪线琶音：如 8:a6f1+4f3+3f2、8:ad6f1+4f3+3f2、8:au3f2+2f0
    m_note_arp = re.match(r"^(?:arp|a)([duv^])?(?=[~]?[1-6][fF:])", body, re.I)
    if m_note_arp:
        ev["arp"] = True
        if (m_note_arp.group(1) or "d").lower() in ("u", "^"):
            ev["arpDir"] = "up"
        body = body[m_note_arp.end():]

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
            rep.err(
                where,
                f"无法识别的吉他音符简写：{item!r}（在 {orig!r} 中；示例：'8:x52'、'16:3f2'、'16:5f3+2f1'、'8:v'、'8:vx'、'4:a'、'4:0'）",
            )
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


def parse_melody_token(tok, where, rep, last_dur=None):
    """解析单个旋律（简谱/音名）简写 token，支持省略时值继承 last_dur。"""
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

    # 只在歌词 [...] 之外找 ':'，避免歌词文本含冒号被误切
    bracket_idx = tok.find("[")
    colon_idx = tok.find(":")
    if colon_idx != -1 and (bracket_idx == -1 or colon_idx < bracket_idx):
        d_str, body = tok[:colon_idx], tok[colon_idx + 1:].strip()
        dur = parse_shorthand_dur(d_str, where, rep)
    elif last_dur is not None:
        dur, body = last_dur, tok.strip()
    else:
        rep.err(where, f"简谱简写缺少 ':' 且前面没有可沿用的时值（应为 '时值:音高[歌词]'，如 '4:3[外]' 或 '8:0'）：{orig!r}")
        return None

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


def _parse_voice_layer_str(layer_str, kind, time_sig, partial, where_prefix, rep):
    """解析单层声部简写字符串，支持按 '|' 逐拍校验和省略时值继承。"""
    segments = [seg.strip() for seg in re.split(r"\|(?![^\[]*\])", layer_str) if seg.strip()]
    beat_len = Fraction(1, time_sig[1])
    check_beats = (len(segments) == time_sig[0] and not partial)
    out_evs = []
    last_dur = None
    for si, seg in enumerate(segments):
        seg_dur = Fraction(0)
        seg_err_before = len(rep.errors)
        tokens = re.findall(r"[^\s\[]+(?:\[[^\]]*\])?", seg)
        for ti, tok in enumerate(tokens):
            w_loc = f"{where_prefix} " + (
                f"第{si + 1}拍 第{ti + 1}个音" if len(segments) > 1 else f"第{len(out_evs) + 1}个事件"
            )
            ev = (
                parse_melody_token(tok, w_loc, rep, last_dur=last_dur)
                if kind == "melody"
                else parse_guitar_token(tok, w_loc, rep, last_dur=last_dur)
            )
            if ev is not None:
                last_dur = ev["dur"]
                out_evs.append(ev)
                d_f = frac(ev["dur"], w_loc, rep)
                if d_f is not None:
                    seg_dur += d_f
        # 仅在当前拍本身没有解析错误时校验本拍时值合计（避免前面小节有错导致全曲静默跳过）
        if check_beats and seg_dur != beat_len and len(rep.errors) == seg_err_before:
            rep.err(f"{where_prefix} 第{si + 1}拍", f"拍内时值之和为 {seg_dur}，应为 1 拍（{beat_len}）")
    return out_evs


def expand_score(score, rep=None, inplace=True):
    """展开 score 中的简写（shapes 字符串、patterns、chords 字符串、voices 字符串与 '&&' 复调层）。
    当 inplace=False 时不修改传入的 score，返回展开后的深拷贝。"""
    if rep is None:
        rep = Report()
    if not isinstance(score, dict):
        return score, rep
    target = score if inplace else copy.deepcopy(score)
    if "shapes" in target and isinstance(target["shapes"], dict):
        parse_shorthand_shapes(target["shapes"], rep)
    patterns = target.pop("patterns", None) if "patterns" in target else None
    part_kind = {p.get("id"): p.get("kind") for p in (target.get("parts") or []) if isinstance(p, dict)}
    time_sig = (4, 4)
    for bi, bar in enumerate(target.get("bars") or []):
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
            kind = part_kind.get(pid, "melody" if pid == "vox" else "guitar")
            if isinstance(evs, str):
                expanded_str = expand_pattern_ref(evs.strip(), patterns or {}, f"{here} {pid}", rep)
                # 支持复调双层/多层：用 '&&' 分隔同一把吉他内的独立时值层（如低音持续 + 高音旋律）
                raw_layers = [x.strip() for x in re.split(r"&&(?![^\[]*\])", expanded_str) if x.strip()]
                if len(raw_layers) <= 1:
                    layer_str = raw_layers[0] if raw_layers else ""
                    voices[pid] = _parse_voice_layer_str(
                        layer_str, kind, time_sig, bar.get("partial"), f"{here} {pid}", rep
                    )
                else:
                    layers_out = []
                    for li, lstr in enumerate(raw_layers):
                        l_expanded = expand_pattern_ref(lstr, patterns or {}, f"{here} {pid} 第{li + 1}层", rep)
                        layers_out.append(
                            _parse_voice_layer_str(
                                l_expanded, kind, time_sig, bar.get("partial"), f"{here} {pid} 第{li + 1}层", rep
                            )
                        )
                    voices[pid] = {"layers": layers_out}
            elif isinstance(evs, dict) and isinstance(evs.get("layers"), list):
                layers_out = []
                for li, layer in enumerate(evs["layers"]):
                    if isinstance(layer, str):
                        l_expanded = expand_pattern_ref(layer.strip(), patterns or {}, f"{here} {pid} 第{li + 1}层", rep)
                        layers_out.append(
                            _parse_voice_layer_str(
                                l_expanded, kind, time_sig, bar.get("partial"), f"{here} {pid} 第{li + 1}层", rep
                            )
                        )
                    else:
                        layers_out.append(layer)
                voices[pid] = {"layers": layers_out}
    return target, rep
