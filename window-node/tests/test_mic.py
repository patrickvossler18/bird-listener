"""Offline tests for mic detection:  python3 -m unittest discover window-node/tests"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import doctor  # noqa: E402
import mic  # noqa: E402

LAV = "usb-id:3302:79e6:A1B2"
CAM = "usb-id:046d:0825:"


def fake_sysfs(root: Path, cards: list[dict]) -> Path:
    """A /sys with these sound cards, in card-number order, linked the way Linux does."""
    sys_root = root / "sys"
    sound = sys_root / "class" / "sound"
    sound.mkdir(parents=True)
    for n, card in enumerate(cards):
        if "usb" in card:
            node = sys_root / "devices" / f"usb1/1-{n}"
            real = node / f"1-{n}:1.0" / "sound" / f"card{n}"
            real.mkdir(parents=True)
            vendor, product, serial = card["usb"]
            (node / "idVendor").write_text(vendor + "\n")
            (node / "idProduct").write_text(product + "\n")
            if serial:
                (node / "serial").write_text(serial + "\n")
        else:
            real = sys_root / "devices" / f"platform/{n}.hdmi/sound/card{n}"
            real.mkdir(parents=True)
        (real / "id").write_text(card["id"] + "\n")
        (sound / f"card{n}").symlink_to(real)
        (sound / f"pcmC{n}D0{'c' if card.get('mic') else 'p'}").mkdir()
    return sys_root


HDMI = dict(id="vc4hdmi0")
LAV_CARD = dict(id="LavMicro-U", usb=("3302", "79e6", "A1B2"), mic=True)
CAM_CARD = dict(id="Webcam", usb=("046d", "0825", ""), mic=True)
SPEAKER = dict(id="Speaker", usb=("1111", "2222", "Z"))
HAT = dict(id="sndrpihifiberry", mic=True)


class Mic(unittest.TestCase):
    def cards(self, *cards):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return mic.capture_cards(fake_sysfs(Path(tmp.name), list(cards)))

    def test_only_cards_that_record(self):
        found = self.cards(HDMI, SPEAKER, LAV_CARD)
        self.assertEqual(found, {2: dict(name="LavMicro-U", token=LAV)})

    def test_no_serial_and_not_usb(self):
        found = self.cards(CAM_CARD, HAT)
        self.assertEqual(found[0]["token"], CAM)
        self.assertIsNone(found[1]["token"])

    def test_stock_default_becomes_the_mic(self):
        cards = self.cards(HDMI, LAV_CARD)
        for stock in ("sysdefault", "default", "", None):
            self.assertEqual(mic.pick_device(stock, cards), LAV)

    def test_card_number_becomes_that_card_or_the_mic(self):
        cards = self.cards(HDMI, CAM_CARD, LAV_CARD)
        self.assertEqual(mic.pick_device(":2,0", cards), LAV)
        self.assertEqual(mic.pick_device("hw:1,0", cards), CAM)
        self.assertEqual(mic.pick_device("plughw:3", cards), CAM)   # renumbered away

    def test_working_choices_are_left_alone(self):
        cards = self.cards(HDMI, LAV_CARD, HAT)
        for chosen in (LAV, "LavMicro-U", "Loopback", "hw:2,0"):
            self.assertIsNone(mic.pick_device(chosen, cards))

    def test_replaced_mic_is_followed(self):
        self.assertEqual(mic.pick_device("usb-id:dead:beef:1", self.cards(LAV_CARD)), LAV)

    def test_nothing_plugged_in_changes_nothing(self):
        self.assertIsNone(mic.pick_device("sysdefault", self.cards(HDMI)))

    def test_serial_is_not_shown(self):
        self.assertEqual(mic.shown(LAV), "usb-id:3302:79e6:<serial>")
        self.assertEqual(mic.shown(CAM), CAM)
        self.assertEqual(mic.shown(":2,0"), ":2,0")


CONFIG = """logging:
    modules:
        audio:
            device: not-this-one
realtime:
    audio:
        sources:
            - name: Sound Card 1
              device: {device}
              gain: 0
        ffmpegpath: /usr/bin/ffmpeg
    rtsp:
        streams: []
"""


class DoctorMic(unittest.TestCase):
    def check(self, device, cards):
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "config.yaml"
            config.write_text(CONFIG.format(device=device))
            with mock.patch.object(doctor, "CONFIG", config), \
                    mock.patch.object(doctor.mic, "capture_cards", return_value=cards), \
                    mock.patch.object(doctor.Path, "exists", return_value=True):
                return doctor.check_mic()

    def test_reads_only_the_audio_source(self):
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "config.yaml"
            config.write_text(CONFIG.format(device='"' + LAV + '"'))
            with mock.patch.object(doctor, "CONFIG", config):
                self.assertEqual(doctor.configured_devices(), [LAV])

    def test_mic_present_but_birdnet_not_listening_to_it(self):
        r = self.check("sysdefault", {1: dict(name="LavMicro-U", token=LAV)})
        self.assertFalse(r["ok"])
        self.assertIn("sysdefault", r["detail"])
        self.assertIn("setup.sh", r["detail"])

    def test_mic_present_and_configured(self):
        self.assertTrue(self.check(LAV, {1: dict(name="LavMicro-U", token=LAV)})["ok"])

    def test_no_mic(self):
        self.assertFalse(self.check(LAV, {})["ok"])


class DoctorMdns(unittest.TestCase):
    def check(self, rc, out):
        with mock.patch.object(doctor.shutil, "which", return_value="/usr/bin/busctl"), \
                mock.patch.object(doctor.socket, "gethostname", return_value="birdpi"), \
                mock.patch.object(doctor, "_run", return_value=(rc, out)):
            return doctor.check_mdns()

    def test_name(self):
        self.assertTrue(self.check(0, 's "birdpi.local"')["ok"])

    def test_renamed_after_a_conflict(self):
        r = self.check(0, 's "birdpi-2.local"')
        self.assertFalse(r["ok"])
        self.assertIn("birdpi-2.local", r["detail"])

    def test_not_running(self):
        self.assertFalse(self.check(1, "Failed to call")["ok"])


if __name__ == "__main__":
    unittest.main()
