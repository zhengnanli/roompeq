"""Terminal interface: choose a target curve and compare the EQ while music plays."""

import base64
import curses
import io
import json
import os
import random
import re
import select
import signal
import struct
import sys
import threading
import time
import unicodedata
from argparse import Namespace
from dataclasses import asdict, replace
from math import comb
from pathlib import Path

import numpy as np

import roompeq as rp
import roompeq_acoustics as room

if rp.WINDOWS:
    import roompeq_windows as windows
else:
    import fcntl
    import termios
    import tty

PRESETS = {  # tilt [dB per octave], bass shelf [dB], treble shelf [dB]
    "Flat": (0.0, 0.0, 0.0),
    "Gentle slope": (-0.5, 0.0, 0.0),
    "Steep slope": (-1.0, 0.0, 0.0),
    "Warm bass": (-0.5, 4.0, 0.0),
    "Soft treble": (-0.5, 0.0, -3.0),
    "Warm and soft": (-0.5, 4.0, -3.0),
}
ROWS = [  # field, label, step, lowest, highest, unit
    ("tilt", "Slope", 0.1, -2, 1, "dB/octave"),
    ("bass", "Bass shelf (120 Hz)", 0.5, -6, 12, "dB"),
    ("treble", "Treble shelf (4 kHz)", 0.5, -12, 6, "dB"),
    ("listening", "Listening level", 5, 40, 80, "phon"),
    ("max_boost", "Largest boost", 0.5, 0, 6, "dB"),
    ("f_high", "Upper limit", 1.12246, 300, 20000, "Hz"),
    ("filters", "Filters per channel", 1, 1, rp.SLOTS, ""),
    ("erb", "Ear-like smoothing", None, None, None, ""),
]
TRIALS = 12
POSITIONS = 5
KEYS = [("Space", "EQ on/off"), ("L", "loudness match"), ("Tab", "channel"),
        ("\u2190\u2192\u2191\u2193", "settings"), ("R", "reset"), ("S", "save"), ("B", "blind test"),
        ("A", "room acoustics"),
        ("V", "before/after test"), ("M", "measure again, no EQ"), ("Q", "quit")]
BLIND_KEYS = [("1", "it is ON"), ("2", "it is OFF"), ("A", "compare with ON"),
              ("B", "compare with OFF"), ("Space", "A/B"), ("X", "back to the unknown one"),
              ("Q", "stop the test")]


def adjust(settings, row, direction):
    """Settings after one key press to the left (-1) or to the right (+1)."""
    if row == 0:
        names = list(PRESETS)
        name = preset_of(settings)
        i = (names.index(name) + direction) % len(names) if name in names else 0
        return replace(settings, **dict(zip(("tilt", "bass", "treble"), PRESETS[names[i]])))
    field, _, step, low, high, _ = ROWS[row - 1]
    value = getattr(settings, field)
    if field == "erb":
        return replace(settings, erb=not value)
    if field == "f_high":  # steps of one sixth of an octave
        value = float(round(value * step**direction, -1))
    else:
        value = round(value + direction * step, 1)
    return replace(settings, **{field: type(getattr(settings, field))(min(max(value, low), high))})


def preset_of(settings):
    current = (settings.tilt, settings.bass, settings.treble)
    return next((name for name, values in PRESETS.items() if values == current), "Custom")


def chance(correct, trials):
    """Probability of at least this many correct answers by guessing."""
    return sum(comb(trials, k) for k in range(correct, trials + 1)) / 2**trials


def braille(curves, width, height, low, high):
    """Draw curves in dB. Returns {(row, column): (character, curve index)}; later curves on top."""
    bits = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))
    cells = {}
    x = np.linspace(np.log(20), np.log(20000), width * 2)
    for index, curve in enumerate(curves):
        y = np.interp(x, np.log(rp.FREQS), curve)
        dots = np.round((high - y) / (high - low) * (height * 4 - 1)).astype(int)
        own, previous = {}, dots[0]
        for column, dot in enumerate(dots):
            # Connect neighbors, so that a steep part has no gaps.
            for d in range(min(previous, dot), max(previous, dot) + 1):
                if 0 <= d < height * 4:
                    cell = (d // 4, column // 2)
                    own[cell] = own.get(cell, 0) | bits[d % 4][column % 2]
            previous = dot
        cells |= {cell: (chr(0x2800 + mask), index) for cell, mask in own.items()}
    return cells


class Terminal:
    """What the terminal can do. The answers come before curses starts."""
    dark, images, background = True, "", "#000000"  # images: "", "kitty" or "sixel"
    cell = None  # width and height of a character in pixels, if the terminal tells it

    @classmethod
    def ask(cls):
        """Ask for the background color, the cell size and image support (Kitty or Sixel)."""
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return
        # All terminals answer the last question, so the wait ends early.
        question = (b"\x1b]11;?\x1b\\\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\"
                    + b"\x1b[16t" * rp.WINDOWS + b"\x1b[c")
        answer = cls.answer(question, rb"\x1b\[\?([\d;]*)c")
        attributes = re.search(rb"\x1b\[\?([\d;]*)c", answer)
        if b"i=31;OK" in answer:
            cls.images = "kitty"
        elif rp.WINDOWS and attributes and b"4" in attributes[1].split(b";")[1:]:
            cls.images = "sixel"
        if size := re.search(rb"\x1b\[6;(\d+);(\d+)t", answer):
            cls.cell = int(size[2]), int(size[1])
        if color := re.search(rb"rgb:(\w\w)\w*/(\w\w)\w*/(\w\w)", answer):
            rgb = [int(c, 16) for c in color.groups()]
            cls.background = "#%02x%02x%02x" % tuple(rgb)
            cls.dark = np.dot(rgb, (0.299, 0.587, 0.114)) < 128

    @staticmethod
    def answer(question, last):
        """What the terminal answers, up to the pattern `last`."""
        if rp.WINDOWS:
            return windows.ask_terminal(question, last)
        fd, answer = sys.stdin.fileno(), b""
        before = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            os.write(sys.stdout.fileno(), question)
            while not re.search(last, answer) and select.select([fd], [], [], 0.5)[0]:
                answer += os.read(fd, 1024)
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, before)
        return answer


