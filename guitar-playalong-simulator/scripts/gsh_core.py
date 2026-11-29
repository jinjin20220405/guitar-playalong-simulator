"""吉他曲谱核心常量与基础解析工具（纯 Python 标准库）。"""
import re
from fractions import Fraction

FORMAT_VERSION = 1
SKILL_VERSION = "2.4.2"
STD_TUNING = {"6": "E2", "5": "A2", "4": "D3", "3": "G3", "2": "B3", "1": "E4"}
MAX_EXPANDED = 5000

NOTE_BASE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
JP_STEP = {1: 0, 2: 2, 3: 4, 4: 5, 5: 7, 6: 9, 7: 11}

DUR_SHORTHAND = {
    "1": "1",
    "2": "1/2", "2.": "3/4",
    "4": "1/4", "4.": "3/8",
    "8": "1/8", "8.": "3/16",
    "16": "1/16", "16.": "3/32",
    "32": "1/32", "32.": "3/64",
}

TECH_SHORTHAND = {
    "h": "h", "p": "p", "s": "s", "sl": "s",
    "b": "b", "v": "v", "n": "harm", "harm": "harm",
}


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


def midi_name(m):
    return f"{NOTE_NAMES[m % 12]}{m // 12 - 1}"


def lyric_list(ev):
    """lyric 可写一个字，也可写列表（多段歌词，第 n 项为第 n 段，没有的写空串）。统一返回列表或 None。"""
    v = ev.get("lyric")
    if isinstance(v, list):
        out = ["" if x is None else str(x) for x in v]
        return out if any(out) else None
    return [str(v)] if v else None


def fnum(x):
    return float(x)
