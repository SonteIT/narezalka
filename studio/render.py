"""Turns a time range into a vertical clip: 9:16 layout, bouncy word captions, hook title, cover."""
import math
import re
import shutil
import tempfile
from pathlib import Path

from . import config, roman, stop
from .media import NO_WINDOW, probe, run

W, H = config.OUT_W, config.OUT_H

# ASS colours are &HBBGGRR. `size` is the ASS font size (line height); _Font turns it into real pixels.
STYLES = {
    "bounce": {"label": "РџСЂС‹Р¶РѕРє", "font": "Poppins ExtraBold", "size": 132, "base": "FFFFFF", "active": "00F0FF",
               "strong": "FFFFFF", "outline": 7, "pop": 112, "upper": True, "per": 3},
    "hype": {"label": "РҐР°Р№Рї", "font": "Anton", "size": 152, "base": "FFFFFF", "active": "3C3CFF",
             "strong": "00D7FF", "outline": 7, "pop": 114, "upper": True, "per": 2},
    "clean": {"label": "Р§РёСЃС‚С‹Р№", "font": "Poppins ExtraBold", "size": 100, "base": "FFFFFF", "active": "6BD7FF",
              "strong": "FFFFFF", "outline": 5, "pop": 106, "upper": False, "per": 4},
    # White, heavy, one word at a time, black outline: the caption look of the reference video.
    "story": {"label": "РСЃС‚РѕСЂРёСЏ", "font": "Montserrat Alternates ExtraBold", "size": 140, "base": "FFFFFF",
              "active": "FFFFFF", "strong": "FFFFFF", "outline": 5, "pop": 110, "upper": True, "per": 1},
}
HOOK = {"font": "Poppins ExtraBold", "size": 96, "ink": "14100E", "box": "FFFFFF", "pad_x": 36, "pad_y": 22, "radius": 26,
        "max_w": 900}
FONT_FILES = {"Poppins ExtraBold": "Poppins-ExtraBold.ttf", "Anton": "Anton-Regular.ttf", "Archivo Black": "ArchivoBlack-Regular.ttf",
              "Montserrat Alternates ExtraBold": "MontserratAlternates-ExtraBold.ttf"}
# Captions in Russian use the one bundled font that has Cyrillic letters ("Montserrat Alternates ExtraBold": the
# full name, because Windows' font provider matches full names before family names).
RU_FONT = "Montserrat Alternates ExtraBold"
CAP_MAX_W = 960   # captions never run wider than this, whatever is said


class _Font:
    """Measures text exactly as the renderer will draw it, so every word can be placed by hand: the highlighted
    word can grow without pushing its neighbours, and the heading box fits its text."""
    _cache: dict = {}

    def __init__(self, name):
        import struct
        path = Path(__file__).resolve().parent / "fonts" / FONT_FILES.get(name, FONT_FILES["Poppins ExtraBold"])
        d = path.read_bytes()
        tables = {}
        for i in range(struct.unpack(">H", d[4:6])[0]):
            tag, _, off, _ = struct.unpack(">4sIII", d[12 + 16 * i: 28 + 16 * i])
            tables[tag] = off
        self.upm = struct.unpack(">H", d[tables[b"head"] + 18: tables[b"head"] + 20])[0]
        o = tables[b"OS/2"]
        self.asc, self.desc = struct.unpack(">HH", d[o + 74: o + 78])      # what the renderer sizes the font by
        self.cap = struct.unpack(">h", d[o + 88: o + 90])[0] or int(self.upm * 0.7)
        self.path = str(path)
        self._pil = {}

    @classmethod
    def get(cls, name):
        if name not in cls._cache:
            cls._cache[name] = cls(name)
        return cls._cache[name]

    def em(self, size):
        return size * self.upm / (self.asc + self.desc)

    def width(self, text, size):
        """Pixels wide at this ASS size."""
        try:
            from PIL import ImageFont
            if "f" not in self._pil:
                self._pil["f"] = ImageFont.truetype(self.path, 200)
            return self._pil["f"].getlength(text) * self.em(size) / 200
        except Exception:  # noqa: BLE001 - no measuring library: a fair estimate keeps clips rendering
            return len(text) * self.em(size) * 0.62

    def cap_shift(self, size):
        """How far below the anchor the middle of a capital letter sits when text is centred on a point."""
        return ((self.asc - self.desc) / 2 - self.cap / 2) * size / (self.asc + self.desc)


CAPTION_LEAD = 0.0  # measured: word stamps are within 0.15 s of the voice, so no shift is needed
def install_fonts():
    """Copy the bundled caption fonts next to the data, so captions look the same on every machine and server."""
    src = Path(__file__).resolve().parent / "fonts"
    for f in src.glob("*.ttf"):
        if not (config.FONTS_DIR / f.name).exists():
            shutil.copyfile(f, config.FONTS_DIR / f.name)


