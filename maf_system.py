"""Windows integration for the GUI: start with Windows, one instance at a time, global hotkeys,
Bluetooth battery levels and the tray icon.

Everything here is optional: if a piece fails (no tray library, a hotkey taken by another app),
MAF keeps working without it.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import winreg
from ctypes import wintypes
from pathlib import Path
from typing import Callable

APP_NAME = "MAF"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_ARG = "--startup"
INSTANCE_MUTEX = "Local\\MAF_MultiAudioFanout_Instance"
SHOW_EVENT = "Local\\MAF_MultiAudioFanout_Show"
BATTERY_TIMEOUT_SECONDS = 45

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.OpenEventW.restype = wintypes.HANDLE
kernel32.SetEvent.argtypes = [wintypes.HANDLE]
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
ASFW_ANY = 0xFFFFFFFF


# ---- Start with Windows ------------------------------------------------------------------------

def startup_command() -> str:
    """The command Windows runs at sign-in: this MAF, started minimised."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" {STARTUP_ARG}'
    # Running from source: pythonw has no console window.
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    interpreter = pythonw if pythonw.exists() else Path(sys.executable)
    script = Path(sys.argv[0]).resolve()
    return f'"{interpreter}" "{script}" {STARTUP_ARG}'


def _startup_value() -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, APP_NAME)
            return str(value)
    except OSError:
        return None


def is_startup_enabled() -> bool:
    return _startup_value() is not None


def set_startup_enabled(enabled: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def refresh_startup_path() -> None:
    """Keeps the startup entry pointing at this MAF if the folder was moved."""
    value = _startup_value()
    if value is not None and value != startup_command():
        try:
            set_startup_enabled(True)
        except OSError:
            pass


def started_by_windows() -> bool:
    return STARTUP_ARG in sys.argv[1:]


# ---- One instance at a time --------------------------------------------------------------------

class SingleInstance:
    """The first MAF owns a named mutex. A second one signals it to show its window, then exits."""

    def __init__(self) -> None:
        self._mutex = None
        self._event = None

    def acquire(self) -> bool:
        self._mutex = kernel32.CreateMutexW(None, False, INSTANCE_MUTEX)
        return bool(self._mutex) and ctypes.get_last_error() != ERROR_ALREADY_EXISTS

    @staticmethod
    def show_existing() -> None:
        event = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT)
        if event:
            # The running MAF may bring its window to the front even though it is not in focus.
            user32.AllowSetForegroundWindow(ASFW_ANY)
            kernel32.SetEvent(event)
            kernel32.CloseHandle(event)

    def listen(self, on_show: Callable[[], None]) -> None:
        """Calls on_show (on a background thread) whenever another MAF was started."""
        self._event = kernel32.CreateEventW(None, False, False, SHOW_EVENT)
        if not self._event:
            return

        def wait() -> None:
            while kernel32.WaitForSingleObject(self._event, 0xFFFFFFFF) == WAIT_OBJECT_0:
                on_show()

        threading.Thread(target=wait, name="MAFShowRequests", daemon=True).start()


# ---- Global hotkeys ----------------------------------------------------------------------------

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000

# id: (shortcut, virtual key, action), all with Ctrl+Alt.
HOTKEYS = {
    1: ("Ctrl+Alt+P", ord("P"), "Start / stop"),
    2: ("Ctrl+Alt+R", ord("R"), "Resync"),
    3: ("Ctrl+Alt+M", ord("M"), "Show or minimise MAF"),
}


