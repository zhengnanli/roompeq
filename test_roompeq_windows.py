"""Tests of the Windows part. Equalizer APO, the room and the microphone are simulated."""

import argparse
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import roompeq as rp
import roompeq_tui as ui
from test_roompeq import equalized, level_of, room

if rp.WINDOWS:
    import roompeq_windows as win

GUID = "{01234567-89ab-cdef-0123-456789abcdef}"
OUTPUT = "Speakers (Test)"


def biquad(kind, f0, gain, q, z):
    """Transfer function from the Audio EQ Cookbook."""
    a, w0 = 10 ** (gain / 40), 2 * np.pi * f0 / rp.RATE
    c, alpha = np.cos(w0), np.sin(w0) / (2 * q)
    if kind == "PK":
        top = 1 + alpha * a, -2 * c, 1 - alpha * a
        bottom = 1 + alpha / a, -2 * c, 1 - alpha / a
    else:
        s, r = {"LSC": 1, "HSC": -1}[kind], 2 * np.sqrt(a) * alpha
        top = (a * (a + 1 - s * (a - 1) * c + r), s * 2 * a * (a - 1 - s * (a + 1) * c),
               a * (a + 1 - s * (a - 1) * c - r))
        bottom = (a + 1 + s * (a - 1) * c + r, -s * 2 * (a - 1 + s * (a + 1) * c),
                  a + 1 + s * (a - 1) * c - r)
    return np.polyval(top[::-1], z) / np.polyval(bottom[::-1], z)


def equalizer_apo(path, z, guid=GUID, gains=None, channels="LR"):
    """Transfer functions of both channels, as Equalizer APO reads its configuration."""
    gains = gains if gains is not None else {"L": np.ones_like(z), "R": np.ones_like(z)}
    active = True
    for line in Path(path).read_bytes().decode().lstrip("\ufeff").splitlines():
        command, colon, value = line.partition(":")
        command, value = command.strip(), value.strip()
        if not colon:
            continue
        if command == "Device":
            active = value == "all" or value in f"Speakers Test {guid}"
        elif not active:
            continue
        elif command == "Include":
            equalizer_apo(Path(path).parent / value, z, guid, gains, channels)
        elif command == "Channel":
            channels = "LR" if value == "all" else value
        elif command == "Preamp":
            for c in channels:
                gains[c] *= 10 ** (float(value.removesuffix("dB")) / 20)
        elif command.startswith("Filter"):
            kind, *numbers = re.fullmatch(
                r"ON (\w+) Fc ([\d.]+) Hz Gain ([-\d.]+) dB Q ([\d.]+)", value).groups()
            for c in channels:
                gains[c] *= biquad(kind, *map(float, numbers), z)
    return gains