LAYOUTS = {"blur": "РџРѕР»РЅС‹Р№ РєР°РґСЂ + СЂР°Р·РјС‹С‚С‹Р№ С„РѕРЅ", "zoom": "РЎ РїСЂРёР±Р»РёР¶РµРЅРёРµРј + СЂР°Р·РјС‹С‚С‹Р№ С„РѕРЅ", "crop": "Р—Р°РїРѕР»РЅРёС‚СЊ СЌРєСЂР°РЅ (С†РµРЅС‚СЂР°Р»СЊРЅР°СЏ РѕР±СЂРµР·РєР°)",
           "left": "Р—Р°РїРѕР»РЅРёС‚СЊ СЌРєСЂР°РЅ, РѕСЃС‚Р°РІРёС‚СЊ Р»РµРІСѓСЋ С‡Р°СЃС‚СЊ", "right": "Р—Р°РїРѕР»РЅРёС‚СЊ СЌРєСЂР°РЅ, РѕСЃС‚Р°РІРёС‚СЊ РїСЂР°РІСѓСЋ С‡Р°СЃС‚СЊ",
           "fit": "РџРѕР»РЅС‹Р№ РєР°РґСЂ РЅР° С‡С‘СЂРЅРѕРј", "split": "Р Р°Р·РґРµР»С‘РЅРЅС‹Р№ СЌРєСЂР°РЅ: Р»РµРІР°СЏ РїРѕР»РѕРІРёРЅР° СЃРІРµСЂС…Сѓ, РїСЂР°РІР°СЏ СЃРЅРёР·Сѓ (РґРІРѕРµ)",
           "gameplay": "Р“РµР№РјРїР»РµР№ РЅР° РІРµСЃСЊ СЌРєСЂР°РЅ, РІРµР±РєР°РјРµСЂР° РІ СѓРіР»Сѓ"}
_FILLS = ("crop", "left", "right", "gameplay")      # layouts where the picture covers the whole frame


