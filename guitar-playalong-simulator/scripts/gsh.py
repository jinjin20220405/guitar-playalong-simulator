#!/usr/bin/env python3
"""吉他曲谱工程数据：校验、展开、预处理、生成离线 HTML 播放器（v2.4.0 模块化入口）。

用法：
  python3 gsh.py check  score.json
  python3 gsh.py build  score.json [-i 原谱1.png -i 原谱2.png] [-o 输出.html]
  python3 gsh.py order  score.json        # 列出展开后的播放顺序
  python3 gsh.py pitchcheck score.json --part g2 [--melody vox]   # 吉他旋律与简谱逐音互校
  python3 gsh.py crop   原谱.png 左 上 宽 高 -o 裁图.png [--ref 2000]  # 裁图放大，供逐小节识读
  python3 gsh.py shrink 原谱.png -o 缩小.png [--width 4000]           # 缩小原谱，供嵌入播放器
  python3 gsh.py prep   原谱.pdf|png|jpg [...] -o 曲名_转录/ [--time 2/4] [--expect 2]  # 一键预处理
  python3 gsh.py expand score.json [-o 展开.score.json]

只依赖 Python 3.8+ 标准库。数据格式见 ../references/format.md。
"""
import argparse
import base64
import json
import mimetypes
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Re-export 公共 API，保持与历史脚本和测试 100% 兼容
from gsh_core import (  # noqa: E402, F401
    DUR_SHORTHAND,
    FORMAT_VERSION,
    JP_STEP,
    MAX_EXPANDED,
    NOTE_BASE,
    NOTE_NAMES,
    SKILL_VERSION,
    STD_TUNING,
    TECH_SHORTHAND,
    Report,
    ScoreError,
    fnum,
    frac,
    jp_to_midi,
    key_to_midi,
    lyric_list,
    midi_name,
    parse_time,
    pitch_to_midi,
)
from gsh_shorthand import (  # noqa: E402, F401
    expand_pattern_ref,
    expand_score,
    parse_guitar_token,
    parse_melody_token,
    parse_shorthand_chords,
    parse_shorthand_dur,
    parse_shorthand_frets_str,
    parse_shorthand_shapes,
)
from gsh_compiler import (  # noqa: E402, F401
    build_payload,
    compile_score,
    expand_order,
    melody_leaps,
    melody_octave_audit,
    pitch_check,
    resolve_sections,
)
from gsh_vision import (  # noqa: E402, F401
    DETECT_SP,
    FONT_5X7,
    bar_has_melody_ink,
    cmd_crop,
    cmd_deskew,
    cmd_prep,
    cmd_shrink,
    cmd_staves,
    crop_rows_gray,
    detect_all_bars,
    draw_label,
    estimate_skew,
    extract_bar_tab_tokens,
    find_staves,
    image_size,
    make_detect_image,
    prepare_input_images,
    read_png_gray,
    resize_rows_gray,
    rotate_rows_gray,
    scale_rows_gray,
    staff_spacing,
    write_png_gray,
)

TEMPLATE = HERE.parent / "template" / "player.html"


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
    audit = payload.get("octaveAudit") or []
    for x in leaps:
        print("  大跳 · " + x)
    for x in audit:
        print("  八度核查 · " + x)
    nbar = len(payload["bars"])
    print(
        f"校验通过：{nbar} 个小节，展开后 {len(payload['seq'])} 个播放位置，"
        f"原速时长 {payload['total']:.1f} 秒，{len(rep.warnings)} 条提醒，"
        f"{len(leaps)} 处旋律大跳、{len(audit)} 处乐句八度/音域提醒待核对。"
    )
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
    # compile_score 不修改原始 score，从而保证内嵌 DATA.source 完整保留简写与 patterns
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
    expanded, rep = expand_score(score, rep, inplace=False)
    print_report(rep)
    if rep.errors:
        print(f"展开未通过：{len(rep.errors)} 处错误。")
        return 1
    out = Path(args.output) if args.output else Path(args.score)
    out.write_text(json.dumps(expanded, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已展开为标准格式：{out}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=f"吉他曲谱工程数据（v{SKILL_VERSION}）：校验、预处理与生成离线播放器")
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
    sv = sub.add_parser("staves", help="找出每行的六线谱组和小节线，可按组分别裁图（支持 PNG/PDF/JPG）")
    sv.add_argument("images", nargs="+", help="原谱图片或 PDF，按页序")
    sv.add_argument("--expect", type=int, help="每行应有几组谱线（双吉他填 2）；不符时报警")
    sv.add_argument("--crop", help="裁图输出文件夹：每行一张全图 _all，另按组各一张 _g1、_g2……")
    sv.add_argument("--max", type=int, default=2600, help="裁图长边像素，默认 2600")
    sv.add_argument("--json", help="把坐标写入 JSON 文件")
    pr = sub.add_parser("prep", help="一键预处理原谱（支持 PNG/PDF/JPG）：缩图、找单/双栏小节框、输出带弦号与小节号的分行裁图、提取六线谱初稿")
    pr.add_argument("images", nargs="+", help="原谱图片或 PDF（按页序）")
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
        return {
            "check": cmd_check, "order": cmd_order, "build": cmd_build, "pitchcheck": cmd_pitchcheck,
            "crop": cmd_crop, "shrink": cmd_shrink, "staves": cmd_staves, "deskew": cmd_deskew,
            "prep": cmd_prep, "expand": cmd_expand,
        }[args.cmd](args)
    except ScoreError as e:
        print(f"错误：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
