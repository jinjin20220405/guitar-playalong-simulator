"""图像处理、PDF/JPG 自动转换、扶正、六线谱/小节线检测与一键预处理（纯 Python 标准库）。"""
import argparse
import json
import math
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from collections import Counter
from fractions import Fraction
from pathlib import Path

from gsh_core import (
    DUR_SHORTHAND,
    FORMAT_VERSION,
    STD_TUNING,
    ScoreError,
    parse_time,
)


def _has_sips():
    return bool(shutil.which("sips"))


def _has_pdftoppm():
    return bool(shutil.which("pdftoppm"))


def _sips(*a):
    if not _has_sips():
        raise ScoreError("找不到 sips（macOS 自带）；非 PNG 图片请先转成 PNG 格式")
    r = subprocess.run(["sips", *map(str, a)], capture_output=True, text=True)
    if r.returncode:
        raise ScoreError("sips 处理失败：" + (r.stderr or r.stdout).strip())
    return r.stdout


def prepare_input_images(raw_paths, work_dir):
    """P2 升级：自动接受 PDF（调用 pdftoppm 按页转 PNG）及 JPG/WEBP/BMP/TIFF（调用 sips 转 PNG），
    直接返回按页序排列的 PNG Path 列表。原文件不动。"""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for idx, raw in enumerate(raw_paths):
        p = Path(raw)
        if not p.exists():
            raise ScoreError(f"找不到原谱文件：{raw}")
        ext = p.suffix.lower()
        if ext == ".png":
            out.append(p)
        elif ext == ".pdf":
            if not _has_pdftoppm():
                raise ScoreError(f"输入了 PDF（{p.name}），但系统未找到 pdftoppm；请安装 poppler 或先将 PDF 导出为每页一张 PNG")
            prefix = work_dir / f"{p.stem}_in{idx + 1}_p"
            r = subprocess.run(["pdftoppm", "-png", "-r", "200", str(p), str(prefix)], capture_output=True, text=True)
            if r.returncode:
                raise ScoreError(f"PDF 转 PNG 失败（{p.name}）：" + (r.stderr or r.stdout).strip())
            pages = sorted(
                work_dir.glob(f"{prefix.name}-*.png"),
                key=lambda x: int(re.search(r"-(\d+)\.png$", x.name).group(1)),
            )
            if not pages:
                raise ScoreError(f"PDF 转换未生成任何页面图片：{p.name}")
            out.extend(pages)
        elif ext in (".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"):
            dst = work_dir / f"{p.stem}_in{idx + 1}.png"
            _sips("-s", "format", "png", str(p), "--out", str(dst))
            out.append(dst)
        else:
            raise ScoreError(f"不支持的图片格式：{p.name}（支持 PNG、PDF、JPG/JPEG/WEBP/TIFF）")
    return out


def image_size(path):
    """优先用 Python 标准库直接读取 PNG 头部宽高（跨平台，无需 sips）；其他格式回退到 sips。"""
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


# 谱线间距处于 14～26 像素时，清晰度充足且不需多余缩放（避免把清晰的 22px 原图缩糊导致假小节线）
DETECT_SP = 18.0
DETECT_SP_MIN = 14.0
DETECT_SP_MAX = 26.0