def _ts(t):
    t = max(0.0, t)
    h, m = int(t // 3600), int(t % 3600 // 60)
    return f"{h}:{m:02d}:{t % 60:05.2f}"


def _clean(text):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", re.sub(r"[{}\\]", "", str(text))).strip()


def _key(word):
    """A word reduced to what is compared when captions are highlighted: letters and digits, in any script."""
    return re.sub(r"[^\w']", "", str(word).casefold())


def _groups(words, per):
    out, cur = [], []
    for w in words:
        if cur and (len(cur) >= per or sum(len(x["w"]) for x in cur) + len(w["w"]) > 16
                    or w["s"] - cur[-1]["e"] > 0.45 or cur[-1]["w"][-1:] in ".?!"):
            out.append(cur)
            cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def geometry(src_w, src_h, layout):
    """Where the video sits in the 1080x1920 frame, and where hook and captions go."""
    if src_h >= src_w and layout != "crop":
        layout = "crop"  # already vertical or square: nothing to gain from a blurred fill
    if layout not in LAYOUTS:
        layout = "blur"
    if layout in ("blur", "fit"):
        fg_h = min(H, int(round(W * src_h / src_w / 2)) * 2)
    elif layout == "zoom":
        fg_h = 1000
    else:
        fg_h = H
    top = (H - fg_h) // 2
    if layout in _FILLS:
        return layout, fg_h, 300, 1380
    if layout == "split":
        return layout, fg_h, 230, H // 2        # captions sit on the line between the two people
    return layout, fg_h, max(230, top - 190), min(1640, top + fg_h + 180)


def _hook_font(text: str = "") -> str:
    """The heading font: the bundled one with Cyrillic letters when the big text is Russian (or the captions are)."""
    return RU_FONT if config.CAPTION_LANG == "ru" or roman.is_cyrillic(text) else HOOK["font"]


def _hook_events(hook, dur, y, font=None):
    """The heading: dark text in a white rounded box that fits it, on one line or two balanced ones."""
    f, size = _Font.get(font or _hook_font(hook)), HOOK["size"]
    words = hook.split()
    if not words:
        return []
    lines = [" ".join(words)]
    if f.width(lines[0], size) > HOOK["max_w"] and len(words) > 1:      # two lines, split where they come out most even
        cut = min(range(1, len(words)), key=lambda i: max(f.width(" ".join(words[:i]), size), f.width(" ".join(words[i:]), size)))
        lines = [" ".join(words[:cut]), " ".join(words[cut:])]
    widest = max(f.width(l, size) for l in lines)
    if widest > HOOK["max_w"]:
        size = max(40, int(size * HOOK["max_w"] / widest))
        widest = max(f.width(l, size) for l in lines)
    line_h = f.em(size) * 1.16
    bw, bh = widest + 2 * HOOK["pad_x"], line_h * len(lines) + 2 * HOOK["pad_y"]
    x0, y0, r = (W - bw) / 2, y - bh / 2, min(HOOK["radius"], bh / 2)
    x1, y1 = x0 + bw, y0 + bh
    n = lambda v: f"{v:.0f}"                                                         # noqa: E731
    box = (f"m {n(x0 + r)} {n(y0)} l {n(x1 - r)} {n(y0)} b {n(x1)} {n(y0)} {n(x1)} {n(y0)} {n(x1)} {n(y0 + r)} "
           f"l {n(x1)} {n(y1 - r)} b {n(x1)} {n(y1)} {n(x1)} {n(y1)} {n(x1 - r)} {n(y1)} "
           f"l {n(x0 + r)} {n(y1)} b {n(x0)} {n(y1)} {n(x0)} {n(y1)} {n(x0)} {n(y1 - r)} "
           f"l {n(x0)} {n(y0 + r)} b {n(x0)} {n(y0)} {n(x0)} {n(y0)} {n(x0 + r)} {n(y0)}")
    span = f"{_ts(0)},{_ts(dur)}"
    ev = [f"Dialogue: 3,{span},Hook,,0,0,0,,{{\\an7\\pos(0,0)\\fad(160,0)\\c&H{HOOK['box']}&\\p1}}{box}{{\\p0}}"]
    for i, line in enumerate(lines):
        cy = y - line_h * (len(lines) - 1) / 2 + i * line_h - f.cap_shift(size)
        ev.append(f"Dialogue: 4,{span},Hook,,0,0,0,,{{\\an5\\pos({W // 2},{cy:.0f})\\fad(160,0)\\fs{size}}}{line}")
    return ev


def build_ass(words, start, end, hook, style_name, highlight, hook_y, cap_y, cap_x=0.5, caption_scale=1.0) -> str:
    st = STYLES.get(style_name, STYLES["bounce"])
    ru = (config.CAPTION_LANG or "en") == "ru"
    if ru:
        st = dict(st, font=RU_FONT)          # the Latin caption fonts cannot draw Cyrillic
    cap_bold = 1 if ru else 0
    try:
        scale = max(.3, min(3.0, float(caption_scale)))      # 1.0 is the style's own size
    except (TypeError, ValueError):
        scale = 1.0
    try:
        cap_x = max(0.0, min(1.0, float(cap_x)))             # where the middle of the line sits, 0 (left) to 1 (right)
    except (TypeError, ValueError):
        cap_x = 0.5
    outline = st["outline"] * scale
    base_size = max(28, int(round(st["size"] * scale)))      # the style's own size, scaled
    hook_text = _clean(hook)
    hook_font = _hook_font(hook_text)
    hook_bold = 1 if hook_font == RU_FONT else 0
    words = [dict(w, s=w["s"] - CAPTION_LEAD, e=w["e"] - CAPTION_LEAD) for w in words]
    strong = {_key(h) for h in highlight if _key(h)}
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{st['font']},{base_size},&H00{st['base']},&H00{st['base']},&H00000000,&H00000000,{cap_bold},0,0,0,100,100,0,0,1,{outline:g},0,5,0,0,0,1
Style: Hook,{hook_font},{HOOK['size']},&H00{HOOK['ink']},&H00{HOOK['ink']},&H00000000,&H00000000,{hook_bold},0,0,0,100,100,0,0,1,0,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    dur = end - start
    ev = _hook_events(hook_text, dur, hook_y, hook_font)
    f = _Font.get(st["font"])
    inside = [dict(w, w=_clean(w["w"])) for w in words if w["s"] >= start - 0.05 and w["s"] < end]
    inside = sorted((w for w in inside if w["w"]), key=lambda w: w["s"])
    for i, w in enumerate(inside[:-1]):
        w["e"] = max(w["s"], min(w["e"], inside[i + 1]["s"]))
    groups = _groups(inside, st["per"])
    for gi, g in enumerate(groups):
        g_start = max(0.0, g[0]["s"] - start)
        g_end = min(g[-1]["e"] + 0.25, groups[gi + 1][0]["s"] if gi + 1 < len(groups) else end) - start
        if g_end - g_start < 0.02:
            continue
        texts = []
        for x in g:
            t = re.sub(r"[.,;:]+$", "", x["w"])
            texts.append(t.upper() if st["upper"] else t)
        if not all(roman.drawable(t, cyrillic=ru) for t in texts):
            # A script the caption font cannot draw (Japanese, Thai, Chinese...): its words cannot be measured, so
            # they are not placed one by one. The line is drawn whole and centred where the person put it.
            line = " ".join(texts)
            fs = max(44, min(int(base_size * 0.7), int(1500 / max(1, len(line)) * 1.6)))
            ly = max(0.02 * H, min(0.98 * H, cap_y))
            ev.append(f"Dialogue: 1,{_ts(g_start)},{_ts(g_end)},Cap,,60,60,0,,{{\\an5\\pos({cap_x * W:.0f},{ly:.0f})\\q0\\fs{fs}}}{line}")
            continue
        size = base_size
        gap = f.width("n n", size) - 2 * f.width("n", size) + (2 * outline + 6) * size / base_size   # a space, plus room for both outlines
        total = sum(f.width(t, size) for t in texts) + gap * (len(texts) - 1)
        avail = max(120, min(CAP_MAX_W, 2 * min(cap_x, 1 - cap_x) * W - 24))   # stay inside the frame around cap_x
        if total > avail:                                      # a long phrase: shrink it to fit, never run off the frame
            size = max(36, int(size * avail / total))
            gap = f.width("n n", size) - 2 * f.width("n", size) + (2 * outline + 6) * size / base_size   # a space, plus room for both outlines
            total = sum(f.width(t, size) for t in texts) + gap * (len(texts) - 1)
        cy = cap_y - f.cap_shift(size)
        cy = max(0.02 * H, min(0.98 * H, cy))
        x = cap_x * W - total / 2
        x = max(0.04 * W, min(0.96 * W - total, x))
        p = st["pop"]
        for i, (w, t) in enumerate(zip(g, texts)):
            wd = f.width(t, size)
            p = max(104, min(st["pop"], 100 + int(2200 / max(wd, 1))))   # long words grow less, so they never touch their neighbours
            pos = f"\\an5\\pos({x + wd / 2:.0f},{cy:.0f})\\fs{size}"
            x += wd + gap
            a = max(g_start, w["s"] - start)
            b = (g[i + 1]["s"] - start) if i + 1 < len(g) else g_end
            base = st["strong"] if _key(w["w"]) in strong else st["base"]
            if a - g_start >= 0.02:                                                   # waiting to be said
                ev.append(f"Dialogue: 1,{_ts(g_start)},{_ts(a)},Cap,,0,0,0,,{{{pos}\\c&H{base}&}}{t}")
            if b - a >= 0.02:                                                         # being said: colour and a quick pop, in front
                ev.append(f"Dialogue: 2,{_ts(a)},{_ts(b)},Cap,,0,0,0,,{{{pos}\\c&H{st['active']}&\\fscx94\\fscy94"
                          f"\\t(0,90,\\fscx{p}\\fscy{p})\\t(90,200,\\fscx{p - 5}\\fscy{p - 5})}}{t}")
            if g_end - b >= 0.02:                                                     # said
                ev.append(f"Dialogue: 1,{_ts(b)},{_ts(g_end)},Cap,,0,0,0,,{{{pos}\\c&H{base}&\\fscx{p - 5}\\fscy{p - 5}"
                          f"\\t(0,90,\\fscx100\\fscy100)}}{t}")
    return head + "\n".join(ev) + "\n"


PIP_W = 380            # how wide the facecam is in the 1080-wide frame
PIP_MARGIN = 26
BAIT_HALF = H // 2
BAIT_HOOK_Y = 300
BAIT_CAP_Y = 1450
BAIT_MAIN_H = int(H * 0.55 / 2) * 2       # 1056 on a 1920-tall frame: the main video, full width on top
BAIT_SQUARE_H = H - BAIT_MAIN_H           # 864: the bait as a square below it


def _filter(layout, fg_h, facecam=None, bait=None, main_x=0.0, main_y=0.0, bait_y=0.0, bait_label="1:v"):
    clamp = lambda v: max(-1.0, min(1.0, float(v if v is not None else 0.0)))  # noqa: E731
    mx, my = int(round(clamp(main_x) * W)), int(round(clamp(main_y) * H))
    by = int(round(clamp(bait_y) * H))
    if bait and layout == "bait_square":
        sq = BAIT_SQUARE_H
        return (f"color=c=black:s={W}x{H}:r={config.OUT_FPS},format=yuv420p[base];"
                f"[0:v]fps={config.OUT_FPS},scale={W}:-2,setsar=1[main];"
                f"[base][main]overlay={mx}:{my}:shortest=1[bg];"
                f"[{bait_label}]fps={config.OUT_FPS},scale={W}:{sq}:force_original_aspect_ratio=increase,"
                f"crop={W}:{sq},setsar=1[bait];"
                f"[bg][bait]overlay=0:{H - sq + by}:shortest=1[v0];")
    if bait:
        return (f"color=c=black:s={W}x{H}:r={config.OUT_FPS},format=yuv420p[base];"
                f"[0:v]fps={config.OUT_FPS},scale={W}:-2,setsar=1[main];"
                f"[base][main]overlay={mx}:{my}:shortest=1[bg];"
                f"[{bait_label}]fps={config.OUT_FPS},scale={W}:{BAIT_HALF}:force_original_aspect_ratio=increase,"
                f"crop={W}:{BAIT_HALF},setsar=1[bait];"
                f"[bg][bait]overlay=0:{H - BAIT_HALF + by}:shortest=1[v0];")
    if layout == "gameplay" and facecam:
        # The game fills the screen, and the webcam sits in the top corner of it, so a viewer sees
        # the play and the face at the same time.
        fx, fy, fw, fh = (int(v) for v in facecam)
        if fw > 8 and fh > 8:
            pip_h = max(2, int(round(PIP_W * fh / fw)))
            return (f"[0:v]fps={config.OUT_FPS},split=2[base][fc];"
                    f"[base]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[b];"
                    f"[fc]crop={fw}:{fh}:{fx}:{fy},scale={PIP_W}:{pip_h},setsar=1[p];"
                    f"[b][p]overlay={W - PIP_W - PIP_MARGIN}:{PIP_MARGIN}[v0];")
    fill = f"[0:v]fps={config.OUT_FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    if layout == "crop" or (layout == "gameplay" and not facecam):
        return fill + ",setsar=1[v0];"
    if layout == "left":
        return fill + ":0:0,setsar=1[v0];"
    if layout == "right":
        return fill + ":in_w-out_w:0,setsar=1[v0];"
    if layout == "fit":
        return f"[0:v]fps={config.OUT_FPS},scale={W}:{fg_h},pad={W}:{H}:0:(oh-ih)/2:black,setsar=1[v0];"
    if layout == "split":
        half = f"scale={W}:{H // 2}:force_original_aspect_ratio=increase,crop={W}:{H // 2}"
        return (f"[0:v]fps={config.OUT_FPS},split=2[l][r];[l]crop=iw/2:ih:0:0,{half}[t];"
                f"[r]crop=iw/2:ih:iw/2:0,{half}[u];[t][u]vstack,setsar=1[v0];")
    return (f"[0:v]fps={config.OUT_FPS},split=2[a][b];"
            f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=6:2,"
            f"scale={W}:{H},eq=brightness=-0.14:saturation=1.15[bg];"
            f"[b]scale={W}:{fg_h}:force_original_aspect_ratio=increase,crop={W}:{fg_h}[fg];"
            f"[bg][fg]overlay=0:(H-h)/2,setsar=1[v0];")


def _hook_y(layout, hook_y, facecam=None):
    """Where the heading goes. In the gameplay layout the webcam sits in the top corner, so a heading
    across the top would run under it: it goes just below the picture instead."""
    if layout == "gameplay" and facecam and len(facecam) == 4 and facecam[2] > 8:
        return PIP_MARGIN + int(round(PIP_W * facecam[3] / facecam[2])) + 32
    return hook_y


_qsv_ok = None
RENDER_SECONDS = 600      # one clip's video encode; far beyond normal, so a frozen encoder is stopped, not waited on

OVERLAY_TYPES = (".gif", ".png", ".webp", ".jpg", ".jpeg")
# Some downloads and phone recordings have a damaged frame or an odd edit list. Telling ffmpeg to keep going
# is much better than losing the whole clip to "Invalid data found when processing input".
INPUT_GUARD = ["-err_detect", "ignore_err", "-fflags", "+discardcorrupt+genpts"]


def normalize_bait(src: Path, out: Path, width=W, height=BAIT_SQUARE_H) -> None:
    stop.check()
    width = int(width)
    height = int(height or width)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".tmp.mp4")
    info = probe(src, audio=False)
    timeout = max(RENDER_SECONDS, int(float(info.get("duration") or 0) * 4))
    cmd = ["ffmpeg", "-y", "-v", "error", *INPUT_GUARD, "-i", str(src),
           "-vf", f"fps={config.OUT_FPS},scale={width}:{height}:force_original_aspect_ratio=increase,"
                  f"crop={width}:{height},setsar=1",
           "-an", "-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p",
           "-movflags", "+faststart", str(tmp)]
    try:
        p = stop.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                     creationflags=NO_WINDOW, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(f"Could not prepare the video for the bottom: {p.stderr[-800:]}")
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
INSERT_TYPES = (".mp4", ".mov", ".webm", ".mkv", ".m4v")


