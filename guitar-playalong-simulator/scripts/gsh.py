#!/usr/bin/env python3
"""吉他曲谱工程数据：校验、展开、生成离线 HTML 播放器。

用法：
  python3 gsh.py check  score.json
  python3 gsh.py build  score.json [-i 原谱1.png -i 原谱2.png] [-o 输出.html]
  python3 gsh.py order  score.json        # 列出展开后的播放顺序
  python3 gsh.py pitchcheck score.json --part g2 [--melody vox]   # 吉他旋律与简谱逐音互校
  python3 gsh.py crop   原谱.png 左 上 宽 高 -o 裁图.png [--ref 2000]  # 裁图放大，供逐小节识读（macOS sips）
  python3 gsh.py shrink 原谱.png -o 缩小.png [--width 4000]           # 缩小原谱，供嵌入播放器

只依赖 Python 3.8+ 标准库。数据格式见 ../references/format.md。
"""
import argparse
import base64
import json
import mimetypes
import re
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


def compile_score(score):
    """校验整份数据，并编译成播放器用的结构。返回 (compiled, report)。"""
    rep = Report()
    if not isinstance(score, dict):
        rep.err("文件", "顶层必须是 JSON 对象")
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


def _sips(*a):
    import shutil
    import subprocess
    if not shutil.which("sips"):
        raise ScoreError("找不到 sips（macOS 自带）；其他系统请用看图软件手工裁图")
    r = subprocess.run(["sips", *map(str, a)], capture_output=True, text=True)
    if r.returncode:
        raise ScoreError("sips 处理失败：" + (r.stderr or r.stdout).strip())
    return r.stdout


def image_size(path):
    out = _sips("-g", "pixelWidth", "-g", "pixelHeight", path)
    w = int(re.search(r"pixelWidth: (\d+)", out).group(1))
    h = int(re.search(r"pixelHeight: (\d+)", out).group(1))
    return w, h


def cmd_crop(args):
    W, H = image_size(args.image)
    k = W / (args.ref or W)
    x, y, w, h = (round(v * k) for v in (args.x, args.y, args.w, args.h))
    x, y = max(0, x), max(0, y)
    w, h = min(w, W - x), min(h, H - y)
    if w <= 0 or h <= 0:
        raise ScoreError("裁剪范围在图片之外")
    _sips("-c", h, w, "--cropOffset", y, x, args.image, "--out", args.output)
    _sips("-Z", args.max, args.output)
    print(f"已裁出原图像素 左{x} 上{y} 宽{w} 高{h} → {args.output}")
    return 0


def cmd_shrink(args):
    W, _ = image_size(args.image)
    _sips("-Z", min(args.width, W), args.image, "--out", args.output)
    print(f"已生成 {args.output}（宽 {min(args.width, W)} 像素；img 坐标按此图计算）")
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
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "r.png"
        _sips("-r", round(ang % 360, 3), args.image, "--out", tmp)  # sips 不接受负角度
        w2, h2, rows2 = read_png_gray(tmp)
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


