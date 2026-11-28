"""Free-form desktop driver over the Citrix session window, built on winio.BgBackend.

The QR tunnel can only talk to the bridge *after* IntelliJ + the bridge plugin are already
running inside the VDI. Bringing the session up from nothing (web logins, launching the
nested dev desktop, starting IntelliJ, opening the bridge tool window) happens entirely in
pixels inside the Citrix session, before any tunnel exists. This module reuses the tunnel's
own background-safe primitives for exactly that:

    shot(...)            PrintWindow capture of the Citrix session window (occlusion-safe)
    click/double_click   posted mouse messages to the ICA display child (no cursor hijack)
    type(text)           WM_CHAR per char (layout-independent -- '$' etc. land verbatim)
    key(name)/combo(...) named keys and chords (Tab, Enter, Esc, Ctrl+A, ...)
    clear()              select-all + Backspace

All coordinates are pixels in the grab image, which equals the Citrix window's own rect --
the same coordinate space winio.BgBackend.focus_click consumes. On the Citrix backend this
drives input WITHOUT foregrounding the window or moving the host's real cursor (see winio.py);
on the RDP/legacy backends it falls back to SendInput bracketed by begin/end_input.

IMPORTANT: this physically drives the VDI. Never run it while the QR tunnel (the vdi-tunnel
MCP server) is also issuing input -- two drivers posting into one session corrupt each other.
Run it inline in the main session only, never from a subagent (see CLAUDE.md).
"""
import os
import re
import time
import ctypes
import unicodedata
from ctypes import wintypes
import cv2
import numpy as np

from . import winio
from . import winput as W
from .config import Config

# OCR is the precision workhorse: locate a UI label by text and click its true centre, instead
# of eyeballing pixel coords off a scaled screenshot (every misclick in the first run came from
# that). tesseract ships on the host at the path below; pytesseract wraps it.
try:
    import pytesseract
    for _p in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
               r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"):
        if os.path.exists(_p):
            pytesseract.pytesseract.tesseract_cmd = _p
            break
    _HAS_OCR = True
except Exception:
    _HAS_OCR = False

# Language data: a repo-local host/tools/tessdata (eng + deu) wins over the system install, which
# ships English only. German matters for the umlauts on a German-language desktop ("Öffnen",
# "Schließen"). TESSDATA_PREFIX rather than --tessdata-dir: pytesseract shlex-splits its config
# string, which eats the backslashes of a Windows path.
_TESSDATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "tools", "tessdata")
_SYSTEM_TESSDATA = r"C:\Program Files\Tesseract-OCR\tessdata"


def _available_langs():
    base = _TESSDATA if os.path.isfile(os.path.join(_TESSDATA, "eng.traineddata")) else _SYSTEM_TESSDATA
    try:
        return base, {f[:-len(".traineddata")] for f in os.listdir(base) if f.endswith(".traineddata")}
    except OSError:
        return base, {"eng"}


_TESS_BASE, _LANGS = _available_langs()
if _TESS_BASE == _TESSDATA:
    os.environ["TESSDATA_PREFIX"] = _TESSDATA
DEFAULT_LANG = "eng+deu" if "deu" in _LANGS else "eng"

# OCR preprocessing passes. tesseract wants dark text on a light ground:
#   plain   the image as captured (web pages, Explorer, light Swing forms)
#   invert  negative (IntelliJ's dark theme, dark title bars, the dark Start menu)
#   adaptive  local (adaptive) threshold + tesseract's single-block layout mode: small captions
#             on coloured buttons and icon toolbars (an application's shortcut bar), where
#             the default page segmentation finds no text blocks at all
PREP_PASSES = ("plain", "invert", "adaptive")

user32 = winio.user32

# Virtual-key codes for named keys. Extended keys (arrows, nav cluster, etc.) must carry the
# 0x01000000 lParam bit on the Citrix WM_KEYDOWN/UP path, or a German layout mis-maps them
# (the VK_DELETE -> ',' trap documented in winput.clear_field). Backspace is preferred over
# Delete everywhere for the same reason.
_VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "back": 0x08, "space": 0x20, "delete": 0x2E, "del": 0x2E,
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "menu": 0x12,
    "win": 0x5B, "lwin": 0x5B,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pgup": 0x21,
    "pagedown": 0x22, "pgdn": 0x22, "insert": 0x2D,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "a": 0x41, "l": 0x4C,  # common combos (Ctrl+A, Ctrl+L address bar)
}
_EXTENDED = {0x26, 0x28, 0x25, 0x27, 0x24, 0x23, 0x21, 0x22, 0x2D, 0x2E, 0x5B}
_MODIFIERS = {"ctrl", "control", "shift", "alt", "menu", "win", "lwin"}


