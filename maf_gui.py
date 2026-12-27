from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import ctypes
from ctypes import wintypes
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tkinter import font
from tkinter import messagebox, ttk

sys.coinit_flags = 2

from comtypes import CLSCTX_ALL, CoInitialize, CoUninitialize
from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

import numpy as np
import soundcard as sc

from fanout import BLOCK_FRAMES, SAMPLE_RATE, device_name, normalize_block
import maf_driver
import maf_system


APP_NAME = "MAF"
MAF_ENDPOINT_MARKER = "MAF Virtual Audio Output"
BASE_BUFFER_BLOCKS = 4
DRIFT_TOLERANCE_BLOCKS = 3
STARTUP_PREBUFFER_BLOCKS = 6
ADAPTIVE_QUEUE_BLOCKS = 36
DRIFT_GAIN = 0.00018
DRIFT_DEADBAND_BLOCKS = 2
DRIFT_SMOOTHING = 0.015
MAX_RESAMPLE_CORRECTION = 0.0008
CORRECTION_HOLD_BLOCKS = 90
SILENCE_RESET_BLOCKS = 30
SILENCE_RMS = 0.0004
VOLUME_STEP = 0.05
DELAY_STEP_MS = 5.0
MIN_DELAY_MS = -1000.0
MAX_DELAY_MS = 2000.0
DEFAULT_OUTPUT_NAME_WIDTH = 42
MIN_OUTPUT_NAME_WIDTH = 24
MAX_OUTPUT_NAME_WIDTH = 64
CHANNEL_MODES = ("Stereo", "Left", "Right")
DEFAULT_CHANNEL_MODE = "Stereo"
WINDOWS_VOLUME_POLL_MS = 150
WINDOWS_VOLUME_RECHECK_POLLS = 13  # about every 2 s: reconnect, or follow a new default device
WHEEL_NOTCH = 120  # one mouse-wheel notch on Windows
WHEEL_VOLUME_STEP = 0.01
WHEEL_DELAY_STEP_MS = 1.0
WHEEL_EQ_STEP_DB = 0.5
LINK_SLIP_WINDOW_SECONDS = 60.0
LINK_SLIP_WARN_COUNT = 3  # slips of one speaker within the window
SPEAKER_VOLUME_POLL_MS = 250
AUTO_RECONNECT_POLL_MS = 4000
AUTO_START_BACKOFF_SECONDS = 30.0
BATTERY_POLL_MS = 60000
LOW_BATTERY_PERCENT = 15
EQ_MAX_DB = 12.0
EQ_BANDS = (("Low", "120 Hz"), ("Mid", "1 kHz"), ("High", "6 kHz"))
FLAT_EQ = (0.0, 0.0, 0.0)
AUTO_RESET_DRAGGING_REPORTS = 3
AUTO_RESET_COOLDOWN_SECONDS = 20.0
RESET_RESTART_DELAY_MS = 700
NATIVE_LATENCY_MS = 100.0
NATIVE_STOP_TIMEOUT_SECONDS = 2.0
NATIVE_AUTO_RESTART_LIMIT = 3
NATIVE_AUTO_RESTART_WINDOW_SECONDS = 60.0
VISUALIZER_REFRESH_MS = 33
VISUALIZER_DECAY = 0.94
METER_FLOOR_DB = -60.0
# Name fragments of virtual audio devices, and the one input of each that is a sensible source.
VIRTUAL_DEVICE_MARKERS = ("vb-audio", "voicemeeter", "virtual audio cable", "virtual cable")
VIRTUAL_MAIN_INPUTS = ("voicemeeter input", "cable input")
SETTINGS_PATH = Path(os.environ.get("APPDATA", str(Path.home()))) / "MAF" / "settings.json"
AVRT_PRIORITY_NORMAL = 0
AVRT_PRIORITY_HIGH = 1


def app_base_dir() -> Path:
    bundled_dir = getattr(sys, "_MEIPASS", None)
    if bundled_dir:
        return Path(bundled_dir).resolve()
    return Path(__file__).resolve().parent


def native_engine_path() -> Path:
    candidates = [
        app_base_dir() / "native_engine" / "maf_native_engine.exe",
        Path(sys.executable).resolve().parent / "native_engine" / "maf_native_engine.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def is_maf_endpoint(name: str) -> bool:
    return MAF_ENDPOINT_MARKER.casefold() in name.casefold()


def is_virtual_endpoint(name: str) -> bool:
    """Virtual cables and mixers (Voicemeeter, VB-Cable, ...): never a real speaker."""
    folded = name.casefold()
    return any(marker in folded for marker in VIRTUAL_DEVICE_MARKERS)


def is_listed_source(source: SourceItem, loopback_only: bool) -> bool:
    """Sources worth offering: the MAF output, real devices, and one main input per virtual tool."""
    if loopback_only and not source.is_loopback:
        return False
    if is_maf_endpoint(source.name):
        return True
    if is_virtual_endpoint(source.name):
        return source.is_loopback and source.name.casefold().startswith(VIRTUAL_MAIN_INPUTS)
    return True


def meter_fraction(level: float) -> float:
    """Linear level (0..1) to bar length on a dB scale, so quiet music still shows."""
    if level <= 0.0:
        return 0.0
    db = 20.0 * np.log10(level)
    return float(min(1.0, max(0.0, (db - METER_FLOOR_DB) / -METER_FLOOR_DB)))


def clamp_eq(values) -> tuple[float, float, float]:
    """Three band gains in dB, each limited to +/- EQ_MAX_DB and rounded to 0.5 dB."""
    try:
        bands = [float(value) for value in values][:3]
    except (TypeError, ValueError):
        return FLAT_EQ
    bands += [0.0] * (3 - len(bands))
    return tuple(round(max(-EQ_MAX_DB, min(EQ_MAX_DB, value)) * 2.0) / 2.0 for value in bands)


def eq_summary(eq) -> str:
    return "flat" if tuple(eq) == FLAT_EQ else " / ".join(f"{value:+g}" for value in eq)


def compact_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 3)] + "..."


def draw_level_bar(
    canvas: tk.Canvas, left: int, top: int, right: int, bottom: int, level: float,
    track: str | None = None, outline: str = "", tick_colour: str | None = None,
) -> None:
    """dB-scaled level bar: green up to -12 dBFS, amber to -3 dBFS, red above."""
    canvas.create_rectangle(left, top, right, bottom, fill=track or "", outline=outline)
    fraction = meter_fraction(level)
    span = right - left
    for start_db, end_db, colour in ((METER_FLOOR_DB, -12.0, "#3a7"), (-12.0, -3.0, "#d9a400"), (-3.0, 0.0, "#d33")):
        start = meter_fraction(10 ** (start_db / 20.0))
        end = min(fraction, meter_fraction(10 ** (end_db / 20.0)))
        if end > start:
            canvas.create_rectangle(left + int(span * start), top, left + int(span * end), bottom, fill=colour, outline="")
    if tick_colour:
        for tick_db in (-40.0, -20.0, -6.0):
            x = left + int(span * meter_fraction(10 ** (tick_db / 20.0)))
            canvas.create_line(x, bottom, x, bottom + 3, fill=tick_colour)


def virtual_screen() -> tuple[int, int, int, int]:
    """Left, top, width and height of the desktop across all monitors."""
    try:
        metrics = ctypes.windll.user32.GetSystemMetrics
        width, height = metrics(78), metrics(79)  # SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN
        if width > 0 and height > 0:
            return metrics(76), metrics(77), width, height  # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN
    except (AttributeError, OSError):
        pass
    return 0, 0, 1920, 1080


@dataclass
class SourceItem:
    index: int
    name: str
    device: object
    is_loopback: bool

    @property
    def label(self) -> str:
        kind = "loopback" if self.is_loopback else "capture"
        if is_maf_endpoint(self.name) and self.is_loopback:
            kind = "MAF source"
        return f"[{self.index}] {self.name} ({kind})"


@dataclass
class OutputItem:
    index: int
    name: str
    device: object | None
    connected: bool = True


@dataclass
class OutputControl:
    item: OutputItem
    enabled: tk.BooleanVar
    volume: tk.DoubleVar
    delay_ms: tk.DoubleVar
    channel_mode: tk.StringVar
    status: tk.StringVar
    # The speaker's own volume; None when Windows does not expose it (then `volume` is shown instead).
    speaker: SpeakerVolume | None = None
    speaker_volume: tk.DoubleVar | None = None
    eq: tuple[float, float, float] = FLAT_EQ
    eq_text: tk.StringVar | None = None
    battery_text: tk.StringVar | None = None


@dataclass
class DriftStatus:
    queue_blocks: int = 0
    correction: float = 1.0
    dropped: int = 0
    underruns: int = 0
    mode: str = "idle"

    @property
    def label(self) -> str:
        if self.mode != "tracking":
            direction = self.mode
        elif self.correction > 1.0004:
            direction = "dragging"
        elif self.correction < 0.9996:
            direction = "leading"
        else:
            direction = "locked"
        return f"{direction} q={self.queue_blocks}x adj={self.correction:.4f}"


def resample_block(block: np.ndarray, correction: float) -> np.ndarray:
    if block.shape[0] < 2:
        return block

    correction = min(1.0 + MAX_RESAMPLE_CORRECTION, max(1.0 - MAX_RESAMPLE_CORRECTION, correction))
    output_frames = max(2, int(round(block.shape[0] / correction)))
    if output_frames == block.shape[0]:
        return block

    source_x = np.arange(block.shape[0], dtype=np.float32)
    target_x = np.linspace(0, block.shape[0] - 1, output_frames, dtype=np.float32)
    channels = [
        np.interp(target_x, source_x, block[:, channel]).astype(np.float32)
        for channel in range(block.shape[1])
    ]
    return np.column_stack(channels)


def apply_channel_mode(block: np.ndarray, mode: str) -> np.ndarray:
    if block.ndim != 2 or block.shape[1] < 2 or mode == "Stereo":
        return block

    if mode == "Left":
        channel = block[:, 0]
    elif mode == "Right":
        channel = block[:, 1]
    else:
        return block
    return np.column_stack((channel, channel)).astype(np.float32, copy=False)


class MmcssAudioTask:
    def __init__(self, task_name: str = "Audio", priority: int = AVRT_PRIORITY_HIGH) -> None:
        self.task_name = task_name
        self.priority = priority
        self._avrt = None
        self._handle = None

    def __enter__(self) -> bool:
        if os.name != "nt":
            return False
        try:
            self._avrt = ctypes.WinDLL("avrt.dll")
            self._avrt.AvSetMmThreadCharacteristicsW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
            self._avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
            self._avrt.AvSetMmThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
            self._avrt.AvSetMmThreadPriority.restype = wintypes.BOOL
            self._avrt.AvRevertMmThreadCharacteristics.argtypes = [wintypes.HANDLE]
            self._avrt.AvRevertMmThreadCharacteristics.restype = wintypes.BOOL

            task_index = wintypes.DWORD(0)
            handle = self._avrt.AvSetMmThreadCharacteristicsW(self.task_name, ctypes.byref(task_index))
            if not handle:
                return False
            self._handle = handle
            self._avrt.AvSetMmThreadPriority(handle, self.priority)
            return True
        except Exception:
            self._handle = None
            return False

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        if self._avrt is not None and self._handle:
            try:
                self._avrt.AvRevertMmThreadCharacteristics(self._handle)
            except Exception:
                pass
        self._handle = None