class GlobalHotkeys:
    """Registers the HOTKEYS on a thread with its own message loop; calls on_hotkey(id) from it."""

    def __init__(self, on_hotkey: Callable[[int], None]) -> None:
        self.on_hotkey = on_hotkey
        self.failed: list[str] = []
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()

    def start(self) -> list[str]:
        """Returns the shortcuts that could not be registered (taken by another app)."""
        self._thread = threading.Thread(target=self._run, name="MAFHotkeys", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return list(self.failed)

    def stop(self) -> None:
        if self._thread and self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            self._thread.join(timeout=2.0)
        self._thread = None
        self._thread_id = 0

    def _run(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()
        registered = []
        for hotkey_id, (label, vk, _action) in HOTKEYS.items():
            if user32.RegisterHotKey(None, hotkey_id, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, vk):
                registered.append(hotkey_id)
            else:
                self.failed.append(label)
        self._ready.set()
        message = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == WM_HOTKEY:
                    self.on_hotkey(int(message.wParam))
        finally:
            for hotkey_id in registered:
                user32.UnregisterHotKey(None, hotkey_id)


# ---- Bluetooth battery levels ------------------------------------------------------------------
#
# Windows keeps the level a speaker reports (over the Hands-Free profile) on its Bluetooth device
# node. The audio endpoint and that node share a container id, which links the two. Speakers
# that never report a level (some JBL models) are simply absent from the result.

_BATTERY_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$ids = $env:MAF_ENDPOINT_IDS -split '\|' | Where-Object { $_ }
$battery = '{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2'
$bt = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'BTHENUM*' } | ForEach-Object InstanceId)
$levels = @{}
if ($bt.Count) {
  $values = @(Get-PnpDeviceProperty -InstanceId $bt -KeyName $battery | Where-Object { $_.Data -ne $null })
  if ($values.Count) {
    $byId = @{}; foreach ($v in $values) { $byId[$v.InstanceId] = [int]$v.Data }
    $containers = Get-PnpDeviceProperty -InstanceId @($values | ForEach-Object InstanceId) -KeyName DEVPKEY_Device_ContainerId
    foreach ($c in $containers) { $levels["$($c.Data)".ToLower()] = $byId[$c.InstanceId] }
  }
}
$result = @{}
if ($ids.Count) {
  $endpoints = Get-PnpDeviceProperty -InstanceId @($ids | ForEach-Object { 'SWD\MMDEVAPI\' + $_ }) -KeyName DEVPKEY_Device_ContainerId
  foreach ($e in $endpoints) {
    $key = "$($e.Data)".ToLower()
    if ($levels.ContainsKey($key)) { $result[$e.InstanceId.Substring(13).ToLower()] = $levels[$key] }
  }
}
$result | ConvertTo-Json -Compress
"""


RENDER_ENDPOINTS_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
ENDPOINT_DEVICE_PROPERTY = "{b3f8fa53-0004-438e-9003-51a46e139bfc},2"  # The audio device behind the endpoint.
BLUETOOTH_ADDRESS = re.compile(r"&([0-9A-F]{12})_", re.IGNORECASE)


def endpoint_hardware_key(endpoint_id: str) -> str | None:
    """What identifies a speaker even when it is renamed: its Bluetooth address, else the endpoint id.

    endpoint_id is a Windows endpoint id like "{0.0.0.00000000}.{guid}".
    """
    guid = endpoint_id.rsplit(".", 1)[-1].lower()
    if not guid.startswith("{"):
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{RENDER_ENDPOINTS_KEY}\{guid}\Properties") as key:
            device, _type = winreg.QueryValueEx(key, ENDPOINT_DEVICE_PROPERTY)
    except OSError:
        return f"ep:{guid}"
    device = str(device).upper()
    match = BLUETOOTH_ADDRESS.search(device) if "BTH" in device else None
    return f"bt:{match.group(1).lower()}" if match else f"ep:{guid}"


def query_battery_levels(endpoint_ids: list[str]) -> dict[str, int]:
    """Battery percent per playback endpoint id (lower case), for the speakers that report one."""
    if not endpoint_ids:
        return {}
    encoded = base64.b64encode(_BATTERY_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ, MAF_ENDPOINT_IDS="|".join(endpoint_ids))
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            env=env,
            timeout=BATTERY_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(result.stdout.strip() or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    levels = {}
    for key, value in data.items():
        try:
            levels[str(key).lower()] = max(0, min(100, int(value)))
        except (TypeError, ValueError):
            continue
    return levels


# ---- Tray icon ---------------------------------------------------------------------------------

def _tray_image():
    from PIL import Image, ImageDraw

    size = 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, size - 2, size - 2), radius=14, fill=(32, 35, 39, 255))
    # Two speakers side by side.
    for left in (10, 34):
        draw.rounded_rectangle((left, 14, left + 20, 50), radius=5, fill=(63, 191, 111, 255))
        draw.ellipse((left + 5, 29, left + 15, 39), fill=(32, 35, 39, 255))
    return image


class TrayIcon:
    """MAF's icon in the notification area. Callbacks run on the tray thread; keep them short."""

    def __init__(self, actions: dict[str, Callable[[], None]], is_running: Callable[[], bool]) -> None:
        self.actions = actions
        self.is_running = is_running
        self._icon = None

    def start(self) -> bool:
        try:
            import pystray
        except Exception:
            return False
        item = pystray.MenuItem
        menu = pystray.Menu(
            item("Open MAF", lambda: self.actions["open"](), default=True),
            item(lambda _item: "Stop" if self.is_running() else "Start", lambda: self.actions["toggle"]()),
            item("Resync", lambda: self.actions["resync"](), enabled=lambda _item: self.is_running()),
            pystray.Menu.SEPARATOR,
            item("Quit MAF", lambda: self.actions["quit"]()),
        )
        try:
            self._icon = pystray.Icon(APP_NAME, _tray_image(), "MAF - Multi Audio Fanout", menu)
            self._icon.run_detached()
        except Exception:
            self._icon = None
            return False
        return True

    def set_title(self, text: str) -> None:
        if self._icon is not None:
            try:
                self._icon.title = text[:120]
                self._icon.update_menu()
            except Exception:
                pass

    def notify(self, message: str, title: str = APP_NAME) -> None:
        if self._icon is not None:
            try:
                self._icon.notify(message, title)
            except Exception:
                pass

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
