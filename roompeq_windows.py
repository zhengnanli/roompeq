"""Windows: WASAPI in place of the PipeWire streams, Equalizer APO in place of the filter chain.

roompeq.py replaces its functions of the same names by the ones in this module.
"""

import ctypes
import json
import msvcrt
import os
import queue
import re
import sys
import threading
import time
import winreg
from ctypes import wintypes
from pathlib import Path

import numpy as np

from roompeq import (CHANNELS, CONFIG, RATE, SLOTS, MeasureError, eq_name, filter_controls,
                     path_controls, db, write_filters)

SETTLE = 0.5  # s, until Equalizer APO has loaded a changed file and faded to it


# --- Devices ----------------------------------------------------------------

THREAD = threading.local()


def active_devices(flow):
    """The active COM devices for playback (0) or recording (1)."""
    import comtypes
    from pycaw.utils import AudioUtilities
    if not hasattr(THREAD, "ready"):  # COM must be started once in each thread
        comtypes.CoInitialize()
        THREAD.ready = True
    found = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(flow, 1)
    return [found.Item(i) for i in range(found.GetCount())]


def interface(device, kind):
    """Another COM interface of a device."""
    import comtypes
    return device.Activate(kind._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(kind)


def nodes():
    """All active outputs and microphones, with the property names of PipeWire.

    Each input of an audio interface is a microphone of its own.
    """
    from pycaw.api.audioclient import IAudioClient
    from pycaw.utils import AudioUtilities
    found = []
    for flow, media_class in ((0, "Audio/Sink"), (1, "Audio/Source")):
        names = []
        for device in active_devices(flow):
            title = AudioUtilities.CreateDevice(device).FriendlyName
            form = interface(device, IAudioClient).GetMixFormat().contents
            channels, rate = form.nChannels, form.nSamplesPerSec
            place = names.count(title)  # Windows allows two devices of the same name
            names.append(title)
            name = f"{title} #{place + 1}" if place else title
            node = {"media.class": media_class, "node.name": name, "state": "",
                    "node.detail": f"{rate} Hz", "windows.title": title, "windows.place": place,
                    "windows.channels": channels, "windows.input": 0,
                    "windows.guid": device.GetId().rpartition(".")[2].lower()}
            if flow == 0:
                found.append(node)
                continue
            for i in range(channels):
                own = f"{name}, input {i + 1}" if channels > 1 else name
                found.append({**node, "node.name": own, "windows.input": i})
    return found


def node_of(name, media_class):
    return next((n for n in nodes() if n["node.name"] == name
                 and n["media.class"] == media_class), None)


def stream(name, media_class, make, raw=False, **options):
    """Open and start a shared WASAPI stream on one device. Returns the stream."""
    import sounddevice as sd
    node = node_of(name, media_class)
    side = "max_output_channels" if media_class == "Audio/Sink" else "max_input_channels"
    same = [i for i, d in enumerate(sd.query_devices()) if node and d[side]
            and sd.query_hostapis(d["hostapi"])["name"] == "Windows WASAPI"
            and d["name"] == node["windows.title"]]
    if not node or len(same) <= node["windows.place"]:
        raise MeasureError(f"{name} is not available. Connect it and start roompeq again.")
    settings = sd.WasapiSettings(auto_convert=True)  # the device may run at another rate
    if raw:
        settings._streaminfo.streamOption = sd._lib.eStreamOptionRaw
    opened = make(device=same[node["windows.place"]], samplerate=RATE, dtype="float32",
                  latency=0.2, extra_settings=settings, **options)
    try:
        opened.start()
    except sd.PortAudioError:
        opened.close()
        raise
    return opened


class Recorder:
    """Blocks of samples from one microphone."""

    def __init__(self, name, size):
        import sounddevice as sd
        node = node_of(name, "Audio/Source")
        if not node:
            raise MeasureError(f"{name} is not connected.")
        self.blocks = queue.SimpleQueue()

        def heard(data, frames, moment, status):
            self.blocks.put(data[:, node["windows.input"]].copy())

        # Raw: without the gain control and noise suppression of Windows and the driver.
        for raw in (True, False):
            try:
                self.stream = stream(name, "Audio/Source", sd.InputStream, raw, blocksize=size,
                                     channels=node["windows.channels"], callback=heard,
                                     finished_callback=lambda: self.blocks.put(None))
                return
            except sd.PortAudioError as error:
                problem = error
        raise MeasureError(f"The microphone does not open: {problem}")

    def read(self):
        """The next block, or None after the end."""
        return self.blocks.get()

    def close(self):
        self.stream.close()
        self.blocks.put(None)


class Player:
    """Plays samples with the axes time and channel on one output."""
    # Some outputs swallow the start of a sound, and the last buffer needs time to play.
    BEFORE, AFTER = RATE // 2, RATE // 2

    def __init__(self, output, stereo):
        import sounddevice as sd
        self.sound = np.pad(stereo, ((self.BEFORE, self.AFTER), (0, 0))).astype("float32")
        self.position = 0

        def feed(out, frames, moment, status):
            part = self.sound[self.position:self.position + frames]
            out[:len(part)] = part
            out[len(part):] = 0
            self.position += len(part)
            if self.position == len(self.sound):
                raise sd.CallbackStop

        try:
            # Not raw: a raw stream would not pass through Equalizer APO.
            self.stream = stream(output, "Audio/Sink", sd.OutputStream, channels=2, callback=feed)
        except sd.PortAudioError as error:
            raise MeasureError(f"The output does not play: {error}")

    def finished(self):
        return not self.stream.active

    def close(self):
        """Stop. True if everything was played."""
        self.stream.close()
        return self.position == len(self.sound)


def playing():
    """Names of the other applications that play sound now, on any output."""
    import psutil
    from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
    from pycaw.api.endpointvolume import IAudioMeterInformation
    meters = []
    for device in active_devices(0):
        sessions = interface(device, IAudioSessionManager2).GetSessionEnumerator()
        for i in range(sessions.GetCount()):
            session = sessions.GetSession(i).QueryInterface(IAudioSessionControl2)
            process = session.GetProcessId()
            if session.GetState() == 1 and process not in (0, os.getpid()):
                meters.append((process, session.QueryInterface(IAudioMeterInformation)))
    # Many programs keep a silent stream open, so only a level counts.
    loud = set()
    for _ in range(10 if meters else 0):
        loud |= {process for process, meter in meters if meter.GetPeakValue() > 1e-5}
        time.sleep(0.03)
    names = set()
    for process in loud:
        try:
            names.add(psutil.Process(process).name().removesuffix(".exe"))
        except psutil.Error:
            names.add(f"process {process}")
    return names


# --- Equalizer APO ----------------------------------------------------------

def registry(path, name=""):
    """A value below HKEY_LOCAL_MACHINE, or None."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def apo_folder():
    """The configuration folder of Equalizer APO, or None if it is not installed."""
    path = registry(r"SOFTWARE\EqualizerAPO", "ConfigPath")
    return Path(path) if path else None


def effects(guid, name):
    return registry(r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
                    rf"\{guid}\FxProperties", name)


def apo_enabled(guid):
    """True if the audio service loads Equalizer APO for the output."""
    for slot in (1, 2, 5, 6, 7, 13, 14, 15):  # effects of a stream, a mode and an endpoint
        value = effects(guid, f"{{d04e05a6-594b-4fb6-a80d-01af5eed7d1d}},{slot}")
        for effect in value if isinstance(value, list) else [value]:
            library = registry(rf"SOFTWARE\Classes\CLSID\{effect}\InprocServer32")
            if library and "equalizerapo" in str(library).lower():
                return True
    return False


def require_engine(output):
    """Stop with an instruction if Equalizer APO cannot filter the output."""
    if not (folder := apo_folder()):
        sys.exit("roompeq needs Equalizer APO to filter the sound of Windows. Install it from "
                 "https://sourceforge.net/projects/equalizerapo/, select your output in its "
                 "Device Selector, and restart Windows.")
    if not (node := node_of(output, "Audio/Sink")):
        sys.exit(f"{output} is not connected.")
    if not apo_enabled(node["windows.guid"]):
        sys.exit(f"Equalizer APO is not enabled for {output}. Select this output in "
                 f"{folder.parent / 'DeviceSelector.exe'}, and restart Windows.")
    if effects(node["windows.guid"], "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},5") == 1:
        sys.exit(f"The audio enhancements of {output} are off, and Equalizer APO is one of them. "
                 "Turn them on in Settings > System > Sound > the output > Audio enhancements.")


def engine_note(output):
    """A warning if Equalizer APO also has filters that are not from roompeq."""
    node = node_of(output, "Audio/Sink")
    if not (folder := apo_folder()) or not node or not apo_enabled(node["windows.guid"]):
        return ""
    try:
        lines = (folder / "config.txt").read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    others = [line.split(":")[0].strip() for line in lines if ":" in line
              and not line.lstrip("\ufeff ").startswith("#") and r"Include: roompeq" not in line]
    return (f"config.txt of Equalizer APO also changes the sound: {', '.join(others)}"
            if others else "")


def eq_files(output):
    """Live configuration, and the saved filters of both channels."""
    name = eq_name(output)
    live = (apo_folder() or CONFIG / "roompeq" / "no-equalizer-apo") / "roompeq" / f"{name}.txt"
    return (live, *(CONFIG / "roompeq" / f"{name}-{c}.txt" for c in CHANNELS))


def include_line(name):
    return rf"Include: roompeq\{name}.txt".encode()


def set_include(folder, name, wanted):
    """Add our line to config.txt or remove it. All other bytes stay as they are."""
    path, line, mark = folder / "config.txt", include_line(name), b"\xef\xbb\xbf"
    old = path.read_bytes() if path.exists() else b""
    kept = [x for x in old.removeprefix(mark).splitlines(keepends=True) if x.strip() != line]
    # The first line, because a Device or Channel command before it would apply to it.
    new = (mark if old.startswith(mark) else b"") + (line + b"\r\n" if wanted else b"") + b"".join(kept)
    if new != old:
        path.write_bytes(new)


def write_live(path, state):
    """Write the configuration that Equalizer APO loads. It notices the change by itself.

    The path without EQ has only its gain, so both paths need no restart.
    """
    controls = state["controls"]
    wet, dry = controls["left_mix:Gain 1"], controls["left_mix:Gain 2"]
    lines = [f"# Room EQ for {state['output']}. roompeq replaces this file.",
             "# state " + json.dumps(state),
             f"Device: {state['guid']}",
             "Channel: all",
             f"Preamp: {20 * np.log10(max(wet, dry, 1e-6)):.3f} dB"]
    for name, letter in zip(CHANNELS, "LR"):
        lines.append(f"Channel: {letter}")
        for i, kind in enumerate(state["kinds"][name], 1):
            f, gain, q = (controls[f"{name}_{i}:{x}"] for x in ("Freq", "Gain", "Q"))
            if wet and gain:
                lines.append(f"Filter: ON {kind} Fc {f:.1f} Hz Gain {gain:.2f} dB Q {q:.3f}")
    # The new file comes from the same folder: the audio service must be able to read it.
    part = path.with_suffix(".tmp")
    part.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for _ in range(50):
        try:
            return os.replace(part, path)
        except PermissionError:  # Equalizer APO reads the old file at this moment
            time.sleep(0.02)
    raise OSError(f"{path} cannot be replaced.")


def read_live(path):
    """The state in a live configuration, or None."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    found = re.search(r"^# state (.*)$", text, re.M)
    return json.loads(found[1]) if found else None


def live_controls(output):
    """Current values of all controls of the running EQ. Empty if it has none."""
    folder, path = apo_folder(), eq_files(output)[0]
    state = read_live(path) if folder else None
    if not state or include_line(path.stem) not in (folder / "config.txt").read_bytes():
        return {}
    # The same device on another USB port has a new GUID, and the EQ must follow it.
    node = node_of(output, "Audio/Sink")
    return {} if node and node["windows.guid"] != state["guid"] else state["controls"]


def is_installed(output):
    return bool(live_controls(output))


def set_controls(output, controls):
    """Change controls of the running EQ. The sound does not stop."""
    path = eq_files(output)[0]
    if not (state := read_live(path)):
        sys.exit("The EQ is not running.")
    state["controls"] |= controls
    write_live(path, state)


def install_filters(output, filters, preamp):
    require_engine(output)
    live, *texts = eq_files(output)
    for path, channel in zip(texts, filters):
        path.parent.mkdir(parents=True, exist_ok=True)
        write_filters(path, channel, preamp)
    kinds = {name: [kind for kind, *_ in channel] + ["PK"] * (SLOTS - len(channel))
             for name, channel in zip(CHANNELS, filters)}
    try:
        live.parent.mkdir(exist_ok=True)
        write_live(live, {"output": output, "kinds": kinds,
                          "guid": node_of(output, "Audio/Sink")["windows.guid"],
                          "controls": filter_controls(filters) | path_controls(db(preamp), 0)})
        set_include(live.parent.parent, live.stem, True)
    except PermissionError as error:
        sys.exit(f"No permission to write the configuration of Equalizer APO: {error.filename}")
    return live


def restart_service():
    """Equalizer APO needs no restart."""


def remove(args):
    folder = apo_folder()
    states = {p: read_live(p) or {} for p in (folder / "roompeq").glob("roompeq-*.txt")} if folder else {}
    matches = [p for p, state in states.items() if args.output == p.stem] or [
        p for p, state in states.items() if args.output.lower() in state.get("output", "").lower()]
    if len(matches) != 1:
        names = ", ".join(s.get("output", p.stem) for p, s in states.items()) or "none"
        sys.exit(f"'{args.output}' matches {len(matches)} installed EQs: {names}")
    path = matches[0]
    set_include(folder, path.stem, False)
    for old in (path, *(CONFIG / "roompeq" / f"{path.stem}{end}"
                        for end in ("-left.txt", "-right.txt", ".json"))):
        old.unlink(missing_ok=True)
    if not any(path.parent.iterdir()):
        path.parent.rmdir()
    print(f"Removed the EQ of {states[path].get('output', path.stem)}")


# --- Console ----------------------------------------------------------------

KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)
KERNEL.GetStdHandle.restype = wintypes.HANDLE
KERNEL.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
KERNEL.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
KERNEL.SetConsoleCtrlHandler.argtypes = [HANDLER, wintypes.BOOL]


