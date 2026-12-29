#!/usr/bin/env python3
"""Measure a loudspeaker in its room and install a system-wide parametric EQ."""

import argparse
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import zlib
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RATE = 48000
SWEEP_BAND = (20.0, 22000.0)
FREQS = np.geomspace(20, 20000, 480)
OCTAVE = np.log2(FREQS[1] / FREQS[0])  # spacing of FREQS in octaves
CHANNELS = ("left", "right")
WINDOWS = sys.platform == "win32"
CONFIG = Path(os.environ["APPDATA"]) if WINDOWS else Path.home() / ".config"
MIN_SNR_DB = 15
MODAL_LIMIT_HZ = 300  # below: narrow filters allowed; above: broad filters only
SLOTS = 16  # filters per channel in the running EQ
Q_MIN, Q_MAX_LOW, Q_MAX_HIGH = 0.5, 8.0, 2.0


# --- PipeWire ---------------------------------------------------------------
# On Windows, roompeq_windows replaces these functions. See the end of this file.

def nodes():
    """Properties of all PipeWire nodes, with the node state added."""
    dump = json.loads(subprocess.run(["pw-dump"], check=True, capture_output=True).stdout)
    found = []
    for item in dump:
        if item.get("type") == "PipeWire:Interface:Node" and item.get("info"):
            found.append({**item["info"].get("props", {}), "state": item["info"].get("state")})
    return found


def find_node(text, media_class):
    """The one node of a class whose name or description contains the text."""
    candidates = [n for n in nodes() if n.get("media.class") == media_class
                  and not n["node.name"].startswith("roompeq-")]
    exact = [n for n in candidates if n["node.name"] == text]
    matches = exact or [n for n in candidates if text.lower() in
                        f'{n["node.name"]} {n.get("node.description", "")}'.lower()]
    if len(matches) != 1:
        names = "\n  ".join(n["node.name"] for n in matches or candidates)
        sys.exit(f"'{text}' matches {len(matches)} {media_class} nodes. Candidates:\n  {names}")
    return matches[0]["node.name"]


class MeasureError(Exception):
    """A problem that the user can correct before another try."""


# Without these properties PipeWire may apply a remembered volume, or move the
# sweep to another loudspeaker when the output disappears.
STREAM = ["--raw", "--format", "f32", "--rate", str(RATE), "-P", json.dumps(
    {"state.restore-props": False, "state.restore-target": False,
     "node.dont-fallback": True, "node.dont-move": True})]


