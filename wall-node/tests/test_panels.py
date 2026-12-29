"""Offline tests for the panels layout (needs Pillow):
    python3 -m unittest discover wall-node/tests"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from PIL import Image, ImageDraw
except ImportError:
    raise unittest.SkipTest("Pillow not installed")

import display_service as ds  # noqa: E402
import panels  # noqa: E402

FONTS = Path(panels.__file__).parent / "fonts"
WINDOW = 900


class Captions(unittest.TestCase):
    def test_quiet_steps(self):
        for elapsed, text in [(900, "15+ minutes"), (3599, "15+ minutes"), (3600, "1+ hour"),
                              (3 * 3600, "3+ hours"), (23 * 3600, "12+ hours"),
                              (86400, "1+ day"), (3.5 * 86400, "3+ days")]:
            caption = panels.quiet_caption(panels.quiet_step(elapsed, WINDOW))
            self.assertEqual(caption, f"It's been {text}\nsince the...")

    def test_long_window_skips_shorter_steps(self):
        self.assertEqual(panels.quiet_step(7200, 7200), 7200)
        self.assertEqual(panels.quiet_step(3 * 3600, 7200), 3 * 3600)

    def test_place(self):
        self.assertIn("in Seattle", panels.common_caption("Seattle"))
        self.assertIn("around here", panels.common_caption(""))


class Birds(unittest.TestCase):
    def setUp(self):
        self.birds = ds.PanelBirds(WINDOW, 3)

    def hear(self, name, now):
        self.birds.add(scientific=name, common=name.title(), when=f"t{now}", now=now)

    def names(self, now):
        return [b["scientific"] for b in self.birds.current(now)]

    def test_first_heard_on_the_left_and_stays_there(self):
        self.hear("wren", 0)
        self.hear("crow", 60)
        before = self.birds.signature(60)
        self.hear("wren", 120)
        self.assertEqual(self.names(120), ["wren", "crow"])
        self.assertEqual(self.birds.signature(120), before)   # no refresh for a repeat
        self.assertEqual(self.birds.current(120)[0]["caption"], "Heard at\nt0")

    def test_too_many_drops_the_one_not_heard_longest(self):
        for i, name in enumerate(["wren", "crow", "jay"]):
            self.hear(name, i)
        self.hear("wren", 10)
        self.hear("owl", 11)
        self.assertEqual(self.names(11), ["wren", "jay", "owl"])

    def test_coming_back_later_is_a_new_visit(self):
        self.hear("wren", 0)
        self.hear("crow", 800)
        self.hear("wren", 1000)
        self.assertEqual(self.names(1000), ["crow", "wren"])

    def test_goes_quiet_once_per_step(self):
        self.assertFalse(self.birds.quiet_since_render(0, ()))
        self.hear("wren", 0)
        self.hear("crow", 60)
        shown = self.birds.signature(60)
        self.assertFalse(self.birds.quiet_since_render(930, shown))   # the crow is still here
        self.assertTrue(self.birds.quiet_since_render(1000, shown))
        self.assertEqual(self.names(1000), ["crow"])
        shown = self.birds.signature(1000)
        self.assertFalse(self.birds.quiet_since_render(2000, shown))
        self.assertTrue(self.birds.quiet_since_render(60 + 3600, shown))
        self.hear("crow", 4000)
        self.assertNotEqual(self.birds.signature(4000), shown)


class Drawing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cutouts = Path(tmp.name)
        for slug in ("genus-one", "genus-two"):
            img = Image.new("RGBA", (300, 200), (0, 0, 0, 0))
            ImageDraw.Draw(img).ellipse([50, 50, 250, 150], fill=(200, 0, 0, 255))
            img.save(self.cutouts / f"{slug}.png")

    def bird(self, sci="Genus one", common="Chestnut-backed Chickadee"):
        return dict(scientific=sci, common=common, caption="Heard at\n3:07 PM")

    def test_every_column_has_a_picture_and_a_name_under_it(self):
        for n in (1, 2, 3, 4):
            frame = panels.compose_panels(800, 480, [self.bird()] * n, self.cutouts, FONTS)
            self.assertEqual(frame.size, (800, 480))
            for i in range(n):
                w = 800 // n
                col = frame.crop((i * w + 4, 0, (i + 1) * w - 4, 480))
                red = [y for y in range(480) if any(
                    col.getpixel((x, y)) == (200, 0, 0) for x in range(0, col.width, 5))]
                ink = [y for y in range(480) if any(
                    col.getpixel((x, y)) == (0, 0, 0) for x in range(col.width))]
                self.assertTrue(red and ink)
                self.assertLess(min(ink), min(red))      # caption above the bird
                self.assertGreater(max(ink), max(red))   # name below it
                self.assertLess(max(ink), 479)

    def test_text_stays_inside_its_column(self):
        frame = panels.compose_panels(800, 480, [self.bird()] * 4, self.cutouts, FONTS)
        for edge in (200, 400, 600):
            for x in (edge - 6, edge + 6):
                self.assertFalse(any(frame.getpixel((x, y)) != (255, 255, 255) for y in range(480)))

    def test_names_wrap_evenly(self):
        draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        font = panels._bold(FONTS, 30)
        self.assertEqual(panels._wrap(draw, "Black-crowned Night-Heron", font, 260, 2, False),
                         ["Black-crowned", "Night-Heron"])
        self.assertEqual(panels._wrap(draw, "Chestnut-backed Chickadee", font, 170, 3, True),
                         ["Chestnut-", "backed", "Chickadee"])
        self.assertIsNone(panels._wrap(draw, "Chestnut-backed Chickadee", font, 60, 2, False))

    def test_missing_picture_still_shows_the_name(self):
        frame = panels.compose_panels(800, 480, [self.bird("No such")], self.cutouts, FONTS)
        self.assertTrue(frame.getcolors())

    def test_common_bird_has_a_picture_and_is_not_on_screen(self):
        self.assertIsNone(panels.pick_common(self.cutouts, set()))
        (self.cutouts / panels.COMMON_FILE).write_text(json.dumps([
            dict(scientific="Genus one", common="One"), dict(scientific="Genus two", common="Two"),
            dict(scientific="Genus three", common="No picture")]))
        for _ in range(20):
            self.assertEqual(panels.pick_common(self.cutouts, {"genus one"})["common"], "Two")
        with mock.patch.object(ds, "CONFIG", mock.Mock(
                art_mode="panels", cutouts_dir=self.cutouts, fonts_dir=FONTS, place="Seattle",
                panel_width=800, panel_height=480, fly_prob=0)), \
                mock.patch.object(ds.panels, "compose_panels") as compose:
            ds.render_frame([self.bird()])
        birds = compose.call_args.args[2]
        self.assertEqual([b["common"] for b in birds], ["Chestnut-backed Chickadee", "Two"])


if __name__ == "__main__":
    unittest.main()
