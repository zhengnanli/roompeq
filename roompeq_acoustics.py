"""Room acoustics from impulse responses: decay times, clarity and early reflections."""

import numpy as np

from roompeq import RATE

BANDS = (125, 250, 500, 1000, 2000, 4000, 8000)
SPEED = 343  # m/s


def octave_band(ir, centre):
    """Zero-phase octave filter with the squared response of a third-order Butterworth filter."""
    n = 2 * len(ir)
    f = np.maximum(np.fft.rfftfreq(n, 1 / RATE), 1e-3)
    gain = 1 / (1 + (np.sqrt(2) * (f / centre - centre / f)) ** 6)
    return np.fft.irfft(np.fft.rfft(ir, n) * gain, n)[:len(ir)]


def onset(ir):
    """First sample within 20 dB of the maximum."""
    return int(np.argmax(np.abs(ir) > np.abs(ir).max() / 10))


def decay(ir, start):
    """Energy decay curve in dB after the start, and the range above the noise in dB.

    The squared response is integrated backwards from the point where it meets
    the noise. The energy after this point follows from the slope before it.
    """
    energy = ir[start:] ** 2
    noise = energy[-len(energy) // 5:].mean() + 1e-30
    block = RATE // 100
    usable = len(energy) // block * block
    smooth = energy[:usable].reshape(-1, block).mean(axis=1)
    depth = 10 * np.log10(smooth.max() / noise)
    first = int(np.argmax(smooth))
    below = np.flatnonzero(smooth[first:] < 2 * noise)
    meet = first + (int(below[0]) if len(below) else len(smooth) - first)
    # Slope of the part between 5 dB below the maximum and 5 dB above the noise.
    level = 10 * np.log10(smooth[first:meet])
    use = (level < level[0] - 5) & (level > 10 * np.log10(noise) + 5)
    tail = 0.0
    if use.sum() >= 2:
        slope = np.polyfit(np.flatnonzero(use) * block / RATE, level[use], 1)[0]
        if slope < 0:
            tail = max(smooth[meet - 1] - noise, 0) * RATE * 10 / np.log(10) / -slope
    clean = energy[:meet * block] - noise
    curve = np.cumsum(clean[::-1])[::-1] + tail
    return 10 * np.log10(np.maximum(curve, 1e-30) / curve[0]), depth


def decay_time(curve, high, low):
    """Time for 60 dB, from a line through the curve between two levels in dB."""
    a, b = (int(np.argmax(curve <= level)) for level in (high, low))
    if b <= a or curve.min() > low:
        return np.nan
    t = np.arange(a, b + 1) / RATE
    return -60 / np.polyfit(t, curve[a:b + 1], 1)[0]


def clarity(curve, seconds):
    """Early energy against late energy in dB."""
    late = 10 ** (curve[min(int(seconds * RATE), len(curve) - 1)] / 10)
    return 10 * np.log10((1 - late) / late)


def envelope(ir):
    """Energy-time curve in dB relative to the direct sound, 1 to 8 kHz, from the onset."""
    spectrum = np.fft.fft(ir)
    f = np.fft.fftfreq(len(ir), 1 / RATE)
    spectrum *= 2 * ((f > 1000) & (f < 8000))  # positive frequencies only: analytic signal
    level = 20 * np.log10(np.abs(np.fft.ifft(spectrum)) + 1e-12)
    start = onset(ir)
    direct = start + int(np.argmax(level[start:start + RATE // 1000]))
    return level[direct:] - level[direct]


def reflections(curve, count=3):
    """Strongest peaks between 1 and 20 ms: delay [ms], level [dB], extra path [cm]."""
    a, b, guard = RATE // 1000, RATE // 50, RATE // 2000
    peaks = [i for i in range(a, b) if curve[i] > -30
             and curve[i] == curve[i - guard:i + guard + 1].max()]
    strongest = sorted(peaks, key=lambda i: -curve[i])[:count]
    return [(1000 * i / RATE, curve[i], 100 * SPEED * i / RATE) for i in sorted(strongest)]


def analyse(irs):
    """Statistics of impulse responses with the axes position, channel, time.

    Values per octave band are averages over the positions and channels. A
    value is missing if the noise is less than 10 dB below the evaluated range.
    """
    table = {name: np.full((len(BANDS), len(irs) * 2), np.nan)
             for name in ("EDT", "T20", "T30", "C50", "C80", "D50", "depth")}
    curves = []
    for b, centre in enumerate(BANDS):
        for i, ir in enumerate(irs.reshape(-1, irs.shape[-1])):
            curve, depth = decay(octave_band(ir, centre), onset(ir))
            table["depth"][b, i] = depth
            if depth >= 25:
                table["EDT"][b, i] = decay_time(curve, 0, -10)
                table["C50"][b, i], table["C80"][b, i] = clarity(curve, 0.05), clarity(curve, 0.08)
                table["D50"][b, i] = 100 * (1 - 10 ** (curve[RATE // 20] / 10)
                                            if len(curve) > RATE // 20 else 1)
            if depth >= 35:
                table["T20"][b, i] = decay_time(curve, -5, -25)
            if depth >= 45:
                table["T30"][b, i] = decay_time(curve, -5, -35)
            if i == 0:
                curves.append(curve)

    def average(values):
        # A band counts if at least half of the responses have a value.
        return np.array([np.nanmean(row) if np.isfinite(row).mean() >= 0.5 else np.nan
                         for row in values])
    result = {name: average(values) for name, values in table.items()}
    mid = [BANDS.index(500), BANDS.index(1000)]
    result["Tm"] = float(np.mean(np.where(np.isfinite(result["T30"]), result["T30"],
                                          result["T20"])[mid]))
    result["curves"] = curves  # first position, left channel
    result["etc"] = [envelope(ir) for ir in irs[0]]
    result["reflections"] = [reflections(curve) for curve in result["etc"]]
    return result


def volume_values(reverberation, volume):
    """Schroeder frequency [Hz], critical distance [m], absorption area [m2] for a volume [m3]."""
    return (2000 * np.sqrt(reverberation / volume), 0.057 * np.sqrt(volume / reverberation),
            0.161 * volume / reverberation)


def report(result, volume):
    """Lines of text with all statistics."""
    def row(name, values, form, unit):
        cells = "".join(f"{format(v, form) if np.isfinite(v) else '-':>7}" for v in values)
        return f"{name:<12}{cells}  {unit}"

    labels = [f"{b // 1000}k" if b >= 1000 else str(b) for b in BANDS]
    lines = [f"{'Octave [Hz]':<12}" + "".join(f"{b:>7}" for b in labels)]
    lines += [row("T30", result["T30"], ".2f", "s   decay time, -5 to -35 dB"),
              row("T20", result["T20"], ".2f", "s   decay time, -5 to -25 dB"),
              row("EDT", result["EDT"], ".2f", "s   early decay time, 0 to -10 dB"),
              row("C50", result["C50"], ".1f", "dB  clarity of speech"),
              row("C80", result["C80"], ".1f", "dB  clarity of music"),
              row("D50", result["D50"], ".0f", "%   energy in the first 50 ms"),
              row("Range", result["depth"], ".0f", "dB  peak above noise"), ""]
    middle = result["Tm"]
    if np.isfinite(middle):
        schroeder, distance, area = volume_values(middle, volume)
        place = "in" if 0.2 <= middle <= 0.4 else "below" if middle < 0.2 else "above"
        lines += [f"Reverberation time (500 Hz and 1 kHz): {middle:.2f} s, {place} the range of "
                  "0.2 to 0.4 s for listening rooms (EBU Tech 3276)",
                  f"For a room of {volume:g} m3: Schroeder frequency {schroeder:.0f} Hz, "
                  f"critical distance {distance:.1f} m, absorption area {area:.0f} m2"]
    else:
        lines.append("Reverberation time: too much noise. Raise the loudspeaker volume.")
    for name, peaks in zip(("left", "right"), result["reflections"]):
        text = ", ".join(f"{level:.0f} dB at {delay:.1f} ms (+{path:.0f} cm)"
                         for delay, level, path in peaks)
        lines.append(f"Early reflections, {name}: {text or 'none above -30 dB'}")
    return lines
