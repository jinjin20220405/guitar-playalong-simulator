"""乐谱工程数据编译、校验、反复展开与音高/八度防错引擎。"""
from fractions import Fraction

from gsh_core import (
    FORMAT_VERSION,
    MAX_EXPANDED,
    STD_TUNING,
    TECH_SHORTHAND,
    Report,
    fnum,
    frac,
    jp_to_midi,
    key_to_midi,
    lyric_list,
    midi_name,
    parse_time,
    pitch_to_midi,
)
from gsh_shorthand import expand_score


def compile_score(score):
    """校验整份数据，并编译成播放器用的结构。返回 (compiled, report)。
    不修改传入的原始 score 对象（保留简写与 patterns 供导出）。"""
    rep = Report()
    if not isinstance(score, dict):
        rep.err("文件", "顶层必须是 JSON 对象")
        return None, rep
    expanded, rep = expand_score(score, rep, inplace=False)
    if rep.errors:
        return None, rep
    if expanded.get("format") != "guitar-score":
        rep.err("format", "应为 \"guitar-score\"")
    if expanded.get("version") != FORMAT_VERSION:
        rep.err("version", f"本脚本只支持版本 {FORMAT_VERSION}，文件中为 {expanded.get('version')!r}")

    meta = expanded.get("meta") or {}
    if not meta.get("title"):
        rep.err("meta.title", "缺少曲名")

    # 调弦与变调夹
    tuning_src = expanded.get("tuning") or STD_TUNING
    tuning = {}
    for s in range(1, 7):
        name = tuning_src.get(str(s))
        midi = pitch_to_midi(name) if name is not None else None
        if midi is None:
            rep.err("tuning", f"{s} 弦的空弦音高无法识别：{name!r}")
        tuning[s] = midi
    capo = expanded.get("capo", 0)
    if not isinstance(capo, int) or not 0 <= capo <= 12:
        rep.err("capo", f"变调夹品位应为 0–12 的整数，实际为 {capo!r}")
        capo = 0
    tonic = key_to_midi(expanded.get("key", "C"))
    if tonic is None:
        rep.err("key", f"无法识别的调：{expanded.get('key')!r}")
        tonic = 60

    # 声部
    parts = expanded.get("parts") or []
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
    for key, sh in (expanded.get("shapes") or {}).items():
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
    for i, t in enumerate(expanded.get("tempo") or []):
        bpm = t.get("bpm")
        if not isinstance(t.get("bar"), int) or not isinstance(bpm, (int, float)) or not 20 <= bpm <= 300:
            rep.err(f"tempo[{i}]", f"应为 {{\"bar\": 小节号, \"bpm\": 20–300}}，实际为 {t!r}")
            continue
        tempo[t["bar"]] = float(bpm)
    # 弱起小节：原谱不编号时可写 n=0（须写 partial），其后从第 1 小节起
    bars0 = expanded.get("bars") or []
    first = 0 if bars0 and isinstance(bars0[0], dict) and bars0[0].get("n") == 0 and bars0[0].get("partial") else 1
    if first not in tempo and 1 in tempo:
        tempo[first] = tempo[1]
    if first not in tempo:
        rep.err("tempo", "第 1 小节必须有速度")
        tempo.setdefault(first, 80.0)

    # 小节
    bars = expanded.get("bars") or []
    if not bars:
        rep.err("bars", "没有小节")
    cbars = {}
    bar_start_ties = {}  # n -> [(pid, desc)] 用于反复跳转边界检查
    time_sig, cur_shape, cur_bpm = None, None, tempo.get(first, 80.0)
    bar_abs = Fraction(0)  # 本小节在谱面顺序中的绝对起点，用于跨小节延音线
    last_note = {}  # (pid, layer_idx) → 弦号或 "m" → (事件, 绝对结束位置)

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
        for pid, raw_evs in voices.items():
            if pid not in part_kind:
                rep.err(here, f"声部 {pid!r} 未在 parts 中定义")
                continue
            kind = part_kind[pid]
            if isinstance(raw_evs, dict) and isinstance(raw_evs.get("layers"), list):
                layers = raw_evs["layers"]
                is_poly = len(layers) > 1
            elif isinstance(raw_evs, list):
                layers = [raw_evs]
                is_poly = False
            else:
                rep.err(here, f"声部 {pid} 的事件格式应为列表或 layers 对象")
                continue

            for li, evs in enumerate(layers):
                pos = Fraction(0)
                ln = last_note.setdefault((pid, li), {})
                layer_tag = f" 第{li + 1}层" if is_poly else ""
                for ei, ev in enumerate(evs):
                    w = f"{here} {pid}{layer_tag} 第{ei + 1}个事件"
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
                    if is_poly:
                        dv["layer"] = li
                    for flag in ("accent", "mute", "tie", "arp"):
                        if ev.get(flag):
                            dv[flag] = True
                    if ev.get("arpDir"):
                        dv["arpDir"] = ev["arpDir"]
                    if k == "notes" and isinstance(ev["notes"], list):
                        dv["notes"] = [
                            {x: nt[x] for x in ("s", "f", "x", "tie", "tech") if x in nt}
                            for nt in ev["notes"] if isinstance(nt, dict)
                        ]
                    elif k in ("shape", "strum") and shape_at(pos) is not None:
                        fr = shapes[shape_at(pos)]["frets"]
                        if k == "shape":
                            dv["strings"] = [s for s in ev["shape"] if isinstance(s, int) and 1 <= s <= 6]
                        else:
                            dv["dir"] = "d" if ev["strum"] == "down" else "u"
                            dv["strings"] = [
                                s for s in (ev.get("strings") or [s for s in range(1, 7) if fr[s] is not None])
                                if isinstance(s, int) and 1 <= s <= 6
                            ]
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
                                if pos == 0:
                                    bar_start_ties.setdefault(n, []).append((pid, str(ev[k])))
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
                        is_note_arp = bool(ev.get("arp"))
                        arp_dir = ev.get("arpDir") or "down"
                        arp_order = {}
                        if is_note_arp:
                            valid_ss = sorted(
                                {nt.get("s") for nt in ev["notes"] if isinstance(nt, dict) and isinstance(nt.get("s"), int) and 1 <= nt.get("s") <= 6},
                                reverse=(arp_dir != "up"),
                            )
                            arp_order = {s_val: idx for idx, s_val in enumerate(valid_ss)}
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
                            raw_tech = nt.get("tech")
                            norm_tech = TECH_SHORTHAND.get(raw_tech, raw_tech) if raw_tech else None
                            midi = tuning[s] + f + capo if tuning[s] is not None else 60
                            if nt.get("tie") or ev.get("tie"):
                                prev, end = ln.get(s, (None, None))
                                if prev is None or prev["midi"] != midi or end != bar_abs + pos:
                                    rep.err(w, f"{s} 弦的延音线前面没有紧邻的同音")
                                else:
                                    prev["d"] += d
                                    ln[s] = (prev, end + d)
                                    if pos == 0:
                                        bar_start_ties.setdefault(n, []).append((pid, f"{s}弦{f}品"))
                                continue
                            e = {
                                "part": pid, "o": pos, "d": d, "t": "x" if nt.get("x") else "n",
                                "s": s, "f": f, "midi": midi, "v": vel,
                            }
                            if norm_tech:
                                e["tech"] = norm_tech
                            if is_note_arp and s in arp_order:
                                e["sd"] = arp_order[s]
                                e["arp"] = 1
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
                                midi = tuning[s] + f + capo if tuning[s] is not None else 60
                                # P0 修复：shape 拨弦同样支持 tie 延音合并，不再重拨
                                if ev.get("tie"):
                                    prev, end = ln.get(s, (None, None))
                                    if prev is None or prev["midi"] != midi or end != bar_abs + pos:
                                        rep.err(w, f"{s} 弦的指型延音线前面没有紧邻的同音")
                                    else:
                                        prev["d"] += d
                                        ln[s] = (prev, end + d)
                                        if pos == 0:
                                            bar_start_ties.setdefault(n, []).append((pid, f"{s}弦({shapes[sk]['name']})"))
                                    continue
                                e = {
                                    "part": pid, "o": pos, "d": d, "t": "n", "s": s, "f": f,
                                    "midi": midi, "v": vel, "c": 1,
                                }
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
                                e = {
                                    "part": pid, "o": pos, "d": d, "t": "x" if ev.get("mute") else "n",
                                    "s": s, "f": f, "midi": tuning[s] + f + capo,
                                    "v": vel * (0.9 if direction == "up" else 1.0),
                                    "sd": i, "dir": direction[0],
                                }
                                if ev.get("arp"):
                                    e["arp"] = 1
                                bar_events.append(e)
                                ln[s] = (e, bar_abs + pos + d)
                    pos += d
                if pos != length:
                    hint = "（若为弱起小节，请写 partial）" if pos < length else ""
                    rep.err(here, f"声部 {pid}{layer_tag} 总时值为 {pos}，小节长度应为 {length}{hint}")

        rs = bar.get("repeatEnd", 0) or 0
        if not isinstance(rs, int) or rs < 0 or rs == 1 or rs > 8:
            rep.err(here, f"repeatEnd 应为 0 或 2–8 的整数，实际为 {rs!r}")
            rs = 0
        ending = bar.get("ending")
        if ending is not None and (
            not isinstance(ending, list) or not ending
            or not all(isinstance(x, int) and x >= 1 for x in ending)
        ):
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
            items = [
                tuple(sorted((k, str(v)) for k, v in e.items() if k != "part"))
                for e in bar_disp if e["part"] == pid
            ]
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
            "showTime": "time" in bar or n == first,
        }
        if chords:
            cur_shape = chords[-1][1]
        bar_abs += length

    for pid, kind in part_kind.items():
        if not any(e["part"] == pid for b in cbars.values() for e in b["events"]):
            rep.warn(f"声部 {pid}", "全曲没有任何发声事件")

    order = expand_order(expanded, cbars, rep)
    sections = resolve_sections(expanded, cbars, order, rep)

    # P0-5：检查跨小节延音在反复跳转边界处是否悬空
    warned_tie_jump = set()
    for idx in range(1, len(order)):
        prev_n, _ = order[idx - 1]
        cur_n, cur_pass = order[idx]
        if cur_n in bar_start_ties and prev_n != cur_n - 1 and (prev_n, cur_n) not in warned_tie_jump:
            warned_tie_jump.add((prev_n, cur_n))
            desc = "、".join(f"{pid}({lb})" for pid, lb in bar_start_ties[cur_n])
            rep.warn(
                f"第{cur_n}小节（第{cur_pass}遍）",
                f"开头含跨小节延音 {desc}，但反复跳转前一小节为第{prev_n}小节（非第{cur_n - 1}小节），请核对跳转处是否应重新发声",
            )

    issues = expanded.get("issues") or []
    for i, q in enumerate(issues):
        if q.get("bar") is not None and q.get("bar") not in cbars:
            rep.err(f"issues[{i}]", f"引用了不存在的小节 {q.get('bar')!r}")
        if q.get("status") not in ("open", "resolved"):
            rep.err(f"issues[{i}]", "status 只能是 open 或 resolved")
        if q.get("level") not in ("key", "minor"):
            rep.err(f"issues[{i}]", "level 只能是 key 或 minor")

    if rep.errors:
        return None, rep
    payload = build_payload(expanded, parts, cbars, order, capo, sections, tuning=tuning)
    payload["leaps"] = melody_leaps(payload)
    payload["octaveAudit"] = melody_octave_audit(payload)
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
            if not (
                isinstance(seg, list) and len(seg) == 2 and all(isinstance(x, int) for x in seg)
                and first <= seg[0] <= seg[1] <= nbars
            ):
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