def console_mode(handle, mode=None):
    """Current mode of a console handle. Sets a new one if given."""
    old = wintypes.DWORD()
    KERNEL.GetConsoleMode(handle, old)
    if mode is not None:
        KERNEL.SetConsoleMode(handle, mode)
    return old.value


def send(data):
    """Write escape sequences to the terminal."""
    # Not to the standard output: curses shows a screen buffer of its own.
    screen = os.open("CONOUT$", os.O_RDWR | os.O_BINARY)
    try:
        handle = msvcrt.get_osfhandle(screen)
        before = console_mode(handle, 7)  # interpret escape sequences
        while data:
            data = data[os.write(screen, data[:16384]):]
        console_mode(handle, before)
    finally:
        os.close(screen)


def ask_terminal(question, last):
    """The answer of the terminal to escape sequences. It ends with the pattern `last`."""
    keyboard, answer = KERNEL.GetStdHandle(-10), b""
    before = console_mode(keyboard, 0x200)  # answers as text, no echo, no wait for Enter
    try:
        send(question)
        deadline = time.time() + 0.5
        while not re.search(last, answer) and time.time() < deadline:
            if msvcrt.kbhit():
                answer += msvcrt.getwch().encode()
            else:
                time.sleep(0.005)
    finally:
        console_mode(keyboard, before)
    return answer


def on_close(clean_up):
    """Call clean_up if the user closes the window, signs out, or turns the computer off."""
    @HANDLER
    def handle(event):
        if event:  # 0 is Ctrl-C, which Python handles
            clean_up()
        return False
    on_close.handlers = [*getattr(on_close, "handlers", []), handle]  # must stay in memory
    KERNEL.SetConsoleCtrlHandler(handle, True)