def find_staves(path, dark=None):
    """找出图上的六线谱组（及五线谱组）、它们组成的“行”（左端有竖线相连）和各组的小节线。
    扫描件的谱线常断续，最低一线又常被符杠盖住，所以按“细横线 + 等间距”认谱线组。
    电子排版谱的谱线常是浅灰色，深色门槛取 215；黑白扫描件几乎没有中间灰度，取 160（取高了会把符杠也算进来）。成排的和弦图网格也是细横线，但沿横向断成一段段，
    用“横向密度”（细横线像素占其左右跨度的比例）排除。"""
    w, h, rows = read_png_gray(path)
    if dark is None:
        tb = bytes(1 if v < 100 else 0 for v in range(256))    # 浅灰像素远多于深色像素的，是电子排版谱
        tg = bytes(1 if 100 <= v <= 230 else 0 for v in range(256))
        black = sum(r.translate(tb).count(1) for r in rows)
        gray = sum(r.translate(tg).count(1) for r in rows)
        dark = 215 if gray > black else 160
    digital = dark > 200
    t01 = bytes(1 if v < dark else 0 for v in range(256))
    tch = bytes(49 if v < dark else 48 for v in range(256))
    B = [int(r.translate(tch), 2) for r in rows]          # 每行一个整数，最高位是最左像素
    raw = [r.translate(t01).count(1) for r in rows]
    thin = [0] * h
    for y in range(4, h - 4):
        v = B[y] & ~B[y - 4] & ~B[y + 4]
        n = bin(v).count("1")
        if n:
            span = v.bit_length() - (v & -v).bit_length() + 1
            if digital and n < 0.5 * span:      # 电子谱里断成一段段的（和弦图网格、文字）不算谱线；
                                                # 扫描件的谱线常被 × 和数字打断，不用这条
                n = 0
        thin[y] = n
    peaks = [y for y in range(5, h - 5) if thin[y] > 0.06 * w and thin[y] == max(thin[y - 5:y + 6])]
    pk = []
    for y in peaks:                                         # 同一条线的相邻两行只留一个
        if pk and y - pk[-1] <= 3:
            continue
        pk.append(y)

    def near(y):
        return any(abs(q - y) <= 3 for q in pk)

    def dense(y):
        return max(raw[max(0, y - 2):y + 3]) > 0.12 * w

    staves, used = [], set()
    for i, top in enumerate(pk):
        if top in used:
            continue
        found = None
        for nxt in pk[i + 1:i + 3]:
            sp = nxt - top
            if not 12 <= sp <= h / 40:
                continue
            for n in (6, 5):
                ys = [round(top + k * sp) for k in range(n)]
                hits = sum(near(y) for y in ys)
                if hits >= n - 1 and all(near(y) or dense(y) for y in ys):
                    found = (n, ys)
                    break
            if found:
                break
        if not found:
            continue
        n, ys = found
        used.update(q for q in pk if ys[0] - 3 <= q <= ys[-1] + 3)
        staves.append({"kind": "tab" if n == 6 else "staff", "top": ys[0], "bottom": ys[-1], "sp": (ys[-1] - ys[0]) / (n - 1)})

    # 全谱六线谱线距相同：用六线谱的中位线距，把每组按 6 条线重新对齐（漏认一条线的组也能纠正）
    tabs = sorted(st["sp"] for st in staves if st["kind"] == "tab")
    if tabs:
        sp = tabs[len(tabs) // 2]

        def fit(t):
            return sum(max(thin[max(0, round(t + k * sp) - 2):round(t + k * sp) + 3] or [0]) for k in range(6))
        for st in staves:
            if abs(st["sp"] - sp) > 0.25 * sp:  # 线距明显不同的（真正的五线谱）不动
                continue
            # 电子谱线条清楚，已认全 6 条线的只微调；扫描件线条断续，一律在 ±1.5 倍线距内重找
            r = 3 if digital and st["kind"] == "tab" else round(1.5 * sp)
            lo, hi = st["top"] - r, st["top"] + r
            t = max(range(max(4, lo), min(h - round(5 * sp) - 5, hi) + 1), key=fit)
            st.update(kind="tab", top=t, bottom=round(t + 5 * sp), sp=sp)
        staves.sort(key=lambda st: st["top"])
        dedup = []
        for st in staves:
            if dedup and st["top"] - dedup[-1]["top"] < sp:
                continue
            dedup.append(st)
        staves = dedup

    def colcount(y0, y1):
        cnt = [0] * w
        for y in range(y0, y1 + 1):
            v = B[y]
            v |= (v << 1) | (v >> 1)
            bs = bin(v)[2:].zfill(w + 1)[-w:]
            for x, ch in enumerate(bs):
                if ch == "1":
                    cnt[x] += 1
        return cnt

    for st in staves:
        top, bot = st["top"], st["bottom"]
        cnt = colcount(top, bot)
        below = bin(B[min(h - 1, round(bot + st["sp"] * 0.6))])[2:].zfill(w)[-w:]
        cols = [x for x in range(w) if cnt[x] >= 0.85 * (bot - top + 1)
                and "1" not in below[max(0, x - 1):x + 2]]
        bl = []
        for x in cols:
            if bl and x - bl[-1][-1] <= 4:
                bl[-1].append(x)
            else:
                bl.append([x])
        st["barlines"] = [round(sum(g) / len(g)) for g in bl]
    # 相邻两组之间左侧有竖线贯通，视为同一行
    systems = []
    for st in staves:
        if systems:
            a = systems[-1][-1]
            gap = colcount(a["bottom"], st["top"])
            need = 0.9 * (st["top"] - a["bottom"] + 1)
            if any(c >= need for c in gap[:int(w * 0.2)]):
                systems[-1].append(st)
                continue
        systems.append([st])
    for sysm in systems:
        for st in sysm:
            st.pop("sp", None)
    return w, h, systems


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
                    _sips("-c", y1 - y0, w, "--cropOffset", y0, 0, img, "--out", o)
                    _sips("-Z", args.max, o)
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
    cr = sub.add_parser("crop", help="裁剪并放大原谱局部（macOS）")
    cr.add_argument("image")
    for k in ("x", "y", "w", "h"):
        cr.add_argument(k, type=float)
    cr.add_argument("-o", "--output", required=True)
    cr.add_argument("--ref", type=float, help="坐标所依据的图宽（例如看图时显示的宽度）；默认为原图宽")
    cr.add_argument("--max", type=int, default=1900, help="输出长边像素，默认 1900")
    sh = sub.add_parser("shrink", help="缩小原谱供嵌入（macOS）")
    sh.add_argument("image")
    sh.add_argument("-o", "--output", required=True)
    sh.add_argument("--width", type=int, default=4000)
    dk = sub.add_parser("deskew", help="扶正倾斜的扫描页（macOS），输出灰度 PNG")
    dk.add_argument("image")
    dk.add_argument("-o", "--output", required=True)
    dk.add_argument("--min", type=float, default=0.1, help="小于此角度（度）不旋转，默认 0.1")
    sv = sub.add_parser("staves", help="找出每行的六线谱组和小节线，可按组分别裁图（多吉他谱防读串行）")
    sv.add_argument("images", nargs="+", help="每页一张 PNG，按页序")
    sv.add_argument("--expect", type=int, help="每行应有几组谱线（双吉他填 2）；不符时报警")
    sv.add_argument("--crop", help="裁图输出文件夹：每行一张全图 _all，另按组各一张 _g1、_g2……")
    sv.add_argument("--max", type=int, default=2600, help="裁图长边像素，默认 2600")
    sv.add_argument("--json", help="把坐标写入 JSON 文件")
    args = ap.parse_args(argv)
    try:
        return {"check": cmd_check, "order": cmd_order, "build": cmd_build, "pitchcheck": cmd_pitchcheck,
                "crop": cmd_crop, "shrink": cmd_shrink, "staves": cmd_staves, "deskew": cmd_deskew}[args.cmd](args)
    except ScoreError as e:
        print(f"错误：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