def build_payload(score, parts, cbars, order, capo, sections=(), tuning=None):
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
    tuning_midi = {str(s): (tuning[s] if tuning and tuning.get(s) is not None else pitch_to_midi(STD_TUNING[str(s)]))
                   for s in range(1, 7)}
    return {
        "title": score["meta"].get("title", ""),
        "meta": score.get("meta", {}),
        "kind": score["meta"].get("kind", "transcription"),
        "capo": capo, "key": score.get("key", "C"),
        "tuning": tuning_midi,
        "parts": [{"id": p["id"], "name": p.get("name", p["id"]), "kind": p["kind"]} for p in parts],
        "shapes": {
            k: {"name": (v or {}).get("name", k), "frets": (v or {}).get("frets") or {}}
            for k, v in (score.get("shapes") or {}).items()
        },
        "bars": bars_out, "seq": seq, "total": fnum(t), "sections": list(sections),
        "issues": score.get("issues") or [], "assumptions": score.get("assumptions") or [],
        "draft": bool(open_key),
    }


def pitch_check(payload, part, melody):
    """旋律每个音起点处，part 声部正在发声的音里有没有同音名的；返回 (不同音名, 只差八度) 两张清单。"""
    mismatch, octave = [], []
    for n in sorted(payload["bars"], key=int):
        ev = payload["bars"][n]["ev"]
        for m in (e for e in ev if e["part"] == melody and e["t"] == "m"):
            sounding = [
                e for e in ev if e["part"] == part and e["t"] == "n"
                and e["o"] <= m["o"] + 1e-9 < e["o"] + e["d"]
            ]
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
    而把其中一个音挪一个八度后只差 near 个半音以内，即本来像是级进。"""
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
                        out.append(
                            f"{pid} 第{prev['n']}小节 {prev['lab']} → 第{n}小节 {m['lab']}："
                            f"{'上' if d > 0 else '下'}跳 {abs(d)} 个半音；其中一个音换八度后只差 {alt} 个半音。"
                            f"请回原图核对这几个音的八度点"
                        )
                prev = {"n": n, "o": m["o"], "lab": m["lab"], "midi": m["midi"], "end": at + m["d"]}
            base += bar["len"]
    return out


def melody_octave_audit(payload):
    """P2 增强八度防错：
    1. 平行小节/重复乐句八度漂移检测：两个小节的旋律音级与节奏序列一致（≥3 音），但部分或全部相差 ±12 半音；
    2. 极端音域离群检测：某未确认小节的旋律音偏离全曲中位音高 ≥14 半音且落在极低/极高人声区（<48 或 >84）。
    已全部 confirmed 或在已解决疑点 leapOk 中的小节跳过。"""
    out = []
    ok_sets = [set(q.get("leapOk") or []) for q in payload["issues"] if q.get("status") == "resolved" and q.get("leapOk")]
    bars = payload["bars"]
    bar_ns = sorted(bars.keys(), key=int)

    for pid in [p["id"] for p in payload["parts"] if p["kind"] == "melody"]:
        # 1. 平行小节音级签名比对
        by_sig = {}
        all_midis = []
        bar_notes = {}
        for n in bar_ns:
            ms = sorted((e for e in bars[n]["ev"] if e["part"] == pid and e["t"] == "m"), key=lambda e: e["o"])
            bar_notes[n] = ms
            all_midis.extend(e["midi"] for e in ms)
            if len(ms) >= 3:
                sig = tuple((round(e["o"] * 48), e["midi"] % 12) for e in ms)
                by_sig.setdefault(sig, []).append((n, [e["midi"] for e in ms], [e["lab"] for e in ms]))

        reported_pairs = set()
        for sig, entries in by_sig.items():
            if len(entries) < 2:
                continue
            ref_n, ref_m, ref_l = entries[0]
            for cmp_n, cmp_m, cmp_l in entries[1:]:
                diffs = [b - a for a, b in zip(ref_m, cmp_m)]
                if any(d != 0 and abs(d) % 12 == 0 for d in diffs):
                    both_ok = (bars[ref_n]["status"] == "confirmed" and bars[cmp_n]["status"] == "confirmed") \
                        or any(ref_n in k and cmp_n in k for k in ok_sets)
                    if not both_ok and (ref_n, cmp_n) not in reported_pairs:
                        reported_pairs.add((ref_n, cmp_n))
                        out.append(
                            f"{pid} 重复乐句八度漂移：第{ref_n}小节（{' '.join(ref_l)}）与第{cmp_n}小节（{' '.join(cmp_l)}）"
                            f"音级和节奏完全一致，但部分/全部相差八度，请回原图核对高低音点"
                        )

        # 2. 极端音域离群预警
        if len(all_midis) >= 8:
            mid_sorted = sorted(all_midis)
            med = mid_sorted[len(mid_sorted) // 2]
            for n in bar_ns:
                if bars[n]["status"] == "confirmed" or any(n in k for k in ok_sets):
                    continue
                outliers = [
                    e for e in bar_notes[n]
                    if abs(e["midi"] - med) >= 14 and (e["midi"] < 48 or e["midi"] > 84)
                ]
                if outliers:
                    labs = "、".join(dict.fromkeys(e["lab"] for e in outliers))
                    out.append(
                        f"{pid} 音域离群预警：第{n}小节的 {labs} 偏离全曲中位音高（{midi_name(med)}）超过 14 个半音，"
                        f"请回原图确认高低音点是否多标或漏标"
                    )
    return out