@unittest.skipUnless(rp.WINDOWS, "only for Windows")
class Windows(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.apo = self.folder / "Equalizer APO" / "config"
        self.apo.mkdir(parents=True)
        self.config = self.apo / "config.txt"
        self.original = b"\xef\xbb\xbf# mine: \xc3\xa9\r\nDevice: Headphones\r\nPreamp: -6 dB\n"
        self.config.write_bytes(self.original)
        self.node = {"node.name": OUTPUT, "media.class": "Audio/Sink", "windows.guid": GUID}
        for patch in (mock.patch.multiple(win, CONFIG=self.folder, nodes=lambda: [self.node],
                                          apo_folder=lambda: self.apo, apo_enabled=lambda _: True,
                                          effects=lambda *_: None),
                      mock.patch.multiple(rp, CONFIG=self.folder, nodes=lambda: [self.node])):
            patch.start()
            self.addCleanup(patch.stop)

    def heard(self, guid=GUID):
        """Gains in dB of both channels at FREQS."""
        gains = equalizer_apo(self.config, np.exp(-2j * np.pi * rp.FREQS / rp.RATE), guid)
        return [20 * np.log10(np.abs(gains[c])) for c in "LR"]

    def test_install_switch_and_remove(self):
        left, right = [("PK", 63, -6.5, 4.0), ("PK", 1000, 2.0, 1.0)], [("PK", 40, -9.0, 8.0)]
        rp.install_filters(OUTPUT, (left, right), -2.0)
        for heard, filters in zip(self.heard(), (left, right)):
            self.assertLess(np.abs(heard - rp.response(filters) + 2).max(), 0.01)
        self.assertEqual(np.abs(self.heard("{another}")).max(), 0)
        rp.set_controls(OUTPUT, rp.path_controls(wet=0, dry=rp.db(-3.7)))
        self.assertLess(np.abs(np.add(self.heard(), 3.7)).max(), 0.01)
        rp.set_controls(OUTPUT, rp.filter_controls((right, left)) | rp.path_controls(wet=1, dry=0))
        self.assertLess(np.abs(self.heard()[0] - rp.response(right)).max(), 0.01)
        rp.install_filters(OUTPUT, (left, right), -2.0)
        self.assertEqual(self.config.read_bytes().count(b"roompeq"), 2)  # one line, folder and file
        rp.remove(argparse.Namespace(output="speakers"))
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(rp.live_controls(OUTPUT), {})
        self.assertEqual([p for p in self.folder.rglob("*roompeq-*")], [])
        self.assertEqual(list(self.apo.iterdir()), [self.config])

    def test_shelves(self):
        shelves = [("LSC", 105, 4.0, 0.7), ("HSC", 5000, -3.0, 0.7)]
        rp.install_filters(OUTPUT, (shelves, shelves), 0.0)
        heard = self.heard()[0]
        self.assertAlmostEqual(heard[0], 4, delta=0.2)
        self.assertAlmostEqual(np.interp(105, rp.FREQS, heard), 2, delta=0.1)
        self.assertAlmostEqual(heard[-1], -3, delta=0.2)

    def test_new_usb_port(self):
        """The same output with another GUID has no running EQ until the next install."""
        rp.install_filters(OUTPUT, ([], []), 0.0)
        self.assertTrue(rp.live_controls(OUTPUT))
        self.node = {**self.node, "windows.guid": "{new}"}
        self.assertEqual(rp.live_controls(OUTPUT), {})
        rp.install_filters(OUTPUT, ([("PK", 100, -5.0, 1.0)], []), 0.0)
        self.assertLess(self.heard("{new}")[0].min(), -4.9)

    def test_missing_engine(self):
        for change, text in (({"apo_folder": lambda: None}, "needs Equalizer APO"),
                             ({"apo_enabled": lambda _: False}, "is not enabled"),
                             ({"effects": lambda *_: 1}, "enhancements"),
                             ({"nodes": lambda: []}, "is not connected")):
            with mock.patch.multiple(win, **change), self.assertRaisesRegex(SystemExit, text):
                rp.install_filters(OUTPUT, ([], []), 0.0)
        with mock.patch.object(win, "apo_folder", lambda: None):
            self.assertEqual(rp.live_controls(OUTPUT), {})  # a measurement needs no EQ

    def test_note_about_other_filters(self):
        self.assertIn("Device, Preamp", rp.engine_note(OUTPUT))
        self.config.write_bytes(b"# Preamp: -6 dB\n")
        rp.install_filters(OUTPUT, ([], []), 0.0)
        self.assertEqual(rp.engine_note(OUTPUT), "")

    def test_translated_names(self):
        names = {rp.eq_name(x) for x in ("扬声器 (Realtek)", "耳机 (Realtek)")}
        self.assertEqual(len(names), 2)
        self.assertTrue(all(name.isascii() for name in names))

    def test_keys_of_an_input_method(self):
        for sent, key in (("\u3000", " "), ("\uff22", "b"), ("\u4e0d", "\u4e0d"), ("\r", "\n")):
            self.assertEqual(ui.get_key(mock.Mock(get_wch=lambda: sent)), key)

    def test_simulated_room(self):
        """Measure, design, install, and measure without and with the EQ."""
        rooms, rng = [room(0), room(1)], np.random.default_rng(0)

        def play(session, sweep, channel, tail=3):
            n = len(sweep) + tail * rp.RATE
            gain = equalizer_apo(self.config, np.exp(-2j * np.pi * np.fft.rfftfreq(n)))["LR"[channel]]
            heard = np.fft.irfft(np.fft.rfft(sweep, n) * np.fft.rfft(rooms[channel], n) * gain, n)
            return heard + 1e-5 * rng.standard_normal(n)

        def measure(name, **options):
            session = rp.Session(OUTPUT, "microphone", str(self.folder / name), seconds=4, **options)
            try:
                session.measure_position(0)
            finally:
                session.close()
            return [path for path, *_ in session.states]

        with mock.patch.multiple(rp.Session, play=play, prepare=lambda _: None,
                                 pause=lambda *_: None), mock.patch.object(rp, "Microphone"):
            before, = measure("before.npz")
            result = rp.design(rp.load_measurement(before), rp.Settings())
            rp.install_filters(OUTPUT, result.filters, result.preamp)
            paths = measure("test.npz", pair=True)
        band = (rp.FREQS > 30) & (rp.FREQS < 18000)
        first, off, on = (np.load(p)["level"] for p in (before, *paths))
        self.assertEqual([bool(np.load(p)["eq_active"]) for p in paths], [False, True])
        self.assertLess(np.abs(off - first)[:, band].max(), 0.1)
        for c in range(2):
            expected = level_of(equalized(rooms[c], result.filters[c])) + result.preamp
            self.assertLess(np.abs(on[c] - expected)[band].max(), 0.5)
            wrong, right = result.errors(c)
            self.assertLess(right, 0.7 * wrong)
        # The session leaves the EQ on.
        self.assertAlmostEqual(rp.live_controls(OUTPUT)["left_mix:Gain 1"], rp.db(result.preamp))


if __name__ == "__main__":
    unittest.main()