def _overlay_filter(overlay, in_idx: int, last="v0", out="v1") -> str:
    """The filter that lays the picture over the clip. The rectangle is chosen by hand, so the picture is
    stretched to fill it exactly."""
    try:
        x, y = float(overlay.get("x", 0)), float(overlay.get("y", 0))
        w, h = float(overlay.get("w", .25)), float(overlay.get("h", .25))
    except (TypeError, ValueError):
        return ""
    ox, oy = int(round(W * max(0.0, min(1.0, x)))), int(round(H * max(0.0, min(1.0, y))))
    ow = max(2, int(round(W * max(0.02, min(1.0, w)))))
    oh = max(2, int(round(H * max(0.02, min(1.0, h)))))
    ox, oy = min(ox, W - 2), min(oy, H - 2)
    ow, oh = min(ow, W - ox), min(oh, H - oy)
    return (f"[{in_idx}:v]scale={ow}:{oh},setsar=1,format=rgba[ov];"
            f"[{last}][ov]overlay={ox}:{oy}[{out}];")


def insertion_starts(dur, ins, every=None) -> list:
    """When the clip pauses for the insert, in seconds of the clip's own time. A clip up to a minute and ten
    seconds gets one insert in its middle. A longer clip gets one in the middle of every full minute, and one in
    the middle of the last, incomplete minute when that part is longer than ten seconds. A start is moved earlier
    when the insert would otherwise run past the end, so the insert always plays whole."""
    minute = float(every or config.INSERT_EVERY)
    dur, ins = float(dur), float(ins)
    if dur <= 0 or ins <= 0 or minute <= 0:
        return []
    if dur <= minute + 10 + 1e-6:          # 1:10 with the usual minute: one banner, in the middle
        starts = [dur / 2]
    else:
        full = int(dur // minute)
        starts = [minute * (i + .5) for i in range(max(1, full))]
        tail = dur - full * minute         # the last, incomplete minute
        if tail > 10 + 1e-6:
            starts.append(full * minute + tail / 2)
    out = []
    for s in starts:
        s = max(0.0, min(s, dur - ins)) if dur >= ins else 0.0
        if out and s < out[-1] + ins:
            continue
        out.append(round(s, 3))
    return out


def _insert_size(info) -> tuple:
    """The insert's size in the output frame: as wide as the screen, its own shape kept, and never taller
    than the screen (a very tall insert is fitted by height instead)."""
    try:
        iw, ih = int(info.get("width") or 0), int(info.get("height") or 0)
    except (TypeError, ValueError):
        iw = ih = 0
    if iw < 2 or ih < 2:
        return W, 2 * (H // 4)
    sw = W
    sh = max(2, int(round(sw * ih / iw / 2)) * 2)
    if sh > H:
        sh = H
        sw = max(2, int(round(sh * iw / ih / 2)) * 2)
    return sw, sh


def _audio_gain(volume=100, muted=False) -> str:
    """The volume the person chose, applied after loudness is evened out. A boost is followed by a limiter so the
    loudest moments do not crackle."""
    try:
        v = 0.0 if muted else max(0.0, min(2.0, float(volume) / 100))
    except (TypeError, ValueError):
        v = 1.0
    if abs(v - 1.0) < 0.001:
        return ""
    if v > 1.0:
        return f",volume={v:.3f},alimiter=limit=0.98:level=false"
    return f",volume={v:.3f}"


def _insertion_graph(dur, insertion, ins_idx: int, v_label: str, base_a=None, base_highpass=False, gain="") -> tuple:
    """Pause the clip at every mark on one blurred frame, and play the insert over it in full width and in the
    middle. Nothing of the insert is cut: the pause lasts exactly as long as the insert. Returns
    (filter text, final picture, final sound, how long the clip now is)."""
    info = insertion or {}
    try:
        ins = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        return "", v_label, "", dur
    every = info.get("every") or config.INSERT_EVERY
    starts = insertion_starts(dur, ins, every)
    if not starts:
        return "", v_label, "", dur
    fps = config.OUT_FPS
    pause = max(1, int(round(ins * fps))) / fps          # the insert's own length, in whole frames
    starts = [max(0.0, min(round(p * fps) / fps, max(0.0, dur - pause))) for p in starts]
    starts = [0.0 if p < 1 / fps - 1e-6 else p for p in starts]      # no sub-frame sliver before the first insert
    kept = []
    for p in starts:
        if not kept or p >= kept[-1] + pause - 1e-6:
            kept.append(p)
    starts = kept
    if not starts:
        return "", v_label, "", dur
    k = len(starts)
    bounds = [0.0] + starts + [float(dur)]
    bases = [(i, bounds[i], bounds[i + 1]) for i in range(k + 1) if bounds[i + 1] - bounds[i] > 1e-4]
    parts = []
    outs = [f"sb{i}" for i in range(len(bases))] + [f"fp{i}" for i in range(k)]
    parts.append(f"[{v_label}]split={len(outs)}" + "".join(f"[{x}]" for x in outs) + ";")
    for n, (_i, a, b) in enumerate(bases):
        parts.append(f"[sb{n}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS,"
                     f"tpad=stop_mode=clone:stop_duration={b - a:.3f},trim=duration={b - a:.3f},"
                     f"setpts=PTS-STARTPTS,format=yuv420p[vb{n}];")
    sw, sh = _insert_size(info)
    parts.append(f"[{ins_idx}:v]fps={fps},scale={sw}:{sh}:flags=lanczos,setsar=1,format=yuv420p,"
                 f"setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={pause:.3f},"
                 f"trim=duration={pause:.3f},setpts=PTS-STARTPTS[iv];")
    if k > 1:
        parts.append("[iv]split=" + str(k) + "".join(f"[iv{i}]" for i in range(k)) + ";")
    for i, p in enumerate(starts):
        q = p + 1 / fps
        src = f"[iv{i}]" if k > 1 else "[iv]"
        parts.append(f"[fp{i}]trim=start={p:.3f}:end={q:.3f},setpts=PTS-STARTPTS,"
                     f"tpad=stop_mode=clone:stop_duration={pause:.3f},trim=duration={pause:.3f},"
                     f"setpts=PTS-STARTPTS,boxblur=10:2,format=yuv420p[fb{i}];")
        parts.append(f"[fb{i}]{src}overlay={max(0, (W - sw) // 2)}:{max(0, (H - sh) // 2)},"
                     f"format=yuv420p[sp{i}];")
    # The clip's own sound plays everywhere except while its picture is frozen.
    if base_a:
        if len(bases) > 1:
            parts.append(f"{base_a}asplit=" + str(len(bases)) + "".join(f"[ba{i}]" for i in range(len(bases))) + ";")
        for n, (_i, a, b) in enumerate(bases):
            src = f"[ba{n}]" if len(bases) > 1 else base_a
            hp = ",highpass=f=70" if base_highpass else ""
            length = b - a
            parts.append(f"{src}atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS{hp},"
                         f"apad=whole_dur={length:.3f},atrim=duration={length:.3f},aresample=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[sa{n}];")
    else:                                   # the clip's own sound is damaged or missing: silence under it
        if len(bases) > 1:
            parts.append("anullsrc=r=48000:cl=stereo,asplit=" + str(len(bases))
                         + "".join(f"[ba{i}]" for i in range(len(bases))) + ";")
        for n, (_i, a, b) in enumerate(bases):
            src = f"[ba{n}]" if len(bases) > 1 else "anullsrc=r=48000:cl=stereo"
            parts.append(f"{src}atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,aresample=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[sa{n}];")
    if info.get("audio", True):
        if k > 1:
            parts.append(f"[{ins_idx}:a]asplit={k}" + "".join(f"[ia{i}]" for i in range(k)) + ";")
        for i in range(k):
            src = f"[ia{i}]" if k > 1 else f"[{ins_idx}:a]"
            parts.append(f"{src}atrim=duration={pause:.3f},asetpts=PTS-STARTPTS,"
                         f"apad=whole_dur={pause:.3f},atrim=duration={pause:.3f},aresample=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[si{i}];")
    else:
        if k > 1:
            parts.append("anullsrc=r=48000:cl=stereo,asplit=" + str(k)
                         + "".join(f"[na{i}]" for i in range(k)) + ";")
        for i in range(k):
            src = f"[na{i}]" if k > 1 else "anullsrc=r=48000:cl=stereo"
            parts.append(f"{src}atrim=duration={pause:.3f},aresample=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[si{i}];")
    by_gap = {i: n for n, (i, _a, _b) in enumerate(bases)}
    order = []
    for j in range(k + 1):
        n = by_gap.get(j)
        if n is not None:
            order.append(f"[vb{n}][sa{n}]")
        if j < k:
            order.append(f"[sp{j}][si{j}]")
    parts.append("".join(order) + f"concat=n={len(order)}:v=1:a=1[vc][ac];")
    parts.append(f"[ac]loudnorm=I=-14:TP=-1.5:LRA=11{gain}[aout];")
    return "".join(parts), "vc", "aout", dur + k * pause


def render_clip(src: Path, out_dir: Path, name: str, clip: dict, words: list, src_w: int, src_h: int) -> dict:
    """Writes <name>.mp4, <name>.jpg and <name>.ass into out_dir. Returns file names."""
    stop.check()
    out_dir.mkdir(parents=True, exist_ok=True)
    start, end = clip["start"], clip["end"]
    bait = clip.get("bait")
    baits = clip.get("baits") or []
    audio = clip.get("audio")
    silent = bool(clip.get("silent"))
    main_x = clip.get("main_x")
    main_x = 0.0 if main_x is None else float(main_x)
    main_y = clip.get("main_y")
    main_y = 0.0 if main_y is None else float(main_y)
    bait_y = clip.get("bait_y")
    bait_y = 0.0 if bait_y is None else float(bait_y)
    if bait or baits:
        if clip.get("template") == "bait_square" or (baits and clip.get("template") != "bait"):
            layout, fg_h, hook_y, cap_y = "bait_square", BAIT_MAIN_H, BAIT_HOOK_Y, BAIT_CAP_Y
        else:
            layout, fg_h, hook_y, cap_y = "bait", BAIT_HALF, BAIT_HOOK_Y, BAIT_CAP_Y
    else:
        layout, fg_h, hook_y, cap_y = geometry(src_w, src_h, clip.get("layout", "blur"))
    face = clip.get("facecam")
    if layout == "gameplay" and not (face and len(face) == 4):
        layout = "crop"     # no webcam found: the game fills the screen, which is still the right shape
    hook_y = _hook_y(layout, hook_y, face)
    cap_x = clip.get("caption_x")
    cap_x = 0.5 if cap_x is None else cap_x
    cap_scale = clip.get("caption_scale")
    if cap_scale is None:                                    # older clips only have caption_size, a percentage
        try:
            cap_scale = float(clip.get("caption_size", 100)) / 100
        except (TypeError, ValueError):
            cap_scale = 1.0
    cap_y_norm = clip.get("caption_y")
    if cap_y_norm is not None:
        try:
            cap_y = float(cap_y_norm) * H
        except (TypeError, ValueError):
            pass
    ass = build_ass(words if clip.get("captions", True) else [], start, end, clip.get("hook") or "", clip.get("style", "bounce"),
                    clip.get("highlight_words", []), hook_y, cap_y, cap_x=cap_x, caption_scale=cap_scale)
    # The clip is made in a short work folder and moved into place afterwards. The caption step of ffmpeg cannot
    # open files whose full path is longer than 260 characters on Windows, which a data folder deep inside other
    # folders easily reaches. Inside the work folder every name is short and relative (a drive colon would also
    # break the filter syntax).
    work = Path(tempfile.mkdtemp(prefix="pk"))
    try:
        if baits:
            raw = clip.get("bait_durations") or []
            durations = [max(0.0, float((raw[i] if i < len(raw) else 1.0) or 0)) for i in range(len(baits))]
            total = max(1.0, sum(durations))       # never loop absurdly many times for missing or zero lengths
            reps = max(1, math.ceil(max(0.0, end - start) / total))
            baits = list(baits) * reps
        # The title and description are also written into the file itself, for any place that reads them from it.
        meta = {"title": clip.get("title") or "", "description": clip.get("description") or "", "comment": clip.get("description") or ""}
        out = _render_in(work, src, out_dir, name, start, end, layout, fg_h, ass, face=face, meta=meta, bait=bait,
                         baits=baits, main_x=main_x, main_y=main_y, bait_y=bait_y, silent=silent, audio=audio,
                         overlay=clip.get("overlay"), insertion=clip.get("insertion"),
                         volume=clip.get("volume", 100), muted=bool(clip.get("muted")))
        if bait or baits:
            out["layout"] = clip.get("layout", "blur")
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _render_in(work: Path, src: Path, out_dir: Path, name: str, start, end, layout, fg_h, ass: str, face=None, meta=None,
               bait=None, baits=None, main_x=0.0, main_y=0.0, bait_y=0.0, silent=False, audio=None,
               overlay=None, insertion=None, volume=100, muted=False) -> dict:
    global _qsv_ok
    (work / f"{name}.ass").write_text(ass, encoding="utf-8")
    (work / "f").mkdir()
    for f in config.FONTS_DIR.glob("*.ttf"):
        shutil.copyfile(f, work / "f" / f.name)
    ov_name = ""
    if overlay and overlay.get("path"):
        src_ov = Path(overlay["path"])
        ext = src_ov.suffix.lower()
        if ext in OVERLAY_TYPES and src_ov.is_file():
            ov_name = f"overlay{ext}"
            shutil.copyfile(src_ov, work / ov_name)
    ins_name = ""
    if insertion and insertion.get("path"):
        src_ins = Path(insertion["path"])
        ext = src_ins.suffix.lower()
        if ext in INSERT_TYPES and src_ins.is_file():
            ins_name = f"insert{ext}"
            shutil.copyfile(src_ins, work / ins_name)
    baits = [Path(p) for p in (baits or []) if p]
    next_idx = 1 + len(baits) if baits else (2 if bait else 1)
    audio_idx = None
    if audio and not silent:
        audio_idx = next_idx
        next_idx += 1
    ov_idx = None
    if ov_name:
        ov_idx = next_idx
        next_idx += 1
    ins_idx = None
    if ins_name:
        ins_idx = next_idx
    fc = ""
    bait_label = "1:v"
    if len(baits) > 1:
        fc += "".join(f"[{1 + i}:v]" for i in range(len(baits))) + f"concat=n={len(baits)}:v=1:a=0[baitcat];"
        bait_label = "baitcat"
    fc += _filter(layout, fg_h, face, bait=bool(baits or bait), main_x=main_x, main_y=main_y, bait_y=bait_y,
                  bait_label=bait_label)
    last = "v0"
    if ov_name:
        chain = _overlay_filter(overlay, ov_idx, "v0", "v1")
        if chain:
            fc += chain
            last = "v1"
    fc += f"[{last}]ass={name}.ass:fontsdir=f[vfull];"
    dur = end - start
    final = dur
    vmap, amap = "[vfull]", None
    base_a = None if silent else (f"[{audio_idx}:a]" if audio_idx is not None else "[0:a]")
    gain = "" if silent else _audio_gain(volume, muted)
    if ins_name:
        graph, vlabel, alabel, final = _insertion_graph(dur, insertion, ins_idx, "vfull", base_a, audio_idx is not None,
                                                        gain)
        if graph:
            fc += graph
            vmap, amap = f"[{vlabel}]", f"[{alabel}]"
        else:
            final = dur
    base = ["ffmpeg", "-y", "-v", "error", *INPUT_GUARD, "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src)]
    if baits:
        for p in baits:
            base += [*INPUT_GUARD, "-i", str(p)]
    elif bait:
        base += [*INPUT_GUARD, "-stream_loop", "-1", "-i", str(bait)]
    if audio and not silent:
        base += [*INPUT_GUARD, "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(audio)]
    if ov_name:
        base += [*INPUT_GUARD, "-stream_loop", "-1", "-i", ov_name]
    if ins_name:
        base += [*INPUT_GUARD, "-i", ins_name]
    if amap:
        base += ["-filter_complex", fc, "-map", vmap, "-map", amap,
                 "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    elif silent:
        base += ["-filter_complex", fc, "-map", vmap, "-an"]
    else:
        source = f"{audio_idx}:a:0" if audio_idx is not None else "0:a:0"
        af = "highpass=f=70,loudnorm=I=-14:TP=-1.5:LRA=11" if audio_idx is not None else "loudnorm=I=-14:TP=-1.5:LRA=11"
        base += ["-filter_complex", fc, "-map", vmap, "-map", source, "-af", af + gain,
                 "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    for k, v in (meta or {}).items():
        if v:
            base += ["-metadata", f"{k}={v}"]
    if bait or baits:
        base += ["-t", f"{(final if amap else dur):.2f}"]
    if ov_name:
        base += ["-shortest"]     # the looping picture never ends by itself: the clip's own length ends it
    base += ["-movflags", "+faststart", "-pix_fmt"]
    encoders = []
    if _qsv_ok is not False:
        encoders.append(("qsv", ["nv12", "-c:v", "h264_qsv", "-global_quality", "23", "-preset", "fast"]))
    encoders.append(("x264", ["yuv420p", "-c:v", "libx264", "-crf", "21", "-preset", "veryfast"]))
    err = None
    timeout = max(RENDER_SECONDS, int(dur * 4))
    for label, enc in encoders:
        p = stop.run(base + enc + [f"{name}.mp4"], cwd=work, capture_output=True, text=True,
                     encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=timeout)
        if p.returncode == 0:
            if label == "qsv":
                _qsv_ok = True
            break
        err = p.stderr[-1200:]
        if label == "qsv":
            _qsv_ok = False
    else:
        raise RuntimeError(f"Render failed: {err}")
    cover_t = min(1.2, (end - start) / 2)
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{cover_t:.2f}", "-i", f"{name}.mp4", "-frames:v", "1",
         "-q:v", "3", f"{name}.jpg"], cwd=work)
    for ext in ("mp4", "jpg", "ass"):
        shutil.move(str(work / f"{name}.{ext}"), str(out_dir / f"{name}.{ext}"))
    return {"file": f"{name}.mp4", "cover": f"{name}.jpg", "layout": layout,
            "duration": round(float(final), 3)}


def render_edit(src: Path, out: Path, start: float, end: float, volume=100, muted=False,
                speed=1.0, rotate=0, flip="", audio=None) -> dict:
    """The source itself, cut and changed: trim, speed, volume, rotate and flip, in its own shape.

    This is the working video an edited job is made from, and the short piece a clip is prepared from when the
    person changed its sound or speed. Nothing is laid over it: no vertical layout, no burned captions."""
    global _qsv_ok
    src, out = Path(src), Path(out)
    stop.check()
    try:
        speed = max(0.5, min(2.0, float(speed)))
    except (TypeError, ValueError):
        speed = 1.0
    try:
        rotate = int(rotate)
    except (TypeError, ValueError):
        rotate = 0
    rotate = rotate if rotate in (0, 90, 180, 270) else 0
    flip = str(flip or "").lower()
    flip = flip if flip in ("h", "v") else ""
    dur = max(0.1, float(end) - float(start))
    out_dur = dur / speed
    if audio is None:
        try:
            audio = bool(probe(src, audio=False).get("audio"))
        except Exception:  # noqa: BLE001 - no readable audio: the picture is still edited
            audio = False
    vf = []
    if abs(speed - 1.0) > 1e-6:
        vf.append(f"setpts=(PTS-STARTPTS)/{speed:.4f}")
    if rotate == 90:
        vf.append("transpose=1")
    elif rotate == 180:
        vf.append("transpose=1,transpose=1")
    elif rotate == 270:
        vf.append("transpose=2")
    if flip == "h":
        vf.append("hflip")
    elif flip == "v":
        vf.append("vflip")
    vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    vf.append("format=yuv420p")
    af = []
    if audio:
        if abs(speed - 1.0) > 1e-6:
            af.append(f"atempo={speed:.4f}")
        gain = _audio_gain(volume, muted).lstrip(",")
        if gain:
            af.append(gain)
    work = Path(tempfile.mkdtemp(prefix="pk-edit-"))
    try:
        base = ["ffmpeg", "-y", "-v", "error", *INPUT_GUARD, "-ss", f"{float(start):.3f}", "-t", f"{dur:.3f}",
                "-i", str(src), "-map", "0:v:0"]
        base += ["-map", "0:a:0?"] if audio else ["-an"]
        base += ["-vf", ",".join(vf)]
        if af:
            base += ["-af", ",".join(x for x in af if x)]
        timeout = max(RENDER_SECONDS, int(out_dur * 4))
        encoders = []
        if _qsv_ok is not False:
            encoders.append(("qsv", ["-c:v", "h264_qsv", "-global_quality", "23", "-preset", "fast", "-pix_fmt", "nv12"]))
        encoders.append(("x264", ["-c:v", "libx264", "-crf", "21", "-preset", "veryfast", "-pix_fmt", "yuv420p"]))
        err = None
        for label, enc in encoders:
            cmd = base + enc
            if audio:
                cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
            cmd += ["-movflags", "+faststart", str(work / "edit.mp4")]
            p = stop.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                         creationflags=NO_WINDOW, timeout=timeout)
            if p.returncode == 0:
                if label == "qsv":
                    _qsv_ok = True
                break
            err = p.stderr[-1200:]
            if label == "qsv":
                _qsv_ok = False
        else:
            raise RuntimeError(f"Render failed: {err}")
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        shutil.move(str(work / "edit.mp4"), str(out))
        return {"file": str(out), "duration": round(out_dur, 3), "audio": bool(audio)}
    finally:
        shutil.rmtree(work, ignore_errors=True)