class ExpectationError(RuntimeError):
    """An action's expected effect (text appeared / disappeared / region changed) did not happen."""


def _fold(s):
    """Strip diacritics (ö -> o, é -> e) so a query matches whether or not OCR read the umlaut."""
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def _norm_text(s):
    return re.sub(r"\s+", " ", _fold(s).strip().lower())


def _prep_image(img, mode):
    """Apply one preprocessing pass (see PREP_PASSES) to a BGR image."""
    if mode == "plain":
        return img
    if mode == "invert":
        return cv2.bitwise_not(img)
    if mode == "adaptive":
        return img      # thresholded after upscaling, in _ocr_image_lines
    raise ValueError(f"unknown prep pass: {mode!r} (known: {PREP_PASSES}, auto, multi)")


def _prep_order(img, prep):
    """Which passes to run, in order. 'auto'/'multi' start with the pass that suits the image's
    overall brightness; a single named pass runs alone."""
    if prep in PREP_PASSES:
        return [prep]
    if prep not in ("auto", "multi"):
        raise ValueError(f"unknown prep: {prep!r}")
    dark = float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).mean()) < 110.0
    return ["invert", "plain", "adaptive"] if dark else ["plain", "invert", "adaptive"]


def _ocr_image_lines(img, upscale=2.0, lang=None, prep="plain"):
    """OCR an (optionally upscaled) BGR image; return lines as lists of word dicts whose coords
    are in the ORIGINAL image's pixel space (the upscale is divided back out). `prep` is one
    preprocessing pass from PREP_PASSES. Module-level so it can be tested on a saved screenshot
    without a live backend."""
    if not _HAS_OCR:
        raise RuntimeError("pytesseract/tesseract not available on host")
    lang = lang or DEFAULT_LANG
    img = _prep_image(img, prep)
    up = float(upscale) if upscale else 1.0
    im = cv2.resize(img, None, fx=up, fy=up, interpolation=cv2.INTER_CUBIC) if up != 1.0 else img
    if prep == "adaptive":
        gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
        src = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                    cv2.THRESH_BINARY, 31, 10)
        config = "--psm 6"
    else:
        src, config = cv2.cvtColor(im, cv2.COLOR_BGR2RGB), ""
    d = pytesseract.image_to_data(src, lang=lang, config=config,
                                  output_type=pytesseract.Output.DICT)
    lines = {}
    for i in range(len(d["text"])):
        t = d["text"][i].strip()
        if not t:
            continue
        conf = float(d["conf"][i])
        if conf < 0:
            continue
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        lines.setdefault(key, []).append({
            "text": t, "conf": conf,
            "x": d["left"][i] / up, "y": d["top"][i] / up,
            "w": d["width"][i] / up, "h": d["height"][i] / up})
    return list(lines.values())


def _match_lines(lines, query):
    """Rank matches for `query` across OCR lines. Exact-span matches first, then whole-token
    matches, then by OCR confidence — so a 'report' folder outranks 'howto-report.txt' and
    'report.7z' even when those have equal or higher confidence. cx,cy is the centre of the
    smallest consecutive word span containing the query. Spaces are ignored when comparing, so
    'DataStore' matches a caption OCR split into 'Data Store' and vice versa."""
    qn = _norm_text(query)
    qs = qn.replace(" ", "")
    if not qs:
        return []
    out = []
    for words in lines:
        norms = [_norm_text(w["text"]).replace(" ", "") for w in words]
        if qs not in "".join(norms):
            continue
        best = None
        for i in range(len(words)):
            acc = ""
            for j in range(i, len(words)):
                acc += norms[j]
                if qs in acc:
                    if best is None or (j - i) < (best[1] - best[0]):
                        best = (i, j)
                    break
        span = words[best[0]:best[1] + 1] if best else words
        span_norm = "".join(norms[best[0]:best[1] + 1]) if best else "".join(norms)
        x0 = min(w["x"] for w in span); y0 = min(w["y"] for w in span)
        x1 = max(w["x"] + w["w"] for w in span); y1 = max(w["y"] + w["h"] for w in span)
        out.append({"text": " ".join(w["text"] for w in span),
                    "cx": int((x0 + x1) / 2), "cy": int((y0 + y1) / 2),
                    "x": int(x0), "y": int(y0), "w": int(x1 - x0), "h": int(y1 - y0),
                    "conf": round(sum(w["conf"] for w in span) / len(span), 1),
                    "exact": 1 if span_norm == qs else 0,
                    "whole": 1 if qs in norms else 0})
    out.sort(key=lambda m: (-m["exact"], -m["whole"], -m["conf"]))
    return out