# Validated for color vision deficiency on a dark and on a light background.
DARK = {"measured": "#9c9c9c", "eq": "#338ced", "target": "#e76624", "verified": "#00a888",
        "ink": "#efefef", "muted": "#9c9c9c", "grid": "#303030"}
LIGHT = {"measured": "#8a8a8a", "eq": "#257de0", "target": "#f47230", "verified": "#00b894",
         "ink": "#191919", "muted": "#666666", "grid": "#e7e7e7"}
# The same roles for text, as numbers of the 256-color palette: dark, light, 8 colors.
TEXT = {"measured": (247, 244, 7), "eq": (75, 26, 4), "target": (208, 166, 3),
        "verified": (43, 36, 6), "dim": (244, 243, 7), "good": (41, 28, 2),
        "warning": (214, 172, 3), "bad": (203, 160, 1), "track": (239, 251, 7)}
STYLE = {}


def set_up(screen):
    curses.curs_set(0)
    curses.use_default_colors()
    column = 2 if curses.COLORS < 256 else 0 if Terminal.dark else 1
    for i, (name, colors) in enumerate(TEXT.items(), 1):
        curses.init_pair(i, colors[column], -1)
        STYLE[name] = curses.color_pair(i)
    curses.init_pair(20, -1, (236, 254, -1)[column])
    STYLE["selected"] = curses.color_pair(20) | (curses.A_REVERSE if column == 2 else 0)
    screen.timeout(100)


def put(screen, y, x, text, style=0):
    """Write text and cut it at the edge of the window. Returns the next column."""
    height, width = screen.getmaxyx()
    if 0 <= y < height and x < width:
        # The last cell of a terminal cannot be written without a scroll.
        screen.addnstr(y, x, text, width - x - (y == height - 1), style)
    return x + len(text)


def put_keys(screen, y, x, keys):
    """Key names in color, each with its action. Continues on the next line if necessary."""
    left, width = x, screen.getmaxyx()[1]
    for key, action in keys:
        if x + len(key) + len(action) + 2 > width:
            y, x = y + 1, left
        x = put(screen, y, x, key, STYLE["eq"] | curses.A_BOLD)
        x = put(screen, y, x + 1, action, STYLE["dim"]) + 3