class Recorder:
    """Blocks of samples from one microphone."""

    def __init__(self, name, size):
        self.size = 4 * size
        self.process = subprocess.Popen(
            ["pw-cat", "--record", "--target", name, "--channels", "1", *STREAM, "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self):
        """The next block, or None after the end."""
        data = self.process.stdout.read(self.size)
        return np.frombuffer(data, "<f4") if len(data) == self.size else None

    def close(self):
        self.process.terminate()
        self.process.wait()


class Player:
    """Plays samples with the axes time and channel on one output."""

    def __init__(self, output, stereo):
        self.file = tempfile.NamedTemporaryFile(suffix=".raw")
        stereo.tofile(self.file.name)
        self.process = subprocess.Popen(["pw-cat", "--playback", "--target", output,
                                         "--channels", "2", *STREAM, self.file.name],
                                        stderr=subprocess.DEVNULL)

    def finished(self):
        return self.process.poll() is not None

    def close(self):
        """Stop. True if everything was played."""
        self.process.terminate()
        self.process.wait()
        self.file.close()
        return self.process.returncode == 0


def playing():
    """Names of the applications that play sound now, on any output."""
    return {n.get("application.name") or n["node.name"] for n in nodes()
            if n.get("media.class") == "Stream/Output/Audio" and n["state"] == "running"
            and "node.link-group" not in n}


SETTLE = 0  # s, until changed controls have an effect


class Microphone:
    """Records all the time, so that the level is visible also between the sweeps."""
    BLOCK = RATE // 20

    def __init__(self, name):
        self.recorder = Recorder(name, self.BLOCK)
        self.blocks = deque(maxlen=20 * 60)  # one minute
        self.peaks = deque(maxlen=20 * 60)
        self.count = 0
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        while (block := self.recorder.read()) is not None:
            self.blocks.append(block)
            self.peaks.append(float(np.abs(block).max()))
            self.count += 1

    def since(self, count):
        blocks = list(self.blocks)
        return np.concatenate(blocks[len(blocks) - (self.count - count):]).astype(float)

    def level(self, seconds=0.05):
        """Peak of the last seconds in dBFS."""
        recent = list(self.peaks)[-max(1, int(seconds * 20)):]
        return 20 * np.log10(max(recent, default=0) + 1e-6)

    def is_quiet(self):
        """True if the last second has no sound above the usual room noise."""
        peaks = list(self.peaks)
        return len(peaks) >= 20 and max(peaks[-20:]) <= 4 * np.percentile(peaks, 30) + 1e-5

    def close(self):
        self.recorder.close()


# --- Measurement ------------------------------------------------------------

def make_sweep(seconds, level_db):
    """Exponential sine sweep with short fades."""
    f1, f2 = SWEEP_BAND
    t = np.arange(int(seconds * RATE)) / RATE
    k = np.log(f2 / f1)
    x = np.sin(2 * np.pi * f1 * seconds / k * (np.exp(t * k / seconds) - 1))
    fade_in, fade_out = int(0.05 * RATE), int(0.005 * RATE)
    x[:fade_in] *= np.sin(np.linspace(0, np.pi / 2, fade_in)) ** 2
    x[-fade_out:] *= np.cos(np.linspace(0, np.pi / 2, fade_out)) ** 2
    return x * 10 ** (level_db / 20)


def impulse_response(recording, sweep):
    """Deconvolve the sweep. Harmonic distortion moves to negative time."""
    n = 1 << int(np.ceil(np.log2(len(recording) + len(sweep))))
    s = np.fft.rfft(sweep, n)
    f = np.fft.rfftfreq(n, 1 / RATE)
    power = np.abs(s) ** 2
    band = (f > SWEEP_BAND[0]) & (f < SWEEP_BAND[1])
    floor = np.where(band, 1e-6, 1.0) * power.max()
    return np.fft.irfft(np.fft.rfft(recording, n) * s.conj() / (power + floor), n)


def windowed_power(ir, centre, cycles=15, longest=0.5, shortest=0.004):
    """Power response at FREQS with a window of a fixed number of cycles.

    Low frequencies keep the room decay; high frequencies keep the direct
    sound and the earliest reflections.
    """
    power = np.empty(len(FREQS))
    for i, f in enumerate(FREQS):
        after = int(np.clip(cycles / f, shortest, longest) * RATE)
        before = after // 4
        n = np.arange(-before, after)
        window = np.cos(np.pi / 2 * np.where(n < 0, n / before, n / after)) ** 2
        segment = np.take(ir, centre + n, mode="wrap")
        power[i] = np.abs(np.sum(segment * window * np.exp(-2j * np.pi * f / RATE * n))) ** 2
    return power


def latest_peak(recording, sweep):
    """The noise reference ends 2.3 s after the peak and must lie in the recording."""
    return len(recording) - len(sweep) - int(2.3 * RATE)


def analyse(recording, sweep):
    """Power response and signal-to-noise ratio in dB at FREQS."""
    ir = impulse_response(recording, sweep)
    peak = int(np.argmax(np.abs(ir[:latest_peak(recording, sweep)])))
    signal_power = windowed_power(ir, peak)
    # From one second after the direct sound, the room decay is over.
    noise_power = np.mean([windowed_power(ir, peak + int(t * RATE))
                           for t in (1, 1.2, 1.4, 1.6, 1.8)], axis=0)
    return signal_power, 10 * np.log10(signal_power / (noise_power + 1e-30))


IMPULSE = np.arange(-RATE // 20, int(1.5 * RATE))  # samples around the direct sound


def cut_impulse(recording, sweep):
    ir = impulse_response(recording, sweep)
    return np.take(ir, np.argmax(np.abs(ir[:latest_peak(recording, sweep)])) + IMPULSE, mode="wrap")


def read_curve(path):
    """Gain in dB at FREQS from a text file with columns of frequency and gain."""
    rows = []
    for line in Path(path).read_text(errors="replace").splitlines():
        try:
            f, gain = (float(v) for v in re.split(r"[\s,;]+", line.strip())[:2])
        except ValueError:
            continue  # header
        if f > 0:
            rows.append((f, gain))
    if len(rows) < 2:
        sys.exit(f"{path} has no frequency and gain columns.")
    f, gain = np.array(sorted(rows)).T
    return np.interp(np.log(FREQS), np.log(f), gain)


def sweep_peak(recording, sweep):
    """Peak of the sweep alone at the microphone, without noise and bumps."""
    ir = impulse_response(recording, sweep)
    centre = int(np.argmax(np.abs(ir[:latest_peak(recording, sweep)])))
    direct = np.take(ir, np.arange(centre - RATE // 10, centre + RATE // 2), mode="wrap")
    n = len(direct) + len(sweep)
    return np.abs(np.fft.irfft(np.fft.rfft(direct, n) * np.fft.rfft(sweep, n), n)).max()


class Session:
    """A measurement of several positions. A failed sweep costs only that sweep.

    With pair=True, each position is measured without and with the EQ.
    """

    def __init__(self, output, mic, file, cal="", seconds=8, level=-20, pair=False, bypass=False):
        self.output, self.mic_name = output, mic
        self.cal = str(Path(cal).resolve()) if cal else ""
        self.calibration = read_curve(cal) if cal else np.zeros(len(FREQS))
        self.seconds, self.level = seconds, level
        installed = is_installed(output)
        self.running = live_controls(output)
        if (pair or (installed and bypass)) and not self.running.get("left_mix:Gain 1"):
            raise MeasureError("The EQ is off, or an older version installed it. "
                               "Open the terminal interface and save the EQ first.")
        without = path_controls(wet=0, dry=1)
        if pair:
            stem = Path(file).with_suffix("")
            self.states = [(f"{stem}-off.npz", False, without), (f"{stem}-on.npz", True, self.running)]
        elif installed and bypass:
            self.states = [(file, False, without)]
        else:
            self.states = [(file, installed, None)]
        self.impulses = {}  # position: impulse responses with the axes state, channel, time
        self.results = {}  # position: (power, snr), each with the axes state, channel, frequency
        self.notes = {}    # (position, state, channel): text for the screen
        self.status = ""
        self.cancel = threading.Event()
        self.mic = Microphone(mic)

    def close(self):
        self.cancel.set()
        self.mic.close()
        if self.running:
            set_controls(self.output, self.running)

    def pause(self, seconds):
        if self.cancel.wait(seconds):
            raise MeasureError("Stopped.")

    def switch(self, controls):
        """Change the running EQ and wait until the change is audible."""
        set_controls(self.output, controls)
        self.pause(SETTLE)

    def play(self, sweep, channel, tail=3):
        """Play the sweep on one channel and return the recording."""
        stereo = np.zeros((len(sweep), 2), "<f4")
        stereo[:, channel] = sweep
        start = self.mic.count
        player, complete = Player(self.output, stereo), False
        try:
            waited = 0
            while not player.finished():
                self.pause(0.05)
                waited += 0.05
                if waited > len(sweep) / RATE + 15:
                    raise MeasureError("The output does not play. Is it connected?")
        finally:
            complete = player.close()
        if not complete:
            raise MeasureError("The output does not play. Is it connected?")
        self.pause(tail)
        if self.mic.count - start < (len(sweep) / RATE + tail - 0.5) * 20:
            raise MeasureError("The microphone sends no signal. Is it connected?")
        return self.mic.since(start)

    def prepare(self):
        """Wait until the hands are off the microphone and the room is quiet."""
        if music := playing():
            raise MeasureError(f"Pause the music first: {', '.join(sorted(music))}")
        self.status = "Hands off, please. Waiting for a quiet room ..."
        self.pause(1.5)
        for _ in range(80):
            if self.mic.is_quiet():
                break
            self.pause(0.1)

    def check(self):
        """Predict the level of the sweeps from short, quieter ones. Returns advice."""
        self.prepare()
        if self.states[0][2]:
            self.switch(self.states[0][2])  # without EQ, the louder state
        advice, mid = [], (FREQS > 100) & (FREQS < 10000)
        for c, name in enumerate(CHANNELS):
            for quieter in (20, 10):  # a second try, louder, if noise hides the first
                self.status = f"Level check, {name}: short sweep, {quieter} dB quieter"
                sweep = make_sweep(2, self.level - quieter)
                recording = self.play(sweep, c)
                if not recording.any():
                    raise MeasureError("The microphone is silent. Check mute, gain and "
                                       "48 V phantom power.")
                snr = np.median(analyse(recording, sweep)[1][mid])
                if snr >= MIN_SNR_DB:
                    break
            else:
                self.notes["check", c] = "hidden by noise"
                advice.append(f"{name}: noise hides the sweep. Raise the loudspeaker volume.")
                continue
            peak = 20 * np.log10(sweep_peak(recording, sweep)) + quieter
            # A sweep that is longer by a factor has more energy by the same factor.
            snr += quieter + 10 * np.log10(self.seconds / 2)
            self.notes["check", c] = f"{peak:.0f} dBFS, SNR {snr:.0f}"
            if peak > -6:
                advice.append(f"{name}: too loud. Lower the microphone gain by {peak + 12:.0f} dB.")
        return advice

    def measure_position(self, p):
        self.prepare()
        sweep = make_sweep(self.seconds, self.level)
        power = np.empty((len(self.states), 2, len(FREQS)))
        snr = np.empty_like(power)
        impulses = np.empty((len(self.states), 2, len(IMPULSE)), "<f4")
        for key in [k for k in self.notes if k[0] == p]:
            del self.notes[key]
        for s, (_, eq_active, controls) in enumerate(self.states):
            if controls:
                self.switch(controls)
            for c, name in enumerate(CHANNELS):
                problem, clipped = "", 0
                for _ in range(3):
                    self.status = (f"{problem}Position {p + 1}, {name}, "
                                   f"EQ {'on' if eq_active else 'off'}: sweep plays")
                    recording = self.play(sweep, c)
                    peak = np.abs(recording).max()
                    power[s, c], snr[s, c] = analyse(recording, sweep)
                    impulses[s, c] = cut_impulse(recording, sweep)
                    mid = np.median(snr[s, c][(FREQS > 100) & (FREQS < 10000)])
                    if peak <= 0.98 and mid >= MIN_SNR_DB:
                        break
                    clipped += peak > 0.98
                    problem = "Disturbed, one more try. "
                    self.status = problem + "Waiting for a quiet room ..."
                    self.pause(1.5)
                else:
                    # One knock is an accident, but a sweep that is too loud clips each time.
                    raise MeasureError(
                        "The input clipped three times. Lower the microphone gain and start again."
                        if clipped == 3 else "Noise disturbed this position three times.")
                self.notes[p, s, c] = f"{20 * np.log10(peak):.0f} dBFS, SNR {mid:.0f}"
        self.results[p], self.impulses[p] = (power, snr), impulses
        self.save()

    def save(self):
        """Write all finished positions. Called after each one, so none is lost."""
        power, snr = (np.array([self.results[p][i] for p in sorted(self.results)])
                      for i in (0, 1))
        impulses = np.array([self.impulses[p] for p in sorted(self.impulses)])
        for s, (path, eq_active, _) in enumerate(self.states):
            np.savez(path, freqs=FREQS, impulses=impulses[:, s], snr=snr[:, s].min(axis=0), power=power[:, s],
                     level=10 * np.log10(power[:, s].mean(axis=0)) - self.calibration,
                     output=self.output, eq_active=eq_active, mic=self.mic_name, cal=self.cal)


def measure(args):
    from roompeq_tui import measure_command
    measure_command(args, pair=False)


def verify(args):
    from roompeq_tui import measure_command
    paths = measure_command(args, pair=True)
    compare(argparse.Namespace(before=paths[0], after=paths[1],
                               plot=f"{Path(args.file).with_suffix('')}.png"))


# --- EQ design --------------------------------------------------------------

def peaking(f0, gain_db, q, freqs=FREQS, xp=np):
    """Gain in dB of a peaking biquad (Audio EQ Cookbook), in NumPy or JAX (xp).

    The product of sines is cos(w) - cos(w0) without the loss of precision
    that the difference has at low frequencies.
    """
    w, w0 = 2 * np.pi * freqs / RATE, 2 * np.pi * f0 / RATE
    a = 10 ** (gain_db / 40)
    alpha = xp.sin(w0) / (2 * q)
    detuning = (2 * xp.sin((w + w0) / 2) * xp.sin((w - w0) / 2)) ** 2
    numerator = detuning + (alpha * a * xp.sin(w)) ** 2
    denominator = detuning + (alpha / a * xp.sin(w)) ** 2
    return 10 * xp.log10(numerator / denominator)


def response(filters, freqs=FREQS):
    return sum((peaking(*f[1:], freqs) for f in filters), np.zeros(len(freqs)))


def smooth(y, octaves):
    """Gaussian smoothing over log frequency, with the given full width at half maximum."""
    sigma = octaves / OCTAVE / 2.355
    n = np.arange(-int(4 * sigma) - 1, int(4 * sigma) + 2)
    kernel = np.exp(-0.5 * (n / sigma) ** 2)
    return (np.convolve(y, kernel)[n[-1]:-n[-1]]
            / np.convolve(np.ones(len(y)), kernel)[n[-1]:-n[-1]])


def erb(f):
    """Equivalent rectangular bandwidth of the auditory filter [Hz] (Glasberg and Moore, 1990)."""
    return 24.7 * (4.37 * f / 1000 + 1)


def modal(f, xp=np):
    """1 for low frequencies and 0 for high ones, with a smooth change at MODAL_LIMIT_HZ."""
    return 1 / (1 + xp.exp(-4 * xp.log2(MODAL_LIMIT_HZ / f)))


def auditory_smooth(level):
    """Average the power over one auditory filter; keep the room modes unsmoothed."""
    kernel = np.exp(-np.pi * ((FREQS - FREQS[:, None]) / erb(FREQS[:, None])) ** 2) * FREQS
    smoothed = 10 * np.log10(kernel @ 10 ** (level / 10) / kernel.sum(axis=1))
    return modal(FREQS) * level + (1 - modal(FREQS)) * smoothed


# ISO 226:2003, Table 1: frequency, exponent, transfer function, threshold of hearing.
ISO_226 = np.array([
    (20, .532, -31.6, 78.5), (25, .506, -27.2, 68.7), (31.5, .480, -23.0, 59.5),
    (40, .455, -19.1, 51.1), (50, .432, -15.9, 44.0), (63, .409, -13.0, 37.5),
    (80, .387, -10.3, 31.5), (100, .367, -8.1, 26.5), (125, .349, -6.2, 22.1),
    (160, .330, -4.5, 17.9), (200, .315, -3.1, 14.4), (250, .301, -2.0, 11.4),
    (315, .288, -1.1, 8.6), (400, .276, -0.4, 6.2), (500, .267, 0.0, 4.4),
    (630, .259, 0.3, 3.0), (800, .253, 0.5, 2.2), (1000, .250, 0.0, 2.4),
    (1250, .246, -2.7, 3.5), (1600, .244, -4.1, 1.7), (2000, .243, -1.0, -1.3),
    (2500, .243, 1.7, -4.2), (3150, .243, 2.5, -6.0), (4000, .242, 1.2, -5.4),
    (5000, .242, -2.1, -1.5), (6300, .245, -7.1, 6.0), (8000, .254, -11.2, 12.6),
    (10000, .271, -10.7, 13.9), (12500, .301, -3.1, 12.3)]).T
REFERENCE_PHON = 80


def equal_loudness(phon):
    """Sound pressure level in dB at FREQS that sounds as loud as `phon` dB at 1 kHz."""
    f, alpha, transfer, threshold = ISO_226
    a = (4.47e-3 * (10 ** (0.025 * phon) - 1.15)
         + (0.4 * 10 ** ((threshold + transfer) / 10 - 9)) ** alpha)
    return np.interp(np.log(FREQS), np.log(f), 10 / alpha * np.log10(a) - transfer + 94)


def k_weight(f):
    """K-weighting of ITU-R BS.1770 in dB, from its filter coefficients at 48 kHz."""
    z = np.exp(-2j * np.pi * f / RATE)
    shelf = ((1.53512485958697 - 2.69169618940638 * z + 1.19839281085285 * z**2)
             / (1 - 1.69065929318241 * z + 0.73248077421585 * z**2))
    high_pass = (1 - 2 * z + z**2) / (1 - 1.99004745483398 * z + 0.99007225036621 * z**2)
    return 20 * np.log10(np.abs(shelf * high_pass))


def loudness_change(levels, gains):
    """Change of the K-weighted level of pink noise in the room, in dB."""
    power = 10 ** ((np.asarray(levels) + k_weight(FREQS)) / 10)  # equal power per octave
    return 10 * np.log10(np.sum(power * 10 ** (np.asarray(gains) / 10)) / np.sum(power))


@dataclass
class Settings:
    tilt: float = -0.5       # dB per octave
    bass: float = 0.0        # dB, shelf below 120 Hz
    treble: float = 0.0      # dB, shelf above 4 kHz
    listening: float = REFERENCE_PHON  # phon
    max_boost: float = 3.0   # dB
    max_cut: float = 15.0    # dB
    f_high: float = 10000.0  # Hz
    filters: int = 10
    erb: bool = True
    target: str = ""         # curve file that replaces the tilt

    def shape(self):
        """Target curve in dB, up to a constant."""
        base = read_curve(self.target) if self.target else self.tilt * np.log2(FREQS / 1000)
        shelves = self.bass / (1 + (FREQS / 120) ** 2) + self.treble / (1 + (4000 / FREQS) ** 2)
        return base + shelves + equal_loudness(self.listening) - equal_loudness(REFERENCE_PHON)


def wanted_correction(level, snr, shape, max_boost, f_high):
    """Target curve, wanted correction in dB, and the band in which it applies."""
    mid = (FREQS > 300) & (FREQS < 3000)
    target = shape + np.median((level - shape)[mid])
    # Below its roll-off the loudspeaker cannot follow a boost.
    f_low = FREQS[np.argmax(smooth(level - target, 1 / 3) > -8)]
    band = (FREQS >= f_low) & (FREQS <= f_high) & (snr >= MIN_SNR_DB)
    wanted = np.where(band, target - level, 0)
    # A narrow dip is an interference null, so boosts follow the smoothed curve.
    boost = np.minimum(smooth(wanted, 1).clip(0, max_boost), wanted)
    return target, np.where(wanted > 0, boost, wanted), band


@functools.cache
def solver(steps):
    """The compiled gradient descent. The README has the equations."""
    os.environ.setdefault("JAX_PLATFORMS", "cpu")  # too small a problem for a GPU
    import jax
    import jax.numpy as jnp
    import optax

    def filters_of(theta, limits):
        """Map unbounded parameters to frequency, gain and Q inside their limits."""
        f_low, f_high, max_boost, max_cut = limits
        u, v, s = jax.nn.sigmoid(theta)
        f0 = f_low * (f_high / f_low) ** u
        gain = -max_cut + (max_cut + max_boost) * v
        q_max = Q_MAX_HIGH * (Q_MAX_LOW / Q_MAX_HIGH) ** modal(f0, jnp)
        return f0, gain, Q_MIN * (q_max / Q_MIN) ** s

    def loss(theta, wanted, weight, limits, sparsity):
        f0, gain, q = filters_of(theta, limits)
        total = peaking(f0[:, None], gain[:, None], q[:, None], FREQS, jnp).sum(axis=0)
        return (jnp.sum(weight * (total - wanted) ** 2)
                + sparsity * jnp.sum(jnp.sqrt(gain**2 + 0.01)))

    optimizer = optax.adam(optax.cosine_decay_schedule(0.05, steps))

    def descend(theta, *problem):
        def step(carry, _):
            theta, state = carry
            update, state = optimizer.update(jax.grad(loss)(theta, *problem), state)
            return (optax.apply_updates(theta, update), state), None
        (theta, _), _ = jax.lax.scan(step, (theta, optimizer.init(theta)), length=steps)
        return theta, loss(theta, *problem)

    @jax.jit
    def solve(theta, wanted, weight, limits, sparsity):
        theta, losses = jax.vmap(descend, (0, None, None, None, None))(
            theta, wanted, weight, limits, sparsity)
        return jnp.stack(filters_of(theta[jnp.argmin(losses)], limits), axis=1)

    return solve


def fit_filters(wanted, band, count, max_boost, max_cut, starts=32, steps=1500, sparsity=0.002):
    """Fit peaking filters by gradient descent from many starts."""
    f_low, f_high = FREQS[band][[0, -1]]
    weight = np.where(band, 1.0, 0.1)
    # Start more filters where the wanted correction is large.
    rng = np.random.default_rng(0)
    density = np.where(band, np.abs(wanted) + 0.1, 0)
    index = rng.choice(len(FREQS), (starts, count), p=density / density.sum())
    u = np.log(FREQS[index] / f_low) / np.log(f_high / f_low)
    v = (wanted[index] / 2 + max_cut) / (max_cut + max_boost)
    start = np.stack([u, v, rng.uniform(0.2, 0.8, u.shape)], axis=1).clip(0.02, 0.98)
    best = solver(steps)(np.log(start / (1 - start)), wanted, weight / weight.sum(),
                         np.array([f_low, f_high, max_boost, max_cut]), sparsity)
    filters = [("PK", round(f), round(g, 1), round(q, 2)) for f, g, q in np.asarray(best).tolist()]
    return sorted(f for f in filters if abs(f[2]) >= 0.3)


@dataclass
class Design:
    """Filters of both channels and the curves behind them."""
    levels: np.ndarray   # measured level, smoothed if the settings say so
    targets: list
    bands: list
    filters: list
    preamp: float        # dB
    match: float         # dB, gain of the unequalized path for equal loudness

    def predicted(self, c):
        return self.levels[c] + response(self.filters[c])

    def errors(self, c):
        """RMS deviation from the target in dB, before and after."""
        return [np.sqrt(np.mean((x - self.targets[c])[self.bands[c]] ** 2))
                for x in (self.levels[c], self.predicted(c))]


def design(data, settings):
    levels = np.array([auditory_smooth(x) if settings.erb else x for x in data["level"]])
    targets, bands, filters = [], [], []
    for level, snr in zip(levels, data["snr"]):
        target, wanted, band = wanted_correction(level, snr, settings.shape(),
                                                 settings.max_boost, settings.f_high)
        if not band.any():
            sys.exit("No frequency has enough SNR for a correction.")
        targets.append(target)
        bands.append(band)
        filters.append(fit_filters(wanted, band, settings.filters,
                                   settings.max_boost, settings.max_cut))
    # The same preamp on both channels keeps the stereo balance.
    dense = np.geomspace(10, 23000, 4000)
    gain = max(0, *(response(f, dense).max() for f in filters))
    preamp = float(-np.ceil(gain * 10) / 10 + 0.0)
    match = preamp + loudness_change(data["level"], [response(f) for f in filters])
    return Design(levels, targets, bands, filters, preamp, float(match))


def load_measurement(path):
    data = dict(np.load(path))
    if data["eq_active"]:
        sys.exit("This measurement was made with the EQ on. Use a measurement without EQ.")
    return data


def write_filters(path, filters, preamp):
    """Equalizer APO and AutoEQ text format."""
    lines = [f"Preamp: {preamp:.1f} dB"]
    lines += [f"Filter {i}: ON {kind} Fc {f:g} Hz Gain {g:.1f} dB Q {q:.2f}"
              for i, (kind, f, g, q) in enumerate(filters, 1)]
    Path(path).write_text("\n".join(lines) + "\n")


def read_filters(path):
    """Filters and preamp from the text format."""
    text = Path(path).read_text()
    number = r"\s+(-?[\d.]+)"
    preamp = re.search(rf"^Preamp:{number}", text, re.M)
    filters = [(kind, float(f), float(g), float(q)) for kind, f, g, q in re.findall(
        rf"^Filter.*: ON (\w+) Fc{number} Hz Gain{number} dB Q{number}", text, re.M)]
    unknown = {kind for kind, *_ in filters} - set(BIQUADS)
    if unknown or len(filters) != len(re.findall(r"^Filter.*: ON ", text, re.M)):
        sys.exit(f"{path} has a filter that is not PK, LSC or HSC with Fc, Gain and Q.")
    if len(filters) > SLOTS:
        sys.exit(f"{path} has more than {SLOTS} filters.")
    return filters, float(preamp[1]) if preamp else 0.0


def fit(args):
    data = load_measurement(args.file)
    prefix = Path(args.file).with_suffix("")
    result = design(data, Settings(**{k: getattr(args, k) for k in Settings.__annotations__}))
    curves = []
    for c, name in enumerate(CHANNELS):
        path, used = f"{prefix}-{name}.txt", FREQS[result.bands[c]]
        write_filters(path, result.filters[c], result.preamp)
        curves.append([("Measured", result.levels[c]), ("Predicted with EQ", result.predicted(c)),
                       ("Target", result.targets[c])])
        before, after = result.errors(c)
        print(f"{name}: {len(result.filters[c])} filters, {used[0]:.0f} to {used[-1]:.0f} Hz, "
              f"RMS error {before:.1f} dB -> {after:.1f} dB (predicted). Wrote {path}")
    difference = np.median((data["level"][0] - data["level"][1])[(FREQS > 300) & (FREQS < 3000)])
    print(f"Preamp {result.preamp:.1f} dB. "
          f"Left minus right level: {difference:+.1f} dB (not corrected).")
    plot(curves, f"{prefix}.png")


def compare(args):
    before, after = (np.load(f)["level"] for f in (args.before, args.after))
    plot([[("Before", b), ("After", a)] for b, a in zip(before, after)], args.plot)


def plot(curves, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 1, figsize=(8, 7), sharex=True, sharey=True, layout="constrained")
    styles = [("#999999", "-"), ("#0072B2", "-"), ("#D55E00", "--")]
    mid = (FREQS > 300) & (FREQS < 3000)
    for ax, name, lines in zip(axes, CHANNELS, curves):
        reference = np.median(lines[0][1][mid])
        for (label, y), (color, style) in zip(lines, styles):
            ax.semilogx(FREQS, y - reference, style, color=color, label=label)
        ax.set_title(name.capitalize())
        ax.set_ylabel("Level [dB]")
        ax.set_xlim(20, 20000)
        ax.set_ylim(-30, 20)
        ax.minorticks_on()
        ax.grid(which="both", color="0.9", linewidth=0.5)
        ax.legend(loc="lower center", ncols=3)
    axes[1].set_xticks([20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000],
                       ["20", "50", "100", "200", "500", "1k", "2k", "5k", "10k", "20k"])
    axes[1].set_xlabel("Frequency [Hz]")
    fig.savefig(path, dpi=150)
    print(f"Wrote {path}")


# --- Installation -----------------------------------------------------------

def eq_name(output):
    name = "roompeq-" + re.sub(r"[^A-Za-z0-9]+", "-", output)
    # Windows translates device names, and two of them may differ in other letters only.
    return name if output.isascii() else f"{name}-{zlib.crc32(output.encode()):08x}"


BIQUADS = {"PK": "bq_peaking", "LSC": "bq_lowshelf", "HSC": "bq_highshelf"}


def db(gain):
    return float(10 ** (gain / 20))


def path_controls(wet, dry):
    """Linear gains of the equalized and of the unequalized path."""
    return {f"{c}_mix:Gain {i}": float(g) for c in CHANNELS for i, g in ((1, wet), (2, dry))}


def filter_controls(filters):
    """Controls of all biquads. Unused slots have no gain."""
    controls = {}
    for name, channel in zip(CHANNELS, filters):
        slots = list(channel) + [("PK", 1000, 0, 1)] * (SLOTS - len(channel))
        for i, (_, f, g, q) in enumerate(slots, 1):
            controls |= {f"{name}_{i}:Freq": float(f), f"{name}_{i}:Gain": float(g),
                         f"{name}_{i}:Q": float(q)}
    return controls


def filter_chain(output, filters, preamp):
    """A filter-chain module that WirePlumber inserts in front of one output only.

    Each channel has two parallel paths, with and without EQ. The gains of a
    mixer select one of them, so a comparison needs no restart.
    """
    name = eq_name(output)
    controls = filter_controls(filters) | path_controls(wet=db(preamp), dry=0)
    graph = {"nodes": [], "links": [], "inputs": [f"{c}_in:In" for c in CHANNELS],
             "outputs": [f"{c}_mix:Out" for c in CHANNELS]}

    def add(node, label):
        own = {k.split(":")[1]: v for k, v in controls.items() if k.split(":")[0] == node}
        graph["nodes"].append({"type": "builtin", "name": node, "label": label,
                               **({"control": own} if own else {})})

    for c, channel in zip(CHANNELS, filters):
        add(f"{c}_in", "copy")
        kinds = [kind for kind, *_ in channel] + ["PK"] * (SLOTS - len(channel))
        for i, kind in enumerate(kinds, 1):
            add(f"{c}_{i}", BIQUADS[kind])
            source = f"{c}_{i - 1}" if i > 1 else f"{c}_in"
            graph["links"].append({"output": f"{source}:Out", "input": f"{c}_{i}:In"})
        add(f"{c}_mix", "mixer")
        graph["links"] += [{"output": f"{c}_{SLOTS}:Out", "input": f"{c}_mix:In 1"},
                           {"output": f"{c}_in:Out", "input": f"{c}_mix:In 2"}]
    args = {
        "node.description": "Room EQ",
        "media.name": "Room EQ",
        "audio.rate": RATE,
        "audio.channels": 2,
        "audio.position": ["FL", "FR"],
        "filter.graph": graph,
        "capture.props": {
            "node.name": name,
            "media.class": "Audio/Sink",
            "filter.smart": True,
            "filter.smart.name": name,
            "filter.smart.target": {"node.name": output},
        },
        # Wait for the output when it is absent (Bluetooth) instead of using another one.
        "playback.props": {"node.name": f"{name}-output", "node.passive": True,
                           "node.dont-fallback": True, "node.linger": True},
    }
    # JSON is valid PipeWire configuration syntax.
    return json.dumps({"context.modules": [{"name": "libpipewire-module-filter-chain",
                                            "args": args}]}, indent=2) + "\n"


def require_engine(output):
    """Stop if nothing can filter the output. PipeWire always can."""


def engine_note(output):
    """A warning if there are filters that are not from roompeq."""
    return ""


def is_installed(output):
    return any(n["node.name"] == eq_name(output) for n in nodes())


def live_node(output):
    """The PipeWire object of the running EQ, or None."""
    dump = json.loads(subprocess.run(["pw-dump"], check=True, capture_output=True).stdout)
    for item in dump:
        info = item.get("info") or {}
        if (info.get("props") or {}).get("node.name") == eq_name(output):
            return item
    return None


def live_controls(output):
    """Current values of all controls of the running EQ. Empty if it has none."""
    node = live_node(output)
    values = {}
    for props in (node["info"].get("params", {}).get("Props", []) if node else []):
        flat = props.get("params", [])
        values |= {k: v for k, v in zip(flat[::2], flat[1::2])
                   if re.fullmatch(r"(left|right)_(\d+:(Freq|Gain|Q)|mix:Gain [12])", k)}
    return values


def set_controls(output, controls):
    """Change controls of the running EQ. The sound does not stop."""
    node = live_node(output)
    if node is None:
        sys.exit("The EQ is not running.")
    flat = [x for pair in controls.items() for x in pair]
    subprocess.run(["pw-cli", "set-param", str(node["id"]), "Props", json.dumps({"params": flat})],
                   check=True, stdout=subprocess.DEVNULL)


def restart_service():
    # Not "enable": the unit would also enable pipewire.socket, which can fail and is not needed.
    subprocess.run(["systemctl", "--user", "add-wants", "default.target",
                    "filter-chain.service"], check=True)
    subprocess.run(["systemctl", "--user", "restart", "filter-chain.service"], check=True)


def eq_files(output):
    name = eq_name(output)
    return (CONFIG / "pipewire/filter-chain.conf.d" / f"{name}.conf",
            CONFIG / "roompeq" / f"{name}-left.txt", CONFIG / "roompeq" / f"{name}-right.txt")


def install_filters(output, filters, preamp):
    conf, *texts = eq_files(output)
    for path, channel in zip(texts, filters):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_filters(path, channel, preamp)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(filter_chain(output, filters, preamp))
    return conf


def install(args):
    output = find_node(args.output, "Audio/Sink")
    (left, preamp_left), (right, preamp_right) = read_filters(args.left), read_filters(args.right)
    conf = install_filters(output, (left, right), min(preamp_left, preamp_right))
    restart_service()
    print(f"The EQ is on for {output}. Configuration: {conf}")
    if note := engine_note(output):
        print(f"Note: {note}")


def remove(args):
    folder = CONFIG / "pipewire/filter-chain.conf.d"
    names = [f.stem for f in folder.glob("roompeq-*.conf")]
    wanted = re.sub(r"[^a-z0-9]+", "-", args.output.lower())
    matches = [n for n in names if wanted in n.lower()]
    if len(matches) != 1:
        sys.exit(f"'{args.output}' matches {len(matches)} installed EQs: {', '.join(names) or 'none'}")
    for path in (folder / f"{matches[0]}.conf",
                 *(CONFIG / "roompeq" / f"{matches[0]}{end}"
                   for end in ("-left.txt", "-right.txt", ".json"))):
        path.unlink(missing_ok=True)
    restart_service()
    print(f"Removed {matches[0]}")


def devices(args):
    for title, media_class in (("Outputs", "Audio/Sink"), ("Microphones", "Audio/Source")):
        print(title)
        for n in nodes():
            if n.get("media.class") == media_class:
                print(f'  {n["node.name"]}  ({n.get("node.description") or n.get("node.detail", "")})')


def acoustics(args):
    from roompeq_acoustics import analyse as analyse_room, report
    data = np.load(args.file)
    if "impulses" not in data:
        sys.exit("This measurement has no impulse responses. Measure again with this version.")
    print("\n".join(report(analyse_room(data["impulses"]), args.volume)))


def tui(args):
    from roompeq_tui import run
    run(args)


def measurement_options(sub):
    sub.add_argument("file", help="result file (.npz)")
    sub.add_argument("--output", required=True, help="name of the output, or a part of it")
    sub.add_argument("--mic", default="", help="name of the microphone, or a part of it")
    sub.add_argument("--cal", default="", help="microphone calibration file")
    sub.add_argument("--positions", type=int, default=5, help="number of microphone positions")
    sub.add_argument("--seconds", type=float, default=8, help="sweep length [s]")
    sub.add_argument("--level", type=float, default=-20, help="sweep level [dBFS]")


def main():
    parser = argparse.ArgumentParser(prog="roompeq", description=__doc__)
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(function, text):
        sub = commands.add_parser(function.__name__, help=text, description=text,
                                  formatter_class=argparse.ArgumentDefaultsHelpFormatter)
        sub.set_defaults(run=function)
        return sub

    command(devices, "list outputs and microphones")

    sub = command(measure, "play sweeps and save the response")
    sub.add_argument("--bypass", action="store_true", help="measure without the installed EQ")
    pair = command(verify, "measure without and with the EQ at each position")
    for sub in (sub, pair):
        measurement_options(sub)

    sub = command(fit, "design the filters from a measurement")
    sub.add_argument("file", help="measurement without EQ (.npz)")
    sub.add_argument("--filters", type=int, default=10, help="largest number of filters per channel")
    target = sub.add_mutually_exclusive_group()
    target.add_argument("--target", default="", help="target curve file with frequency and gain")
    target.add_argument("--tilt", type=float, default=-0.5,
                        help="slope of a straight target [dB per octave]")
    sub.add_argument("--bass", type=float, default=0, help="bass shelf of the target [dB]")
    sub.add_argument("--treble", type=float, default=0, help="treble shelf of the target [dB]")
    sub.add_argument("--listening", type=float, default=REFERENCE_PHON,
                     help="listening level for the equal-loudness compensation [phon]")
    sub.add_argument("--erb", action=argparse.BooleanOptionalAction, default=True,
                     help="smooth the measurement like the ear")
    sub.add_argument("--max-boost", type=float, default=3, help="largest boost per filter [dB]")
    sub.add_argument("--max-cut", type=float, default=15, help="largest cut per filter [dB]")
    sub.add_argument("--f-high", type=float, default=10000, help="upper correction limit [Hz]")

    sub = command(tui, "choose a target and compare the EQ while music plays")
    sub.add_argument("file", help="measurement without EQ (.npz)")
    sub.add_argument("--target", default="", help="target curve file with frequency and gain")
    sub.add_argument("--mic", default="", help="microphone for new measurements")

    sub = command(acoustics, "show the decay times, clarity and early reflections of the room")
    sub.add_argument("file", help="measurement (.npz)")
    sub.add_argument("--volume", type=float, default=30, help="volume of the room [m3]")

    sub = command(install, "turn the EQ on for one output")
    sub.add_argument("left", help="filter file of the left channel")
    sub.add_argument("right", help="filter file of the right channel")
    sub.add_argument("--output", required=True, help="name of the output, or a part of it")

    sub = command(remove, "remove the EQ of one output")
    sub.add_argument("--output", required=True, help="name of the output, or a part of it")

    sub = command(compare, "plot two measurements")
    sub.add_argument("before")
    sub.add_argument("after")
    sub.add_argument("--plot", default="compare.png", help="image file")

    args = parser.parse_args()
    if getattr(args, "file", "x.npz")[-4:] != ".npz":
        parser.error("the measurement file must end in .npz")
    if getattr(args, "positions", 1) < 1:
        parser.error("--positions must be at least 1")
    if not 1 <= getattr(args, "filters", 1) <= SLOTS:
        parser.error(f"--filters must be between 1 and {SLOTS}")
    if not 40 <= getattr(args, "listening", 40) <= 80:
        parser.error("--listening must be between 40 and 80")
    if getattr(args, "seconds", 4) < 4:
        parser.error("--seconds must be at least 4: a shorter sweep is inaccurate in the bass")
    try:
        args.run(args)
    except KeyboardInterrupt:
        sys.exit("\nStopped.")


if WINDOWS and __name__ != "__main__":  # after everything that roompeq_windows imports from here
    from roompeq_windows import (  # noqa: F401
        SETTLE, Player, Recorder, engine_note, eq_files, install_filters, is_installed,
        live_controls, nodes, playing, remove, require_engine, restart_service, set_controls)


if __name__ == "__main__":
    from roompeq import main as imported_main  # the module that the other files also use
    imported_main()