def staff_spacing(path):
    """估计图上六线谱的线距（像素）；找不到谱线返回 None。"""
    try:
        _, _, systems = find_staves(path, keep_meta=True)
    except Exception:
        return None
    sps = sorted(st["sp"] for sy in systems for st in sy if st.get("sp"))
    return sps[len(sps) // 2] if sps else None


def make_detect_image(src, out_path):
    """生成检测专用图：仅在谱线间距偏离黄金区间 [14, 26] 时缩放到 DETECT_SP。
    返回 (缩放倍数 k, 检测图路径)，坐标除以 k 即回到原图。"""
    W, H = image_size(src)
    sp = staff_spacing(src)
    if sp is None:
        for target_w in (2000, 2800, 4000):
            k_try = target_w / W
            _scale_png(src, out_path, round(W * k_try), round(H * k_try))
            sp2 = staff_spacing(out_path)
            if sp2:
                sp = sp2 / k_try
                break
    if sp is None:
        return 1.0, src
    if DETECT_SP_MIN <= sp <= DETECT_SP_MAX:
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


def read_png_gray(path):
    """用标准库解 8 位 PNG（灰度、RGB、带透明、调色板），返回 宽、高、每行灰度 bytes。"""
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
    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xffffffff)
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    Path(path).write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, len(rows), 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def estimate_skew(w, h, rows, dark=160):
    """比较左右两条竖带的横向投影，求谱线倾斜角（度）；正值表示右端偏高，需顺时针转正。"""
    t01 = bytes(1 if v < dark else 0 for v in range(256))
    xa, xb, xc, xd = int(w * .12), int(w * .27), int(w * .73), int(w * .88)
    L = [r[xa:xb].translate(t01).count(1) for r in rows]
    R = [r[xc:xd].translate(t01).count(1) for r in rows]
    lim = int(w * 0.04)
    best = max(range(-lim, lim + 1), key=lambda d: sum(L[y] * R[y + d] for y in range(lim, h - lim)))
    return -math.degrees(math.atan(best / ((xc + xd) / 2 - (xa + xb) / 2)))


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
    """小节线正上方是不是房子记号（“1.”“2.”括号）的左竖钩。"""
    y_lo = max(0, round(top - 4.0 * sp))
    y_hi = max(0, round(top - 0.8 * sp))
    run_len = max(6, round(2.0 * sp))
    for xc in range(max(0, x - 3), min(w_full - run_len - 1, x + 4)):
        for y in range(y_lo, y_hi):
            if rows[y][xc] >= dark:
                continue
            horiz = sum(
                1 for xx in range(xc, xc + run_len)
                if min(rows[y][xx], rows[min(len(rows) - 1, y + 1)][xx]) < dark
            )
            if horiz < 0.85 * run_len:
                continue
            down = sum(1 for yy in range(y, y_hi + 1) if min(rows[yy][max(0, xc - 1):xc + 2]) < dark)
            if down < 0.85 * (y_hi - y + 1):
                continue
            left = sum(1 for xx in range(max(0, xc - run_len), max(0, xc - 3)) if rows[y][xx] < dark)
            if left > 0.3 * run_len:
                continue
            hook_h = y_hi - y + 1
            full_cols = [
                xx for xx in range(xc + 4, xc + run_len)
                if sum(1 for yy in range(y + 2, y_hi + 1) if rows[yy][xx] < dark) >= 0.85 * max(1, hook_h - 2)
            ]
            clusters = sum(1 for i, xx in enumerate(full_cols) if i == 0 or xx - full_cols[i - 1] > 2)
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
    sp = max(
        [best_sp + d * 0.2 for d in range(-5, 6)],
        key=lambda sp_c: sum(score_top(y, sp_c) for y in cand_ys),
    ) if cand_ys else float(best_sp)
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

    # 第二遍：补找较短的谱线组（如末行只有 1～2 小节）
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
    short_ids = {id(st) for st in extra}
    if extra:
        staves = sorted(staves + extra, key=lambda s: s["top"])

    for st in staves:
        top, bot = st["top"], st["bottom"]
        sp_cur = st["sp"]
        top_of_system = not any(0 < top - o["bottom"] < 10 * sp_cur for o in staves if o is not st)
        n_lines = 6 if st["kind"] == "tab" else 5
        ys = [min(h - 2, max(1, round(top + k * sp_cur))) for k in range(n_lines)]
        xs = [
            x for x in range(x0 + 1, x1 - 1)
            if sum(1 for y in ys if min(rows[y - 1][x], rows[y][x], rows[y + 1][x]) < dark) >= n_lines - 2
        ]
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
                below_dark = sum(
                    1 for y in range(y_b0, y_b1 + 1)
                    if min(rows[y][x - 1], rows[y][x], rows[y][x + 1]) < dark
                )
                if below_dark >= 0.30 * max(1, y_b1 - y_b0 + 1):
                    continue
                y_a0, y_a1 = max(0, round(top - 0.45 * sp_cur)), max(0, top - 3)
                above_dark = sum(
                    1 for y in range(y_a0, y_a1 + 1)
                    if min(rows[y][max(0, x - 2):min(w_full, x + 3)]) < dark
                )
                if above_dark >= 0.35 * max(1, y_a1 - y_a0 + 1) and not (
                    top_of_system and _volta_hook_above(rows, w_full, x, top, sp_cur, dark)
                ):
                    continue
                # 排除扫弦箭头（小节线左右 2..5px 处不应在 1 弦或 6 弦附近突然展开三角形箭头）
                arrow_w = 0
                for y_arr in (max(0, round(top - 0.15 * sp_cur)), min(h - 1, round(bot + 0.15 * sp_cur))):
                    flank = sum(
                        1 for dx in (-4, -3, 3, 4)
                        if 0 <= x + dx < w_full and rows[y_arr][x + dx] < dark
                    )
                    if flank >= 3:
                        arrow_w += 1
                if arrow_w >= 1 and cov < 0.96 * span_h:
                    continue
            else:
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
                    sum(
                        1 for y in range(a["bottom"], st["top"] + 1)
                        if min(rows[y][max(x0, x - 1):min(x1, x + 2)]) < dark
                    ) >= need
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
    """找出图上的六线谱组、它们组成的“行”和各组的小节线。支持单栏与左右双栏排版。"""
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


