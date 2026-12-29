"""Tests. The end-to-end test runs a simulated room in PipeWire and is silent."""

import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

import roompeq as rp
import roompeq_acoustics as ra
import roompeq_tui as ui


def room(seed):
    """Direct sound, three room modes, and a decaying tail of reflections."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(0.6 * rp.RATE)) / rp.RATE
    ir = np.zeros(len(t))
    ir[0] = 0.5
    for f, gain, decay in ((48, 0.0012, 0.12), (83, 0.0008, 0.10), (140, 0.0006, 0.08)):
        ir += gain * np.sin(2 * np.pi * f * (1 + 0.03 * seed) * t) * np.exp(-t / decay)
    late = rng.integers(200, 9000, 60)
    ir[late] += 0.06 * rng.standard_normal(60) * np.exp(-late / 2500)
    return ir


def level_of(ir):
    padded = np.concatenate([np.zeros(rp.RATE), ir, np.zeros(rp.RATE)])
    return 10 * np.log10(rp.windowed_power(padded, rp.RATE))


def equalized(ir, filters):
    """Impulse response after the EQ, from the transfer functions of the biquads."""
    n = 4 * rp.RATE
    z = np.exp(-2j * np.pi * np.fft.rfftfreq(n))
    h = np.fft.rfft(ir, n)
    for _, f0, gain, q in filters:
        a, w0 = 10 ** (gain / 40), 2 * np.pi * f0 / rp.RATE
        alpha, middle = np.sin(w0) / (2 * q), -2 * np.cos(w0) * z
        h *= ((1 + alpha * a + middle + (1 - alpha * a) * z**2)
              / (1 + alpha / a + middle + (1 - alpha / a) * z**2))
    return np.fft.irfft(h, n)


class Offline(unittest.TestCase):
    def test_deconvolution_recovers_response(self):
        sweep, ir = rp.make_sweep(4, -20), room(0)
        n = len(sweep) + 3 * rp.RATE
        recording = np.fft.irfft(np.fft.rfft(sweep, n) * np.fft.rfft(ir, n), n)
        recording += 1e-5 * np.random.default_rng(1).standard_normal(n)
        power, snr = rp.analyse(recording, sweep)
        band = (rp.FREQS > 30) & (rp.FREQS < 18000)
        self.assertLess(np.abs(10 * np.log10(power) - level_of(ir))[band].max(), 0.5)
        self.assertGreater(np.median(snr[band]), 30)

    def session(self, recordings):
        """A session whose sweeps return the given recordings instead of sound."""
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        with mock.patch.multiple(rp, nodes=lambda: [], live_controls=lambda _: {},
                                 Microphone=mock.Mock()):
            session = rp.Session("speaker", "microphone", f"{folder}/m.npz")
        session.prepare = lambda: None
        session.pause = lambda seconds: None
        session.play = lambda sweep, channel: recordings(sweep)
        return session

    def test_level_check(self):
        rng = np.random.default_rng(2)

        def advice(gain, noise, bump=0):
            def record(sweep):
                heard = np.concatenate([np.zeros(9000), sweep, np.zeros(3 * rp.RATE)])
                heard = gain * heard + noise * rng.standard_normal(len(heard))
                heard[3000:3010] += bump
                return heard
            return " ".join(self.session(record).check())

        self.assertEqual(advice(2, 1e-4), "")
        self.assertEqual(advice(2, 1e-4, bump=0.9), "")  # a knock is not a loud sweep
        self.assertRegex(advice(10, 1e-4), "Lower the microphone gain by 1[123] dB")
        self.assertIn("noise hides the sweep", advice(0.0001, 1e-2))
        with self.assertRaises(rp.MeasureError):
            advice(0, 0)

    def test_disturbed_sweep_is_repeated(self):
        """A knock costs one sweep. After three knocks the finished positions remain."""
        knocks = iter([0, 1, 0] + [0, 0] + [1, 1, 1] + [0, 0])

        def record(sweep):
            heard = np.concatenate([np.zeros(9000), 2 * sweep, np.zeros(3 * rp.RATE)])
            heard += 1e-4 * np.random.default_rng(3).standard_normal(len(heard))
            heard[5000] += 2 * next(knocks)
            return heard.clip(-1, 1)

        session = self.session(record)
        session.measure_position(0)
        session.measure_position(1)
        with self.assertRaises(rp.MeasureError):
            session.measure_position(2)
        self.assertEqual(len(np.load(session.states[0][0])["power"]), 2)
        session.measure_position(2)
        self.assertEqual(len(np.load(session.states[0][0])["power"]), 3)

    def test_room_acoustics(self):
        """Exponentially decaying noise has a known decay time and clarity."""
        rng, time_60 = np.random.default_rng(0), 0.4
        t = np.arange(len(rp.IMPULSE) + rp.IMPULSE[0]) / rp.RATE
        irs = 3e-4 * rng.standard_normal((4, 2, len(rp.IMPULSE)))
        irs[..., -rp.IMPULSE[0]:] += rng.standard_normal((4, 2, len(t))) * 10 ** (-3 * t / time_60)
        result = ra.analyse(irs)
        self.assertLess(np.abs(result["T30"][2:] / time_60 - 1).max(), 0.05)
        self.assertAlmostEqual(result["Tm"], time_60, delta=0.02)
        expected = 10 * np.log10(10 ** (6 * 0.08 / time_60) - 1)
        self.assertLess(np.abs(result["C80"][2:] - expected).max(), 1)

    def test_early_reflections(self):
        ir = np.zeros(rp.RATE)
        ir[[2400, 2640, 2976]] = 1, 0.3, -0.2
        found = [(round(delay, 1), round(level)) for delay, level, _ in ra.reflections(ra.envelope(ir))]
        self.assertEqual(found, [(5.0, -10), (12.0, -14)])

    def test_sweep_that_clips_each_time(self):
        def record(sweep):
            return (20 * np.concatenate([sweep, np.zeros(4 * rp.RATE)])).clip(-1, 1)
        with self.assertRaisesRegex(rp.MeasureError, "Lower the microphone gain"):
            self.session(record).measure_position(0)

    def test_curve_file(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "curve.txt")
            file.write_text("*1000Hz\t-39.9\n20\t-2.0\n1000\t0.0\n20000\t4.0\n")
            gain = rp.read_curve(file)
        self.assertAlmostEqual(gain[0], -2)
        self.assertAlmostEqual(gain[-1], 4)

    def test_fit_recovers_known_filters(self):
        truth = [("PK", 60, -8.0, 4.0), ("PK", 150, -5.0, 3.0), ("PK", 2000, 2.0, 1.0)]
        band = (rp.FREQS > 30) & (rp.FREQS < 10000)
        fitted = rp.fit_filters(rp.response(truth), band, 10, 3, 15)
        self.assertLess(np.abs(rp.response(fitted) - rp.response(truth)).max(), 0.5)

    def test_closed_form_gain(self):
        filters = [("PK", 25, -12.0, 8.0), ("PK", 90, 3.0, 0.5), ("PK", 9000, -6.0, 2.0)]
        impulse = np.eye(1, rp.RATE)[0]
        h = np.fft.rfft(equalized(impulse, filters))
        f = np.fft.rfftfreq(4 * rp.RATE, 1 / rp.RATE)[1:-1]
        self.assertLess(np.abs(20 * np.log10(np.abs(h[1:-1])) - rp.response(filters, f)).max(), 1e-6)

    def test_equal_loudness_contour(self):
        """Values of the 40 phon contour: 99.9 dB at 20 Hz and 40 dB at 1 kHz."""
        contour = rp.equal_loudness(40)
        self.assertAlmostEqual(contour[0], 99.9, delta=0.1)
        self.assertAlmostEqual(np.interp(1000, rp.FREQS, contour), 40, delta=0.2)

    def test_auditory_smoothing(self):
        """A constant level stays; a narrow notch at 5 kHz nearly disappears; a mode stays."""
        self.assertLess(np.abs(rp.auditory_smooth(np.full(480, -7.0)) + 7).max(), 1e-9)
        notch, mode = rp.peaking(5000, -20, 150), rp.peaking(50, 12, 8)
        self.assertGreater(rp.auditory_smooth(notch).min(), -3)
        self.assertGreater(rp.auditory_smooth(mode).max(), 11.5)

    def test_loudness_change(self):
        """A constant gain changes the loudness by that gain; deep bass hardly matters."""
        flat = np.zeros((2, 480))
        self.assertAlmostEqual(rp.loudness_change(flat, flat - 4), -4)
        self.assertLess(abs(rp.loudness_change(flat, flat - 20 * (rp.FREQS < 40))), 0.3)
        # The cut of a loud, narrow peak removes most of the energy, but little loudness.
        peak = flat + 25 * np.exp(-(np.log2(rp.FREQS / 9000) / 0.15) ** 2)
        self.assertLess(abs(rp.loudness_change(peak, flat - peak)), 3)

    def test_filter_file_round_trip(self):
        filters = [("LSC", 105, 4.0, 0.7), ("PK", 1000, -3.5, 2.0)]
        with tempfile.TemporaryDirectory() as folder:
            rp.write_filters(Path(folder, "eq.txt"), filters, -4.0)
            self.assertEqual(rp.read_filters(Path(folder, "eq.txt")), (filters, -4.0))

    def test_sixel_image(self):
        """The colors and the size of an image survive the Sixel format."""
        from PIL import Image
        pixels = np.zeros((14, 20, 3), "u1")
        pixels[3:9, 5:] = 255, 0, 0
        pixels[:, 2] = 0, 0, 255
        png = io.BytesIO()
        Image.fromarray(pixels).save(png, "png")
        data = ui.sixel(png.getvalue()).decode()
        width, height, body = re.fullmatch(r'\x1bP0;0q"1;1;(\d+);(\d+)(.*)\x1b\\', data, re.S).groups()
        self.assertEqual((int(width), int(height)), (20, 12))  # complete rows of six pixels
        colors, shown, row, x, color = {}, np.zeros((12, 20, 3)), 0, 0, 0
        for name, rgb, count, code, end in re.findall(
                r"#(\d+)((?:;\d+){4})?|(?:!(\d+))?([?-~])|([$-])", body):
            if rgb:
                colors[name] = [int(v) * 2.55 for v in rgb.split(";")[2:]]
            elif name:
                color = colors[name]
            elif code:
                for _ in range(int(count or 1)):
                    for bit in range(6):
                        if (ord(code) - 63) >> bit & 1:
                            shown[row + bit, x] = color
                    x += 1
            else:
                row, x = row + 6 * (end == "-"), 0
        self.assertLess(np.abs(shown - pixels[:12]).max(), 3)

    def test_keys_of_the_blind_test(self):
        app, heard = ui.App.__new__(ui.App), []
        app.blind, app.worker, app.design, app.on = None, None, object(), True
        app.switch = heard.append
        app.key("b")
        self.assertEqual(heard, [app.blind["x"]])  # a trial starts with the unknown one
        for key in (" ", " ", "x", "\u4e0d"):  # the last one is from an input method
            app.key(key)
        self.assertEqual(heard[1:], [True, False, heard[0]])
        self.assertIn("input method", app.message)

    def test_blind_test(self):
        for skill, result in ((lambda on: on, "12 of 12 correct: audible difference (prob"),
                              (lambda on: not on, "0 of 12 correct: audible difference, but ON"),
                              (lambda on: True, "6 of 12 correct: no audible difference")):
            app, heard = ui.App.__new__(ui.App), []
            app.blind, app.worker, app.design, app.on = None, None, object(), True
            app.switch = heard.append
            with mock.patch("random.random", side_effect=[0.1, 0.9, 0.9, 0.1] * 3):
                app.key("b")
                while app.blind:
                    app.key("1" if skill(heard[-1]) else "2")
            self.assertEqual(heard, [True, False, False, True] * 3 + [True])
            self.assertIn(result, app.message)

    def test_blind_test_probability(self):
        self.assertAlmostEqual(ui.chance(12, 12), 1 / 4096)
        self.assertAlmostEqual(ui.chance(0, 12), 1)
        self.assertLess(ui.chance(10, 12), 0.05)
        self.assertGreater(ui.chance(9, 12), 0.05)

    def test_settings_stay_in_limits(self):
        for row in range(len(ui.ROWS) + 1):
            for direction in (-1, 1):
                settings = rp.Settings()
                for _ in range(60):
                    settings = ui.adjust(settings, row, direction)
                for field, _, step, low, high, _ in ui.ROWS:
                    if step:
                        self.assertTrue(low <= getattr(settings, field) <= high, field)
                self.assertEqual(rp.Settings(**vars(settings)), settings)

    def test_null_is_not_boosted(self):
        level = rp.peaking(100, -25, 8)
        _, wanted, _ = rp.wanted_correction(level, np.full(len(level), 60), 0, 3, 10000)
        self.assertLess(wanted.max(), 3.01)
        self.assertLess(wanted[np.argmin(level)], 25 / 4)


@unittest.skipUnless(shutil.which("pw-cat"), "PipeWire is not installed")
class EndToEnd(unittest.TestCase):
    """Loudspeaker, room and microphone replaced by a convolver between virtual nodes."""

    def start(self, folder, name, text):
        """Run a filter chain from a drop-in file, as the installed EQ does."""
        drop_in = Path(folder, name, "pipewire/filter-chain.conf.d/test.conf")
        drop_in.parent.mkdir(parents=True)
        drop_in.write_text(text)
        process = subprocess.Popen(["pipewire", "-c", "filter-chain.conf"],
                                   env={**os.environ, "XDG_CONFIG_HOME": f"{folder}/{name}"})
        self.addCleanup(process.wait)
        self.addCleanup(process.terminate)
        time.sleep(1.5)
        self.assertIsNone(process.poll(), "pipewire did not start")

    def measure(self, path, pair):
        """Levels of all states from the real measurement session."""
        streams = rp.nodes
        with mock.patch.object(rp, "nodes", lambda: [  # music on another output may play
                n for n in streams() if n.get("media.class") != "Stream/Output/Audio"]):
            session = rp.Session("fakeroom_speaker", "fakeroom_mic", path, seconds=4, pair=pair)
            try:
                session.measure_position(0)
            finally:
                session.close()
        return [np.load(path)["level"] for path, *_ in session.states]

    def test_simulated_room(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        rooms = [room(0), room(1)]
        for c, ir in enumerate(rooms):
            with wave.open(f"{folder}/{c}.wav", "wb") as f:
                f.setparams((1, 2, rp.RATE, 0, "NONE", ""))
                f.writeframes((ir * 32767).round().astype("<i2").tobytes())
        convolvers = [{"type": "builtin", "label": "convolver", "name": f"room{c}",
                       "config": {"filename": f"{folder}/{c}.wav"}} for c in range(2)]
        # The loudspeaker is a plain sink, because WirePlumber does not insert an
        # EQ in front of a node that is a filter.
        # It exists as long as this pw-cli session.
        speaker = {"factory.name": "support.null-audio-sink", "node.name": "fakeroom_speaker",
                   "media.class": "Audio/Sink", "audio.position": "FL,FR", "priority.session": 0}
        session = subprocess.Popen(["pw-cli"], stdin=subprocess.PIPE, text=True,
                                   stdout=subprocess.DEVNULL)
        self.addCleanup(session.communicate)
        self.addCleanup(session.terminate)
        session.stdin.write(f"create-node adapter {json.dumps(speaker)}\n")
        session.stdin.flush()
        acoustics = {"name": "libpipewire-module-filter-chain", "args": {
            "filter.graph": {
                "nodes": [*convolvers, {"type": "builtin", "label": "mixer", "name": "sum"}],
                "links": [{"output": f"room{c}:Out", "input": f"sum:In {c + 1}"} for c in range(2)],
                "inputs": ["room0:In", "room1:In"], "outputs": ["sum:Out"]},
            "capture.props": {"node.name": "fakeroom_air", "node.autoconnect": False,
                              "audio.position": ["FL", "FR"]},
            "playback.props": {"node.name": "fakeroom_mic", "media.class": "Audio/Source",
                               "audio.position": ["MONO"], "priority.session": 0}}}
        self.start(folder, "room", json.dumps({"context.modules": [acoustics]}, indent=2))
        # Linked by hand, because WirePlumber would move this stream in front of the EQ.
        for channel in ("FL", "FR"):
            subprocess.run(["pw-link", f"fakeroom_speaker:monitor_{channel}",
                            f"fakeroom_air:input_{channel}"], check=True)
        band = (rp.FREQS > 30) & (rp.FREQS < 18000)

        before, = self.measure(f"{folder}/before.npz", pair=False)
        truth = np.array([level_of(ir) for ir in rooms])
        error = np.abs(before - truth)[:, band].max()
        print(f"\nmeasured against true response: largest error {error:.2f} dB")
        self.assertLess(error, 0.5)

        fits = []
        for c in range(2):
            target, wanted, used = rp.wanted_correction(before[c], np.full(len(rp.FREQS), 60),
                                                        0, 3, 10000)
            filters = rp.fit_filters(wanted, used, 10, 3, 15)
            fits.append((target, wanted, used, filters))
        self.start(folder, "eq", rp.filter_chain("fakeroom_speaker",
                                                 [f for *_, f in fits], -3.0))
        off, after = self.measure(f"{folder}/test.npz", pair=True)
        error = np.abs(off - before)[:, band].max()
        print(f"EQ switched off while running: largest error {error:.2f} dB")
        self.assertLess(error, 0.1)
        for c, (target, wanted, used, filters) in enumerate(fits):
            expected = level_of(equalized(rooms[c], filters)) - 3.0
            error = np.abs(after[c] - expected)[band].max()
            rms = [np.sqrt(np.mean((x - target)[used] ** 2)) for x in
                   (before[c], before[c] + wanted, after[c] + 3.0)]
            print(f"{rp.CHANNELS[c]}: {len(filters)} filters, largest error with EQ "
                  f"{error:.2f} dB, RMS error {rms[0]:.2f} -> {rms[2]:.2f} dB "
                  f"({rms[1]:.2f} dB with the exact wanted correction)")
            self.assertLess(error, 0.5)
            self.assertLess(rms[2], rms[1] + 0.5)


if __name__ == "__main__":
    unittest.main()
