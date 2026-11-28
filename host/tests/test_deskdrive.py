"""Offline tests for the desktop driver's locating / verifying logic (no live session).

deskdrive imports cv2, numpy and the Windows-only winio, so the whole module is skipped where
those are missing (the codec-only CI job). OCR-dependent tests are skipped without tesseract.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import numpy as np
    import cv2
    from vdi_tunnel import deskdrive as dd
    _SKIP = None
except Exception as e:  # ImportError, or AttributeError/OSError from ctypes off Windows
    _SKIP = f"deskdrive not importable here: {type(e).__name__}: {e}"


def _word(text, x, y, conf=90.0, w=None, h=10):
    return {"text": text, "conf": conf, "x": x, "y": y, "w": w or 7 * len(text), "h": h}


@unittest.skipIf(_SKIP, _SKIP)
class MatchTests(unittest.TestCase):
    def test_norm_folds_umlauts_and_whitespace(self):
        self.assertEqual(dd._norm_text("  Öffnen \n Schließen "), "offnen schließen")
        self.assertEqual(dd._norm_text("Größe ändern"), "große andern")

    def test_umlaut_query_matches_either_spelling(self):
        lines = [[_word("Offnen", 10, 10)], [_word("Öffnen", 10, 40)]]
        self.assertEqual(len(dd._match_lines(lines, "Öffnen")), 2)
        self.assertEqual(len(dd._match_lines(lines, "ffnen")), 2)

    def test_exact_beats_longer_names_with_higher_confidence(self):
        lines = [[_word("howto-report.txt", 10, 10, conf=95)],
                 [_word("report", 10, 30, conf=80)],
                 [_word("report.7z", 10, 50, conf=96)]]
        self.assertEqual(dd._match_lines(lines, "report")[0]["text"], "report")

    def test_full_label_separates_similar_names(self):
        lines = [[_word("start_a1.cmd", 10, 10, conf=70)],
                 [_word("start_a1_big.cmd", 10, 30, conf=95)]]
        self.assertEqual(dd._match_lines(lines, "start_a1.cmd")[0]["text"], "start_a1.cmd")

    def test_spaces_are_ignored_both_ways(self):
        split = [[_word("Data", 10, 10), _word("Store", 45, 10)]]
        joined = [[_word("DataStore", 10, 10)]]
        self.assertEqual(dd._match_lines(split, "DataStore")[0]["exact"], 1)
        self.assertEqual(dd._match_lines(joined, "Data Store")[0]["exact"], 1)
        self.assertEqual(dd._match_lines(joined, "   "), [])

    def test_multi_word_span_centre(self):
        lines = [[_word("Build-Servers", 20, 100, w=100), _word("EU", 125, 100, w=20)]]
        m = dd._match_lines(lines, "Build-Servers EU")[0]
        self.assertEqual((m["exact"], m["x"], m["w"]), (1, 20, 125))


@unittest.skipIf(_SKIP, _SKIP)
class ImageHelperTests(unittest.TestCase):
    def test_prep_order_follows_brightness(self):
        dark = np.full((40, 40, 3), 30, np.uint8)
        light = np.full((40, 40, 3), 230, np.uint8)
        self.assertEqual(dd._prep_order(dark, "auto")[0], "invert")
        self.assertEqual(dd._prep_order(light, "auto")[0], "plain")
        self.assertEqual(dd._prep_order(light, "adaptive"), ["adaptive"])
        with self.assertRaises(ValueError):
            dd._prep_order(light, "nonsense")

    def test_changed_fraction(self):
        a = np.zeros((10, 10, 3), np.uint8)
        b = a.copy()
        self.assertEqual(dd._changed_fraction(a, b), 0.0)
        b[:5] = 255
        self.assertAlmostEqual(dd._changed_fraction(a, b), 0.5)
        self.assertEqual(dd._changed_fraction(a, np.zeros((5, 5, 3), np.uint8)), 1.0)


class _FakeBackend:
    """Stands in for winio's backend: a scripted sequence of frames, and a log of input."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.clicks = []
        self.ctx = 0

    def grab(self):
        return self.frames[0] if len(self.frames) == 1 else self.frames.pop(0)

    def focus_click(self, x, y):
        self.clicks.append((x, y))

    def begin_input(self): pass
    def end_input(self): pass