class AudioSettings:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.master_volume = 1.0
        self.sync_enabled = True
        self.auto_reset_enabled = False
        self.output_name_width = DEFAULT_OUTPUT_NAME_WIDTH
        self.calibration_mic = ""  # Empty: the engine picks the default / built-in microphone.
        self.delay_floor_ms = 0.0
        self.widget_position: tuple[int, int] | None = None
        self.output_volume: dict[str, float] = {}
        self.output_delay_ms: dict[str, float] = {}
        self.output_selected: dict[str, bool] = {}
        self.output_channel_mode: dict[str, str] = {}
        self.output_eq: dict[str, tuple[float, float, float]] = {}
        self.eq_linked = False
        self.reference_output = ""  # Speaker whose volume loudness matching keeps.
        self.auto_reconnect = True
        self.hotkeys_enabled = True
        self.known_outputs: set[str] = set()
        self.output_hardware: dict[str, str] = {}  # name -> Bluetooth address or endpoint id, to follow renames.
        self._load()

    def _load(self) -> None:
        try:
            if not SETTINGS_PATH.exists():
                return
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if "sync_enabled" in data:
                self.sync_enabled = bool(data["sync_enabled"])
            if "auto_reset_enabled" in data:
                self.auto_reset_enabled = bool(data["auto_reset_enabled"])
            if "output_name_width" in data:
                self.output_name_width = min(
                    MAX_OUTPUT_NAME_WIDTH,
                    max(MIN_OUTPUT_NAME_WIDTH, int(data["output_name_width"])),
                )
            if isinstance(data.get("calibration_mic"), str):
                self.calibration_mic = data["calibration_mic"]
            position = data.get("widget_position")
            if isinstance(position, list) and len(position) == 2:
                self.widget_position = (int(position[0]), int(position[1]))
            for key in ("eq_linked", "auto_reconnect", "hotkeys_enabled"):
                if key in data:
                    setattr(self, key, bool(data[key]))
            if isinstance(data.get("reference_output"), str):
                self.reference_output = data["reference_output"]
            outputs = data.get("outputs", {})
            if not isinstance(outputs, dict):
                return

            for name, values in outputs.items():
                if not isinstance(name, str) or not isinstance(values, dict):
                    continue
                self.known_outputs.add(name)
                if "volume" in values:
                    self.output_volume[name] = max(0.0, float(values["volume"]))
                if "delay_ms" in values:
                    self.output_delay_ms[name] = min(MAX_DELAY_MS, max(MIN_DELAY_MS, float(values["delay_ms"])))
                if "selected" in values:
                    self.output_selected[name] = bool(values["selected"])
                if values.get("channel_mode") in CHANNEL_MODES:
                    self.output_channel_mode[name] = str(values["channel_mode"])
                eq = values.get("eq")
                if isinstance(eq, list) and len(eq) == 3:
                    self.output_eq[name] = clamp_eq(eq)
                if isinstance(values.get("hardware"), str):
                    self.output_hardware[name] = values["hardware"]
        except Exception:
            pass

    def _save(self) -> None:
        try:
            with self._lock:
                names = (
                    set(self.output_volume)
                    | set(self.output_delay_ms)
                    | set(self.output_selected)
                    | set(self.output_channel_mode)
                    | set(self.known_outputs)
                )
                data = {
                    "sync_enabled": self.sync_enabled,
                    "auto_reset_enabled": self.auto_reset_enabled,
                    "output_name_width": self.output_name_width,
                    "calibration_mic": self.calibration_mic,
                    "widget_position": list(self.widget_position) if self.widget_position else None,
                    "eq_linked": self.eq_linked,
                    "reference_output": self.reference_output,
                    "auto_reconnect": self.auto_reconnect,
                    "hotkeys_enabled": self.hotkeys_enabled,
                    "outputs": {
                        name: {
                            "volume": self.output_volume.get(name, 1.0),
                            "delay_ms": self.output_delay_ms.get(name, 0.0),
                            "selected": self.output_selected.get(name, False),
                            "channel_mode": self.output_channel_mode.get(name, DEFAULT_CHANNEL_MODE),
                            "eq": list(self.output_eq.get(name, FLAT_EQ)),
                            **({"hardware": self.output_hardware[name]} if name in self.output_hardware else {}),
                        }
                        for name in sorted(names)
                    }
                }
            SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            temp_path = SETTINGS_PATH.with_suffix(".tmp")
            temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            temp_path.replace(SETTINGS_PATH)
        except Exception:
            pass

    def set_master_volume(self, value: float) -> None:
        with self._lock:
            self.master_volume = max(0.0, float(value))

    def set_output_volume(self, name: str, value: float) -> None:
        with self._lock:
            self.known_outputs.add(name)
            self.output_volume[name] = max(0.0, float(value))
            self._save()

    def set_output_delay_ms(self, name: str, value: float) -> None:
        with self._lock:
            self.known_outputs.add(name)
            self.output_delay_ms[name] = min(MAX_DELAY_MS, max(MIN_DELAY_MS, float(value)))
            self._save()

    def set_output_selected(self, name: str, value: bool) -> None:
        with self._lock:
            self.known_outputs.add(name)
            self.output_selected[name] = bool(value)
            self._save()

    def set_output_channel_mode(self, name: str, value: str) -> None:
        if value not in CHANNEL_MODES:
            value = DEFAULT_CHANNEL_MODE
        with self._lock:
            self.known_outputs.add(name)
            self.output_channel_mode[name] = value
            self._save()

    def remember_output(self, name: str) -> None:
        with self._lock:
            if name not in self.known_outputs:
                self.known_outputs.add(name)
                self._save()

    def adopt_renamed(self, name: str, hardware: str | None, connected: set[str]) -> list[str]:
        """Records which speaker `name` is. If the same speaker is remembered under an older name that is not
        connected now, it was renamed: a new name takes over the old settings, and the old entry goes.
        Returns the old names."""
        if not hardware:
            return []
        with self._lock:
            old_names = [
                other for other, key in self.output_hardware.items()
                if key == hardware and other != name and other not in connected
            ]
            if not old_names and self.output_hardware.get(name) == hardware:
                return []
            if old_names and name not in self.known_outputs:
                source = old_names[0]
                for values in (self.output_volume, self.output_delay_ms, self.output_selected,
                               self.output_channel_mode, self.output_eq):
                    if source in values:
                        values[name] = values[source]
            self.known_outputs.add(name)
            self.output_hardware[name] = hardware
            for old in old_names:
                if self.reference_output == old:
                    self.reference_output = name
                self.forget_output(old)
            self._save()
            return old_names

    def forget_output(self, name: str) -> None:
        with self._lock:
            self.known_outputs.discard(name)
            self.output_hardware.pop(name, None)
            self.output_volume.pop(name, None)
            self.output_delay_ms.pop(name, None)
            self.output_selected.pop(name, None)
            self.output_channel_mode.pop(name, None)
            self.output_eq.pop(name, None)
            self._save()

    def set_sync_enabled(self, value: bool) -> None:
        with self._lock:
            self.sync_enabled = bool(value)
            self._save()

    def set_auto_reset_enabled(self, value: bool) -> None:
        with self._lock:
            self.auto_reset_enabled = bool(value)
            self._save()

    def set_output_name_width(self, value: int) -> None:
        with self._lock:
            self.output_name_width = min(MAX_OUTPUT_NAME_WIDTH, max(MIN_OUTPUT_NAME_WIDTH, int(value)))
            self._save()

    def set_output_eq(self, name: str, eq) -> None:
        with self._lock:
            self.known_outputs.add(name)
            self.output_eq[name] = clamp_eq(eq)
            self._save()

    def set_option(self, key: str, value) -> None:
        """eq_linked, reference_output, auto_reconnect or hotkeys_enabled."""
        with self._lock:
            setattr(self, key, value)
            self._save()

    def set_widget_position(self, x: int, y: int) -> None:
        with self._lock:
            self.widget_position = (int(x), int(y))
            self._save()

    def set_delay_floor_ms(self, value: float) -> None:
        with self._lock:
            self.delay_floor_ms = min(0.0, float(value))

    def snapshot(self, name: str) -> tuple[float, int, bool, str]:
        with self._lock:
            gain = self.master_volume * self.output_volume.get(name, 1.0)
            delay_ms = self.output_delay_ms.get(name, 0.0) - self.delay_floor_ms
            sync_enabled = self.sync_enabled
            channel_mode = self.output_channel_mode.get(name, DEFAULT_CHANNEL_MODE)
        return max(0.0, gain), int((max(0.0, delay_ms) / 1000.0) * SAMPLE_RATE), sync_enabled, channel_mode


class WheelStepper:
    """Moves a value one step per mouse-wheel notch, snapped to the step. Touchpads send small deltas,
    so they are added up until they make a notch."""

    def __init__(self, variable: tk.DoubleVar, step: float, minimum: float, maximum: float) -> None:
        self.variable, self.step, self.minimum, self.maximum = variable, step, minimum, maximum
        self.pending = 0

    def __call__(self, delta: int) -> bool:
        self.pending += delta
        notches = int(self.pending / WHEEL_NOTCH)
        if not notches:
            return False
        self.pending -= notches * WHEEL_NOTCH
        value = round(self.variable.get() / self.step + notches) * self.step
        self.variable.set(round(min(self.maximum, max(self.minimum, value)), 4))
        return True


class WindowsMasterVolume:
    def __init__(self) -> None:
        self.endpoint = None
        self.device_id: str | None = None
        self.refresh()

    def default_changed(self) -> bool:
        return getattr(AudioUtilities.GetSpeakers(), "id", None) != self.device_id

    def refresh(self) -> None:
        devices = AudioUtilities.GetSpeakers()
        self.device_id = getattr(devices, "id", None)
        if hasattr(devices, "EndpointVolume"):
            self.endpoint = devices.EndpointVolume
            return

        interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        self.endpoint = interface.QueryInterface(IAudioEndpointVolume)

    def get(self) -> float:
        if self.endpoint is None:
            self.refresh()
        return float(self.endpoint.GetMasterVolumeLevelScalar())

    def set(self, value: float) -> None:
        if self.endpoint is None:
            self.refresh()
        value = min(1.0, max(0.0, float(value)))
        self.endpoint.SetMasterVolumeLevelScalar(value, None)


class SpeakerVolume:
    """A playback device's own Windows volume.

    For Bluetooth speakers with absolute volume (the usual case) this is the speaker's internal
    volume: Windows and the speaker's buttons stay in step both ways.
    """

    def __init__(self, endpoint_id: str) -> None:
        device = AudioUtilities.GetDeviceEnumerator().GetDevice(endpoint_id)
        interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        self.endpoint = interface.QueryInterface(IAudioEndpointVolume)
        self.min_db, self.max_db, _step = self.endpoint.GetVolumeRange()
        # ENDPOINT_HARDWARE_SUPPORT_VOLUME: the device itself changes volume (absolute volume).
        self.in_device = bool(self.endpoint.QueryHardwareSupport() & 1)

    def get(self) -> float:
        return float(self.endpoint.GetMasterVolumeLevelScalar())

    def set(self, value: float) -> None:
        self.endpoint.SetMasterVolumeLevelScalar(min(1.0, max(0.0, float(value))), None)

    def get_db(self) -> float:
        return float(self.endpoint.GetMasterVolumeLevel())

    def set_db(self, value: float) -> float:
        value = min(self.max_db, max(self.min_db, float(value)))
        self.endpoint.SetMasterVolumeLevel(value, None)
        return value


class LoudnessMatcher:
    """Brings every speaker to the reference speaker's loudness at the mic, using the speakers' own volumes.

    The reference speaker's volume is never touched. Speaker volume steps are not exact dB, so each
    pass measures how far a change actually moved the loudness and corrects with that. A speaker
    can go up to its full volume, no further.
    """

    TOLERANCE_DB = 1.0
    MAX_PASSES = 3

    def __init__(
        self,
        levels: dict[str, float],
        volume_db: dict[str, float],
        ranges: dict[str, tuple[float, float]],
        reference: str | None = None,
    ) -> None:
        # Without a chosen reference, match the quietest so nothing has to go up.
        self.reference = reference if reference in levels else min(levels, key=levels.get)
        self.levels = dict(levels)
        self.start_db = dict(volume_db)
        self.volume_db = dict(volume_db)
        self.ranges = ranges
        self.slope = {name: 1.0 for name in levels}
        self.passes = 0
        self._last_change: dict[str, tuple[float, float]] = {}  # name -> (volume dB change, level before)

    def gap(self, name: str) -> float:
        return self.levels[name] - self.levels[self.reference]

    def worst_gap(self) -> float:
        return max(abs(self.gap(name)) for name in self.levels)

    def plan(self) -> dict[str, float]:
        """Speaker volumes (dB) to set next; empty when matched or out of passes."""
        if self.passes >= self.MAX_PASSES:
            return {}
        changes: dict[str, float] = {}
        for name in self.levels:
            gap = self.gap(name)
            if name == self.reference or abs(gap) <= self.TOLERANCE_DB:
                continue
            low, high = self.ranges[name]
            target = self.volume_db[name] - (gap / self.slope[name])
            target = min(high, max(low, target))
            if abs(target - self.volume_db[name]) >= 0.1:
                changes[name] = target
        if changes:
            self.passes += 1
        self._last_change = {}
        return changes

    def applied(self, name: str, volume_db: float) -> None:
        """Records the volume the speaker actually took (it may round to its own steps)."""
        self._last_change[name] = (volume_db - self.volume_db[name], self.levels[name])
        self.volume_db[name] = volume_db

    def measured(self, levels: dict[str, float]) -> None:
        for name, (change, before) in self._last_change.items():
            if name in levels and abs(change) >= 0.5:
                ratio = (levels[name] - before) / change
                if 0.2 <= ratio <= 4.0:
                    self.slope[name] = ratio
        self.levels.update({name: value for name, value in levels.items() if name in self.levels})
        self._last_change = {}