def _find_in_image(img, query, upscale=2.0, lang=None, prep="auto"):
    """Find `query` in a BGR image, trying the preprocessing passes in turn. Stops at the first
    pass that yields an exact match; otherwise merges what every pass found. Each match carries
    the pass that produced it in 'prep'."""
    found = []
    for mode in _prep_order(img, prep):
        ms = _match_lines(_ocr_image_lines(img, upscale, lang, mode), query)
        for m in ms:
            m["prep"] = mode
        found.extend(ms)
        if any(m["exact"] for m in ms):
            break
    # the same label seen by two passes: keep the better-ranked one
    found.sort(key=lambda m: (-m["exact"], -m["whole"], -m["conf"]))
    out = []
    for m in found:
        if not any(abs(m["cx"] - o["cx"]) <= 8 and abs(m["cy"] - o["cy"]) <= 8 for o in out):
            out.append(m)
    return out


def _read_image_text(img, upscale=2.0, lang=None, prep="auto", min_conf=40.0):
    """Everything readable in a BGR image as text lines [{text,x,y,w,h,conf,prep}], top to
    bottom. 'auto' reads with the one pass that suits the image's brightness; 'multi' merges all
    passes (for screens that mix light and dark areas)."""
    order = _prep_order(img, prep)
    passes = order if prep == "multi" else order[:1]
    out = []
    for mode in passes:
        segments = []
        for words in _ocr_image_lines(img, upscale, lang, mode):
            words = sorted((w for w in words if w["conf"] >= min_conf), key=lambda w: w["x"])
            # one OCR line can span unrelated columns (a label, then a field far to its right):
            # cut it where the gap is much wider than the text is tall
            seg = []
            for w in words:
                if seg and w["x"] - (seg[-1]["x"] + seg[-1]["w"]) > 3.0 * max(w["h"], seg[-1]["h"]):
                    segments.append(seg); seg = []
                seg.append(w)
            if seg:
                segments.append(seg)
        for words in segments:
            x0 = min(w["x"] for w in words); y0 = min(w["y"] for w in words)
            x1 = max(w["x"] + w["w"] for w in words); y1 = max(w["y"] + w["h"] for w in words)
            line = {"text": " ".join(w["text"] for w in words),
                    "x": int(x0), "y": int(y0), "w": int(x1 - x0), "h": int(y1 - y0),
                    "conf": round(sum(w["conf"] for w in words) / len(words), 1), "prep": mode}
            cy = line["y"] + line["h"] / 2
            dup = next((o for o in out
                        if abs((o["y"] + o["h"] / 2) - cy) <= 6
                        and min(o["x"] + o["w"], line["x"] + line["w"]) - max(o["x"], line["x"]) > 0), None)
            if dup is None:
                out.append(line)
            elif line["conf"] > dup["conf"]:
                out[out.index(dup)] = line
    out.sort(key=lambda l: (l["y"], l["x"]))
    return out


def _changed_fraction(a, b):
    """Fraction of pixels that differ noticeably between two same-sized BGR images."""
    if a.shape != b.shape:
        return 1.0
    diff = cv2.absdiff(cv2.cvtColor(a, cv2.COLOR_BGR2GRAY), cv2.cvtColor(b, cv2.COLOR_BGR2GRAY))
    return float((diff > 25).mean())