def _desk(frames):
    d = dd.Desk.__new__(dd.Desk)   # skip __init__: no live session window
    d.be = _FakeBackend(frames)
    d.kind = "Fake"
    d.top = None
    d.keys = []
    d.key = lambda name: d.keys.append(name)
    return d


@unittest.skipIf(_SKIP, _SKIP)
class ExpectTests(unittest.TestCase):
    REGION = (0, 0, 10, 10)

    def setUp(self):
        self.blank = np.zeros((10, 10, 3), np.uint8)
        self.dialog = np.full((10, 10, 3), 255, np.uint8)

    def test_no_expectation_just_runs(self):
        d = _desk([self.blank])
        self.assertEqual(d.with_expect(lambda: "ok"), ("ok", None))

    def test_change_seen_after_click(self):
        d = _desk([self.blank, self.dialog])
        _, seen = d.with_expect(lambda: d.click(3, 4, settle=0),
                                {"change": self.REGION, "timeout": 0.2})
        self.assertEqual(d.be.clicks, [(3, 4)])
        self.assertGreaterEqual(seen["changed"], 0.99)

    def test_missing_effect_raises(self):
        d = _desk([self.blank])
        with self.assertRaises(dd.ExpectationError):
            d.with_expect(lambda: d.click(3, 4, settle=0), {"change": self.REGION, "timeout": 0.2})
        self.assertEqual(len(d.be.clicks), 1)          # no silent retry

    def test_retry_repeats_the_action(self):
        # frames: before the action, still blank after click 1, changed after click 2
        d = _desk([self.blank, self.blank, self.dialog])
        d.with_expect(lambda: d.click(3, 4, settle=0),
                      {"change": self.REGION, "timeout": 0.0, "retry": 1})
        self.assertEqual(len(d.be.clicks), 2)

    def test_fallback_key_instead_of_second_click(self):
        d = _desk([self.blank, self.blank, self.dialog])
        d.with_expect(lambda: d.click(3, 4, settle=0),
                      {"change": self.REGION, "timeout": 0.0, "retry": 1, "fallback_key": "space"})
        self.assertEqual(len(d.be.clicks), 1)          # focused button: do not click again
        self.assertEqual(d.keys, ["space"])

    def test_wait_change_needs_region(self):
        with self.assertRaises(ValueError):
            _desk([self.blank]).wait_change(None)

    def test_resolve_without_anchor_is_identity(self):
        self.assertEqual(_desk([self.blank]).resolve(12, 34), (12, 34))


@unittest.skipIf(_SKIP, _SKIP)
class OcrTests(unittest.TestCase):
    """Rendered text through real tesseract: the three cases that failed on the live desktop."""

    def setUp(self):
        if not dd._HAS_OCR:
            self.skipTest("pytesseract not installed")
        try:
            dd.pytesseract.get_tesseract_version()
        except Exception as e:
            self.skipTest(f"tesseract not runnable: {e}")

    @staticmethod
    def _render(text, fg, bg, size=(60, 420)):
        img = np.zeros((size[0], size[1], 3), np.uint8)
        img[:] = bg
        cv2.putText(img, text, (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.0, fg, 2, cv2.LINE_AA)
        return img

    def test_dark_theme_text_found_by_auto(self):
        img = self._render("Terminal Local", fg=(200, 200, 200), bg=(43, 43, 43))
        ms = dd._find_in_image(img, "Terminal", upscale=1.0)
        self.assertTrue(ms)
        self.assertEqual(ms[0]["prep"], "invert")

    def test_white_caption_on_coloured_button(self):
        img = self._render("Open Report", fg=(255, 255, 255), bg=(200, 60, 20))
        self.assertTrue(dd._find_in_image(img, "Open Report", upscale=1.0))

    def test_read_text_returns_lines_with_positions(self):
        img = self._render("Load completed", fg=(0, 0, 0), bg=(240, 240, 150))
        lines = dd._read_image_text(img, upscale=1.0)
        self.assertTrue(any("completed" in l["text"] for l in lines))
        self.assertTrue(all({"x", "y", "w", "h", "text"} <= set(l) for l in lines))


if __name__ == "__main__":
    unittest.main()