class PlaybackWorker(threading.Thread):
    def __init__(
        self,
        control: OutputControl,
        settings: AudioSettings,
        stop_event: threading.Event,
    ) -> None:
        super().__init__(name=f"maf-output-{control.item.index}", daemon=True)
        self.control = control
        self.settings = settings
        self.stop_event = stop_event
        self.frames: queue.Queue[np.ndarray | None] = queue.Queue(maxsize=ADAPTIVE_QUEUE_BLOCKS)
        self.error: BaseException | None = None
        self.dropped = 0
        self.underruns = 0
        self._correction = 1.0
        self._status_lock = threading.Lock()
        self._status = DriftStatus()

    def push(self, block: np.ndarray) -> None:
        try:
            self.frames.put_nowait(block)
        except queue.Full:
            self.dropped += 1
            try:
                self.frames.get_nowait()
            except queue.Empty:
                pass
            try:
                self.frames.put_nowait(block)
            except queue.Full:
                pass

    def close(self) -> None:
        try:
            self.frames.put_nowait(None)
        except queue.Full:
            pass

    def status(self) -> DriftStatus:
        with self._status_lock:
            return DriftStatus(
                queue_blocks=self._status.queue_blocks,
                correction=self._status.correction,
                dropped=self._status.dropped,
                underruns=self._status.underruns,
                mode=self._status.mode,
            )

    def _set_status(self, queue_blocks: int, correction: float, mode: str = "tracking") -> None:
        with self._status_lock:
            self._status.queue_blocks = queue_blocks
            self._status.correction = correction
            self._status.dropped = self.dropped
            self._status.underruns = self.underruns
            self._status.mode = mode

    def _reset_correction(self) -> None:
        self._correction = 1.0

    def run(self) -> None:
        CoInitialize()
        mmcss = MmcssAudioTask()
        mmcss_enabled = mmcss.__enter__()
        if mmcss_enabled:
            self._set_status(0, self._correction, "audio prio")
        delayed_blocks: deque[np.ndarray] = deque()
        buffered_frames = 0
        last_playable: np.ndarray | None = None
        started_audio = False
        hold_blocks = CORRECTION_HOLD_BLOCKS
        silent_blocks = 0
        try:
            with self.control.item.device.player(
                samplerate=SAMPLE_RATE,
                channels=2,
                blocksize=BLOCK_FRAMES,
            ) as player:
                while not self.stop_event.is_set():
                    block = self.frames.get()
                    if block is None:
                        break

                    delayed_blocks.append(block)
                    buffered_frames += len(block)
                    gain, delay_frames, sync_enabled, channel_mode = self.settings.snapshot(self.control.item.name)
                    block_rms = float(np.sqrt(np.mean(np.square(block)))) if block.size else 0.0
                    is_silent = block_rms < SILENCE_RMS

                    if not sync_enabled and self._correction != 1.0:
                        self._reset_correction()

                    if is_silent:
                        silent_blocks += 1
                        if silent_blocks == SILENCE_RESET_BLOCKS:
                            self._reset_correction()
                            hold_blocks = CORRECTION_HOLD_BLOCKS
                            self._set_status(self.frames.qsize(), self._correction, "silent")
                    else:
                        if silent_blocks >= SILENCE_RESET_BLOCKS:
                            self._reset_correction()
                            started_audio = False
                            hold_blocks = CORRECTION_HOLD_BLOCKS
                        silent_blocks = 0

                    if not started_audio:
                        queue_blocks = len(delayed_blocks) + self.frames.qsize()
                        if len(delayed_blocks) < STARTUP_PREBUFFER_BLOCKS:
                            self._set_status(queue_blocks, self._correction, "warming")
                            continue
                        started_audio = True

                    while delayed_blocks and buffered_frames > delay_frames:
                        playable = delayed_blocks.popleft()
                        buffered_frames -= len(playable)
                        last_playable = playable
                        playable = apply_channel_mode(playable, channel_mode)
                        queue_blocks = self.frames.qsize()
                        if not sync_enabled:
                            target_correction = 1.0
                            mode = "sync off"
                        elif is_silent:
                            target_correction = 1.0
                            mode = "silent"
                        elif hold_blocks > 0:
                            hold_blocks -= 1
                            target_correction = 1.0
                            mode = "settling"
                        else:
                            drift_error = queue_blocks - BASE_BUFFER_BLOCKS
                            if abs(drift_error) <= DRIFT_DEADBAND_BLOCKS:
                                target_correction = 1.0
                            else:
                                target_correction = 1.0 + max(
                                    -MAX_RESAMPLE_CORRECTION,
                                    min(MAX_RESAMPLE_CORRECTION, drift_error * DRIFT_GAIN),
                                )
                            mode = "tracking"
                        self._correction += (target_correction - self._correction) * DRIFT_SMOOTHING
                        correction = self._correction
                        corrected = playable if not sync_enabled else resample_block(playable, correction)
                        self._set_status(queue_blocks, correction, mode)
                        player.play(np.asarray(corrected * gain, dtype=np.float32))

                    if not delayed_blocks and self.frames.qsize() == 0 and last_playable is not None:
                        self.underruns += 1
                        hold_blocks = max(hold_blocks, CORRECTION_HOLD_BLOCKS // 2)
                        self._correction += (1.0 - self._correction) * DRIFT_SMOOTHING
                        self._set_status(0, self._correction, "underrun")
                        time.sleep(0.001)
        except BaseException as exc:
            self.error = exc
        finally:
            mmcss.__exit__(None, None, None)
            CoUninitialize()


class FanoutSession(threading.Thread):
    def __init__(
        self,
        source: SourceItem,
        controls: list[OutputControl],
        settings: AudioSettings,
        stop_event: threading.Event,
        status_queue: queue.Queue[object],
    ) -> None:
        super().__init__(name="maf-capture", daemon=True)
        self.source = source
        self.controls = controls
        self.settings = settings
        self.stop_event = stop_event
        self.status_queue = status_queue
        self.workers: list[PlaybackWorker] = []

    def run(self) -> None:
        CoInitialize()
        mmcss = MmcssAudioTask()
        mmcss_enabled = mmcss.__enter__()
        if mmcss_enabled:
            self.status_queue.put(("status", "MMCSS audio scheduling enabled."))
        else:
            self.status_queue.put(("status", "MMCSS audio scheduling unavailable; running normal priority."))
        try:
            blocked = [control.item.name for control in self.controls if is_maf_endpoint(control.item.name)]
            if blocked:
                self.status_queue.put(
                    ("status", "Refusing to play into the MAF virtual output; remove it from selected outputs.")
                )
                return

            if not self.controls:
                self.status_queue.put(("status", "No outputs selected."))
                return

            self.workers = [
                PlaybackWorker(control, self.settings, self.stop_event)
                for control in self.controls
            ]
            for worker in self.workers:
                worker.start()

            self.status_queue.put((
                "status",
                f"Running: {self.source.name} -> "
                + ", ".join(control.item.name for control in self.controls)
            ))

            blocks = 0
            started = time.monotonic()
            with self.source.device.recorder(
                samplerate=SAMPLE_RATE,
                channels=2,
                blocksize=BLOCK_FRAMES,
            ) as recorder:
                while not self.stop_event.is_set():
                    block = normalize_block(recorder.record(numframes=BLOCK_FRAMES))
                    block_level = float(np.sqrt(np.mean(np.square(block)))) if block.size else 0.0
                    for worker in self.workers:
                        worker.push(block.copy())
                        self.status_queue.put((
                            "device_level",
                            worker.control.item.name,
                            min(1.0, block_level * 1.4142),
                        ))
                    blocks += 1

                    if blocks % 250 == 0:
                        elapsed = max(time.monotonic() - started, 0.001)
                        dropped = sum(worker.status().dropped for worker in self.workers)
                        underruns = sum(worker.status().underruns for worker in self.workers)
                        self.status_queue.put((
                            "status",
                            f"Running: {blocks / elapsed:.1f} blocks/s, "
                            f"dropped={dropped}, underruns={underruns}"
                        ))
                    if blocks % 50 == 0:
                        for worker in self.workers:
                            status = worker.status()
                            self.status_queue.put((
                                "device_status",
                                worker.control.item.name,
                                f"{status.label} drop={status.dropped} under={status.underruns}",
                            ))
        except BaseException as exc:
            self.status_queue.put(("status", f"Error: {exc}"))
        finally:
            mmcss.__exit__(None, None, None)
            self.stop_event.set()
            for worker in self.workers:
                worker.close()
            for worker in self.workers:
                worker.join(timeout=2)

            failed = [worker for worker in self.workers if worker.error is not None]
            for worker in failed:
                self.status_queue.put(("status", f"Output failed: {worker.control.item.name}: {worker.error}"))
            CoUninitialize()


class NativeFanoutSession(threading.Thread):
    def __init__(
        self,
        source: SourceItem,
        controls: list[OutputControl],
        stop_event: threading.Event,
        status_queue: queue.Queue[object],
        engine_path: Path,
        master_gain: float,
        sync_enabled: bool,
        latency_ms: float = NATIVE_LATENCY_MS,
        calibration_mic: str = "",
    ) -> None:
        super().__init__(name="maf-native-engine", daemon=True)
        self.source = source
        self.controls = controls
        self.stop_event = stop_event
        self.status_queue = status_queue
        self.engine_path = engine_path
        self.master_gain = max(0.0, float(master_gain))
        self.sync_enabled = bool(sync_enabled)
        self.latency_ms = float(latency_ms)
        self.calibration_mic = calibration_mic
        self.process: subprocess.Popen[str] | None = None
        self.unexpected_exit = False
        self._control_lock = threading.Lock()
        self._control_index = {control.item.name: index for index, control in enumerate(controls)}

    def _send_control(self, command: str) -> None:
        process = self.process
        if not process or process.poll() is not None or not process.stdin:
            return
        try:
            with self._control_lock:
                process.stdin.write(command + "\n")
                process.stdin.flush()
        except Exception:
            pass

    def set_master_gain(self, gain: float) -> None:
        self._send_control(f"master {max(0.0, float(gain)):.4f}")

    def set_output_gain(self, name: str, gain: float) -> None:
        index = self._control_index.get(name)
        if index is None:
            return
        self._send_control(f"gain {index} {max(0.0, float(gain)):.4f}")

    def set_output_delay(self, name: str, delay_ms: float) -> None:
        index = self._control_index.get(name)
        if index is None:
            return
        self._send_control(f"delay {index} {float(delay_ms):.1f}")

    def set_output_channel_mode(self, name: str, mode: str) -> None:
        index = self._control_index.get(name)
        if index is None:
            return
        self._send_control(f"mode {index} {mode.lower()}")

    def set_output_eq(self, name: str, eq) -> None:
        index = self._control_index.get(name)
        if index is None:
            return
        low, mid, high = clamp_eq(eq)
        self._send_control(f"eq {index} {low:.1f} {mid:.1f} {high:.1f}")

    def set_sync(self, enabled: bool) -> None:
        self._send_control(f"sync {1 if enabled else 0}")

    def resync(self) -> None:
        self._send_control("resync")

    def calibrate(self) -> None:
        self._send_control("calibrate")

    def mic_check(self) -> None:
        self._send_control("miccheck")

    def measure_levels(self) -> None:
        self._send_control("levels")

    @staticmethod
    def _device_status_text(fields: dict[str, str]) -> str:
        state = fields.get("state", "?")
        text = state
        if "err" in fields:
            text += f" {fields['err']}ms {fields.get('ppm', '0')}ppm"
        extras = [
            f"{label}={fields[key]}"
            for key, label in (("under", "under"), ("snaps", "snap"), ("catchups", "catch-up"))
            if fields.get(key, "0") != "0"
        ]
        if extras:
            text += " " + " ".join(extras)
        return text

    def _read_stdout(self) -> None:
        if not self.process or not self.process.stdout:
            return
        for line in self.process.stdout:
            text = line.strip()
            if not text:
                continue
            parts = text.split()
            if parts[0] == "lvl":
                # Peak level of each output since the previous line, in output order.
                for index, value in enumerate(parts[1:]):
                    if index < len(self.controls):
                        try:
                            level = float(value)
                        except ValueError:
                            continue
                        self.status_queue.put(("device_level", self.controls[index].item.name, level))
                continue
            if parts[0] == "dev" and len(parts) >= 2 and parts[1].isdigit():
                index = int(parts[1])
                if index < len(self.controls):
                    fields = dict(part.split("=", 1) for part in parts[2:] if "=" in part)
                    self.status_queue.put((
                        "device_status",
                        self.controls[index].item.name,
                        self._device_status_text(fields),
                    ))
                continue
            if parts[0] == "out" and len(parts) >= 3 and parts[1].isdigit() and parts[2] in ("snap", "catchup"):
                index = int(parts[1])
                if index < len(self.controls):
                    self.status_queue.put(("link_slip", self.controls[index].item.name, text))
                    continue
            if parts[0] == "cal" and len(parts) >= 2:
                try:
                    event = json.loads(text[4:])
                except ValueError:
                    event = None
                if isinstance(event, dict):
                    index = event.get("index")
                    if isinstance(index, int) and 0 <= index < len(self.controls):
                        event["name"] = self.controls[index].item.name
                    self.status_queue.put(("calibration", event))
                    continue
            if parts[0] == "src" and len(parts) >= 2 and parts[1].startswith("state="):
                if parts[1] != "state=running":
                    self.status_queue.put(("status_bar", "Waiting for the MAF source..."))
                continue
            self.status_queue.put(("status", text))

    def _output_selector(self, control: OutputControl) -> str:
        device_id = getattr(control.item.device, "id", None)
        return str(device_id) if device_id else control.item.name

    def _stop_process(self) -> None:
        if not self.process or self.process.poll() is not None:
            return
        # Ask first so the engine stops its audio clients cleanly; Bluetooth recovers faster that way.
        self._send_control("quit")
        try:
            self.process.wait(timeout=NATIVE_STOP_TIMEOUT_SECONDS)
            return
        except subprocess.TimeoutExpired:
            pass
        self.process.terminate()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)

    def run(self) -> None:
        if not self.engine_path.exists():
            self.status_queue.put(("status", f"Native engine missing: {self.engine_path}"))
            self.stop_event.set()
            return

        source_selector = MAF_ENDPOINT_MARKER if is_maf_endpoint(self.source.name) else self.source.name
        args = [
            str(self.engine_path),
            "--source",
            source_selector,
            "--master",
            f"{self.master_gain:.4f}",
            "--latency-ms",
            f"{self.latency_ms:.0f}",
            "--exit-on-stdin-eof",
        ]
        if not self.sync_enabled:
            args.append("--no-sync")
        if self.calibration_mic:
            args.extend(["--mic", self.calibration_mic])
        for control in self.controls:
            mode = control.channel_mode.get().lower()
            gain = max(0.0, float(control.volume.get()))
            delay_ms = float(control.delay_ms.get())
            eq = ",".join(f"{value:.1f}" for value in control.eq)
            args.extend(["--out", f"{self._output_selector(control)}|{mode}|{gain:.4f}|{delay_ms:.1f}|{eq}"])

        creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self.process = subprocess.Popen(
                args,
                cwd=str(self.engine_path.parent),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
            )
            self.status_queue.put((
                "status",
                "Running native engine: " + ", ".join(control.item.name for control in self.controls),
            ))
            for control in self.controls:
                self.status_queue.put(("device_status", control.item.name, "starting"))

            reader = threading.Thread(target=self._read_stdout, name="maf-native-stdout", daemon=True)
            reader.start()
            while not self.stop_event.is_set():
                if self.process.poll() is not None:
                    break
                time.sleep(0.05)

            if self.stop_event.is_set():
                self._stop_process()
            else:
                self.unexpected_exit = True
                return_code = self.process.returncode
                self.status_queue.put(("status", f"Error: native engine exited with code {return_code}"))
        except BaseException as exc:
            self.status_queue.put(("status", f"Error: native engine failed: {exc}"))
        finally:
            self.stop_event.set()


class MAFApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("MAF - Multi Audio Fanout")
        self.geometry("920x620")
        self.minsize(760, 520)

        self.sources: list[SourceItem] = []
        self.outputs: list[OutputItem] = []
        self.controls: list[OutputControl] = []
        self.source_var = tk.StringVar()
        self.master_volume = tk.DoubleVar(value=1.0)
        self.settings = AudioSettings()
        self.output_name_width = self.settings.output_name_width
        self.sync_enabled = tk.BooleanVar(value=self.settings.sync_enabled)
        self.sync_button_text = tk.StringVar()
        self.auto_reset_enabled = tk.BooleanVar(value=self.settings.auto_reset_enabled)
        self.windows_volume: WindowsMasterVolume | None = None
        self.follow_windows_volume = tk.BooleanVar(value=True)
        self._syncing_windows_volume = False
        self._syncing_speaker_volume = False
        self._last_windows_volume: float | None = None
        self._windows_volume_polls = 0
        self.status_var = tk.StringVar(value="Idle")
        self.status_queue: queue.Queue[object] = queue.Queue()
        self.output_levels: dict[str, float] = {}
        self.stop_event: threading.Event | None = None
        self.session: FanoutSession | NativeFanoutSession | None = None
        self._reset_pending = False
        self._restart_scheduled = False
        self._dragging_reports: dict[str, int] = {}
        self._last_auto_reset = 0.0
        self._native_restarts: deque[float] = deque()
        self._calibration_report: list[str] = []
        self._calibration_mode = ""
        self._calibration_levels: dict[str, float] = {}
        self._loudness: LoudnessMatcher | None = None
        self._loudness_start_volume: dict[str, float] = {}
        self._loudness_result = (messagebox.showinfo, "")
        self._name_resize_start_x = 0
        self._name_resize_start_width = self.output_name_width
        self.driver_button_text = tk.StringVar(value="Driver")
        self.driver_dialog: DriverDialog | None = None
        self.driver_summary: maf_driver.DriverSummary | None = None
        self._driver_checking = False
        self._driver_installing = False
        self._driver_first_check = True
        self.mini_widget: MiniWidget | None = None
        self.reference_var = tk.StringVar(value=self.settings.reference_output)
        self._link_slips: deque[tuple[float, str]] = deque()
        self._last_link_warning = -LINK_SLIP_WINDOW_SECONDS
        self.reference_var.trace_add("write", lambda *_args: self.settings.set_option("reference_output", self.reference_var.get()))
        self.eq_linked = tk.BooleanVar(value=self.settings.eq_linked)
        self.auto_reconnect = tk.BooleanVar(value=self.settings.auto_reconnect)
        self.hotkeys_enabled = tk.BooleanVar(value=self.settings.hotkeys_enabled)
        self.eq_dialog: EqDialog | None = None
        self.settings_dialog: SettingsDialog | None = None
        self.battery_levels: dict[str, int] = {}
        self._battery_busy = False
        self._low_battery_warned: set[str] = set()
        self._user_stopped = False
        self._calibration_busy = False
        self._last_connected_names: set[str] | None = None
        self._last_auto_start = 0.0
        self.tray: maf_system.TrayIcon | None = None
        self.hotkeys: maf_system.GlobalHotkeys | None = None

        self._build_ui()
        self._update_sync_button()
        self._bind_master_volume()
        self._init_windows_volume()
        self.refresh_devices()
        self.after(WINDOWS_VOLUME_POLL_MS, self._poll_windows_volume)
        self.after(SPEAKER_VOLUME_POLL_MS, self._poll_speaker_volumes)
        self.after(1500, self._poll_auto_reconnect)
        self.after(2000, self._poll_battery)
        self.after(200, self._poll_status)
        self.after(VISUALIZER_REFRESH_MS, self._draw_visualizer)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        # The floating widget stands in for the window while it is minimised.
        self.bind("<Unmap>", self._on_main_unmap)
        self.bind("<Map>", self._on_main_map)
        self._log("MAF ready")
        self.after(500, self.check_driver)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        top = ttk.Frame(outer)
        top.pack(fill=tk.X)

        ttk.Label(top, text="MAF Source").pack(side=tk.LEFT)
        self.source_combo = ttk.Combobox(top, textvariable=self.source_var, state="readonly", width=54)
        self.source_combo.pack(side=tk.LEFT, padx=(10, 8), fill=tk.X, expand=True)
        self.source_combo.bind("<<ComboboxSelected>>", lambda _event: self._render_outputs())
        ttk.Button(top, text="Refresh", command=self.refresh_devices).pack(side=tk.LEFT)
        ttk.Button(top, textvariable=self.driver_button_text, command=self.open_driver_dialog).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(top, text="Settings", command=self.open_settings_dialog).pack(side=tk.LEFT, padx=(8, 0))

        volume_row = ttk.Frame(outer)
        volume_row.pack(fill=tk.X, pady=(14, 8))
        ttk.Label(volume_row, text="Master Volume").pack(side=tk.LEFT)
        ttk.Button(
            volume_row,
            text="-",
            width=3,
            command=lambda: self._nudge(self.master_volume, -VOLUME_STEP, 0.0, 1.5),
        ).pack(side=tk.LEFT, padx=(10, 0))
        master_scale = ttk.Scale(
            volume_row,
            from_=0.0,
            to=1.5,
            variable=self.master_volume,
            orient=tk.HORIZONTAL,
        )
        master_scale.pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)
        self.bind_wheel(master_scale, self.master_volume, WHEEL_VOLUME_STEP, 0.0, 1.5)
        ttk.Button(
            volume_row,
            text="+",
            width=3,
            command=lambda: self._nudge(self.master_volume, VOLUME_STEP, 0.0, 1.5),
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(volume_row, textvariable=self._volume_label(self.master_volume)).pack(side=tk.LEFT)
        ttk.Checkbutton(
            volume_row,
            text="Follow Windows",
            variable=self.follow_windows_volume,
        ).pack(side=tk.LEFT, padx=(12, 0))

        body = ttk.Frame(outer)
        body.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

        output_area = ttk.Frame(body)
        output_area.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.output_canvas = tk.Canvas(output_area, highlightthickness=0)
        scrollbar = ttk.Scrollbar(output_area, orient=tk.VERTICAL, command=self.output_canvas.yview)
        self.output_frame = ttk.Frame(self.output_canvas)
        self.output_window = self.output_canvas.create_window((0, 0), window=self.output_frame, anchor="nw")
        self.output_frame.bind(
            "<Configure>",
            lambda _event: self.output_canvas.configure(scrollregion=self.output_canvas.bbox("all")),
        )
        self.output_canvas.bind(
            "<Configure>",
            lambda event: self.output_canvas.itemconfigure(self.output_window, width=event.width),
        )
        self.output_canvas.configure(yscrollcommand=scrollbar.set)
        self.output_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        side_panel = ttk.Frame(body, width=320)
        side_panel.pack(side=tk.RIGHT, fill=tk.Y, padx=(12, 0))
        side_panel.pack_propagate(False)

        session_panel = ttk.PanedWindow(side_panel, orient=tk.VERTICAL)
        session_panel.pack(fill=tk.BOTH, expand=True)

        log_frame = ttk.Frame(session_panel)
        ttk.Label(log_frame, text="Session Log").pack(anchor="w")
        self.log_text = tk.Text(log_frame, height=10, wrap=tk.WORD, state=tk.DISABLED)
        log_font = font.nametofont(str(self.log_text.cget("font")))
        self.log_timestamp_font = log_font.copy()
        self.log_timestamp_font.configure(weight="bold")
        self.log_text.tag_configure("timestamp", font=self.log_timestamp_font)
        log_scrollbar = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scrollbar.set)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, pady=(4, 0))
        log_scrollbar.pack(side=tk.RIGHT, fill=tk.Y, pady=(4, 0))

        visual_frame = ttk.Frame(session_panel)
        ttk.Label(visual_frame, text="Output Levels").pack(anchor="w")
        self.visual_canvas = tk.Canvas(visual_frame, height=140, highlightthickness=0)
        self.visual_canvas.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

        session_panel.add(log_frame, weight=1)
        session_panel.add(visual_frame, weight=1)

        bottom = ttk.Frame(outer)
        bottom.pack(fill=tk.X, pady=(12, 0))
        self.start_button = ttk.Button(bottom, text="Start", command=self.start)
        self.start_button.pack(side=tk.LEFT)
        self.start_button.configure(command=self.user_start)
        self.stop_button = ttk.Button(bottom, text="Stop", command=self.user_stop, state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, padx=(8, 0))
        self.reset_button = ttk.Button(bottom, text="Reset", command=self.reset, state=tk.DISABLED)
        self.reset_button.pack(side=tk.LEFT, padx=(8, 0))
        self.resync_button = ttk.Button(bottom, text="Resync", command=self.resync, state=tk.DISABLED)
        self.resync_button.pack(side=tk.LEFT, padx=(8, 0))
        self.mic_check_button = ttk.Button(bottom, text="Test Mic", command=self.mic_check, state=tk.DISABLED)
        self.mic_check_button.pack(side=tk.LEFT, padx=(8, 0))
        self.calibrate_button = ttk.Button(bottom, text="Calibrate", command=self.calibrate, state=tk.DISABLED)
        self.calibrate_button.pack(side=tk.LEFT, padx=(8, 0))
        self.sync_button = ttk.Button(bottom, textvariable=self.sync_button_text, command=self._toggle_sync)
        self.sync_button.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Checkbutton(
            bottom,
            text="Auto Reset",
            variable=self.auto_reset_enabled,
            command=self._toggle_auto_reset,
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(bottom, textvariable=self.status_var).pack(side=tk.LEFT, padx=(16, 0), fill=tk.X, expand=True)

    def _bind_master_volume(self) -> None:
        def update(*_args: object) -> None:
            self.settings.set_master_volume(self.master_volume.get())
            self._send_native_master_gain()
            if (
                self.windows_volume is not None
                and not self._syncing_windows_volume
            ):
                try:
                    windows_value = min(1.0, max(0.0, self.master_volume.get()))
                    self.windows_volume.set(windows_value)
                    self._last_windows_volume = windows_value
                except Exception:
                    pass

        self.master_volume.trace_add("write", update)
        update()

    def _send_native_master_gain(self) -> None:
        if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
            self.session.set_master_gain(self.master_volume.get())

    def _send_native_output_gain(self, control: OutputControl) -> None:
        if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
            self.session.set_output_gain(control.item.name, control.volume.get())

    def _send_native_output_delay(self, control: OutputControl) -> None:
        if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
            self.session.set_output_delay(control.item.name, control.delay_ms.get())

    def _send_native_channel_mode(self, control: OutputControl) -> None:
        if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
            self.session.set_output_channel_mode(control.item.name, control.channel_mode.get())

    def _toggle_sync(self) -> None:
        self.sync_enabled.set(not self.sync_enabled.get())
        self.settings.set_sync_enabled(self.sync_enabled.get())
        self._update_sync_button()
        if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
            self.session.set_sync(self.sync_enabled.get())
        self._log(f"Sync {'enabled' if self.sync_enabled.get() else 'disabled'}")

    def _toggle_auto_reset(self) -> None:
        self.settings.set_auto_reset_enabled(self.auto_reset_enabled.get())
        self._dragging_reports.clear()
        self._log(f"Auto reset {'enabled' if self.auto_reset_enabled.get() else 'disabled'}")

    def _update_sync_button(self) -> None:
        if self.sync_enabled.get():
            self.sync_button_text.set("Sync On")
        else:
            self.sync_button_text.set("Sync Off")

    def _log(self, message: str) -> None:
        if not hasattr(self, "log_text"):
            return
        timestamp = f"[{time.strftime('%H:%M:%S')}] "
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, timestamp, "timestamp")
        self.log_text.insert(tk.END, f"{message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _draw_visualizer(self) -> None:
        if not hasattr(self, "visual_canvas"):
            return
        canvas = self.visual_canvas
        canvas.delete("all")
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        active = [
            control
            for control in self.controls
            if control.item.connected and control.enabled.get()
        ]
        if not active:
            canvas.create_text(width // 2, height // 2, text="No active outputs", fill="#666")
            self._redraw_mini_widget()
            self.after(VISUALIZER_REFRESH_MS, self._draw_visualizer)
            return

        row_height = max(22, height // max(1, len(active)))
        label_width = min(120, max(72, width // 3))
        bar_left = label_width + 8
        bar_right = width - 8
        for index, control in enumerate(active):
            top = index * row_height + 4
            center = top + row_height // 2
            name = compact_text(control.item.name, 18)
            canvas.create_text(4, center, text=name, anchor="w", fill="#333")
            draw_level_bar(
                canvas, bar_left, center - 5, bar_right, center + 5,
                self.output_levels.get(control.item.name, 0.0), outline="#aaa", tick_colour="#999",
            )
        self._redraw_mini_widget()
        for name in list(self.output_levels):
            self.output_levels[name] *= VISUALIZER_DECAY
            if self.output_levels[name] < 0.001:
                self.output_levels[name] = 0.0
        self.after(VISUALIZER_REFRESH_MS, self._draw_visualizer)

    def _init_windows_volume(self) -> None:
        try:
            self.windows_volume = WindowsMasterVolume()
            value = self.windows_volume.get()
            self._last_windows_volume = value
            self._syncing_windows_volume = True
            self.master_volume.set(value)
            self._syncing_windows_volume = False
        except Exception as exc:
            self.windows_volume = None
            self.status_var.set(f"Windows volume unavailable: {exc}")

    def _poll_windows_volume(self) -> None:
        # The link must never stay broken: after a failure (sleep, audio service or driver restart,
        # the default device changing) it reconnects on the next recheck and follows Windows again.
        try:
            self._windows_volume_polls += 1
            if self._windows_volume_polls % WINDOWS_VOLUME_RECHECK_POLLS == 0:
                if self.windows_volume is None:
                    self.windows_volume = WindowsMasterVolume()
                    self._last_windows_volume = None
                elif self.windows_volume.default_changed():
                    self.windows_volume.refresh()
                    self._last_windows_volume = None
            if self.windows_volume is not None and self.follow_windows_volume.get():
                value = self.windows_volume.get()
                if self._last_windows_volume is None or abs(value - self._last_windows_volume) > 0.002:
                    self._last_windows_volume = value
                    self._syncing_windows_volume = True
                    self.master_volume.set(value)
                    self._syncing_windows_volume = False
        except Exception:
            self.windows_volume = None
            self._syncing_windows_volume = False
        finally:
            self.after(WINDOWS_VOLUME_POLL_MS, self._poll_windows_volume)

    def _nudge(self, variable: tk.DoubleVar, delta: float, minimum: float, maximum: float) -> None:
        value = min(maximum, max(minimum, variable.get() + delta))
        variable.set(round(value, 4))

    def bind_wheel(self, scale: ttk.Scale, variable: tk.DoubleVar, step: float, minimum: float, maximum: float,
                   on_change=None) -> None:
        """Scrolling over a slider moves it one step per notch, snapped to that step."""
        wheel_step = WheelStepper(variable, step, minimum, maximum)

        def wheel(event: tk.Event) -> str:
            if not scale.instate(["disabled"]) and wheel_step(event.delta) and on_change is not None:
                on_change()
            return "break"

        scale.bind("<MouseWheel>", wheel)

    def _volume_label(self, variable: tk.DoubleVar) -> tk.StringVar:
        label = tk.StringVar()

        def update(*_args: object) -> None:
            label.set(f"{round(variable.get() * 100)}%")

        variable.trace_add("write", update)
        update()
        return label

    def _begin_name_resize(self, event: tk.Event) -> None:
        self._name_resize_start_x = int(event.x_root)
        self._name_resize_start_width = self.output_name_width
        self.bind("<B1-Motion>", self._drag_name_resize)
        self.bind("<ButtonRelease-1>", self._end_name_resize)

    def _drag_name_resize(self, event: tk.Event) -> None:
        delta_chars = round((int(event.x_root) - self._name_resize_start_x) / 8)
        new_width = min(
            MAX_OUTPUT_NAME_WIDTH,
            max(MIN_OUTPUT_NAME_WIDTH, self._name_resize_start_width + delta_chars),
        )
        if new_width == self.output_name_width:
            return
        self.output_name_width = new_width
        self.settings.set_output_name_width(new_width)
        self._render_outputs()

    def _end_name_resize(self, _event: tk.Event) -> None:
        self.unbind("<B1-Motion>")
        self.unbind("<ButtonRelease-1>")

    def refresh_devices(self) -> None:
        previous_source = self.sources[self.source_combo.current()].name if self.sources and self.source_combo.current() >= 0 else None
        # The native engine only captures playback devices (loopback); the Python engine can use inputs too.
        loopback_only = native_engine_path().exists()
        candidates = [
            SourceItem(
                index=0,
                name=device_name(device),
                device=device,
                is_loopback=bool(getattr(device, "isloopback", False)),
            )
            for device in sc.all_microphones(include_loopback=True)
        ]
        self.sources = [source for source in candidates if is_listed_source(source, loopback_only)]
        for index, source in enumerate(self.sources):
            source.index = index
        connected_outputs = [
            OutputItem(index=index, name=device_name(device), device=device, connected=True)
            for index, device in enumerate(
                device
                for device in sc.all_speakers()
                if not is_maf_endpoint(device_name(device)) and not is_virtual_endpoint(device_name(device))
            )
        ]
        connected_names = {output.name for output in connected_outputs}
        for output in connected_outputs:
            endpoint_id = getattr(output.device, "id", None)
            hardware = maf_system.endpoint_hardware_key(str(endpoint_id)) if endpoint_id else None
            renamed_from = self.settings.adopt_renamed(output.name, hardware, connected_names)
            if renamed_from:
                if self.reference_var.get() in renamed_from:
                    self.reference_var.set(output.name)
                if hasattr(self, "log_text"):
                    self._log(f"{output.name} is {', '.join(renamed_from)} renamed; kept its settings")
        for name in connected_names:
            self.settings.remember_output(name)
        for name in [name for name in self.settings.known_outputs if is_virtual_endpoint(name)]:
            self.settings.forget_output(name)
        offline_outputs = [
            OutputItem(index=-1, name=name, device=None, connected=False)
            for name in sorted(self.settings.known_outputs - connected_names)
        ]
        self.outputs = connected_outputs + offline_outputs

        self.source_combo["values"] = [source.label for source in self.sources]
        kept = next((i for i, source in enumerate(self.sources) if source.name == previous_source), None)
        preferred = kept if kept is not None else self._preferred_source_index()
        if preferred is not None:
            self.source_combo.current(preferred)
        elif self.sources:
            self.source_combo.current(0)

        self._render_outputs()
        self.status_var.set(f"Found {len(connected_outputs)} connected outputs")
        if hasattr(self, "log_text"):
            self._log(
                f"Refreshed devices: {len(connected_outputs)} connected, {len(offline_outputs)} offline remembered"
            )

    def _preferred_source_index(self) -> int | None:
        for index, source in enumerate(self.sources):
            if is_maf_endpoint(source.name) and source.is_loopback and source.name.startswith("Speakers"):
                return index
        for index, source in enumerate(self.sources):
            if is_maf_endpoint(source.name) and source.is_loopback:
                return index
        for index, source in enumerate(self.sources):
            if source.is_loopback and source.name.casefold().startswith(VIRTUAL_MAIN_INPUTS):
                return index
        for index, source in enumerate(self.sources):
            if "Virtual Audio Cable" in source.name and not source.is_loopback:
                return index
        for index, source in enumerate(self.sources):
            if "Line 1" in source.name and not source.is_loopback:
                return index
        return None

    def _selected_source(self) -> SourceItem:
        selection = self.source_combo.current()
        if selection < 0:
            raise ValueError("No source selected.")
        return self.sources[selection]

    def _render_outputs(self) -> None:
        for child in self.output_frame.winfo_children():
            child.destroy()
        self.controls = []

        outputs_header = ttk.Label(self.output_frame, text="Outputs", cursor="sb_h_double_arrow")
        outputs_header.grid(row=0, column=0, sticky="ew", padx=(0, 12), pady=(0, 4))
        outputs_header.bind("<ButtonPress-1>", self._begin_name_resize)
        outputs_header.bind("<B1-Motion>", self._drag_name_resize)
        ttk.Label(self.output_frame, text="Speaker volume").grid(
            row=0,
            column=1,
            columnspan=4,
            sticky="w",
            padx=(4, 0),
            pady=(0, 4),
        )
        ttk.Label(self.output_frame, text="Delay ms").grid(
            row=0,
            column=5,
            columnspan=4,
            sticky="w",
            padx=(4, 0),
            pady=(0, 4),
        )
        ttk.Label(self.output_frame, text="Channel").grid(row=0, column=9, sticky="w", padx=(8, 0), pady=(0, 4))
        ttk.Label(self.output_frame, text="EQ").grid(row=0, column=10, sticky="w", padx=(8, 0), pady=(0, 4))
        ttk.Label(self.output_frame, text="Ref").grid(row=0, column=11, sticky="w", padx=(8, 0), pady=(0, 4))
        ttk.Label(self.output_frame, text="Battery").grid(row=0, column=12, sticky="w", padx=(8, 0), pady=(0, 4))
        ttk.Label(self.output_frame, text="Sync").grid(row=0, column=13, sticky="w", padx=(8, 0), pady=(0, 4))

        source_name = ""
        try:
            source_name = self._selected_source().name
        except Exception:
            pass

        row = 1
        for output in self.outputs:
            if is_maf_endpoint(output.name):
                continue
            if output.connected and output.name == source_name:
                continue

            enabled = tk.BooleanVar(value=output.connected and self.settings.output_selected.get(output.name, False))
            speaker = self._open_speaker_volume(output)
            # With the speaker's own volume available, MAF's digital volume for it stays at 100%:
            # turning the speaker itself down keeps the full audio quality.
            volume = tk.DoubleVar(value=1.0 if speaker else self.settings.output_volume.get(output.name, 1.0))
            delay_ms = tk.DoubleVar(value=self.settings.output_delay_ms.get(output.name, 0.0))
            channel_mode = tk.StringVar(value=self.settings.output_channel_mode.get(output.name, DEFAULT_CHANNEL_MODE))
            status = tk.StringVar(value="idle" if output.connected else "offline")
            control = OutputControl(output, enabled, volume, delay_ms, channel_mode, status)
            control.eq = self.settings.output_eq.get(output.name, FLAT_EQ)
            control.eq_text = tk.StringVar(value=self._eq_button_text(control.eq))
            battery = self.battery_levels.get(output.name)
            control.battery_text = tk.StringVar(value=f"{battery}%" if battery is not None and output.connected else "-")
            if speaker:
                control.speaker = speaker
                control.speaker_volume = tk.DoubleVar(value=round(speaker.get(), 4))
                self._bind_speaker_volume(control)
            self.controls.append(control)
            self._bind_output_settings(control)
            shown_volume = control.speaker_volume or volume
            volume_max = 1.0 if control.speaker_volume else 1.5

            ttk.Checkbutton(
                self.output_frame,
                text=compact_text(
                    f"[{output.index}] {output.name}" if output.connected else output.name,
                    self.output_name_width,
                ),
                width=self.output_name_width,
                variable=enabled,
                command=lambda control=control: self._toggle_output_selected(control),
                state=tk.NORMAL if output.connected else tk.DISABLED,
            ).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=7)
            ttk.Button(
                self.output_frame,
                text="-",
                width=3,
                command=lambda variable=shown_volume, top=volume_max: self._nudge(variable, -VOLUME_STEP, 0.0, top),
                state=tk.NORMAL if output.connected else tk.DISABLED,
            ).grid(row=row, column=1, sticky="e", padx=(4, 2), pady=7)
            volume_scale = ttk.Scale(
                self.output_frame,
                from_=0.0,
                to=volume_max,
                variable=shown_volume,
                orient=tk.HORIZONTAL,
                length=145,
                state=tk.NORMAL if output.connected else tk.DISABLED,
            )
            volume_scale.grid(row=row, column=2, sticky="ew", padx=(4, 4), pady=7)
            self.bind_wheel(volume_scale, shown_volume, WHEEL_VOLUME_STEP, 0.0, volume_max)
            ttk.Button(
                self.output_frame,
                text="+",
                width=3,
                command=lambda variable=shown_volume, top=volume_max: self._nudge(variable, VOLUME_STEP, 0.0, top),
                state=tk.NORMAL if output.connected else tk.DISABLED,
            ).grid(row=row, column=3, sticky="w", padx=(2, 8), pady=7)
            ttk.Label(self.output_frame, textvariable=self._volume_label(shown_volume), width=5).grid(
                row=row,
                column=4,
                sticky="w",
                padx=(0, 14),
            )
            ttk.Button(
                self.output_frame,
                text="-5",
                width=4,
                command=lambda variable=delay_ms: self._nudge(variable, -DELAY_STEP_MS, MIN_DELAY_MS, MAX_DELAY_MS),
                state=tk.NORMAL if output.connected else tk.DISABLED,
            ).grid(row=row, column=5, sticky="e", padx=(4, 2), pady=7)
            delay_scale = ttk.Scale(
                self.output_frame,
                from_=MIN_DELAY_MS,
                to=MAX_DELAY_MS,
                variable=delay_ms,
                orient=tk.HORIZONTAL,
                length=155,
                state=tk.NORMAL if output.connected else tk.DISABLED,
            )
            delay_scale.grid(row=row, column=6, sticky="ew", padx=(4, 4), pady=7)
            self.bind_wheel(delay_scale, delay_ms, WHEEL_DELAY_STEP_MS, MIN_DELAY_MS, MAX_DELAY_MS)
            ttk.Button(
                self.output_frame,
                text="+5",
                width=4,
                command=lambda variable=delay_ms: self._nudge(variable, DELAY_STEP_MS, MIN_DELAY_MS, MAX_DELAY_MS),
                state=tk.NORMAL if output.connected else tk.DISABLED,
            ).grid(row=row, column=7, sticky="w", padx=(2, 8), pady=7)
            ttk.Label(self.output_frame, textvariable=self._delay_label(delay_ms), width=9).grid(
                row=row,
                column=8,
                sticky="w",
            )
            channel_combo = ttk.Combobox(
                self.output_frame,
                textvariable=channel_mode,
                values=CHANNEL_MODES,
                state="readonly" if output.connected else tk.DISABLED,
                width=8,
            )
            channel_combo.bind("<<ComboboxSelected>>", lambda _event, control=control: self._set_output_channel_mode(control))
            channel_combo.grid(row=row, column=9, sticky="w", padx=(8, 0), pady=7)
            ttk.Button(
                self.output_frame,
                textvariable=control.eq_text,
                width=5,
                command=lambda name=output.name: self.open_eq_dialog(name),
            ).grid(row=row, column=10, sticky="w", padx=(8, 0), pady=7)
            ttk.Radiobutton(
                self.output_frame,
                variable=self.reference_var,
                value=output.name,
                state=tk.NORMAL if output.connected else tk.DISABLED,
            ).grid(row=row, column=11, padx=(8, 0), pady=7)
            ttk.Label(self.output_frame, textvariable=control.battery_text, width=6).grid(
                row=row, column=12, sticky="w", padx=(8, 0))
            if output.connected:
                ttk.Label(self.output_frame, textvariable=status, width=34).grid(
                    row=row,
                    column=13,
                    sticky="w",
                    padx=(8, 0),
                )
            else:
                offline_cell = ttk.Frame(self.output_frame)
                offline_cell.grid(row=row, column=13, sticky="w", padx=(8, 0))
                ttk.Label(offline_cell, textvariable=status, width=12).pack(side=tk.LEFT)
                ttk.Button(
                    offline_cell,
                    text="Delete",
                    command=lambda name=output.name: self._forget_output(name),
                ).pack(side=tk.LEFT, padx=(6, 0))
            row += 1

        self.output_frame.columnconfigure(0, weight=0, minsize=(self.output_name_width * 8) + 24)
        self.output_frame.columnconfigure(2, weight=0)
        self.output_frame.columnconfigure(6, weight=0)
        self.output_frame.columnconfigure(9, weight=0)
        self.output_frame.columnconfigure(10, weight=0)
        self.output_frame.columnconfigure(13, weight=1)
        self._ensure_reference()

    def _ensure_reference(self) -> None:
        # Loudness matching needs a reference speaker; default to the first selected one.
        selected = [control.item.name for control in self.controls if control.item.connected and control.enabled.get()]
        if selected and self.reference_var.get() not in selected:
            self.reference_var.set(selected[0])

    # ---- Equaliser ------------------------------------------------------------------------------

    @staticmethod
    def _eq_button_text(eq) -> str:
        return "EQ" if tuple(eq) == FLAT_EQ else "EQ *"

    def open_eq_dialog(self, name: str) -> None:
        if self.eq_dialog and self.eq_dialog.winfo_exists():
            self.eq_dialog.destroy()
        self.eq_dialog = EqDialog(self, name)

    def output_eq(self, name: str) -> tuple[float, float, float]:
        return self.settings.output_eq.get(name, FLAT_EQ)

    def set_output_eq(self, name: str, eq) -> None:
        eq = clamp_eq(eq)
        names = set(self.settings.known_outputs) | {control.item.name for control in self.controls} if self.eq_linked.get() else {name}
        for target in names:
            self.settings.set_output_eq(target, eq)
            for control in self.controls:
                if control.item.name == target:
                    control.eq = eq
                    if control.eq_text is not None:
                        control.eq_text.set(self._eq_button_text(eq))
            if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
                self.session.set_output_eq(target, eq)

    def set_eq_linked(self, linked: bool, source_name: str) -> None:
        self.eq_linked.set(linked)
        self.settings.set_option("eq_linked", bool(linked))
        if linked:
            # Linking copies the speaker being edited to all the others.
            self.set_output_eq(source_name, self.output_eq(source_name))
            self._log(f"EQ linked: every speaker uses {eq_summary(self.output_eq(source_name))}")

    def _open_speaker_volume(self, output: OutputItem) -> SpeakerVolume | None:
        endpoint_id = getattr(output.device, "id", None) if output.connected else None
        if not endpoint_id:
            return None
        try:
            return SpeakerVolume(str(endpoint_id))
        except Exception:
            return None

    def _bind_speaker_volume(self, control: OutputControl) -> None:
        def update(*_args: object) -> None:
            if self._syncing_speaker_volume or control.speaker is None:
                return
            try:
                control.speaker.set(control.speaker_volume.get())
            except Exception:
                control.speaker = None

        control.speaker_volume.trace_add("write", update)

    def _poll_speaker_volumes(self) -> None:
        # Follows the speakers' own buttons (and any other app) changing their volume.
        try:
            for control in self.controls:
                if control.speaker is None or control.speaker_volume is None:
                    continue
                try:
                    value = control.speaker.get()
                except Exception:
                    control.speaker = None
                    continue
                if abs(value - control.speaker_volume.get()) > 0.004:
                    self._syncing_speaker_volume = True
                    try:
                        control.speaker_volume.set(round(value, 4))
                    finally:
                        self._syncing_speaker_volume = False
        finally:
            self.after(SPEAKER_VOLUME_POLL_MS, self._poll_speaker_volumes)

    def _bind_output_settings(self, control: OutputControl) -> None:
        def update_volume(*_args: object) -> None:
            self.settings.set_output_volume(control.item.name, control.volume.get())
            self._send_native_output_gain(control)

        def update_delay(*_args: object) -> None:
            self.settings.set_output_delay_ms(control.item.name, control.delay_ms.get())
            self._sync_delay_floor()
            self._send_native_output_delay(control)

        def update_channel(*_args: object) -> None:
            self.settings.set_output_channel_mode(control.item.name, control.channel_mode.get())
            self._send_native_channel_mode(control)

        control.volume.trace_add("write", update_volume)
        control.delay_ms.trace_add("write", update_delay)
        control.channel_mode.trace_add("write", update_channel)
        update_volume()
        update_delay()
        update_channel()

    def _set_output_channel_mode(self, control: OutputControl) -> None:
        self.settings.set_output_channel_mode(control.item.name, control.channel_mode.get())
        self._log(f"Channel for {control.item.name}: {control.channel_mode.get()}")

    def _toggle_output_selected(self, control: OutputControl) -> None:
        if not control.item.connected:
            control.enabled.set(False)
            return
        self.settings.set_output_selected(control.item.name, control.enabled.get())
        self._sync_delay_floor()
        self._log(f"{'Selected' if control.enabled.get() else 'Deselected'} output: {control.item.name}")

    def _forget_output(self, name: str) -> None:
        self.settings.forget_output(name)
        self.outputs = [output for output in self.outputs if output.name != name]
        self._render_outputs()
        self._log(f"Deleted offline device from history: {name}")

    def _sync_delay_floor(self) -> None:
        active = [
            control.delay_ms.get()
            for control in self.controls
            if control.item.connected and control.enabled.get()
        ]
        floor = min(active) if active else 0.0
        self.settings.set_delay_floor_ms(floor)

    def _delay_label(self, variable: tk.DoubleVar) -> tk.StringVar:
        label = tk.StringVar()

        def update(*_args: object) -> None:
            label.set(f"{int(variable.get())} ms")

        variable.trace_add("write", update)
        update()
        return label

    def start(self) -> None:
        if self.session and self.session.is_alive():
            return

        self._reset_pending = False
        self._restart_scheduled = False
        self._calibration_busy = False
        self._dragging_reports.clear()
        selected = [control for control in self.controls if control.item.connected and control.enabled.get()]
        blocked = [control.item.name for control in selected if is_maf_endpoint(control.item.name)]
        if blocked:
            messagebox.showerror(
                APP_NAME,
                "MAF cannot fan out to its own virtual output. Select only physical or Bluetooth outputs.",
            )
            return
        if not selected:
            messagebox.showwarning(APP_NAME, "Select at least one output device.")
            return

        self._sync_delay_floor()

        try:
            source = self._selected_source()
        except Exception as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return

        self.stop_event = threading.Event()
        engine_path = native_engine_path()
        if engine_path.exists():
            self.session = NativeFanoutSession(
                source=source,
                controls=selected,
                stop_event=self.stop_event,
                status_queue=self.status_queue,
                engine_path=engine_path,
                master_gain=self.master_volume.get(),
                sync_enabled=self.sync_enabled.get(),
                calibration_mic=self.settings.calibration_mic,
            )
            self._log(f"Using native engine: {engine_path}")
        else:
            self.session = FanoutSession(
                source=source,
                controls=selected,
                settings=self.settings,
                stop_event=self.stop_event,
                status_queue=self.status_queue,
            )
            self._log("Native engine not found; using Python engine")
        self.session.start()
        self.start_button.configure(state=tk.DISABLED)
        self.stop_button.configure(state=tk.NORMAL)
        self.reset_button.configure(state=tk.NORMAL)
        self.resync_button.configure(state=tk.NORMAL)
        self._set_calibration_buttons(isinstance(self.session, NativeFanoutSession))
        self.status_var.set("Starting...")
        self.output_levels = {control.item.name: 0.0 for control in selected}
        self._log("Started fanout: " + ", ".join(control.item.name for control in selected))

    def stop(self, status: str = "Stopping...") -> None:
        if self.stop_event:
            self.stop_event.set()
        self.settings.set_delay_floor_ms(0.0)
        self.start_button.configure(state=tk.NORMAL)
        self.stop_button.configure(state=tk.DISABLED)
        self.reset_button.configure(state=tk.DISABLED)
        self.resync_button.configure(state=tk.DISABLED)
        self._set_calibration_buttons(False)
        self.status_var.set(status)
        self._log(status)

    def _set_calibration_buttons(self, enabled: bool) -> None:
        state = tk.NORMAL if enabled else tk.DISABLED
        self.mic_check_button.configure(state=state)
        self.calibrate_button.configure(state=state)

    def mic_check(self) -> None:
        if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
            self.session.mic_check()

    def calibrate(self) -> None:
        if not (isinstance(self.session, NativeFanoutSession) and self.session.is_alive()):
            return
        if not messagebox.askokcancel(
            APP_NAME,
            "Calibration mutes the music for about 12 seconds and plays a short sweep on each speaker, "
            "three times. Then it evens out the speakers' loudness by turning the louder ones down "
            "(a few more short sweeps).\n\nPut the laptop where you usually listen, keep the room quiet, then press OK.",
        ):
            return
        self.session.calibrate()

    def _handle_calibration_event(self, event: dict) -> None:
        kind = event.get("event")
        name = str(event.get("name", ""))
        detail = str(event.get("detail", ""))
        if kind == "start":
            self._calibration_busy = True
            self._calibration_mode = str(event.get("mode", ""))
            self._calibration_levels = {}
            self._set_calibration_buttons(False)
            if self._calibration_mode == "levels":
                self.status_var.set("Matching loudness: measuring...")
                return
            self._calibration_report = []
            self._loudness = None
            if self._calibration_mode == "calibrate":
                self._log("Calibration started")
                self.status_var.set("Calibrating: checking the microphone...")
            else:
                self._log("Microphone test started")
                self.status_var.set("Testing the microphone...")
        elif kind == "mic":
            if self._calibration_mode != "levels":
                raw = " (unprocessed)" if event.get("raw") else ""
                self._log(f"Microphone: {name}{raw}")
        elif kind == "warning":
            if self._calibration_mode != "levels":
                self._calibration_report.append(f"Warning: {detail}")
            self._log(f"Microphone warning: {detail}")
        elif kind == "mic_ok":
            if self._calibration_mode != "levels":
                self._log(f"Microphone OK, level {event.get('level_dbfs', 0):.0f} dBFS")
        elif kind == "playing":
            if self._calibration_mode != "levels":
                self.status_var.set("Calibrating: playing sweeps...")
        elif kind == "dev":
            if "level_db" in event and event.get("level_reliable", True):
                self._calibration_levels[name] = float(event["level_db"])
            status = event.get("status")
            if self._calibration_mode == "levels":
                if "level_db" in event:
                    self._log(f"Loudness {name}: {float(event['level_db']):.1f} dB")
                return
            if status == "ok":
                line = f"{name}: {event.get('latency_ms', 0):.1f} ms (spread {event.get('spread_ms', 0):.1f} ms)"
            elif status == "unknown":
                return
            else:
                line = f"{name}: {detail}"
            self._calibration_report.append(line)
            self._log(f"Calibration {line}")
        elif kind == "delay":
            for control in self.controls:
                if control.item.name == name:
                    control.delay_ms.set(round(float(event.get("ms", 0.0)), 1))
                    break
            self._calibration_report.append(f"{name}: delay set to {event.get('ms', 0):.1f} ms")
        elif kind in ("done", "fail"):
            self._calibration_busy = False
            code = str(event.get("code", ""))
            self._log(f"Calibration {kind}: {code} {detail}")
            if self._calibration_mode == "levels":
                self._on_loudness_measured(kind == "done" and code == "LEVELS", detail)
                return
            if kind == "fail" and code == "STOPPED":
                self._set_calibration_buttons(self._native_running())
                self.status_var.set(detail)
                return
            if kind == "fail":
                title = "Microphone problem" if code.startswith("MIC_") else "Calibration failed"
                self._show_calibration_result(messagebox.showwarning, title, detail)
                return
            show = messagebox.showinfo if event.get("applied") or code == "MIC_OK" else messagebox.showwarning
            if self._calibration_mode == "calibrate" and self._start_loudness_match(show, detail):
                return
            self._show_calibration_result(show, APP_NAME, detail)

    def _native_running(self) -> bool:
        return isinstance(self.session, NativeFanoutSession) and self.session.is_alive()

    def _show_calibration_result(self, show, title: str, detail: str) -> None:
        self._set_calibration_buttons(self._native_running())
        self.status_var.set(detail)
        report = "\n".join(self._calibration_report)
        show(title, detail + (f"\n\n{report}" if report else ""))

    def _speaker_control(self, name: str) -> OutputControl | None:
        return next((control for control in self.controls if control.item.name == name and control.speaker), None)

    def _start_loudness_match(self, show, detail: str) -> bool:
        """Starts evening out the speakers' loudness; False (with a note in the report) when it cannot."""
        session_names = [control.item.name for control in self.session.controls] if self._native_running() else []
        levels = {name: self._calibration_levels[name] for name in session_names if name in self._calibration_levels}
        if len(session_names) < 2:
            return False
        if len(levels) < len(session_names):
            self._calibration_report.append("Loudness: not every speaker was measured, so volumes were left alone.")
            return False
        missing = [name for name in levels if self._speaker_control(name) is None]
        if missing:
            self._calibration_report.append(f"Loudness: Windows does not expose the volume of {', '.join(missing)}.")
            return False
        speakers = {name: self._speaker_control(name).speaker for name in levels}
        try:
            matcher = LoudnessMatcher(
                levels,
                {name: speaker.get_db() for name, speaker in speakers.items()},
                {name: (speaker.min_db, speaker.max_db) for name, speaker in speakers.items()},
                reference=self.reference_var.get(),
            )
            start_volume = {name: speaker.get() for name, speaker in speakers.items()}
        except Exception as exc:
            self._calibration_report.append(f"Loudness: could not read the speaker volumes ({exc}).")
            return False
        if matcher.worst_gap() <= LoudnessMatcher.TOLERANCE_DB:
            self._calibration_report.append(f"Loudness: already even (within {matcher.worst_gap():.1f} dB).")
            return False
        self._loudness = matcher
        self._loudness_start_volume = start_volume
        self._loudness_result = (show, detail)
        self._calibration_report.append(f"Loudness reference: {matcher.reference} (its volume stays as it is).")
        self._log(f"Matching loudness to {matcher.reference}: " + ", ".join(
            f"{name} {matcher.gap(name):+.1f} dB" for name in levels if name != matcher.reference))
        self._apply_loudness_plan()
        return True

    def _apply_loudness_plan(self) -> None:
        matcher = self._loudness
        changes = matcher.plan() if matcher else {}
        if not changes:
            self._finish_loudness_match()
            return
        for name, target_db in changes.items():
            control = self._speaker_control(name)
            if control is None:
                continue
            try:
                control.speaker.set_db(target_db)
                matcher.applied(name, control.speaker.get_db())
            except Exception as exc:
                self._log(f"Could not set the volume of {name}: {exc}")
        self.status_var.set("Matching loudness: checking...")
        # Let the speakers take the new volume before measuring again.
        self.after(800, self._measure_loudness)

    def _measure_loudness(self) -> None:
        if self._loudness and self._native_running():
            self.session.measure_levels()
        elif self._loudness:
            self._calibration_report.append("Loudness: MAF stopped before the check finished.")
            self._finish_loudness_match()

    def _on_loudness_measured(self, ok: bool, detail: str) -> None:
        matcher = self._loudness
        if matcher is None:
            self._set_calibration_buttons(self._native_running())
            return
        if not ok:
            self._calibration_report.append(f"Loudness: the check did not finish ({detail})")
            self._finish_loudness_match()
            return
        matcher.measured(self._calibration_levels)
        if matcher.worst_gap() <= LoudnessMatcher.TOLERANCE_DB:
            self._finish_loudness_match()
            return
        self._apply_loudness_plan()

    def _finish_loudness_match(self) -> None:
        matcher = self._loudness
        self._loudness = None
        if matcher is not None:
            for name, before in self._loudness_start_volume.items():
                control = self._speaker_control(name)
                try:
                    now = control.speaker.get() if control else before
                except Exception:
                    now = before
                if abs(now - before) >= 0.005:
                    self._calibration_report.append(f"{name}: speaker volume {before:.0%} -> {now:.0%}")
            gap = matcher.worst_gap()
            if gap <= LoudnessMatcher.TOLERANCE_DB:
                self._calibration_report.append(f"Loudness matched (within {gap:.1f} dB).")
            else:
                self._calibration_report.append(
                    f"Loudness: still {gap:.1f} dB apart; a speaker may already be at full volume, "
                    "or its volume steps are too coarse.")
            self._log(self._calibration_report[-1])
        show, detail = self._loudness_result
        self._show_calibration_result(show, APP_NAME, detail)

    def resync(self) -> None:
        # Native engine: realign every output in place, without reopening the speakers.
        if isinstance(self.session, NativeFanoutSession) and self.session.is_alive():
            self.session.resync()
            self._log("Resync requested")
            return
        self.reset(reason="Resync")

    def reset(self, reason: str = "Manual reset") -> None:
        if self.session and self.session.is_alive():
            self._reset_pending = True
            self._restart_scheduled = False
            self._dragging_reports.clear()
            self._log(f"Reset requested: {reason}")
            self.stop(status=f"Resetting: {reason}")
            return
        self.start()

    def _restart_after_reset(self) -> None:
        self._restart_scheduled = False
        if not self._reset_pending:
            return
        self._reset_pending = False
        self.status_var.set("Restarting...")
        self.start()

    def _maybe_auto_reset(self, name: str, text: str) -> None:
        if not self.auto_reset_enabled.get() or not self.sync_enabled.get():
            return
        if self._reset_pending or self._restart_scheduled:
            return
        if not (self.session and self.session.is_alive()):
            return

        if text.startswith("dragging"):
            count = self._dragging_reports.get(name, 0) + 1
            self._dragging_reports[name] = count
        else:
            self._dragging_reports[name] = 0
            return

        now = time.monotonic()
        if count < AUTO_RESET_DRAGGING_REPORTS:
            return
        if now - self._last_auto_reset < AUTO_RESET_COOLDOWN_SECONDS:
            return

        self._last_auto_reset = now
        self._log(f"Auto reset triggered: {name} reported dragging")
        self.reset(reason=f"{name} dragging")

    def _poll_status(self) -> None:
        while True:
            try:
                event = self.status_queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(event, tuple) and event:
                if event[0] == "status" and len(event) >= 2:
                    text = str(event[1])
                    self.status_var.set(text)
                    if not text.startswith("Running:") or "blocks/s" not in text:
                        self._log(text)
                elif event[0] == "status_bar" and len(event) >= 2:
                    self.status_var.set(str(event[1]))
                elif event[0] == "link_slip" and len(event) >= 3:
                    self._on_link_slip(str(event[1]), str(event[2]))
                elif event[0] == "calibration" and len(event) >= 2 and isinstance(event[1], dict):
                    self._handle_calibration_event(event[1])
                elif event[0] == "driver_status" and len(event) >= 2:
                    self._on_driver_status(event[1])
                elif event[0] == "show_main":
                    self.show_main_window()
                elif event[0] == "tray" and len(event) >= 2:
                    self._on_tray(str(event[1]))
                elif event[0] == "hotkey" and len(event) >= 2:
                    self._on_hotkey(int(event[1]))
                elif event[0] == "battery" and len(event) >= 2:
                    self._on_battery(event[1])
                elif event[0] == "driver_install_done" and len(event) >= 3:
                    self._on_driver_install_done(int(event[1]), str(event[2]))
                elif event[0] == "device_status" and len(event) >= 3:
                    name = str(event[1])
                    text = str(event[2])
                    for control in self.controls:
                        if control.item.name == name:
                            control.status.set(text)
                            break
                    self._maybe_auto_reset(name, text)
                elif event[0] == "device_level" and len(event) >= 3:
                    name = str(event[1])
                    try:
                        level = float(event[2])
                    except Exception:
                        level = 0.0
                    self.output_levels[name] = max(self.output_levels.get(name, 0.0), level)
            else:
                self.status_var.set(str(event))

        if self.session and not self.session.is_alive():
            self.settings.set_delay_floor_ms(0.0)
            if not self._reset_pending and self._should_auto_restart_native():
                self._reset_pending = True
                self._restart_scheduled = False
                self._log("Native engine stopped unexpectedly; restarting")
            if self._reset_pending:
                self.start_button.configure(state=tk.DISABLED)
                self.stop_button.configure(state=tk.DISABLED)
                self.reset_button.configure(state=tk.DISABLED)
                self.resync_button.configure(state=tk.DISABLED)
                self._set_calibration_buttons(False)
                if not self._restart_scheduled:
                    self._restart_scheduled = True
                    self.after(RESET_RESTART_DELAY_MS, self._restart_after_reset)
            else:
                current_status = self.status_var.get()
                self.session = None
                self.start_button.configure(state=tk.NORMAL)
                self.stop_button.configure(state=tk.DISABLED)
                self.reset_button.configure(state=tk.DISABLED)
                self.resync_button.configure(state=tk.DISABLED)
                self._set_calibration_buttons(False)
                self._dragging_reports.clear()
                if not (current_status.startswith("Error:") or current_status.startswith("Output failed:")):
                    self.status_var.set("Stopped")
                    self._log("Stopped")

        self.after(200, self._poll_status)

    def _should_auto_restart_native(self) -> bool:
        if not (isinstance(self.session, NativeFanoutSession) and self.session.unexpected_exit):
            return False
        now = time.monotonic()
        while self._native_restarts and now - self._native_restarts[0] > NATIVE_AUTO_RESTART_WINDOW_SECONDS:
            self._native_restarts.popleft()
        if len(self._native_restarts) >= NATIVE_AUTO_RESTART_LIMIT:
            self._log("Native engine keeps stopping; not restarting again automatically")
            return False
        self._native_restarts.append(now)
        return True

    def check_driver(self) -> None:
        if self._driver_checking:
            return
        self._driver_checking = True
        if self.driver_dialog:
            self.driver_dialog.set_busy("Checking the driver...")

        def worker() -> None:
            self.status_queue.put(("driver_status", maf_driver.query_status()))

        threading.Thread(target=worker, name="MAFDriverStatus", daemon=True).start()

    def _on_driver_status(self, status: dict | None) -> None:
        self._driver_checking = False
        summary = maf_driver.summarize(status)
        previous = self.driver_summary
        self.driver_summary = summary
        self.driver_button_text.set("Driver" if summary.level == maf_driver.OK else "Driver (!)")
        if summary.level != maf_driver.OK and (previous is None or previous.headline != summary.headline):
            self._log(f"Driver: {summary.headline}")
        if self.driver_dialog:
            self.driver_dialog.show_summary(summary)
        first_check = self._driver_first_check
        self._driver_first_check = False
        if first_check and summary.level == maf_driver.ERROR and not any(is_maf_endpoint(s.name) for s in self.sources):
            self.open_driver_dialog()

    def open_driver_dialog(self) -> None:
        if self.driver_dialog and self.driver_dialog.winfo_exists():
            self.driver_dialog.lift()
            self.driver_dialog.focus_set()
            return
        self.driver_dialog = DriverDialog(self)
        if self.driver_summary:
            self.driver_dialog.show_summary(self.driver_summary)
        if not self._driver_installing:
            self.check_driver()

    def install_driver(self, clean: bool) -> None:
        if self._driver_installing:
            return
        text = (
            "Windows will ask for administrator permission.\n\n"
            "Sound through the MAF output stops for a few seconds while the driver is replaced; "
            "MAF reconnects by itself."
        )
        if clean:
            text += "\n\nA clean reinstall removes the MAF device first, so Windows may switch the default output. MAF sets it back."
        if not messagebox.askokcancel("Install MAF driver", text, parent=self.driver_dialog or self):
            return
        self._driver_installing = True
        if self.driver_dialog:
            self.driver_dialog.set_busy("Installing... approve the administrator prompt, then wait for the PowerShell window to close.")
        self._log("Driver: installing" + (" (clean)" if clean else ""))

        def worker() -> None:
            try:
                code, log = maf_driver.run_install_elevated(clean=clean)
            except Exception as exc:  # keep the UI usable whatever happens
                code, log = maf_driver.EXIT_FAILED, str(exc)
            self.status_queue.put(("driver_install_done", code, log))

        threading.Thread(target=worker, name="MAFDriverInstall", daemon=True).start()

    def _on_driver_install_done(self, code: int, log: str) -> None:
        self._driver_installing = False
        level, message = maf_driver.exit_code_message(code)
        self._log(f"Driver: {message}")
        if self.driver_dialog and self.driver_dialog.winfo_exists():
            self.driver_dialog.show_install_result(level, message, log)
        elif level == maf_driver.ERROR:
            messagebox.showerror("MAF driver", message, parent=self)
        self.check_driver()
        self.after(1500, self.refresh_devices)

    # ---- Start/stop by the user -----------------------------------------------------------------

    def user_start(self) -> None:
        self._user_stopped = False
        self.start()

    def user_stop(self) -> None:
        # Auto reconnect leaves MAF alone until the user starts it again.
        self._user_stopped = True
        self.stop()

    # ---- Settings ---------------------------------------------------------------------------------

    def open_settings_dialog(self) -> None:
        if self.settings_dialog and self.settings_dialog.winfo_exists():
            self.settings_dialog.lift()
            return
        self.settings_dialog = SettingsDialog(self)

    def set_auto_reconnect(self, enabled: bool) -> None:
        self.auto_reconnect.set(enabled)
        self.settings.set_option("auto_reconnect", bool(enabled))
        self._log(f"Auto reconnect {'on' if enabled else 'off'}")

    def set_hotkeys_enabled(self, enabled: bool) -> list[str]:
        self.hotkeys_enabled.set(enabled)
        self.settings.set_option("hotkeys_enabled", bool(enabled))
        return self._apply_hotkeys()

    # ---- Tray, hotkeys, second launches ----------------------------------------------------------

    def start_integrations(self, start_minimised: bool = False) -> None:
        """Tray icon and hotkeys; separate from __init__ so tests can build the window without them."""
        self.tray = maf_system.TrayIcon(
            {
                "open": lambda: self.status_queue.put(("show_main",)),
                "toggle": lambda: self.status_queue.put(("tray", "toggle")),
                "resync": lambda: self.status_queue.put(("tray", "resync")),
                "quit": lambda: self.status_queue.put(("tray", "quit")),
            },
            self.is_running,
        )
        if not self.tray.start():
            self.tray = None
            self._log("Tray icon unavailable")
        self._apply_hotkeys()
        if start_minimised:
            self.after(300, self.iconify)

    def _apply_hotkeys(self) -> list[str]:
        if self.hotkeys:
            self.hotkeys.stop()
            self.hotkeys = None
        if not self.hotkeys_enabled.get():
            return []
        self.hotkeys = maf_system.GlobalHotkeys(lambda hotkey_id: self.status_queue.put(("hotkey", hotkey_id)))
        failed = self.hotkeys.start()
        if failed:
            self._log("Shortcuts taken by another app: " + ", ".join(failed))
        return failed

    def _on_hotkey(self, hotkey_id: int) -> None:
        if hotkey_id == 1:
            self.toggle_running()
        elif hotkey_id == 2:
            self.resync()
        elif hotkey_id == 3:
            if self.state() == "normal" and self.focus_displayof() is not None:
                self.iconify()
            else:
                self.show_main_window()

    def _on_tray(self, action: str) -> None:
        if action == "toggle":
            self.toggle_running()
        elif action == "resync":
            self.resync()
        elif action == "quit":
            self._on_close()

    # ---- Auto reconnect ----------------------------------------------------------------------------

    def _poll_auto_reconnect(self) -> None:
        try:
            if self.auto_reconnect.get() and not self._user_stopped and not self._reset_pending \
                    and not self._calibration_busy and self._loudness is None and not self._driver_installing:
                self._auto_reconnect_step()
        except Exception as exc:
            self._log(f"Auto reconnect: {exc}")
        finally:
            self.after(AUTO_RECONNECT_POLL_MS, self._poll_auto_reconnect)

    def _auto_reconnect_step(self) -> None:
        connected = {
            device_name(device)
            for device in sc.all_speakers()
            if not is_maf_endpoint(device_name(device)) and not is_virtual_endpoint(device_name(device))
        }
        if self._last_connected_names is not None and connected != self._last_connected_names:
            arrived = sorted(connected - self._last_connected_names)
            if arrived:
                self._log("Connected: " + ", ".join(arrived))
            self.refresh_devices()
        self._last_connected_names = connected
        wanted = [control for control in self.controls if control.item.connected and control.enabled.get()]
        if not wanted or self.source_combo.current() < 0:
            return
        if not self.is_running():
            # Back off so a start that keeps failing (no MAF source, engine error) does not loop.
            if self.session is None and time.monotonic() - self._last_auto_start >= AUTO_START_BACKOFF_SECONDS:
                self._last_auto_start = time.monotonic()
                self._log("Auto reconnect: starting with " + ", ".join(control.item.name for control in wanted))
                self.start()
            return
        if isinstance(self.session, NativeFanoutSession):
            playing = {control.item.name for control in self.session.controls}
            missing = [control.item.name for control in wanted if control.item.name not in playing]
            if missing:
                self.reset(reason="adding " + ", ".join(missing))

    # ---- Battery ------------------------------------------------------------------------------------

    def _poll_battery(self) -> None:
        try:
            if not self._battery_busy:
                ids = {
                    str(getattr(output.device, "id", "")).lower(): output.name
                    for output in self.outputs
                    if output.connected and getattr(output.device, "id", None)
                }
                if ids:
                    self._battery_busy = True

                    def worker() -> None:
                        levels = maf_system.query_battery_levels(list(ids))
                        self.status_queue.put(("battery", {ids[key]: value for key, value in levels.items() if key in ids}))

                    threading.Thread(target=worker, name="MAFBattery", daemon=True).start()
        finally:
            self.after(BATTERY_POLL_MS, self._poll_battery)

    def _on_link_slip(self, name: str, text: str) -> None:
        """A speaker fell behind (caught up smoothly, or skipped). Repeats mean its Bluetooth link is busy."""
        self._log(text)
        now = time.monotonic()
        self._link_slips.append((now, name))
        while self._link_slips and now - self._link_slips[0][0] > LINK_SLIP_WINDOW_SECONDS:
            self._link_slips.popleft()
        count = sum(1 for _when, slipped in self._link_slips if slipped == name)
        if count >= LINK_SLIP_WARN_COUNT and now - self._last_link_warning > LINK_SLIP_WINDOW_SECONDS:
            self._last_link_warning = now
            message = (f"Bluetooth link struggling on {name}: switch off nearby Bluetooth devices or other phones/laptops "
                       f"it is connected to, or move it closer.")
            self.status_var.set(message)
            self._log(message)

    def _on_battery(self, levels: dict[str, int]) -> None:
        self._battery_busy = False
        self.battery_levels = dict(levels)
        selected = {control.item.name for control in self.controls if control.enabled.get()}
        for control in self.controls:
            if control.battery_text is None:
                continue
            value = levels.get(control.item.name)
            control.battery_text.set(f"{value}%" if value is not None and control.item.connected else "-")
        for name, value in levels.items():
            if value <= LOW_BATTERY_PERCENT and name in selected and name not in self._low_battery_warned:
                self._low_battery_warned.add(name)
                message = f"{name} battery is at {value}%."
                self._log(message)
                if self.tray:
                    self.tray.notify(message, "MAF: low battery")
            elif value >= LOW_BATTERY_PERCENT + 5:
                self._low_battery_warned.discard(name)

    def _on_main_unmap(self, event: tk.Event) -> None:
        if event.widget is self:
            # The state reads "iconic" only once the minimise has finished.
            self.after_idle(self._show_mini_widget_if_minimised)

    def _show_mini_widget_if_minimised(self) -> None:
        if self.state() != "iconic":
            return
        if not (self.mini_widget and self.mini_widget.winfo_exists()):
            self.mini_widget = MiniWidget(self)
        self.mini_widget.show()

    def _on_main_map(self, event: tk.Event) -> None:
        if event.widget is self and self.mini_widget and self.mini_widget.winfo_exists():
            self.mini_widget.hide()

    def _redraw_mini_widget(self) -> None:
        if self.mini_widget and self.mini_widget.winfo_exists() and self.mini_widget.winfo_viewable():
            self.mini_widget.redraw()

    def show_main_window(self) -> None:
        self.deiconify()
        self.lift()
        self.focus_force()

    def is_running(self) -> bool:
        return bool(self.session and self.session.is_alive())

    def toggle_running(self) -> None:
        if self.is_running():
            self.user_stop()
            return
        self.user_start()
        if not self.is_running():
            # start() refused (no outputs, bad source...): its message needs the window.
            self.show_main_window()

    def _on_close(self) -> None:
        self.stop()
        if self.hotkeys:
            self.hotkeys.stop()
            self.hotkeys = None
        if self.tray:
            self.tray.stop()
            self.tray = None
        if self.mini_widget and self.mini_widget.winfo_exists():
            self.mini_widget.destroy()
        self.destroy()


def speaker_dot_colour(status: str, running: bool) -> str:
    """Sync dot colour from an output's status text (first word is the engine state)."""
    if not running:
        return MiniWidget.DOT_IDLE
    state = status.split()[0].casefold() if status.strip() else ""
    if state in ("locked", "free", "leading"):
        return MiniWidget.DOT_GOOD
    if state in ("settling", "opening", "starting", "dragging", "idle"):
        return MiniWidget.DOT_BUSY
    return MiniWidget.DOT_BAD


class MiniWidget(tk.Toplevel):
    """Always-on-top strip shown while MAF is minimised: one dot per speaker, one level meter."""

    WIDTH = 240
    HEIGHT = 36
    BACKGROUND = "#202327"
    FOREGROUND = "#d8dadd"
    BUTTON_HOVER = "#3a3f46"
    TRACK = "#383d44"
    DOT_GOOD = "#3fbf6f"
    DOT_BUSY = "#e0a800"
    DOT_BAD = "#e5534b"
    DOT_IDLE = "#6b7178"
    VOLUME_READOUT_MS = 1200

    def __init__(self, app: MAFApp) -> None:
        super().__init__(app)
        self.app = app
        self.withdraw()
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-alpha", 0.92)
        except tk.TclError:
            pass
        self.configure(background=self.BACKGROUND)
        self.canvas = tk.Canvas(
            self, width=self.WIDTH, height=self.HEIGHT, background=self.BACKGROUND,
            highlightthickness=1, highlightbackground="#444a52", borderwidth=0,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self._drag_offset: tuple[int, int] | None = None
        self._dragged = False
        self._volume_readout_until = 0.0
        self._wheel: WheelStepper | None = None
        self._hover_button: str | None = None
        self._tooltip: tk.Toplevel | None = None
        self._tooltip_label: tk.Label | None = None
        self._tooltip_job: str | None = None

        self.menu = tk.Menu(self, tearoff=False)
        self.menu.add_command(label="Open MAF", command=self.app.show_main_window)
        self.menu.add_command(label="Resync", command=self.app.resync)
        self.menu.add_separator()
        self.menu.add_command(label="Test Mic", command=lambda: self._in_main_window(self.app.mic_check))
        self.menu.add_command(label="Calibrate", command=lambda: self._in_main_window(self.app.calibrate))
        self.menu.add_separator()
        self.menu.add_command(label="Quit MAF", command=self.app._on_close)

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", lambda _event: self.app.show_main_window())
        self.canvas.bind("<Button-3>", self._on_menu)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Enter>", self._on_enter)
        self.canvas.bind("<Leave>", self._on_leave)
        self._place()

    # Layout -------------------------------------------------------------------------------

    def _buttons(self) -> list[tuple[str, str, int, int, bool]]:
        """(key, glyph, left, right, enabled) for the buttons at the right end."""
        running = self.app.is_running()
        native = isinstance(self.app.session, NativeFanoutSession) and running
        right = self.WIDTH - 4
        layout = []
        for key, glyph, enabled in (
            ("open", "⤢", True),
            ("resync", "⟳", native),
            ("toggle", "■" if running else "▶", True),
        ):
            layout.append((key, glyph, right - 26, right, enabled))
            right -= 28
        return layout

    def _active_controls(self) -> list[OutputControl]:
        return [control for control in self.app.controls if control.item.connected and control.enabled.get()]

    def redraw(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        middle = self.HEIGHT // 2
        running = self.app.is_running()
        controls = self._active_controls()

        x = 12
        for control in controls[:6]:
            colour = speaker_dot_colour(control.status.get(), running)
            canvas.create_oval(x - 5, middle - 5, x + 5, middle + 5, fill=colour, outline="")
            x += 15

        buttons = self._buttons()
        meter_left = max(x + 2, 12)
        meter_right = buttons[-1][2] - 8
        if time.monotonic() < self._volume_readout_until:
            volume = int(round(self.app.master_volume.get() * 100))
            canvas.create_text((meter_left + meter_right) // 2, middle, text=f"Volume {volume}%", fill=self.FOREGROUND)
        else:
            level = max((self.app.output_levels.get(control.item.name, 0.0) for control in controls), default=0.0)
            draw_level_bar(canvas, meter_left, middle - 4, meter_right, middle + 4, level, track=self.TRACK)

        for key, glyph, left, right, enabled in buttons:
            if enabled and key == self._hover_button:
                canvas.create_rectangle(left, 5, right, self.HEIGHT - 5, fill=self.BUTTON_HOVER, outline="")
            canvas.create_text(
                (left + right) // 2, middle, text=glyph, font=("Segoe UI Symbol", 11),
                fill=self.FOREGROUND if enabled else self.DOT_IDLE,
            )
        if self._tooltip_label is not None:
            self._tooltip_label.configure(text=self._tooltip_text())

    def _button_at(self, x: int, y: int) -> tuple[str, bool] | None:
        for key, _glyph, left, right, enabled in self._buttons():
            if left <= x <= right and 0 <= y <= self.HEIGHT:
                return key, enabled
        return None

    # Showing and placing ------------------------------------------------------------------

    def show(self) -> None:
        self._place()
        self.redraw()
        self.deiconify()
        self.attributes("-topmost", True)
        self.lift()

    def hide(self) -> None:
        self._hide_tooltip()
        self.menu.unpost()
        self.withdraw()

    def _place(self) -> None:
        left, top, width, height = virtual_screen()
        position = self.app.settings.widget_position
        if position is None:
            # Bottom right of the main screen, above the taskbar.
            x = self.winfo_screenwidth() - self.WIDTH - 24
            y = self.winfo_screenheight() - self.HEIGHT - 72
        else:
            x, y = position
        x = min(max(x, left), left + width - self.WIDTH)
        y = min(max(y, top), top + height - self.HEIGHT)
        self.geometry(f"{self.WIDTH}x{self.HEIGHT}+{x}+{y}")

    # Mouse --------------------------------------------------------------------------------

    def _on_press(self, event: tk.Event) -> None:
        self._hide_tooltip()
        self._dragged = False
        if self._button_at(event.x, event.y):
            self._drag_offset = None
            return
        self._drag_offset = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())

    def _on_drag(self, event: tk.Event) -> None:
        if self._drag_offset is None:
            return
        self._dragged = True
        x = event.x_root - self._drag_offset[0]
        y = event.y_root - self._drag_offset[1]
        self.geometry(f"+{x}+{y}")

    def _on_release(self, event: tk.Event) -> None:
        if self._drag_offset is not None:
            if self._dragged:
                self.app.settings.set_widget_position(self.winfo_x(), self.winfo_y())
            self._drag_offset = None
            return
        hit = self._button_at(event.x, event.y)
        if not hit or not hit[1]:
            return
        key = hit[0]
        if key == "open":
            self.app.show_main_window()
        elif key == "resync":
            self.app.resync()
        elif key == "toggle":
            self.app.toggle_running()
        self.redraw()

    def _on_motion(self, event: tk.Event) -> None:
        hit = self._button_at(event.x, event.y)
        hover = hit[0] if hit and hit[1] else None
        if hover != self._hover_button:
            self._hover_button = hover
            self.redraw()

    def _on_wheel(self, event: tk.Event) -> None:
        if self._wheel is None:
            self._wheel = WheelStepper(self.app.master_volume, WHEEL_VOLUME_STEP, 0.0, 1.5)
        self._wheel(event.delta)
        self._volume_readout_until = time.monotonic() + self.VOLUME_READOUT_MS / 1000.0
        self.redraw()

    def _on_menu(self, event: tk.Event) -> None:
        self._hide_tooltip()
        native = isinstance(self.app.session, NativeFanoutSession) and self.app.is_running()
        state = tk.NORMAL if native else tk.DISABLED
        for label in ("Resync", "Test Mic", "Calibrate"):
            self.menu.entryconfigure(label, state=state)
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _in_main_window(self, action) -> None:
        # Mic test and calibration open message boxes, which belong to the main window.
        self.app.show_main_window()
        self.app.after(150, action)

    # Tooltip ------------------------------------------------------------------------------

    def _tooltip_text(self) -> str:
        running = self.app.is_running()
        lines = [f"MAF  {self.app.status_var.get()}" if running else "MAF  stopped"]
        for control in self._active_controls():
            state = control.status.get() if running else "idle"
            battery = self.app.battery_levels.get(control.item.name)
            battery_text = f"   battery {battery}%" if battery is not None else ""
            lines.append(f"{compact_text(control.item.name, 34)}:  {state}{battery_text}")
        lines.append("Wheel: volume   Drag: move   Right-click: more")
        return "\n".join(lines)

    def _on_enter(self, _event: tk.Event) -> None:
        if self._tooltip_job is None:
            self._tooltip_job = self.after(500, self._show_tooltip)

    def _on_leave(self, _event: tk.Event) -> None:
        self._hover_button = None
        self._hide_tooltip()
        self.redraw()

    def _show_tooltip(self) -> None:
        self._tooltip_job = None
        if self._drag_offset is not None or self._tooltip is not None:
            return
        tip = tk.Toplevel(self)
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        label = tk.Label(
            tip, text=self._tooltip_text(), justify=tk.LEFT, background="#2b2f35", foreground=self.FOREGROUND,
            padx=8, pady=6, borderwidth=1, relief=tk.SOLID,
        )
        label.pack()
        tip.update_idletasks()
        left, top, width, _height = virtual_screen()
        x = min(max(self.winfo_x(), left), left + width - tip.winfo_reqwidth())
        y = self.winfo_y() - tip.winfo_reqheight() - 6
        if y < top:
            y = self.winfo_y() + self.HEIGHT + 6
        tip.geometry(f"+{x}+{y}")
        self._tooltip = tip
        self._tooltip_label = label

    def _hide_tooltip(self) -> None:
        if self._tooltip_job is not None:
            self.after_cancel(self._tooltip_job)
            self._tooltip_job = None
        if self._tooltip is not None:
            self._tooltip.destroy()
        self._tooltip = None
        self._tooltip_label = None


class EqDialog(tk.Toplevel):
    """Low / Mid / High sliders for one speaker, applied live."""

    def __init__(self, app: MAFApp, name: str) -> None:
        super().__init__(app)
        self.app = app
        self.name = name
        self.title(f"EQ - {compact_text(name, 40)}")
        self.resizable(False, False)
        self.transient(app)
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=name, font=font.nametofont("TkHeadingFont")).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(
            body,
            text="Boosting a band lowers this speaker's level by the same amount first, so it never distorts.",
            wraplength=360,
            foreground="#666",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 10))
        self.values = [tk.DoubleVar(value=value) for value in app.output_eq(name)]
        self.labels = [tk.StringVar() for _ in EQ_BANDS]
        for index, ((band, frequency), variable) in enumerate(zip(EQ_BANDS, self.values)):
            ttk.Label(body, text=f"{band}  ({frequency})", width=14).grid(row=2 + index, column=0, sticky="w", pady=4)
            scale = ttk.Scale(body, from_=-EQ_MAX_DB, to=EQ_MAX_DB, variable=variable, orient=tk.HORIZONTAL,
                              length=240, command=lambda _value: self._changed())
            scale.grid(row=2 + index, column=1, padx=8)
            app.bind_wheel(scale, variable, WHEEL_EQ_STEP_DB, -EQ_MAX_DB, EQ_MAX_DB, self._changed)
            ttk.Label(body, textvariable=self.labels[index], width=8).grid(row=2 + index, column=2, sticky="w")
        self.linked = tk.BooleanVar(value=app.eq_linked.get())
        ttk.Checkbutton(body, text="Same EQ for all speakers", variable=self.linked,
                        command=lambda: app.set_eq_linked(self.linked.get(), self.name)).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(10, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=6, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Flat", command=self._flat).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side=tk.LEFT, padx=(8, 0))
        self._show_labels()
        self.bind("<Escape>", lambda _event: self.destroy())

    def _current(self) -> tuple[float, float, float]:
        return clamp_eq(variable.get() for variable in self.values)

    def _show_labels(self) -> None:
        for label, value in zip(self.labels, self._current()):
            label.set(f"{value:+.1f} dB")

    def _changed(self) -> None:
        eq = self._current()
        self._show_labels()
        if eq != self.app.output_eq(self.name):
            self.app.set_output_eq(self.name, eq)

    def _flat(self) -> None:
        for variable in self.values:
            variable.set(0.0)
        self._changed()


class SettingsDialog(tk.Toplevel):
    def __init__(self, app: MAFApp) -> None:
        super().__init__(app)
        self.app = app
        self.title("MAF settings")
        self.resizable(False, False)
        self.transient(app)
        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        hint = {"wraplength": 420, "foreground": "#666"}

        self.startup = tk.BooleanVar(value=maf_system.is_startup_enabled())
        ttk.Checkbutton(body, text="Start with Windows", variable=self.startup, command=self._toggle_startup).pack(anchor="w")
        ttk.Label(body, text="MAF opens minimised when you sign in.", **hint).pack(anchor="w", padx=(22, 0), pady=(0, 10))

        ttk.Checkbutton(body, text="Auto reconnect", variable=app.auto_reconnect,
                        command=lambda: app.set_auto_reconnect(app.auto_reconnect.get())).pack(anchor="w")
        ttk.Label(
            body,
            text="Starts playing by itself when your ticked speakers are connected, and adds a speaker back "
                 "when it reconnects. Pressing Stop pauses this until you press Start again.",
            **hint,
        ).pack(anchor="w", padx=(22, 0), pady=(0, 10))

        ttk.Checkbutton(body, text="Keyboard shortcuts", variable=app.hotkeys_enabled, command=self._toggle_hotkeys).pack(anchor="w")
        shortcuts = "\n".join(f"{keys}   {action}" for keys, _vk, action in maf_system.HOTKEYS.values())
        ttk.Label(body, text=shortcuts, **hint).pack(anchor="w", padx=(22, 0))
        self.hotkey_note = tk.StringVar()
        ttk.Label(body, textvariable=self.hotkey_note, wraplength=420, foreground="#b3261e").pack(anchor="w", padx=(22, 0), pady=(0, 10))

        ttk.Button(body, text="Close", command=self.destroy).pack(anchor="e", pady=(6, 0))
        self.bind("<Escape>", lambda _event: self.destroy())

    def _toggle_startup(self) -> None:
        try:
            maf_system.set_startup_enabled(self.startup.get())
            self.app._log(f"Start with Windows {'on' if self.startup.get() else 'off'}")
        except OSError as exc:
            self.startup.set(maf_system.is_startup_enabled())
            messagebox.showerror(APP_NAME, f"Could not change the Windows startup setting: {exc}", parent=self)

    def _toggle_hotkeys(self) -> None:
        failed = self.app.set_hotkeys_enabled(self.app.hotkeys_enabled.get())
        self.hotkey_note.set(("Taken by another app: " + ", ".join(failed)) if failed else "")


class DriverDialog(tk.Toplevel):
    LEVEL_COLOURS = {maf_driver.OK: "#1b7f3a", maf_driver.WARNING: "#a15c00", maf_driver.ERROR: "#b3261e"}
    ACTION_LABELS = {
        "install": "Install driver",
        "update": "Update driver",
        "clean": "Reinstall driver",
        "restart": "Install again",
        None: "Install again",
    }

    def __init__(self, app: MAFApp) -> None:
        super().__init__(app)
        self.app = app
        self.title("MAF Driver")
        self.geometry("620x560")
        self.minsize(520, 460)
        self.transient(app)
        self.summary: maf_driver.DriverSummary | None = None

        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)

        heading_font = font.nametofont("TkDefaultFont").copy()
        heading_font.configure(weight="bold", size=heading_font.cget("size") + 1)
        self.headline_var = tk.StringVar(value="Checking the driver...")
        self.headline = tk.Label(body, textvariable=self.headline_var, font=heading_font, anchor="w", justify=tk.LEFT, wraplength=580)
        self.headline.pack(fill=tk.X)

        self.details_var = tk.StringVar()
        ttk.Label(body, textvariable=self.details_var, justify=tk.LEFT).pack(fill=tk.X, pady=(8, 0))

        steps_frame = ttk.LabelFrame(body, text="Manual steps", padding=8)
        steps_frame.pack(fill=tk.BOTH, expand=True, pady=(12, 0))
        self.steps_text = tk.Text(steps_frame, height=7, wrap=tk.WORD)
        self.steps_text.pack(fill=tk.BOTH, expand=True)
        ttk.Button(steps_frame, text="Copy steps", command=self._copy_steps).pack(anchor="e", pady=(6, 0))

        self.result_frame = ttk.LabelFrame(body, text="Last install", padding=8)
        self.result_var = tk.StringVar()
        self.result_label = tk.Label(self.result_frame, textvariable=self.result_var, anchor="w", justify=tk.LEFT, wraplength=560)
        self.result_label.pack(fill=tk.X)
        self.log_text = tk.Text(self.result_frame, height=8, wrap=tk.NONE)
        self.log_text.pack(fill=tk.BOTH, expand=True, pady=(6, 0))

        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(12, 0))
        self.install_button = ttk.Button(buttons, text="Install driver", command=lambda: self.app.install_driver(clean=False))
        self.install_button.pack(side=tk.LEFT)
        self.clean_button = ttk.Button(buttons, text="Clean reinstall", command=lambda: self.app.install_driver(clean=True))
        self.clean_button.pack(side=tk.LEFT, padx=(8, 0))
        self.check_button = ttk.Button(buttons, text="Check again", command=self.app.check_driver)
        self.check_button.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Close", command=self._close).pack(side=tk.RIGHT)

        self.protocol("WM_DELETE_WINDOW", self._close)
        self._set_text(self.steps_text, "")

    def _close(self) -> None:
        self.app.driver_dialog = None
        self.destroy()

    @staticmethod
    def _set_text(widget: tk.Text, text: str) -> None:
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.insert("1.0", text)
        widget.configure(state=tk.DISABLED)

    def _copy_steps(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.steps_text.get("1.0", tk.END).strip())

    def set_busy(self, text: str) -> None:
        self.headline_var.set(text)
        self.headline.configure(fg="#444444")
        for button in (self.install_button, self.clean_button, self.check_button):
            button.configure(state=tk.DISABLED)

    def show_summary(self, summary: maf_driver.DriverSummary) -> None:
        self.summary = summary
        if self.app._driver_installing:
            return
        self.headline_var.set(summary.headline)
        self.headline.configure(fg=self.LEVEL_COLOURS.get(summary.level, "#000000"))
        self.details_var.set("\n".join(summary.details))
        steps = summary.steps or maf_driver.manual_steps(maf_driver.driver_root())
        self._set_text(self.steps_text, "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1)))
        self.install_button.configure(text=self.ACTION_LABELS.get(summary.action, "Install again"))
        can_install = (maf_driver.driver_root() / maf_driver.PACKAGE_DIR).exists() and maf_driver.install_script().exists()
        self.install_button.configure(state=tk.NORMAL if can_install else tk.DISABLED)
        self.clean_button.configure(state=tk.NORMAL if can_install else tk.DISABLED)
        self.check_button.configure(state=tk.NORMAL)

    def show_install_result(self, level: str, message: str, log: str) -> None:
        self.result_frame.pack(fill=tk.BOTH, expand=True, pady=(12, 0), before=self.install_button.master)
        self.result_var.set(message)
        self.result_label.configure(fg=self.LEVEL_COLOURS.get(level, "#000000"))
        self._set_text(self.log_text, log or "(no log)")
        if self.summary:
            self.show_summary(self.summary)


def main() -> None:
    instance = maf_system.SingleInstance()
    if not instance.acquire():
        # MAF is already running: bring its window forward instead of opening a second one.
        instance.show_existing()
        return
    maf_system.refresh_startup_path()
    app = MAFApp()
    instance.listen(lambda: app.status_queue.put(("show_main",)))
    app.start_integrations(start_minimised=maf_system.started_by_windows())
    app.mainloop()


if __name__ == "__main__":
    main()