def sixel(png):
    """An image in the Sixel format, which has rows of six pixels and up to 256 colors."""
    from PIL import Image  # a dependency of Matplotlib
    image = Image.open(io.BytesIO(png)).convert("RGB").quantize(64, dither=Image.Dither.NONE)
    pixels = np.asarray(image)
    pixels = pixels[:len(pixels) // 6 * 6]  # a part of a row could scroll the window
    colors = np.reshape(image.getpalette(), (-1, 3))
    out = [b'\x1bP0;0q"1;1;%d;%d' % pixels.shape[::-1]]
    out += [b"#%d;2;%d;%d;%d" % (i, *np.round(colors[i] / 2.55)) for i in np.unique(pixels)]
    for top in range(0, len(pixels), 6):
        band = pixels[top:top + 6]
        lines = []
        for color in np.unique(band):
            codes = 63 + (1 << np.arange(6)) @ (band == color)
            starts = np.flatnonzero(np.diff(codes, prepend=-1))
            lengths = np.diff(starts, append=len(codes))
            lines.append(b"#%d" % color + b"".join(
                b"!%d%c" % (n, code) if n > 3 else b"%c" % code * n
                for n, code in zip(lengths.tolist(), codes[starts].tolist())))
        out.append(b"$".join(lines) + b"-" * (top + 6 < len(pixels)))
    return b"".join(out) + b"\x1b\\"


class Picture:
    """An image in the terminal. It is sent again only if its content changes."""

    def __init__(self):
        self.shown = None

    @staticmethod
    def cell():
        """Width and height of a character cell in pixels."""
        if rp.WINDOWS:
            return Terminal.cell or (10, 20)
        rows, columns, x, y = struct.unpack(
            "HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, bytes(8)))
        return (x / columns, y / rows) if x and y else (10, 20)

    def show(self, y, x, columns, rows, content, make):
        """Show make(width, height) at a cell. `content` identifies what it shows."""
        place = (y, x, columns, rows, self.cell(), content)
        if place == self.shown:
            return
        width, height = self.cell()
        png = make(round(columns * width), round(rows * height), height)
        if Terminal.images == "sixel":
            self.send(b"\x1b7\x1b[%d;%dH%s\x1b8" % (y + 1, x + 1, sixel(png)))
            self.shown = place
            return
        data = base64.b64encode(png)
        parts = [data[i:i + 4096] for i in range(0, len(data), 4096)]
        out = b"\x1b7\x1b[%d;%dH" % (y + 1, x + 1)
        for i, part in enumerate(parts):
            head = b"a=T,f=100,i=7,p=1,C=1,q=2,c=%d,r=%d," % (columns, rows) if i == 0 else b""
            out += b"\x1b_G%sm=%d;%s\x1b\\" % (head, i < len(parts) - 1, part)
        self.send(out + b"\x1b8")
        self.shown = place

    def hide(self):
        if self.shown:
            if Terminal.images == "sixel":  # erased characters also erase the image
                y, x, columns, rows, *_ = self.shown
                self.send(b"\x1b7" + b"".join(b"\x1b[%d;%dH\x1b[%dX" % (y + i + 1, x + 1, columns)
                                              for i in range(rows)) + b"\x1b8")
            else:
                self.send(b"\x1b_Ga=d,d=I,i=7,q=2\x1b\\")
            self.shown = None

    @staticmethod
    def send(data):
        sys.stdout.flush()
        if rp.WINDOWS:
            return windows.send(data)
        while data:  # a terminal may accept only a part
            data = data[os.write(sys.stdout.fileno(), data):]


def draw_png(panels, width, height, line):
    """Response plots as PNG. Each panel: title, curves (name, dB, role), filters, band."""
    from matplotlib.figure import Figure

    color = DARK if Terminal.dark else LIGHT
    size = line * 0.62 * 0.72  # text height in points at 100 dpi, close to the terminal font
    figure = Figure((width / 100, height / 100), dpi=100, facecolor=Terminal.background,
                    layout="constrained")
    figure.get_layout_engine().set(w_pad=0.02, h_pad=0.02, hspace=0.02, wspace=0.02)
    filters = any(panel[2] for panel in panels)
    axes = figure.subplots(1 + filters, len(panels), sharex=True, sharey="row", squeeze=False,
                           height_ratios=(3, 1) if filters else None)
    for column, (title, curves, channel, band) in enumerate(panels):
        top = axes[0][column]
        for name, level, role in curves:
            emphasis = role in ("eq", "verified")
            top.semilogx(rp.FREQS, level, color=color[role], label=name, linewidth=2 if emphasis
                         else 1.4, linestyle="--" if role == "target" else "-",
                         zorder=3 if emphasis else 2, solid_joinstyle="round")
        top.set_ylim(-24, 16)
        top.set_yticks(range(-24, 17, 8))
        top.set_title(title, color=color["ink"], fontsize=size * 1.1, loc="left", fontweight="bold")
        legend = top.legend(loc="lower right", frameon=False, fontsize=size, ncols=2)
        for text in legend.get_texts():
            text.set_color(color["ink"])
        if filters:
            bottom = axes[1][column]
            for one in channel:
                bottom.fill_between(rp.FREQS, rp.peaking(*one[1:]), color=color["eq"], alpha=0.22,
                                    linewidth=0)
            bottom.semilogx(rp.FREQS, rp.response(channel), color=color["eq"], linewidth=2)
            bottom.set_ylim(-16, 6)
            bottom.set_yticks((-12, -6, 0, 6))
            axes[1][0].set_ylabel("Filters [dB]", color=color["muted"], fontsize=size)
        if band is not None:  # shade the frequencies without correction
            for ax in axes[:, column]:
                ax.axvspan(20, band[0], color=color["muted"], alpha=0.10, linewidth=0)
                ax.axvspan(band[1], 20000, color=color["muted"], alpha=0.10, linewidth=0)
        axes[-1][column].set_xticks(
            [20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000],
            ["20", "50", "100", "200", "500", "1k", "2k", "5k", "10k", "20k"])
        axes[-1][column].set_xlabel("Frequency [Hz]", color=color["muted"], fontsize=size)
    axes[0][0].set_ylabel("Level [dB]", color=color["muted"], fontsize=size)
    for ax in axes.flat:
        ax.set_facecolor(Terminal.background)
        ax.set_xlim(20, 20000)
        ax.minorticks_on()
        ax.tick_params(which="both", colors=color["muted"], labelsize=size, length=0)
        ax.grid(which="major", color=color["grid"], linewidth=0.8)
        ax.axhline(0, color=color["muted"], linewidth=0.8, alpha=0.6)
        for side in ax.spines.values():
            side.set_color(color["grid"])
    out = io.BytesIO()
    figure.savefig(out, format="png", facecolor=figure.get_facecolor())
    return out.getvalue()


def acoustics_png(result, width, height, line):
    """Decay curves, decay time per octave, and early reflections as PNG."""
    from matplotlib import colormaps
    from matplotlib.figure import Figure

    color = DARK if Terminal.dark else LIGHT
    size = line * 0.62 * 0.72
    figure = Figure((width / 100, height / 100), dpi=100, facecolor=Terminal.background,
                    layout="constrained")
    decay, times, early = figure.subplots(1, 3)
    # Octaves have an order, so they get one hue from dark to light.
    shades = colormaps["Blues"](np.linspace(0.35, 0.95, len(room.BANDS))[::1 if Terminal.dark else -1])
    names = [f"{b // 1000}k" if b >= 1000 else str(b) for b in room.BANDS]
    for curve, shade, name in zip(result["curves"], shades[::-1], names):
        step = rp.RATE // 1000
        decay.plot(np.arange(len(curve))[::step] / rp.RATE * 1000, curve[::step], color=shade,
                   linewidth=1.8, label=name)
    longest = np.nanmax([*result["T20"], *result["EDT"], 0.2])
    decay.set(xlim=(0, 1000 * min(1.4, longest)), ylim=(-60, 2), xlabel="Time [ms]",
              ylabel="Energy decay [dB]")
    x = np.arange(len(names))
    times.axhspan(0.2, 0.4, color=color["muted"], alpha=0.15, linewidth=0,
                  label="EBU Tech 3276 range")
    for name, role, mark in (("T30", "eq", "o"), ("T20", "target", "s"), ("EDT", "verified", "^")):
        times.plot(x, result[name], mark + "-", color=color[role], linewidth=1.8, markersize=7,
                   label=name)
    times.set_xticks(x, names)
    times.set(xlabel="Octave band [Hz]", ylabel="Decay time [s]",
              ylim=(0, 1.25 * max(0.45, longest)))
    for curve, peaks, name, role in zip(result["etc"], result["reflections"], rp.CHANNELS,
                                        ("eq", "target")):
        part = curve[:rp.RATE // 40]
        early.plot(np.arange(len(part)) / rp.RATE * 1000, part, color=color[role], linewidth=1.4,
                   label=name.capitalize())
        early.plot([p[0] for p in peaks], [p[1] for p in peaks], "o", color=color[role],
                   markersize=7, markeredgecolor=Terminal.background)
    early.set(xlim=(0, 25), ylim=(-50, 3), xlabel="Delay after the direct sound [ms]",
              ylabel="Level [dB]")
    for ax, title in ((decay, "Decay per octave, left"), (times, "Decay times"),
                      (early, "Early reflections, 1 to 8 kHz")):
        ax.set_title(title, color=color["ink"], fontsize=size * 1.1, loc="left", fontweight="bold")
        ax.set_facecolor(Terminal.background)
        ax.tick_params(which="both", colors=color["muted"], labelsize=size, length=0)
        ax.xaxis.label.set(color=color["muted"], fontsize=size)
        ax.yaxis.label.set(color=color["muted"], fontsize=size)
        ax.grid(color=color["grid"], linewidth=0.8)
        ax.set_axisbelow(True)
        for text in ax.legend(frameon=False, fontsize=size * 0.95, loc="upper right",
                              ncols=2).get_texts():
            text.set_color(color["ink"])
        for side in ax.spines.values():
            side.set_color(color["grid"])
    out = io.BytesIO()
    figure.savefig(out, format="png", facecolor=figure.get_facecolor())
    return out.getvalue()


def acoustics_screen(screen, impulses, name):
    """Statistics of the room. The arrow keys change its volume."""
    put(screen, 0, 1, "Calculating the room acoustics ...", STYLE["warning"])
    screen.refresh()
    result, volume, picture = room.analyse(impulses), 30, Picture()
    while True:
        screen.erase()
        height, width = screen.getmaxyx()
        x = put(screen, 0, 1, "Room acoustics", curses.A_BOLD | STYLE["eq"])
        put(screen, 0, x + 2, f"{name}, average of {len(impulses)} positions, without EQ", STYLE["dim"])
        lines = room.report(result, volume)
        for i, text in enumerate(lines):
            put(screen, 2 + i, 1, text, curses.A_BOLD if i == 0 else 0)
        keys = 3 + len(lines)
        put_keys(screen, keys, 1, [("\u2190\u2192", f"room volume ({volume} m3, your estimate)"),
                                   ("Q", "back")])
        screen.refresh()
        rows = height - keys - 2
        if Terminal.images and rows >= 8:
            picture.show(keys + 2, 1, width - 2, rows, "room", lambda *size: acoustics_png(result, *size))
        key = get_key(screen)
        if key in ("q", "a", "\n"):
            picture.hide()
            return
        volume = min(max(volume + 5 * ((key == "KEY_RIGHT") - (key == "KEY_LEFT")), 10), 500)


def draw_dots(screen, y, height, width, curves):
    """The plot with braille characters, for terminals without images."""
    low, high, left, columns = -24, 16, 8, width - 10
    x = left
    for name, _, role in curves:
        x = put(screen, y, x, f"\u2501 {name}", STYLE[role]) + 3
    for level in range(low, high + 1, 8):
        row = y + 1 + round((high - level) / (high - low) * (height - 3))
        put(screen, row, 1, f"{level:+3d} dB" if level else "  0 dB", STYLE["dim"])
        put(screen, row, left, "\u00b7" * columns, STYLE["track"])
    cells = braille([c[1] for c in curves], columns, height - 2, low, high)
    for (row, column), (character, index) in cells.items():
        put(screen, y + 1 + row, left + column, character, STYLE[curves[index][2]])
    for f, label in ((20, "20 Hz"), (50, "50"), (100, "100"), (200, "200"), (500, "500"),
                     (1000, "1k"), (2000, "2k"), (5000, "5k"), (10000, "10k")):
        put(screen, y + height - 1, left + round(np.log(f / 20) / np.log(1000) * (columns - 1)),
            label, STYLE["dim"])


def get_key(screen):
    try:
        key = screen.get_wch() if rp.WINDOWS else screen.getkey()
    except curses.error:  # no key, or a new window size
        return ""
    if rp.WINDOWS:
        # An input method for Chinese or Japanese can send full-width letters and spaces.
        key = (curses.keyname(key).decode() if isinstance(key, int)
               else unicodedata.normalize("NFKC", key))
        if key == "KEY_RESIZE":  # not automatic here
            curses.resize_term(0, 0)
            windows.send(b"\x1b[2J")  # curses does not know the parts of an old image
            screen.clear()
            return ""
        key = {"\r": "\n", "PADENTER": "\n"}.get(key, key)
    return key if key.startswith("KEY_") else key.lower()


def choose_microphone(screen):
    """Name of the chosen microphone, or an empty text."""
    found = [n for n in rp.nodes() if n.get("media.class") == "Audio/Source"
             and not n["node.name"].startswith("roompeq-")]
    row = 0
    while found:
        screen.erase()
        put(screen, 0, 1, "Which microphone?", curses.A_BOLD)
        for i, n in enumerate(found):
            put(screen, 2 + i, 1, f" {n.get('node.description', n['node.name'])} ",
                STYLE["selected"] | curses.A_BOLD if i == row else 0)
        put_keys(screen, 3 + len(found), 1, [("\u2191\u2193", "select"), ("Enter", "use"), ("Q", "cancel")])
        screen.refresh()
        key = get_key(screen)
        if key == "q":
            return ""
        if key == "\n":
            return found[row]["node.name"]
        row = (row + (key == "KEY_DOWN") - (key == "KEY_UP")) % len(found)
    return ""


class MeasureScreen:
    """Level meter, instructions and progress of a measurement."""

    def __init__(self, screen, session, positions):
        self.screen, self.session, self.positions = screen, session, positions
        self.checked, self.worker, self.busy = False, None, None
        self.next, self.problem, self.picture = 0, "", Picture()
        self.level_ok = False  # the last task was a level check without a problem
        self.name = next((n["node.description"] for n in rp.nodes() if "node.description" in n
                          and n["node.name"] == session.mic_name), session.mic_name)
        self.note = rp.engine_note(session.output)

    def start(self, task, position=None):
        def work():
            try:
                if position is None:
                    self.problem = "  ".join(self.session.check())
                    self.checked = self.level_ok = not self.problem
                else:
                    self.session.measure_position(position)
                    self.next = max(self.session.results) + 1
            except Exception as error:  # shown on the screen; finished positions remain
                self.problem = str(error)
        self.problem, self.busy, self.level_ok = "", task, False
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def run(self):
        """True if at least one position is measured and accepted."""
        try:
            while True:
                if self.worker and not self.worker.is_alive():
                    self.worker = self.busy = None
                self.draw()
                key = get_key(self.screen)
                done = len(self.session.results)
                if key == "q":
                    return False
                if self.worker:
                    continue
                if key == "\n" and self.next >= self.positions or key == "f" and done:
                    return True
                if key == "\n" and not self.checked:
                    self.start("check")
                elif key == "\n":
                    self.start("position", self.next)
                elif key == "c":
                    self.start("check")
                elif key == "u" and not self.checked:
                    self.checked, self.problem = True, ""
                elif key == "r" and done:
                    self.start("position", max(self.session.results))
        finally:
            self.picture.hide()
            self.session.cancel.set()
            if self.worker:
                self.worker.join()
            self.session.close()

    def instruction(self):
        """What to do now, and the keys for it."""
        done, cancel = len(self.session.results), ("Q", "cancel")
        if self.busy:
            return self.session.status, [cancel]
        if not self.checked:
            anyway = [("U", "use this level anyway")] if self.problem else []
            return ("Put the microphone at your head position. Pause the music.",
                    [("Enter", "check the level"), *anyway, cancel])
        if self.next >= self.positions:
            return "All positions are measured.", [
                ("Enter", "use the result"), ("R", "repeat the last position"), ("Q", "discard")]
        text = (f"Move the microphone to position {self.next + 1}, within 20 cm of the first."
                if done else "Position 1 is your head position. Leave the microphone there.")
        if self.level_ok:
            text = f"\u2713 Level OK. {text}"
        keys = [("Enter", f"measure position {self.next + 1}")]
        if done:
            keys += [("R", f"repeat position {max(self.session.results) + 1}"),
                     ("F", f"finish with {done}")]
        return text, [*keys, ("C", "check level"), cancel]

    def draw(self):
        screen, session = self.screen, self.session
        screen.erase()
        height, width = screen.getmaxyx()
        title = ("Before and after test: each position without and with the EQ"
                 if len(session.states) > 1 else
                 f"New measurement {'with' if session.states[0][1] else 'without'} EQ")
        x = put(screen, 0, 1, title, curses.A_BOLD)
        put(screen, 0, x + 2, self.name, STYLE["dim"])
        self.draw_meter(2, width)
        text, keys = self.instruction()
        put(screen, 4, 1, self.note, STYLE["warning"])
        put(screen, 5, 1, "\u25b6 " + text, curses.A_BOLD | STYLE[
            "warning" if self.busy else "good" if self.level_ok else "eq"])
        put(screen, 6, 3, self.problem, curses.A_BOLD | STYLE["bad"])
        put_keys(screen, 7, 3, keys)
        columns = [(s, c) for s in range(len(session.states)) for c in range(2)]
        for i, (s, c) in enumerate(columns):
            put(screen, 10, 16 + 21 * i, f"{rp.CHANNELS[c]}, EQ "
                f"{'on' if session.states[s][1] else 'off'}", STYLE["dim"])
        put(screen, 11, 3, "Level check", STYLE["dim"])
        for c in range(2):
            put(screen, 11, 16 + 21 * c, session.notes.get(("check", c), ""), STYLE["dim"])
        for p in range(self.positions):
            finished = p in session.results
            now = p == self.next
            put(screen, 12 + p, 1, "\u2713" if finished else "\u25b6" if now else " ",
                STYLE["good" if finished else "eq"] | curses.A_BOLD)
            put(screen, 12 + p, 3, f"Position {p + 1}", curses.A_BOLD if now else 0)
            for i, (s, c) in enumerate(columns):
                note = session.notes.get((p, s, c))
                put(screen, 12 + p, 16 + 21 * i, note or "\u00b7", 0 if note else STYLE["track"])
        screen.refresh()
        self.draw_result(13 + self.positions, height, width)

    def draw_result(self, top, height, width):
        """Average of the finished positions."""
        results, session = dict(self.session.results), self.session
        rows = height - top
        if not (results and Terminal.images and rows >= 8):
            return
        mid = (rp.FREQS > 300) & (rp.FREQS < 3000)
        panels = []
        for c, name in enumerate(rp.CHANNELS):
            curves = []
            for s, (_, eq_active, _) in enumerate(session.states):
                level = 10 * np.log10(np.mean([r[0][s, c] for r in results.values()], axis=0))
                level = rp.auditory_smooth(level - session.calibration)
                curves.append((f"EQ {'on' if eq_active else 'off'}", level - np.median(level[mid]),
                               "verified" if eq_active else "measured"))
            panels.append((f"{name.capitalize()}, average of {len(results)}", curves, None, None))
        self.picture.show(top, 1, width - 2, rows, tuple(id(r) for r in results.values()),
                          lambda *size: draw_png(panels, *size))

    def draw_meter(self, y, width):
        """Bar from -70 to 0 dBFS with the highest level of the last 2 s."""
        screen, columns = self.screen, max(10, min(80, width - 34))
        now, hold = self.session.mic.level(), self.session.mic.level(2)

        def place(level):
            return float(np.clip((level + 70) / 70, 0, 1) * columns)

        put(screen, y, 1, "Microphone")
        for x in range(columns):
            level = -70 + 70 * x / columns
            style = STYLE["bad" if level > -6 else "warning" if level > -18 else "good"]
            eighths = int(np.clip((place(now) - x) * 8, 0, 8))
            if eighths:
                put(screen, y, 13 + x, " \u258f\u258e\u258d\u258c\u258b\u258a\u2589\u2588"[eighths], style)
            elif x == int(place(hold)):
                put(screen, y, 13 + x, "\u2502", style | curses.A_BOLD)
            else:
                put(screen, y, 13 + x, "\u2500", STYLE["track"])
        clipped = hold > -0.2
        shown = "no signal" if hold < -110 else f"{hold:4.0f} dBFS peak"
        put(screen, y, 15 + columns, "CLIPPED" if clipped else shown,
            curses.A_BOLD | STYLE["bad" if clipped else "dim"])
        for level in (-60, -40, -20, -10):
            put(screen, y + 1, 12 + int(place(level)), f"{level}", STYLE["dim"])


def measure_command(args, pair):
    """The commands measure and verify: the measurement screen without the rest."""
    output = rp.find_node(args.output, "Audio/Sink")
    mic = rp.find_node(args.mic, "Audio/Source") if args.mic else ""

    def show(screen):
        set_up(screen)
        name = mic or choose_microphone(screen)
        if not name:
            return None
        session = rp.Session(output, name, args.file, args.cal, args.seconds, args.level,
                             pair, not pair and args.bypass)
        if rp.WINDOWS:
            windows.on_close(lambda: session.running
                             and rp.set_controls(session.output, session.running))
        return MeasureScreen(screen, session, args.positions).run() and session

    Terminal.ask()
    try:
        session = curses.wrapper(show)
    except rp.MeasureError as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        session = None
    if not session:
        sys.exit("No measurement.")
    paths = [path for path, *_ in session.states]
    print("\n".join(f"Saved {path}" for path in paths))
    return paths


class App:
    def __init__(self, args):
        self.file, self.mic = args.file, args.mic
        self.data = rp.load_measurement(args.file)
        self.output = str(self.data["output"])
        self.store = rp.CONFIG / "roompeq" / f"{rp.eq_name(self.output)}.json"
        self.settings = rp.Settings()
        if self.store.exists():
            self.settings = rp.Settings(**json.loads(self.store.read_text()))
        if args.target:
            self.settings.target = str(Path(args.target).resolve())
        self.settings.shape()  # stop here if the target file is not usable
        self.on, self.matched, self.saved = True, True, False
        self.row, self.channel = 0, 0
        self.design = self.designed = None  # result, and the settings it belongs to
        self.worker = self.failure = None
        self.verified = None                # responses measured without and with the EQ
        self.blind = None
        self.message, self.picture = "", Picture()
        self.impulses = self.data.get("impulses")  # older files have none

    # --- Running EQ

    def start_eq(self):
        """Make sure that a live EQ runs, without a change of the sound."""
        rp.require_engine(self.output)
        self.message = rp.engine_note(self.output)
        _, left, right = rp.eq_files(self.output)
        self.was_installed = left.exists() and right.exists()
        filters, preamp = ([], []), 0.0
        if self.was_installed:
            (a, preamp_a), (b, preamp_b) = rp.read_filters(left), rp.read_filters(right)
            filters, preamp = (a, b), min(preamp_a, preamp_b)
            if any(kind != "PK" for channel in filters for kind, *_ in channel):
                sys.exit("The installed EQ has shelf filters, which cannot change while music "
                         "plays. Remove it first: roompeq remove")
        self.original = (rp.filter_controls(filters)
                         | rp.path_controls(wet=rp.db(preamp), dry=0))
        if not rp.live_controls(self.output):
            rp.install_filters(self.output, filters, preamp)
            rp.restart_service()
            deadline = time.time() + 8
            while not rp.live_controls(self.output):
                if time.time() > deadline:
                    sys.exit("The EQ did not start. See: journalctl --user -u filter-chain")
                time.sleep(0.2)

    def stop_eq(self):
        """Leave the saved EQ on, or no EQ if there was none."""
        if self.was_installed:
            rp.set_controls(self.output, self.original)
        else:
            rp.remove(Namespace(output=rp.eq_name(self.output)))

    def gains(self, on):
        if on:
            return rp.path_controls(wet=rp.db(self.design.preamp), dry=0)
        return rp.path_controls(wet=0, dry=rp.db(self.design.match if self.matched else 0))

    def switch(self, on):
        rp.set_controls(self.output, self.gains(on))

    def save(self):
        rp.install_filters(self.output, self.design.filters, self.design.preamp)
        self.store.write_text(json.dumps(asdict(self.designed)))
        self.original = rp.filter_controls(self.design.filters) | self.gains(True)
        self.was_installed = self.saved = True
        self.message = "Saved. The EQ also starts at the next login."

    # --- Design in the background

    def update_design(self):
        if self.worker and not self.worker.is_alive():
            self.worker = None
            if self.failure:
                self.message, self.failure = str(self.failure), None
            else:
                rp.set_controls(self.output,
                                rp.filter_controls(self.design.filters) | self.gains(self.on))
        if self.worker is None and self.designed != self.settings and not self.blind:
            self.designed, self.saved, self.verified = replace(self.settings), False, None
            self.worker = threading.Thread(target=self.compute, daemon=True)
            self.worker.start()

    def compute(self):
        try:
            import matplotlib.figure  # noqa: F401  (slow, so not in the thread of the screen)
            self.design = rp.design(self.data, self.designed)
        except (SystemExit, Exception) as error:
            self.failure = error

    # --- Measurement

    def measure(self, pair):
        """A new measurement without EQ, or a before and after test of the current EQ."""
        name = time.strftime("test-%Y%m%d-%H%M%S" if pair else "roompeq-%Y%m%d-%H%M%S")
        path = str(Path(self.file).with_name(f"{name}.npz"))
        try:
            mic = (rp.find_node(self.mic, "Audio/Source") if self.mic
                   else str(self.data.get("mic", "")) or choose_microphone(self.screen))
            session = mic and rp.Session(self.output, mic, path, str(self.data.get("cal", "")),
                                         pair=pair, bypass=not pair)
        except (SystemExit, rp.MeasureError) as error:
            self.message = str(error)
            return
        if not mic:
            return
        self.mic = mic
        self.picture.hide()
        if not MeasureScreen(self.screen, session, POSITIONS).run():
            self.message = "No measurement."
        elif pair:
            self.impulses = np.load(session.states[0][0])["impulses"]
            self.verified = [rp.auditory_smooth(x) if self.designed.erb else x
                             for path, *_ in session.states for x in np.load(path)["level"]]
        else:
            self.data, self.file, self.designed = rp.load_measurement(path), path, None
            self.impulses = self.data["impulses"]

    # --- Keys

    def key(self, key):
        self.message = ""
        if not key.isascii():
            self.message = "An input method catches the keys. Switch it to English, often with Shift."
            return True
        if self.blind:
            return self.blind_key(key)
        ready = self.design is not None and self.worker is None
        if key == "q":
            return False
        if key == "KEY_UP":
            self.row = (self.row - 1) % (len(ROWS) + 1)
        elif key == "KEY_DOWN":
            self.row = (self.row + 1) % (len(ROWS) + 1)
        elif key in ("KEY_LEFT", "KEY_RIGHT"):
            self.settings = adjust(self.settings, self.row, 1 if key == "KEY_RIGHT" else -1)
        elif key == "\t":
            self.channel = 1 - self.channel
        elif key == "a":
            if self.impulses is None:
                self.message = "This file has no impulse responses. Press V or M to measure them."
            else:
                self.picture.hide()
                acoustics_screen(self.screen, self.impulses, Path(self.file).name)
        elif key == "r":
            self.settings = rp.Settings(target=self.settings.target)
        elif key in (" ", "l", "s", "b", "m", "v") and not ready:
            self.message = "Wait for the filter search."
        elif key == " ":
            self.on = not self.on
            self.switch(self.on)
        elif key == "l":
            self.matched = not self.matched
            self.switch(self.on)
        elif key == "s":
            self.save()
        elif key == "b":
            self.matched = True
            self.blind = {"trial": 0, "correct": 0}
            self.next_trial()
        elif key == "m":
            self.measure(pair=False)
        elif key == "v":
            self.on = True
            self.switch(True)
            self.measure(pair=True)
        return True

    def next_trial(self):
        """Play the EQ or no EQ at random. The listener must say which one it is."""
        self.blind |= {"trial": self.blind["trial"] + 1, "x": random.random() < 0.5, "heard": "X"}
        self.switch(self.blind["x"])

    def blind_key(self, key):
        test = self.blind
        if key == " ":
            key = "b" if test["heard"] == "A" else "a"
        if key in ("a", "b", "x"):
            test["heard"] = key.upper()
            self.switch({"a": True, "b": False, "x": test["x"]}[key])
        elif key in ("1", "2"):
            test["correct"] += (key == "1") == test["x"]
            if test["trial"] == TRIALS:
                p, swapped = (chance(n, TRIALS) for n in (test["correct"], TRIALS - test["correct"]))
                verdict = "audible difference" if p < 0.05 else "no audible difference shown"
                if swapped < 0.05:
                    p, verdict = swapped, "audible difference, but ON and OFF mixed up"
                self.message = (f"{test['correct']} of {TRIALS} correct: {verdict} "
                                f"(probability by guessing {p:.3f})")
                self.blind = None
                self.switch(self.on)
            else:
                self.next_trial()
        elif key == "q":
            self.blind, self.message = None, "The blind test stopped. No result."
            self.switch(self.on)
        return True

    # --- Screen

    def text(self, y, x, text, style=0):
        return put(self.screen, y, x, text, style)

    def draw(self):
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        below = len(ROWS) + 6
        if width < 84 or height < below + 9:
            self.picture.hide()
            self.text(0, 0, f"The terminal is too small. It needs 84 x {below + 9}.")
            return self.screen.refresh()
        self.draw_header(width)
        panels = self.panels(width) if self.design else []
        rows = height - below - 1
        if not panels:
            self.text(3, 2, "Searching for filters ...", STYLE["warning"])
        elif not Terminal.images:
            draw_dots(self.screen, 1, rows, width, panels[0][1])
        top = height - below + 1
        self.draw_settings(top)
        self.draw_status(top, 63)
        self.text(height - 4, 1, self.message, curses.A_BOLD | STYLE["warning"])
        put_keys(self.screen, height - 2, 1, BLIND_KEYS if self.blind else KEYS)
        self.screen.refresh()
        if panels and Terminal.images:
            content = (id(self.design), len(panels), self.channel, id(self.verified))
            self.picture.show(1, 1, width - 2, rows, content, lambda *size: draw_png(panels, *size))

    def draw_header(self, width):
        x = self.text(0, 1, "roompeq", curses.A_BOLD | STYLE["eq"])
        x = self.text(0, x + 2, Path(self.file).name, STYLE["dim"])
        if width < 130 and not self.blind:
            self.text(0, x + 2, f"{rp.CHANNELS[self.channel]} channel (Tab)", STYLE["dim"])
        if self.blind:
            heard = {"A": "A, EQ ON", "B": "B, EQ OFF", "X": "ON or OFF?"}[self.blind["heard"]]
            state, style = f" BLIND TEST: {heard} ", STYLE["warning"]
        elif self.on:
            state, style = " \u25cf EQ ON ", STYLE["good"]
        else:
            state, style = " \u25cb EQ OFF ", STYLE["bad"]
        self.text(0, width - len(state) - 1, state, style | curses.A_REVERSE | curses.A_BOLD)

    def panels(self, width):
        """Both channels in a wide window, otherwise the selected one."""
        result, mid = self.design, (rp.FREQS > 300) & (rp.FREQS < 3000)
        panels = []
        for c in (0, 1) if width >= 130 and Terminal.images else (self.channel,):
            zero = np.median(result.targets[c][mid])
            curves = [("Measured", result.levels[c] - zero, "measured"),
                      ("Target", result.targets[c] - zero, "target"),
                      ("With EQ, predicted", result.predicted(c) - zero, "eq")]
            if self.verified:
                curves.append(("With EQ, measured",
                               self.aligned(self.verified[2 + c], c) - zero, "verified"))
            panels.append((rp.CHANNELS[c].capitalize(), curves, result.filters[c],
                           rp.FREQS[result.bands[c]][[0, -1]]))
        return panels

    def aligned(self, level, c):
        """Shift a measured curve to the level of the target."""
        mid = (rp.FREQS > 300) & (rp.FREQS < 3000)
        return level + np.median((self.design.targets[c] - level)[mid])

    def draw_settings(self, top):
        s = self.settings
        lines = [("Target", preset_of(s), None)]
        for field, label, step, low, high, unit in ROWS:
            value = getattr(s, field)
            place = None
            if field == "tilt" and s.target:
                shown = f"file {Path(s.target).name}"
            elif field == "erb":
                shown = "on" if value else "off"
            else:
                shown = f"{value:g} {unit}"
                if field == "listening" and value == rp.REFERENCE_PHON:
                    shown += ", off"
                place = (np.log(value / low) / np.log(high / low) if field == "f_high"
                         else (value - low) / (high - low))
            lines.append((label, shown, place))
        for i, (label, shown, place) in enumerate(lines):
            selected = i == self.row and not self.blind
            back = STYLE["selected"] if selected else 0
            self.text(top + i, 1, " " * 60, back)
            self.text(top + i, 1, "\u25b8" if selected else " ", back | curses.A_BOLD)
            self.text(top + i, 3, label, back | (curses.A_BOLD if selected else 0))
            if place is not None:
                knob = round(place * 15)
                self.text(top + i, 25, "\u2501" * knob, STYLE["eq"])
                self.text(top + i, 25 + knob, "\u25cf", STYLE["eq"] | curses.A_BOLD)
                self.text(top + i, 26 + knob, "\u2500" * (15 - knob), STYLE["track"])
                self.text(top + i, 43, shown, back)
            else:
                self.text(top + i, 25, f"\u2039 {shown} \u203a" if selected else f"  {shown}",
                          back | curses.A_BOLD)

    def draw_status(self, top, x):
        if self.design is None:
            return
        if self.blind:
            self.text(top, x, f"Trial {self.blind['trial']} of {TRIALS}", curses.A_BOLD)
            self.text(top + 2, x, "Is the EQ", curses.A_BOLD)
            self.text(top + 3, x, "1 ON or 2 OFF?", curses.A_BOLD)
            self.text(top + 5, x, "Repeats are normal.", STYLE["dim"])
            return
        result = self.design
        self.text(top, x, f"RMS error, {'measured' if self.verified else 'predicted'}", STYLE["dim"])
        for c, name in enumerate(rp.CHANNELS):
            before, after = result.errors(c)
            if self.verified:
                before, after = (np.sqrt(np.mean((self.aligned(self.verified[i], c)
                                                  - result.targets[c])[result.bands[c]] ** 2))
                                 for i in (c, 2 + c))
            end = self.text(top + 1 + c, x, f"{name:<6}{before:4.1f} \u2192 ")
            self.text(top + 1 + c, end, f"{after:.1f} dB",
                      curses.A_BOLD | STYLE["good" if after < before else "bad"])
        self.text(top + 4, x, f"Preamp {result.preamp:.1f} dB", STYLE["dim"])
        self.text(top + 5, x, f"No EQ at {result.match if self.matched else 0:.1f} dB", STYLE["dim"])
        self.text(top + 6, x, "loudness matched" if self.matched else "NOT matched",
                  STYLE["dim" if self.matched else "bad"])
        state, style = (("Searching ...", "warning") if self.worker else
                        ("\u2713 Saved", "good") if self.saved else ("Not saved", "warning"))
        self.text(top + 8, x, state, curses.A_BOLD | STYLE[style])

    def loop(self, screen):
        self.screen = screen
        set_up(screen)
        running = True
        while running:
            self.update_design()
            self.draw()
            if key := get_key(screen):
                running = self.key(key)


def run(args):
    app = App(args)
    app.start_eq()
    Terminal.ask()

    def leave(*_):
        raise KeyboardInterrupt
    if rp.WINDOWS:
        windows.on_close(app.stop_eq)
    else:
        for closed in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(closed, leave)
    try:
        curses.wrapper(app.loop)
    except KeyboardInterrupt:
        pass
    finally:
        app.picture.hide()
        app.stop_eq()
    print("The saved EQ is on." if app.was_installed else "No EQ is installed.")