def _find_row_gutter(rows, x0, x1, lo, hi, pref_y):
    """在相邻两行谱之间寻找最宽的水平空白缝隙作为切分线，避免切到上一行符杠或下一行和弦图。"""
    h = len(rows)
    lo = max(0, int(round(lo)))
    hi = min(h - 1, int(round(hi)))
    if lo >= hi:
        return max(0, min(h - 1, (lo + hi) // 2))
    span = max(1, x1 - x0)
    thresh = max(2, int(span * 0.002))
    runs = []
    cur = None
    dark_counts = []
    for y in range(lo, hi + 1):
        row = rows[y]
        dark = 0
        for x in range(x0, x1):
            if row[x] < 180:
                dark += 1
        dark_counts.append((dark, y))
        if dark <= thresh:
            if cur is None:
                cur = [y, y]
            else:
                cur[1] = y
        else:
            if cur is not None:
                runs.append((cur[0], cur[1]))
                cur = None
    if cur is not None:
        runs.append((cur[0], cur[1]))
    if runs:
        max_len = max(b - a + 1 for a, b in runs)
        cands = [r for r in runs if (r[1] - r[0] + 1) >= max(4, int(max_len * 0.75))]
        if not cands:
            cands = [r for r in runs if (r[1] - r[0] + 1) == max_len]
        best = min(cands, key=lambda r: abs((r[0] + r[1]) / 2.0 - pref_y))
        return (best[0] + best[1]) // 2
    # 无完全空白带（如扫影/重叠）时，取暗像素最少且靠近参考线的行
    min_d = min(d for d, _ in dark_counts)
    near = [y for d, y in dark_counts if d <= min_d + max(2, int(span * 0.005))]
    return min(near, key=lambda y: abs(y - pref_y))


def _trim_last_row_bottom(rows, x0, x1, bot_y, y1_max, sp):
    """裁剪每栏最后一行底部的多余空白与页脚页码，保留适度留白。"""
    h = len(rows)
    lo = max(0, int(round(bot_y + 1.5 * sp)))
    hi = min(h - 1, int(round(y1_max)))
    if lo >= hi:
        return min(h, int(round(y1_max)))
    span = max(1, x1 - x0)
    thresh = max(2, int(span * 0.002))
    gap_need = max(12, int(round(2.5 * sp)))
    blank_start = None
    for y in range(lo, hi + 1):
        row = rows[y]
        dark = 0
        for x in range(x0, x1):
            if row[x] < 180:
                dark += 1
                if dark > thresh:
                    break
        if dark <= thresh:
            if blank_start is None:
                blank_start = y
            if y - blank_start + 1 >= gap_need:
                return min(h, blank_start + int(round(1.0 * sp)))
        else:
            blank_start = None
    return min(h, int(round(y1_max)))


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
        # 先计算相邻两行之间的零重叠空白切分线 y_splits[si]（分隔 si 与 si+1）
        y_splits = []
        for si in range(len(col_sys) - 1):
            p_bot_st = col_sys[si][-1]
            n_top_st = col_sys[si + 1][0]
            sp_mid = p_bot_st.get("sp") or (p_bot_st["bottom"] - p_bot_st["top"]) / 5.0
            gx0 = max(0, min(p_bot_st.get("staff_x_left", 0), n_top_st.get("staff_x_left", 0)))
            gx1 = min(w, max(p_bot_st.get("staff_x_right", w), n_top_st.get("staff_x_right", w)))
            lo = p_bot_st["bottom"] + 1.0 * sp_mid
            hi = n_top_st["top"] - 0.8 * sp_mid
            pref = (p_bot_st["bottom"] + n_top_st["top"]) / 2.0
            y_splits.append(_find_row_gutter(rows, gx0, gx1, lo, hi, pref))
        for si, sysm in enumerate(col_sys):
            top_st, bot_st = sysm[0], sysm[-1]
            sp = top_st.get("sp") or (top_st["bottom"] - top_st["top"]) / 5.0
            if si == 0:
                y0 = max(0, int(round(top_st["top"] - 6.1 * sp)))
            else:
                y0 = y_splits[si - 1]
            if si + 1 < len(col_sys):
                y1 = y_splits[si]
            else:
                gx0 = max(0, bot_st.get("staff_x_left", 0))
                gx1 = min(w, bot_st.get("staff_x_right", w))
                y1 = _trim_last_row_bottom(rows, gx0, gx1, bot_st["bottom"], bot_st["bottom"] + 12.8 * sp, sp)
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
        best_y = min(
            range(lo, hi + 1),
            key=lambda y: sum(rows[y - 1][x] + rows[y][x] + rows[y + 1][x] for x in range(x0, x1)),
        )
        ys.append(best_y)
    return ys


def _whole_rest(bar_len):
    """整小节休止的简写，如 4/4 为 '1:0'，2/4 为 '2:0'，3/4 为 '2.:0'。"""
    names = {Fraction(1): "1", Fraction(1, 2): "2", Fraction(3, 4): "2.", Fraction(3, 8): "4.", Fraction(1, 4): "4"}
    d = names.get(bar_len, f"{bar_len.numerator}/{bar_len.denominator}")
    return f"{d}:0"


def extract_bar_tab_tokens(rows, st, x_left, x_right, has_clef=False, dark=180, bar_len=Fraction(1), beat_len=Fraction(1, 4), flags=None):
    """基于像素几何提取小节内六线谱的节奏、弦号、×指型拨弦、扫弦与延音线，生成简写初稿。
    P2 升级：增加二分音符短符干、符干附点、无符干全音符的识别，降低指弹谱误触发推算时值的比例。"""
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

    # 长符干区域
    yb0 = min(h - 1, round(y6 + 0.58 * sp))
    yb1 = min(h - 1, round(y6 + 1.48 * sp))
    span_b = max(1, yb1 - yb0 + 1)
    # 短符干区域（二分音符：上半截有竖干、下半截空白）
    ys0 = min(h - 1, round(y6 + 0.36 * sp))
    ys1 = min(h - 1, round(y6 + 1.00 * sp))
    yl0 = min(h - 1, round(y6 + 1.15 * sp))
    yl1 = min(h - 1, round(y6 + 1.55 * sp))
    span_s = max(1, ys1 - ys0 + 1)
    span_l = max(1, yl1 - yl0 + 1)

    raw_long = set(
        x for x in range(x0 + 10, x1 - 8)
        if sum(1 for y in range(yb0, yb1 + 1) if rows[y][x] < dark) >= 0.72 * span_b
    )
    raw_short = set(
        x for x in range(x0 + 10, x1 - 8)
        if x not in raw_long
        and sum(1 for y in range(ys0, ys1 + 1) if rows[y][x] < dark) >= 0.75 * span_s
        and sum(1 for y in range(yl0, yl1 + 1) if rows[y][x] < dark) <= 0.20 * span_l
    )

    def cluster_xs(xs_sorted):
        grps = []
        for x in xs_sorted:
            if grps and x - grps[-1][-1] <= 4:
                grps[-1].append(x)
            else:
                grps.append([x])
        return [round(sum(g) / len(g)) for g in grps if len(g) <= 6]

    long_stems = [(x, False) for x in cluster_xs(sorted(raw_long))]
    short_stems = [(x, True) for x in cluster_xs(sorted(raw_short)) if all(abs(x - lx) > 0.55 * sp for lx, _ in long_stems)]
    combined = sorted(long_stems + short_stems, key=lambda t: t[0])

    stems = []
    for x, is_short in combined:
        if stems and x - stems[-1][0] < 0.55 * sp:
            continue
        stems.append((x, is_short))

    dx0, dx1 = max(3, round(0.14 * sp)), max(6, round(0.42 * sp))
    dy0, dy1 = max(4, round(0.20 * sp)), max(7, round(0.42 * sp))

    def detect_active_strings_at(sx):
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
        return active

    # 若未检测到任何符干，检查谱线内部是否实际存在无符干音符（全音符）
    if not stems:
        probe_x = x0 + round(1.8 * sp)
        if probe_x < x1 - round(1.0 * sp):
            best_x, best_act = None, []
            step = max(2, round(0.4 * sp))
            for px in range(probe_x, min(x1 - round(0.8 * sp), x0 + round(6.5 * sp)), step):
                act = detect_active_strings_at(px)
                if len(act) > len(best_act):
                    best_act, best_x = act, px
            if best_act:
                dur_rev = {Fraction(int(v.split("/")[0]), int(v.split("/")[1]) if "/" in v else 1): k
                           for k, v in DUR_SHORTHAND.items()}
                d_s = dur_rev.get(bar_len, f"{bar_len.numerator}/{bar_len.denominator}")
                if flags is not None:
                    flags.append("未检测到符干但谱线上有音符，暂按整小节长音处理，请对照原图核对")
                parts = [f"{s}f?" for s in sorted(best_act)]
                return f"{d_s}:{'+'.join(parts)}"
        return _whole_rest(bar_len)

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

    def has_dot_right(sx, next_sx):
        """检测符干右侧是否存在独立附点黑点。"""
        rx0 = sx + max(3, round(0.24 * sp))
        rx1 = min(x1 - 4, sx + max(6, round(0.68 * sp)))
        if next_sx is not None:
            rx1 = min(rx1, next_sx - max(3, round(0.22 * sp)))
        if rx1 <= rx0 + 1:
            return False
        ry0 = min(h - 2, round(y6 + 0.85 * sp))
        ry1 = min(h - 2, round(y6 + 1.48 * sp))
        cnt = sum(1 for y in range(ry0, ry1 + 1) for x in range(rx0, rx1 + 1) if rows[y][x] < dark)
        if not (3 <= cnt <= max(24, round(0.10 * sp * sp))):
            return False
        # 确认上下边界有留白（排除横向符杠穿过）
        top_dark = sum(1 for x in range(rx0, rx1 + 1) if rows[max(0, ry0 - 1)][x] < dark)
        bot_dark = sum(1 for x in range(rx0, rx1 + 1) if rows[min(h - 1, ry1 + 1)][x] < dark)
        return top_dark == 0 and bot_dark == 0

    raw_evs = []
    for i, (sx, is_short) in enumerate(stems):
        active = detect_active_strings_at(sx)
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
        if is_short and beams == 0:
            d = Fraction(1, 2)
        else:
            d = {0: Fraction(1, 4), 1: Fraction(1, 8), 2: Fraction(1, 16), 3: Fraction(1, 32)}.get(beams, Fraction(1, 16))
        next_sx = stems[i + 1][0] if i + 1 < len(stems) else None
        if beams <= 1 and has_dot_right(sx, next_sx):
            d = d * Fraction(3, 2)
        raw_evs.append({"x": sx, "dur": d, "active": active, "is_shape": is_shape, "strum": is_strum, "tie": tie_in})

    # 若小节总时值不符，按音符间距补足或截取，并写入 flags 强制人工核对
    total = sum(e["dur"] for e in raw_evs)
    if flags is not None and total != bar_len:
        flags.append(f"符干符杠读出的时值合计 {total}，与小节长度 {bar_len} 不符，已按音符间距推算补足或截取，须对照原图核对时值")
    if total > bar_len:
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
        if len(raw_evs) == 1:
            raw_evs[0]["dur"] = bar_len
        elif bar_len == Fraction(1, 1) and total == Fraction(3, 4) and len(raw_evs) >= 3:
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


# ---------------------------------------------------------------- 图像与预处理 CLI 命令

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
        if Path(args.image).resolve() != Path(args.output).resolve():
            shutil.copyfile(args.image, args.output)
    elif _has_sips():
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


def cmd_deskew(args):
    src = Path(args.image)
    with tempfile.TemporaryDirectory() as td:
        if src.suffix.lower() != ".png":
            converted = prepare_input_images([src], td)
            src = converted[0]
        w, h, rows = read_png_gray(src)
        ang = estimate_skew(w, h, rows)
        if abs(ang) < args.min:
            write_png_gray(args.output, w, rows)
            print(f"倾斜 {ang:.2f}°，小于 {args.min}°，未旋转 → {args.output}")
            return 0
        if _has_sips():
            tmp = Path(td) / "r.png"
            _sips("-r", round(ang % 360, 3), str(src), "--out", str(tmp))
            w2, h2, rows2 = read_png_gray(tmp)
        else:
            w2, h2, rows2 = rotate_rows_gray(w, h, rows, ang)
    fixed = []
    for r in rows2:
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


def cmd_prep(args):
    """一键预处理原谱（支持 PNG、PDF、JPG/WEBP）：缩图、检测小节框、导出标注裁图、生成 draft.score.json。"""
    ts = parse_time(args.time)
    if not ts:
        raise ScoreError(f"--time 拍号写法不对：{args.time!r}，应写成 4/4、3/4、2/4、6/8 这样")
    bar_len, beat_len = Fraction(ts[0], ts[1]), Fraction(1, ts[1])
    out_dir = Path(args.output)
    crops_dir = out_dir / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)
    work_dir = out_dir / ".detect"
    work_dir.mkdir(exist_ok=True)

    # 自动把 PDF / JPG / WEBP 转成按页排序的 PNG
    png_inputs = prepare_input_images(args.images, work_dir)

    shrunk_paths = []
    all_bars = []
    bar_n = 1
    row_idx = 1
    report_lines = []
    page_warnings = []

    for pi, src in enumerate(png_inputs):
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
            if src.resolve() != shrunk.resolve():
                sh_ns = argparse.Namespace(image=str(src), output=str(shrunk), width=args.width)
                cmd_shrink(sh_ns)
        shrunk_paths.append(shrunk)

        k_det, det_path = make_detect_image(shrunk, work_dir / f"{shrunk.stem}_detect.png")
        w, h, rows = read_png_gray(det_path)
        _, _, systems = find_staves(det_path, keep_meta=True)
        page_bars = detect_all_bars(w, h, rows, systems, page=pi, start_n=bar_n)
        for b in page_bars:
            b["box_out"] = [round(v / k_det) for v in b["box"]]
        if not page_bars:
            page_warnings.append(
                f"⚠ 第{pi + 1}页（{src.name}）没有找到六线谱小节。请确认图片是六线谱页、没有严重倾斜"
                f"（倾斜的先运行 deskew），否则这一页改用 crop 手工裁图读谱、手工填写 img.box。"
            )
        bar_n += len(page_bars)

        if pi == 0 and systems:
            min_top = min(s[0]["top"] for s in systems)
            sp0 = systems[0][0].get("sp", 22.0)
            hy1 = min(h, max(int(round(min_top + 1.5 * sp0)), int(h * 0.22)))
            col0_sys = [s for s in systems if s[0].get("col", 0) == 0]
            if col0_sys:
                hy1 = min(h, int(round(col0_sys[0][0]["top"] - 0.5 * sp0)))
            if hy1 > 60:
                h_crop = crop_rows_gray(rows, 0, 0, w, hy1)
                write_png_gray(crops_dir / "header_chords.png", w, h_crop)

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
                for py in range(pad_top):
                    buf[py][bx_rel] = 60
                draw_label(buf, max(2, bx_rel + 5), 5, f"#{bn}", scale=2, fg=255, bg=30, pad=2)
                for st in sysm:
                    sp = st.get("sp") or (st["bottom"] - st["top"]) / 5.0
                    for k in range(6):
                        yk_rel = pad_top + round(st["top"] + k * sp) - ry0
                        draw_label(buf, max(1, bx_rel - 10), yk_rel - 4, str(k + 1), scale=1, fg=0, bg=255, pad=1)
                b["flags"] = []
                b["g_tokens"] = [
                    extract_bar_tab_tokens(
                        rows, st, b["x_left"], b["x_right"],
                        has_clef=(b["bar_in_sys"] == 0 and abs(b["x_left"] - st.get("staff_x_left", b["x_left"])) < 35),
                        bar_len=bar_len, beat_len=beat_len, flags=b["flags"],
                    )
                    for st in sysm
                ]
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

    patterns = {}
    pat_rev = {}
    if max_guitars == 1:
        counts = Counter(
            b["g_tokens"][0] for b in all_bars if b["g_tokens"] and not b["flags"]
            and "?" not in b["g_tokens"][0] and b["g_tokens"][0] != _whole_rest(bar_len)
        )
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
            draft_issues.append({
                "id": f"prep-{bn}", "bar": bn, "level": "key", "status": "open",
                "desc": "预处理自动读谱：" + "；".join(dict.fromkeys(b["flags"])),
            })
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
        "playOrder": None,
        "bars": bars_json,
        "assumptions": [],
        "issues": draft_issues,
        "edits": [],
    }
    if not bars_json:
        raise ScoreError(
            "预处理没有找到任何六线谱小节，没有生成 draft.score.json。\n" + "\n".join(page_warnings)
            + "\n可以先运行 deskew 扶正，或改用 crop 手工裁图读谱（见 references/transcription.md 第1节）。"
        )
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
    with tempfile.TemporaryDirectory() as td:
        pngs = prepare_input_images(args.images, td)
        for pi, img_p in enumerate(pngs):
            img = str(img_p)
            w, h, systems = find_staves(img)
            out_all.append({"page": pi, "image": img, "width": w, "height": h, "systems": systems})
            print(f"第{pi + 1}页（{img_p.name}）：{len(systems)} 行")
            for si, sysm in enumerate(systems):
                desc = "，".join(
                    f"{'六线谱' if s['kind'] == 'tab' else '五线谱'} y{s['top']}–{s['bottom']}"
                    f"（小节线 {len(s['barlines'])} 条）" for s in sysm
                )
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