class Desk:
    def __init__(self, cfg=None):
        self.cfg = cfg or Config()
        self.be = winio.make_backend(self.cfg)
        self.kind = type(self.be).__name__
        # top-level hwnd for geometry/title (BgBackend.top, RdpBgBackend.top; legacy has none)
        self.top = getattr(self.be, "top", None)

    # --- info ---
    def window(self):
        if self.top is None:
            return {"kind": self.kind, "title": None, "rect": None}
        r = wintypes.RECT()
        user32.GetWindowRect(self.top, ctypes.byref(r))
        return {"kind": self.kind, "title": winio._title_of(self.top),
                "rect": (r.left, r.top, r.right, r.bottom),
                "size": (r.right - r.left, r.bottom - r.top)}

    # --- capture ---
    def grab(self):
        return self.be.grab()

    def shot(self, path, region=None, scale=1.0):
        """Grab the session window; optionally crop region=(x,y,w,h) and/or scale; save PNG.
        Returns (saved_path, (full_w, full_h))."""
        img = self.be.grab()
        h, w = img.shape[:2]
        if region:
            x, y, rw, rh = region
            x = max(0, min(x, w - 1)); y = max(0, min(y, h - 1))
            rw = max(1, min(rw, w - x)); rh = max(1, min(rh, h - y))
            img = img[y:y + rh, x:x + rw]
        if scale != 1.0:
            img = cv2.resize(img, (int(img.shape[1] * scale), int(img.shape[0] * scale)))
        cv2.imwrite(path, img)
        return path, (w, h)

    # --- input: bracket SendInput backends, no-op on BgBackend ---
    def _begin(self):
        self.be.begin_input()

    def _end(self):
        self.be.end_input()

    def click(self, x, y, settle=0.25):
        self._begin()
        try:
            self.be.focus_click(int(x), int(y))
        finally:
            self._end()
        time.sleep(settle)

    def double_click(self, x, y, settle=0.3):
        self._begin()
        try:
            self.be.focus_click(int(x), int(y))
            time.sleep(0.08)
            self.be.focus_click(int(x), int(y))
        finally:
            self._end()
        time.sleep(settle)

    def type(self, text, settle=0.2):
        self._begin()
        try:
            self.be.type_text(text)
        finally:
            self._end()
        time.sleep(settle)

    def clear(self):
        self._begin()
        try:
            self.be.clear_field()
        finally:
            self._end()

    # --- named keys / chords ---
    def _bg_key(self, vk, up):
        sc = user32.MapVirtualKeyW(vk, 0)
        ext = 0x01000000 if vk in _EXTENDED else 0
        lp = (sc << 16) | ext | (0xC0000001 if up else 1)
        res = ctypes.c_ulong(0)
        msg = winio.WM_KEYUP if up else winio.WM_KEYDOWN
        user32.SendMessageTimeoutW(self.be.ctx, msg, vk, lp,
                                   winio.SMTO_ABORTIFHUNG, 1000, ctypes.byref(res))

    def _key_down_up(self, vks_down, settle=0.03):
        """Press the given VKs in order, release in reverse. On BgBackend via posted messages;
        otherwise via SendInput, bracketed by begin/end_input."""
        if self.kind == "BgBackend":
            for vk in vks_down:
                self._bg_key(vk, False); time.sleep(0.015)
            for vk in reversed(vks_down):
                self._bg_key(vk, True); time.sleep(0.015)
        else:
            self._begin()
            try:
                for vk in vks_down:
                    W._vk(vk); time.sleep(0.015)
                for vk in reversed(vks_down):
                    W._vk(vk, True); time.sleep(0.015)
            finally:
                self._end()
        time.sleep(settle)

    def key(self, name):
        name = name.strip().lower()
        if name not in _VK:
            raise ValueError(f"unknown key: {name!r} (known: {sorted(_VK)})")
        self._key_down_up([_VK[name]])

    def combo(self, spec):
        """A chord like 'ctrl+a', 'ctrl+shift+l', 'alt+f4'."""
        parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
        vks = []
        for p in parts:
            if p not in _VK:
                raise ValueError(f"unknown key in combo {spec!r}: {p!r}")
            vks.append(_VK[p])
        self._key_down_up(vks)

    # --- element finding: OCR text + template matching (the precision layer) ---
    @staticmethod
    def _norm(s):
        return re.sub(r"\s+", " ", s.strip().lower())

    def _clamp_region(self, img, region):
        if not region:
            return img, 0, 0
        H, W = img.shape[:2]
        x, y, w, h = region
        x = max(0, min(int(x), W - 1)); y = max(0, min(int(y), H - 1))
        w = max(1, min(int(w), W - x)); h = max(1, min(int(h), H - y))
        return img[y:y + h, x:x + w], x, y

    def find_text(self, query, region=None, upscale=2.0, lang=None, prep="auto"):
        """Locate `query` (case-, whitespace- and diacritic-insensitive substring of a line).
        Returns matches [{text,cx,cy,x,y,w,h,conf,exact,whole,prep}] ranked exact → whole-token →
        confidence, in full-res grab coords; cx,cy is the centre of the smallest word span
        containing the query. `prep` picks the preprocessing: 'auto' tries plain / inverted /
        adaptive-threshold passes until one gives an exact match, or name a single pass."""
        if not _HAS_OCR:
            raise RuntimeError("pytesseract/tesseract not available on host")
        img, ox, oy = self._clamp_region(self.be.grab(), region)
        matches = _find_in_image(img, query, upscale, lang, prep)
        for m in matches:
            m["cx"] += ox; m["cy"] += oy; m["x"] += ox; m["y"] += oy
        return matches

    def read_text(self, region=None, upscale=2.0, lang=None, prep="auto", min_conf=40.0):
        """All readable text lines in the (optionally cropped) grab, top to bottom, in full-res
        grab coords: [{text,x,y,w,h,conf,prep}]. The cheap way to see what a mask says without
        opening a screenshot. Use prep='multi' when the region mixes light and dark areas."""
        if not _HAS_OCR:
            raise RuntimeError("pytesseract/tesseract not available on host")
        img, ox, oy = self._clamp_region(self.be.grab(), region)
        lines = _read_image_text(img, upscale, lang, prep, min_conf)
        for l in lines:
            l["x"] += ox; l["y"] += oy
        return lines

    def resolve(self, x, y, anchor=None, anchor_region=None, lang=None, prep="auto"):
        """Turn (x, y) into full-res grab coords. Without `anchor` they already are. With
        `anchor` (a text on screen, e.g. a window title or a field label) they are offsets from
        the anchor text's top-left corner -- so a position recorded relative to something that
        moves with the window stays valid when the window does."""
        if not anchor:
            return int(x), int(y)
        matches = self.find_text(anchor, anchor_region, lang=lang, prep=prep)
        if not matches:
            raise LookupError(f"anchor text not found: {anchor!r}")
        return matches[0]["x"] + int(x), matches[0]["y"] + int(y)

    def click_text(self, query, region=None, upscale=2.0, lang=None, index=0,
                   dbl=False, settle=0.3, dx=0, dy=0, prep="auto"):
        matches = self.find_text(query, region, upscale, lang, prep)
        if not matches:
            raise LookupError(f"text not found: {query!r}")
        m = matches[index]
        (self.double_click if dbl else self.click)(m["cx"] + dx, m["cy"] + dy, settle=settle)
        return m

    def find_template(self, tmpl_path, region=None, threshold=0.72):
        """Locate an icon/image template on screen via normalised cross-correlation. Returns
        {cx,cy,score} of the best match, or None below threshold."""
        img, ox, oy = self._clamp_region(self.be.grab(), region)
        tmpl = cv2.imread(tmpl_path)
        if tmpl is None:
            raise FileNotFoundError(tmpl_path)
        if float(tmpl.std()) < 8.0:
            # a near-uniform template makes TM_CCOEFF_NORMED spike to 1.0 on any flat patch
            # (top-left corner etc.) — a useless match. Capture a distinctive crop instead.
            raise ValueError(f"template too uniform (std<8): {tmpl_path}")
        res = cv2.matchTemplate(img, tmpl, cv2.TM_CCOEFF_NORMED)
        import numpy as _np
        res = _np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
        _, maxv, _, maxl = cv2.minMaxLoc(res)
        th, tw = tmpl.shape[:2]
        m = {"score": round(float(maxv), 3),
             "cx": int(ox + maxl[0] + tw / 2), "cy": int(oy + maxl[1] + th / 2)}
        return m if maxv >= threshold else None

    def click_template(self, tmpl_path, region=None, threshold=0.72, dbl=False, settle=0.3):
        m = self.find_template(tmpl_path, region, threshold)
        if not m:
            raise LookupError(f"template below {threshold}: {tmpl_path}")
        (self.double_click if dbl else self.click)(m["cx"], m["cy"], settle=settle)
        return m

    def wait_text(self, query, region=None, upscale=2.0, lang=None, timeout=20.0, poll=1.0,
                  prep="auto"):
        """Poll until `query` appears (e.g. a page finished loading). Returns the match or raises."""
        end = time.time() + timeout
        while True:
            m = self.find_text(query, region, upscale, lang, prep)
            if m:
                return m[0]
            if time.time() >= end:
                raise TimeoutError(f"text never appeared: {query!r}")
            time.sleep(poll)

    def wait_gone(self, query, region=None, upscale=2.0, lang=None, timeout=20.0, poll=1.0,
                  prep="auto"):
        """Poll until `query` is no longer on screen (a dialog closed, a 'Loading…' vanished)."""
        end = time.time() + timeout
        while True:
            if not self.find_text(query, region, upscale, lang, prep):
                return True
            if time.time() >= end:
                raise TimeoutError(f"text still on screen: {query!r}")
            time.sleep(poll)

    def wait_change(self, region, before=None, min_fraction=0.005, timeout=20.0, poll=0.5):
        """Poll until `region` (x,y,w,h -- required: the animated tunnel panel makes the whole
        window change constantly) differs from `before` (default: its state on entry) in at
        least `min_fraction` of its pixels. Returns the changed fraction or raises."""
        if not region:
            raise ValueError("wait_change needs a region")
        if before is None:
            before = self.be.grab()
        ref, _, _ = self._clamp_region(before, region)
        end = time.time() + timeout
        while True:
            cur, _, _ = self._clamp_region(self.be.grab(), region)
            frac = _changed_fraction(ref, cur)
            if frac >= min_fraction:
                return round(frac, 4)
            if time.time() >= end:
                raise TimeoutError(f"region {tuple(region)} did not change (max {frac:.4f})")
            time.sleep(poll)

    # --- verified actions ---
    def with_expect(self, action, expect=None):
        """Run `action()` and verify its effect. `expect` is a dict (all keys optional):
            text      a text that must be on screen afterwards
            gone      a text that must no longer be on screen
            change    region (x,y,w,h) that must look different than before the action
            region    where to look for text/gone (default: whole window)
            timeout   seconds to wait for the effect (default 5)
            retry     how many times to try again if the effect is missing (default 0)
            fallback_key   on a retry press this key instead of repeating the action -- e.g.
                           'space' for a Swing button that a click only gave focus
        Returns (action result, what was observed). Raises ExpectationError if the effect never
        shows. A click that only focused a control, armed a menu or activated a background
        window is caught here instead of one screenshot later."""
        if not expect:
            return action(), None
        before = self.be.grab() if expect.get("change") else None
        result = action()
        seen = self._check_expect(expect, before)
        tries = int(expect.get("retry", 0))
        while seen is None and tries > 0:
            tries -= 1
            if expect.get("fallback_key"):
                self.key(expect["fallback_key"])
            else:
                result = action()
            seen = self._check_expect(expect, before)
        if seen is None:
            want = {k: expect[k] for k in ("text", "gone", "change") if expect.get(k)}
            raise ExpectationError(f"expected effect did not happen: {want}")
        return result, seen

    def _check_expect(self, expect, before):
        timeout = float(expect.get("timeout", 5.0))
        region = expect.get("region")
        seen = {}
        try:
            if expect.get("text"):
                seen["text"] = self.wait_text(expect["text"], region, timeout=timeout, poll=0.5)
            if expect.get("gone"):
                self.wait_gone(expect["gone"], region, timeout=timeout, poll=0.5)
                seen["gone"] = expect["gone"]
            if expect.get("change"):
                seen["changed"] = self.wait_change(expect["change"], before, timeout=timeout)
        except TimeoutError:
            return None
        return seen

    # convenience
    def enter(self): self.key("enter")
    def tab(self): self.key("tab")
    def esc(self): self.key("esc")
