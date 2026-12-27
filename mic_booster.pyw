"""Mic Booster - raise your mic gain, test it, and use it in other apps.

Run:    double-click this file (Windows), or  python3 mic_booster.pyw
Needs:  Python 3.9+. Missing packages are offered for install on first run.

Test recordings live in a temporary folder that is deleted when the app closes.
"""
import collections
import importlib.util
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.request
import wave
import webbrowser
import zipfile
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


def ensure_packages():
    """Offer to install missing packages, then restart the app."""
    needed = ["numpy", "sounddevice"] + (["pycaw"] if IS_WIN else [])
    missing = [p for p in needed if importlib.util.find_spec(p) is None]
    if not missing:
        return
    root = tk.Tk()
    root.withdraw()
    names = ", ".join(missing)
    if not messagebox.askyesno(
            "Mic Booster", f"These free Python packages are needed:\n\n{names}\n\n"
            "Install them now? It can take a minute."):
        sys.exit()
    result = subprocess.run([sys.executable, "-m", "pip", "install", *missing],
                            capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if result.returncode:
        messagebox.showerror(
            "Mic Booster", "The install failed. Run this in a terminal instead:\n\n"
            f"python -m pip install {' '.join(missing)}\n\n{result.stderr[-500:]}")
        sys.exit(1)
    subprocess.Popen([sys.executable, os.path.abspath(__file__)])
    sys.exit()


if __name__ == "__main__":
    ensure_packages()

import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402

MAX_GAIN_DB = 40
MAX_RECORD_SECONDS = 600
FLOOR_DB = -60.0
TEMP_PREFIX = "mic_booster_"
VIRTUAL_HINTS = ("cable input", "vb-audio", "blackhole", "voicemeeter", "virtual", "null")
# Stricter: outputs that other apps really can use as a mic. VR and streaming tools
# also add "virtual" devices, and those must not hide the setup guide.
CABLE_HINTS = ("cable input", "vb-audio", "blackhole", "voicemeeter")
CABLE_URL = "https://vb-audio.com/Cable/"
CABLE_ZIP = re.compile(r"https://download\.vb-audio\.com/Download_CABLE/VBCABLE_Driver_Pack(\d+)\.zip")
CABLE_SETUP = "VBCABLE_Setup_x64.exe"
CABLE_SIGNER = "CN=BUREL VINCENT"  # VB-Audio's developer, who signs the installer
INSTALL_STEPS = (
    "Click Install VB-CABLE.",
    "When Windows asks for permission, click Yes. It may need a parent's password.",
    "In the VB-CABLE window, click Install Driver. Wait until it says it is finished.",
    "Come back here and click Restart PC.",
)
MANUAL_STEPS = (
    "Click Open download page, then click the Windows download picture.",
    "In Downloads, right-click the VBCABLE ZIP and choose Extract All.",
    "In the new folder, right-click VBCABLE_Setup_x64 and choose Run as administrator. "
    "Then click Install Driver.",
    "Restart the PC and open Mic Booster again.",
)


# ---------------------------------------------------------------- audio maths

def to_db(x):
    return max(FLOOR_DB, 20 * math.log10(x)) if x > 1e-9 else FLOOR_DB


def from_db(db):
    return 10 ** (db / 20)


def boost(x, gain, limit):
    """Apply linear gain (number or per-sample array), then keep it within +/-1."""
    y = x * gain
    if not limit:
        return np.clip(y, -1.0, 1.0)
    knee = 0.7  # untouched below this level, smoothly rounded off above it
    mag = np.abs(y)
    soft = knee + (1 - knee) * np.tanh((mag - knee) / (1 - knee))
    return np.where(mag <= knee, y, np.sign(y) * soft)


def suggest_gain(x, rate, target_db=-18.0):
    """Gain in dB that brings the loud (spoken) parts to a healthy level."""
    size = max(1, int(rate * 0.05))
    count = len(x) // size
    if count < 4:
        return None
    rms = np.sqrt(np.mean(x[:count * size].reshape(count, size) ** 2, axis=1))
    speech = to_db(float(np.percentile(rms, 90)))
    if speech <= FLOOR_DB:
        return None
    return min(MAX_GAIN_DB, max(0, round(target_db - speech)))


def read_wav(path):
    with wave.open(path, "rb") as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i4")
        return (data / 2147483648.0).astype(np.float32), w.getframerate()


def open_temp_wav(path, rate):
    # 32-bit, so quiet recordings can be boosted later without added noise
    w = wave.open(path, "wb")
    w.setnchannels(1)
    w.setsampwidth(4)
    w.setframerate(rate)
    return w


def float_to_i4(x):
    return (np.clip(x.astype(np.float64), -1, 1) * 2147483647).astype("<i4").tobytes()


def export_wav(path, x, rate):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())


# ---------------------------------------------------------- system mic level

class SystemMic:
    """The operating system's own input level for the default mic (0-100)."""

    def __init__(self):
        self._endpoint = None
        if IS_WIN:
            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
            mic = AudioUtilities.GetMicrophone()
            raw = mic.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            self._endpoint = raw.QueryInterface(IAudioEndpointVolume)
        self.get()  # raises if unsupported

    @staticmethod
    def _run(*args):
        return subprocess.run(args, capture_output=True, text=True, check=True, timeout=5).stdout

    def get(self):
        if IS_WIN:
            return round(self._endpoint.GetMasterVolumeLevelScalar() * 100)
        if IS_MAC:
            return int(self._run("osascript", "-e", "input volume of (get volume settings)"))
        text = self._run("pactl", "get-source-volume", "@DEFAULT_SOURCE@")
        return int(re.search(r"(\d+)%", text).group(1))

    def set(self, percent):
        percent = int(percent)
        if IS_WIN:
            self._endpoint.SetMasterVolumeLevelScalar(percent / 100, None)
        elif IS_MAC:
            self._run("osascript", "-e", f"set volume input volume {percent}")
        else:
            self._run("pactl", "set-source-volume", "@DEFAULT_SOURCE@", f"{percent}%")


# --------------------------------------------------------- VB-CABLE installer

def download_cable(folder, progress):
    """Fetch the current VB-CABLE package from VB-Audio. Returns the setup program's path."""
    with urllib.request.urlopen(CABLE_URL, timeout=20) as page:
        links = list(CABLE_ZIP.finditer(page.read().decode("utf-8", "replace")))
    if not links:
        raise RuntimeError("the download link was not found")
    url = max(links, key=lambda link: int(link[1]))[0]
    package = os.path.join(folder, "vbcable.zip")
    with urllib.request.urlopen(url, timeout=20) as source, open(package, "wb") as target:
        total, done = int(source.headers.get("Content-Length") or 0), 0
        while block := source.read(65536):
            target.write(block)
            done += len(block)
            if total:
                progress(f"Downloading VB-CABLE: {100 * done // total}%")
    with zipfile.ZipFile(package) as z:
        z.extractall(folder)
    return os.path.join(folder, CABLE_SETUP)


def is_signed_by_vb_audio(path):
    shell = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    command = ("$s = Get-AuthenticodeSignature -LiteralPath $env:MIC_BOOSTER_FILE; "
               "\"$($s.Status)|$($s.SignerCertificate.Subject)\"")
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                            env={**os.environ, "MIC_BOOSTER_FILE": path}, capture_output=True,
                            text=True, timeout=60, stdin=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    return result.stdout.strip().startswith(f"Valid|{CABLE_SIGNER} ")


def run_and_wait(path, verb="runas"):
    """Run a program, by default as administrator, until it closes. False if permission is refused."""
    import ctypes
    from ctypes import wintypes

    class ExecuteInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                    ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                    ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR),
                    ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
                    ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]

    info = ExecuteInfo(fMask=0x40 | 0x100 | 0x400, lpVerb=verb,  # keep handle, wait, no error box
                       lpFile=path, lpDirectory=os.path.dirname(path), nShow=1)
    info.cbSize = ctypes.sizeof(info)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        code = ctypes.get_last_error()
        if code == 1223:  # the person clicked No
            return False
        raise ctypes.WinError(code)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF)
    kernel32.CloseHandle(info.hProcess)
    return True


# --------------------------------------------------------------- live engine

class Engine:
    """Mic in -> gain -> limiter -> meters, recorder and optional live output."""

    def __init__(self):
        self.gain = 1.0
        self.limit = True
        self.rate = 48000
        self.recording = False
        self.record_queue = queue.Queue()
        self._applied = 1.0
        self._in = self._out = None
        self._lock = threading.Lock()
        self._peak_in = self._peak_out = 0.0
        self._over = False
        self._route = collections.deque()
        self._route_len = 0

    # input
    def start_input(self, device):
        self.stop_input()
        self.rate = int(sd.query_devices(device)["default_samplerate"])
        self._in = sd.InputStream(device=device, channels=1, samplerate=self.rate,
                                  dtype="float32", callback=self._on_input)
        self._in.start()

    def stop_input(self):
        self.stop_output()
        if self._in:
            self._in.close()
            self._in = None

    def _on_input(self, data, frames, _time, _status):
        x = data[:, 0].copy()
        target = self.gain
        ramp = np.linspace(self._applied, target, frames, dtype=np.float32)  # no clicks
        self._applied = target
        y = boost(x, ramp, self.limit).astype(np.float32)
        peak_in = float(np.max(np.abs(x)))
        with self._lock:
            self._peak_in = max(self._peak_in, peak_in)
            self._peak_out = max(self._peak_out, float(np.max(np.abs(y))))
            self._over |= peak_in * target > 1.0
            if self._out:
                self._route.append(y)
                self._route_len += frames
                while self._route_len > self.rate // 4 and len(self._route) > 1:
                    self._route_len -= len(self._route.popleft())  # cap the delay
        if self.recording:
            self.record_queue.put(x)

    def levels(self):
        with self._lock:
            result = self._peak_in, self._peak_out, self._over
            self._peak_in = self._peak_out = 0.0
            self._over = False
        return result

    # live output
    def start_output(self, device):
        self.stop_output()
        channels = min(2, sd.query_devices(device)["max_output_channels"])
        out = sd.OutputStream(device=device, channels=channels, samplerate=self.rate,
                              dtype="float32", callback=self._on_output)
        with self._lock:
            self._route.clear()
            self._route_len = 0
            self._out = out
        try:
            out.start()
        except Exception:
            self.stop_output()
            raise

    def stop_output(self):
        with self._lock:
            out, self._out = self._out, None
        if out:
            out.close()

    @property
    def routing(self):
        return self._out is not None

    def _on_output(self, out, frames, _time, _status):
        out.fill(0)
        pos = 0
        with self._lock:
            while pos < frames and self._route:
                block = self._route.popleft()
                take = min(len(block), frames - pos)
                out[pos:pos + take] = block[:take, None]
                if take < len(block):
                    self._route.appendleft(block[take:])
                self._route_len -= take
                pos += take


# ------------------------------------------------------------------------ UI

BG, PANEL, WELL = "#1b1f22", "#24292d", "#14171a"
TEXT, MUTED, LINE = "#eceae4", "#a3a9ad", "#3a4146"
AMBER, GREEN, RED = "#f2ab3c", "#6cc08b", "#ef6a5b"
FONT = "Segoe UI" if IS_WIN else ("Helvetica Neue" if IS_MAC else "DejaVu Sans")


class Meter(tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, height=14, bg=WELL, highlightthickness=0)
        self.level = self.hold = FLOOR_DB
        self.hold_until = 0.0

    def update_level(self, peak):
        db = to_db(peak)
        now = time.monotonic()
        self.level = max(db, self.level - 2.0)
        if db >= self.hold:
            self.hold, self.hold_until = db, now + 1.0
        elif now > self.hold_until:
            self.hold = max(self.level, self.hold - 1.5)
        width = self.winfo_width()

        def pos(value):
            return width * (min(0.0, value) - FLOOR_DB) / -FLOOR_DB

        self.delete("all")
        for low, high, colour in ((FLOOR_DB, -12, GREEN), (-12, -3, AMBER), (-3, 0, RED)):
            if self.level > low:
                self.create_rectangle(pos(low), 0, pos(min(high, self.level)), 14,
                                      fill=colour, width=0)
        if self.hold > FLOOR_DB:
            self.create_rectangle(pos(self.hold) - 2, 0, pos(self.hold), 14, fill=TEXT, width=0)


class App:
    def __init__(self, root):
        self.root = root
        self.engine = Engine()
        self.temp_dir = tempfile.mkdtemp(prefix=TEMP_PREFIX)
        self.takes = {}
        self.take_count = 0
        self.writer = None
        self.recorded = 0
        self.over_until = 0.0
        self.play_token = 0
        self.inputs, self.outputs = {}, {}
        self.setup_state = "ready"  # ready, busy, restart or manual
        self.setup_news = queue.Queue()  # the install thread reports here
        try:
            self.system_mic = SystemMic()
        except Exception:
            self.system_mic = None

        root.title("Mic Booster")
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.style()
        self.build()
        self.load_devices()
        self.fit_window()
        self.tick()

    # ---- layout
    def style(self):
        s = ttk.Style()
        s.theme_use("clam")
        s.configure(".", background=PANEL, foreground=TEXT, font=(FONT, 10),
                    bordercolor=LINE, lightcolor=PANEL, darkcolor=PANEL, focuscolor=AMBER)
        s.configure("Muted.TLabel", foreground=MUTED)
        s.configure("Head.TLabel", font=(FONT, 12, "bold"))
        s.configure("Gain.TLabel", font=(FONT, 28, "bold"), foreground=AMBER)
        s.configure("Step.TLabel", font=(FONT, 10, "bold"), foreground=AMBER)
        s.configure("TButton", background="#333a3f", padding=(12, 6), relief="flat")
        s.map("TButton", background=[("disabled", PANEL), ("active", "#414a50")],
              foreground=[("disabled", "#6d7478")])
        s.configure("Main.TButton", background=AMBER, foreground="#1b1f22", font=(FONT, 10, "bold"))
        s.map("Main.TButton", background=[("disabled", LINE), ("active", "#ffc266")],
              foreground=[("disabled", MUTED)])
        s.configure("TCombobox", fieldbackground=WELL, background="#333a3f", arrowcolor=TEXT, padding=5)
        s.map("TCombobox", fieldbackground=[("readonly", WELL)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", WELL)], selectforeground=[("readonly", TEXT)])
        s.configure("TCheckbutton", indicatorbackground=WELL, indicatorforeground=AMBER)
        s.map("TCheckbutton", background=[("active", PANEL)],
              indicatorbackground=[("selected", WELL)])
        s.configure("Horizontal.TScale", background="#59636a", troughcolor=WELL)
        s.map("Horizontal.TScale", background=[("active", AMBER)])
        s.configure("Treeview", background=WELL, fieldbackground=WELL, foreground=TEXT,
                    rowheight=tkfont.Font(font=(FONT, 10)).metrics("linespace") + 8, borderwidth=0)
        s.map("Treeview", background=[("selected", "#4a4027")], foreground=[("selected", TEXT)])
        s.configure("Treeview.Heading", background=PANEL, foreground=MUTED, relief="flat")
        s.map("Treeview.Heading", background=[("active", PANEL)])
        for key, value in (("background", WELL), ("foreground", TEXT),
                           ("selectBackground", "#4a4027"), ("selectForeground", TEXT)):
            self.root.option_add(f"*TCombobox*Listbox.{key}", value)

    def px(self, size):
        """Scale a pixel size to the screen's DPI, as the fonts already are."""
        return round(size * self.root.winfo_fpixels("1i") / 96)

    def panel(self, title, side, expand=False):
        frame = ttk.Frame(self.columns[side], padding=(16, 9))
        frame.pack(fill="both", expand=expand, pady=(12, 0))
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text=title, style="Head.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        return frame

    def build(self):
        self.status = tk.Label(self.root, bg=BG, fg=MUTED, font=(FONT, 9), anchor="w",
                               wraplength=900, justify="left")
        self.status.pack(side="bottom", fill="x", padx=16, pady=10)
        self.columns = []
        for index in range(2):
            column = tk.Frame(self.root, bg=BG)
            column.pack(side="left", fill="both", expand=True, padx=(12, 0 if index == 0 else 12))
            self.columns.append(column)

        p = self.panel("Microphone", 0)
        ttk.Label(p, text="Device").grid(row=1, column=0, sticky="w", padx=(0, 12))
        self.input_box = ttk.Combobox(p, state="readonly", width=34)
        self.input_box.grid(row=1, column=1, sticky="ew")
        self.input_box.bind("<<ComboboxSelected>>", lambda _e: self.open_mic())
        self.refresh_button = ttk.Button(p, text="Refresh", command=self.load_devices)
        self.refresh_button.grid(row=1, column=2, padx=(10, 0))
        if self.system_mic:
            ttk.Label(p, text="System level").grid(row=2, column=0, sticky="w", padx=(0, 12), pady=(10, 0))
            self.system_var = tk.DoubleVar(value=self.system_mic.get())
            scale = ttk.Scale(p, from_=0, to=100, variable=self.system_var,
                              command=lambda _v: self.show_system())
            scale.grid(row=2, column=1, sticky="ew", pady=(10, 0))
            scale.bind("<ButtonRelease-1>", lambda _e: self.set_system())
            scale.bind("<KeyRelease>", lambda _e: self.set_system())
            self.system_label = ttk.Label(p, width=5, anchor="e")
            self.system_label.grid(row=2, column=2, sticky="e", pady=(10, 0))
            self.show_system()
            ttk.Label(p, text="Affects every app. Try 100% before adding boost.",
                      style="Muted.TLabel").grid(row=3, column=1, columnspan=2, sticky="w", pady=(4, 0))

        p = self.panel("Boost", 0)
        self.gain_label = ttk.Label(p, text="+0 dB", style="Gain.TLabel", width=6)
        self.gain_label.grid(row=1, column=0, rowspan=2, sticky="w", padx=(0, 12))
        self.gain_var = tk.DoubleVar(value=0)
        ttk.Scale(p, from_=0, to=MAX_GAIN_DB, variable=self.gain_var,
                  command=lambda _v: self.gain_changed()).grid(row=1, column=1, columnspan=2, sticky="ew")
        row = ttk.Frame(p)
        row.grid(row=2, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        self.limit_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="Limiter (prevents distortion)", variable=self.limit_var,
                        command=self.gain_changed).pack(side="left")
        ttk.Button(row, text="Reset", command=lambda: self.set_gain(0)).pack(side="right")
        ttk.Label(p, text="Mic").grid(row=3, column=0, sticky="w", pady=(12, 0))
        self.meter_in = Meter(p)
        self.meter_in.grid(row=3, column=1, columnspan=2, sticky="ew", pady=(12, 0))
        ttk.Label(p, text="Boosted").grid(row=4, column=0, sticky="w", pady=(6, 0))
        self.meter_out = Meter(p)
        self.meter_out.grid(row=4, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        self.advice = ttk.Label(p, text="", style="Muted.TLabel")
        self.advice.grid(row=5, column=1, columnspan=2, sticky="w", pady=(6, 0))

        p = self.panel("Mic test", 1, expand=True)
        row = ttk.Frame(p)
        row.grid(row=1, column=0, columnspan=3, sticky="ew")
        self.record_button = ttk.Button(row, text="Record", style="Main.TButton", width=14,
                                        command=self.toggle_record)
        self.record_button.pack(side="left")
        self.clock = ttk.Label(row, text="Talk normally for about 5 seconds.", style="Muted.TLabel")
        self.clock.pack(side="left", padx=12)
        self.tree = ttk.Treeview(p, columns=("length", "peak"), height=4, selectmode="browse")
        for column, text, width in (("#0", "Recording", 200), ("length", "Length", 100),
                                    ("peak", "Mic peak", 110)):
            self.tree.heading(column, text=text, anchor="w")
            self.tree.column(column, width=width, anchor="w")
        p.rowconfigure(2, weight=1)
        self.tree.grid(row=2, column=0, columnspan=3, sticky="nsew", pady=10)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.update_buttons())
        play_row, edit_row = ttk.Frame(p), ttk.Frame(p)
        play_row.grid(row=3, column=0, columnspan=3, sticky="ew")
        edit_row.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.take_buttons = []
        for text, command in (("Play original", lambda: self.play(False)),
                              ("Play boosted", lambda: self.play(True)),
                              ("Auto-set boost", self.auto_gain),
                              ("Save boosted...", self.save),
                              ("Delete", self.delete)):
            row = play_row if text.startswith("Play") else edit_row
            button = ttk.Button(row, text=text, command=command)
            button.pack(side="left", padx=(0, 8))
            self.take_buttons.append(button)
        self.stop_button = ttk.Button(play_row, text="Stop", command=self.stop_playback)
        self.stop_button.pack(side="left")
        ttk.Label(p, text="Recordings are temporary and are deleted when you close the app.",
                  style="Muted.TLabel").grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))

        p = self.panel("Use the boost in other apps", 0, expand=True)
        self.send_label = ttk.Label(p, text="Send to")
        self.send_label.grid(row=1, column=0, sticky="w", padx=(0, 12))
        self.output_box = ttk.Combobox(p, state="readonly")
        self.output_box.grid(row=1, column=1, sticky="ew")
        self.output_box.bind("<<ComboboxSelected>>", lambda _e: self.output_changed())
        self.route_button = ttk.Button(p, text="Start", width=8, command=self.toggle_route)
        self.route_button.grid(row=1, column=2, padx=(10, 0))
        self.route_intro = ttk.Label(p, wraplength=self.px(500), justify="left")
        self.route_intro.grid(row=2, column=0, columnspan=3, sticky="w")
        self.steps_frame = ttk.Frame(p)
        self.steps_frame.grid(row=3, column=0, columnspan=3, sticky="ew")
        self.setup_row = ttk.Frame(p)
        self.setup_row.grid(row=4, column=0, columnspan=3, sticky="w", pady=(12, 0))
        self.setup_button = ttk.Button(self.setup_row, style="Main.TButton")
        self.setup_button.pack(side="left")
        self.setup_button2 = ttk.Button(self.setup_row)
        self.setup_button2.pack(side="left", padx=(8, 0))
        self.route_tip = ttk.Label(p, style="Muted.TLabel", wraplength=self.px(500), justify="left")
        self.route_tip.grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.update_buttons()

    # ---- devices
    def load_devices(self):
        if self.writer:
            return
        self.stop_route()
        self.stop_playback()
        self.engine.stop_input()
        old_in, old_out = self.input_box.get(), self.output_box.get()
        try:
            sd._terminate()  # PortAudio only notices newly plugged devices on restart
            sd._initialize()
            api = sd.query_hostapis(sd.default.hostapi)
            devices = [(i, sd.query_devices(i)) for i in api["devices"]]
        except Exception as error:
            devices, api = [], {"default_input_device": -1}
            self.say(f"Could not read audio devices: {error}", True)
        self.inputs = {f"{d['name']}  [{i}]": i for i, d in devices if d["max_input_channels"]}
        self.outputs = {f"{d['name']}  [{i}]": i for i, d in devices if d["max_output_channels"]}
        self.input_box["values"] = list(self.inputs)
        self.output_box["values"] = list(self.outputs)

        default = next((n for n, i in self.inputs.items() if i == api["default_input_device"]), "")
        if self.is_virtual(default):  # installing a cable can make it the default mic
            default = next((n for n in self.inputs if not self.is_virtual(n)
                            and "sound mapper" not in n.lower()), default)
        choice = old_in if old_in in self.inputs else default or next(iter(self.inputs), "")
        self.input_box.set(choice)
        cables = [n for n in self.outputs if self.is_cable(n)]
        cable = next((n for n in cables if "cable input" in n.lower()), cables[0] if cables else "")
        self.output_box.set(old_out if old_out in self.outputs else cable)
        self.show_route_help()
        if choice:
            self.open_mic()
        elif not self.status["text"]:
            self.say("No microphone found. Plug one in, then press Refresh.", True)
        self.update_buttons()

    @staticmethod
    def is_virtual(name):
        return any(hint in name.lower() for hint in VIRTUAL_HINTS)

    @staticmethod
    def is_cable(name):
        hints = CABLE_HINTS if IS_WIN else VIRTUAL_HINTS
        return any(hint in name.lower() for hint in hints)

    def open_mic(self):
        self.finish_recording()
        self.stop_route()
        try:
            self.engine.start_input(self.inputs[self.input_box.get()])
            self.mic_ok = True
            self.say("Mic is on. Audio stays on this computer.")
        except Exception as error:
            self.mic_ok = False
            self.say(f"Could not open this mic: {error}  Check that microphone access is "
                     "allowed in your privacy settings.", True)
        self.update_buttons()

    # ---- gain
    def show_system(self):
        self.system_label["text"] = f"{self.system_var.get():.0f}%"

    def set_system(self):
        try:
            self.system_mic.set(round(self.system_var.get()))
        except Exception as error:
            self.say(f"Could not change the system level: {error}", True)

    def set_gain(self, db):
        self.gain_var.set(db)
        self.gain_changed()

    def gain_changed(self):
        db = round(self.gain_var.get())
        self.gain_label["text"] = f"+{db} dB"
        self.engine.gain = from_db(db)
        self.engine.limit = self.limit_var.get()

    # ---- recording
    def toggle_record(self):
        if self.writer:
            self.finish_recording()
            return
        self.stop_playback()
        self.take_count += 1
        self.take_path = os.path.join(self.temp_dir, f"test_{self.take_count}.wav")
        try:
            self.writer = open_temp_wav(self.take_path, self.engine.rate)
        except OSError as error:
            self.say(f"Could not create the temporary recording: {error}", True)
            return
        self.recorded, self.take_peak = 0, 0.0
        while not self.engine.record_queue.empty():
            self.engine.record_queue.get_nowait()
        self.engine.recording = True
        self.record_button["text"] = "Stop recording"
        self.update_buttons()

    def drain(self):
        while self.writer:
            try:
                block = self.engine.record_queue.get_nowait()
            except queue.Empty:
                return
            self.writer.writeframes(float_to_i4(block))
            self.recorded += len(block)
            self.take_peak = max(self.take_peak, float(np.max(np.abs(block))))

    def finish_recording(self):
        if not self.writer:
            return
        self.engine.recording = False
        self.drain()
        self.writer.close()
        self.writer = None
        self.record_button["text"] = "Record"
        self.clock["text"] = "Play it back, or use Auto-set boost."
        if self.recorded:
            seconds = self.recorded / self.engine.rate
            item = self.tree.insert("", 0, text=f"Test {self.take_count}", values=(
                f"{seconds:.1f} s", f"{to_db(self.take_peak):.0f} dB"))
            self.takes[item] = self.take_path
            self.tree.selection_set(item)
        else:
            os.remove(self.take_path)
            self.say("Nothing was recorded. The mic sent no audio.", True)
        self.update_buttons()

    def selected(self):
        chosen = self.tree.selection()
        return self.takes.get(chosen[0]) if chosen else None

    def update_buttons(self):
        busy = bool(self.writer)
        state = "normal" if self.selected() and not busy else "disabled"
        for button in self.take_buttons:
            button["state"] = state
        mic_ok = getattr(self, "mic_ok", False)
        self.record_button["state"] = "normal" if mic_ok else "disabled"
        self.route_button["state"] = "normal" if mic_ok and self.outputs else "disabled"
        self.refresh_button["state"] = "disabled" if busy else "normal"
        waiting = busy or self.setup_state == "busy"
        self.setup_button["state"] = self.setup_button2["state"] = "disabled" if waiting else "normal"
        self.stop_button["state"] = "normal" if self.play_token else "disabled"

    def play(self, boosted):
        self.stop_playback()
        audio, rate = read_wav(self.selected())
        if boosted:
            audio = boost(audio, self.engine.gain, self.engine.limit).astype(np.float32)
        try:
            sd.play(audio, rate)
        except Exception as error:
            self.say(f"Could not play the recording: {error}", True)
            return
        self.play_token = self.root.after(int(len(audio) / rate * 1000) + 400, self.stop_playback)
        self.say("Playing with boost." if boosted else "Playing the original.")
        self.update_buttons()

    def stop_playback(self):
        if self.play_token:
            self.root.after_cancel(self.play_token)
            self.play_token = 0
            sd.stop()
            self.say("Playback stopped.")
            self.update_buttons()

    def auto_gain(self):
        db = suggest_gain(*read_wav(self.selected()))
        if db is None:
            self.say("That recording is too short or silent to measure. Record a few seconds of speech.", True)
            return
        self.set_gain(db)
        note = " That is the maximum, so also move closer or raise the system level." if db == MAX_GAIN_DB else ""
        self.say(f"Boost set to +{db} dB from that recording.{note}")

    def save(self):
        source = self.selected()
        path = filedialog.asksaveasfilename(defaultextension=".wav", initialfile="mic_test.wav",
                                            filetypes=[("WAV audio", "*.wav")])
        if not path:
            return
        try:
            audio, rate = read_wav(source)
            export_wav(path, boost(audio, self.engine.gain, self.engine.limit), rate)
            self.say(f"Saved to {path}")
        except OSError as error:
            self.say(f"Could not save: {error}", True)

    def delete(self):
        self.stop_playback()
        item = self.tree.selection()[0]
        os.remove(self.takes.pop(item))
        self.tree.delete(item)
        self.update_buttons()

    # ---- live output
    def show_route_help(self):
        """Show the setup guide until a cable exists, then how to use it."""
        found = any(self.is_cable(n) for n in self.outputs)
        setup = IS_WIN and (not found or self.setup_state in ("busy", "restart"))
        for widget in (self.send_label, self.output_box, self.route_button):
            widget.grid_remove() if setup else widget.grid()
        self.setup_row.grid() if setup else self.setup_row.grid_remove()

        name = self.output_box.get()
        intro, steps, tip = "", (), ""
        if setup:
            intro = "One-time setup: other apps need a free virtual cable to hear you."
            steps = INSTALL_STEPS
            tip = "VB-CABLE is donationware by VB-Audio. Donations welcome: www.vb-cable.com"
            first = "Install VB-CABLE", self.install_cable
            second = "Check again", self.check_cable
            if self.setup_state == "restart":
                intro = ("Did the installer say it was finished? Then restart the PC "
                         "and open Mic Booster again. If not, install again.")
                steps = ()
                first, second = ("Restart PC", self.restart_pc), ("Install again", self.install_cable)
            elif self.setup_state == "manual":
                intro = "The automatic install did not work. You can do it yourself:"
                steps = MANUAL_STEPS
                first, second = ("Open download page", self.get_cable), ("Try again", self.install_cable)
            self.setup_button.configure(text=first[0], command=first[1])
            self.setup_button2.configure(text=second[0], command=second[1])
        elif not found:
            intro = ("Other apps need a virtual audio cable to receive the boosted mic, such as "
                     "BlackHole on Mac. Install one, press Refresh, and choose it here.")
        elif name and not self.is_cable(name):
            intro = ("This only plays your voice out loud. For Discord or games, "
                     "choose a virtual cable above.")
        else:
            steps = ("Click Start.",
                     f"In Discord or your game, open the voice settings and set the microphone "
                     f"to {self.mic_name(name)}.",
                     "Keep this window open while you talk.")
            if IS_WIN:
                tip = "No sound from your PC? Choose your speakers again in Windows sound settings."
        self.show_text(self.route_intro, intro)
        self.show_text(self.route_tip, tip)
        for child in self.steps_frame.winfo_children():
            child.destroy()
        for number, text in enumerate(steps, 1):
            ttk.Label(self.steps_frame, text=number, style="Step.TLabel").grid(
                row=number, column=0, sticky="nw", padx=(0, 10), pady=(5, 0))
            ttk.Label(self.steps_frame, text=text, wraplength=self.px(475), justify="left").grid(
                row=number, column=1, sticky="w", pady=(5, 0))
        self.steps_frame.grid() if steps else self.steps_frame.grid_remove()
        self.fit_window()

    @staticmethod
    def show_text(label, text):
        label["text"] = text
        label.grid() if text else label.grid_remove()

    @staticmethod
    def mic_name(output):
        """What other apps call the far end of this cable."""
        name = output.lower()
        if "voicemeeter" in name:
            return "the Voicemeeter Out you use"
        if "blackhole" in name:
            return "BlackHole"
        return "CABLE Output" if "cable" in name else "the cable's output"

    def fit_window(self):
        self.root.update_idletasks()
        self.root.minsize(self.root.winfo_reqwidth(), self.root.winfo_reqheight())

    def output_changed(self):
        self.stop_route()
        self.show_route_help()

    def set_setup(self, state):
        self.setup_state = state
        self.show_route_help()
        self.update_buttons()

    def install_cable(self):
        self.set_setup("busy")
        self.say("Finding the latest VB-CABLE...")
        threading.Thread(target=self.install_worker, daemon=True).start()

    def install_worker(self):
        """Runs in a thread, so it must not touch the window. It only posts (state, text)."""
        post = self.setup_news.put
        folder = None
        try:
            # Not in temp_dir: the installer still needs its files if this app is closed.
            folder = tempfile.mkdtemp(prefix=TEMP_PREFIX)
            setup = download_cable(folder, lambda text: post(("busy", text)))
            post(("busy", "Checking that the installer really comes from VB-Audio..."))
            if not is_signed_by_vb_audio(setup):
                raise RuntimeError("the installer's signature could not be confirmed, so it was not opened")
            post(("busy", "Click Yes when Windows asks, then click Install Driver."))
            if run_and_wait(setup):
                post(("restart", "The installer has closed."))
            else:
                post(("ready", "Windows did not get permission, so nothing was installed. "
                               "Click Install VB-CABLE to try again."))
        except Exception as error:
            post(("manual", f"Could not install VB-CABLE: {error}"))
        if folder:
            shutil.rmtree(folder, ignore_errors=True)

    def read_setup_news(self):
        while not self.setup_news.empty():
            state, text = self.setup_news.get_nowait()
            if state != self.setup_state:
                self.set_setup(state)
            self.say(text, state in ("ready", "manual"))

    def restart_pc(self):
        if not messagebox.askokcancel("Restart PC", "Save anything you have open first.\n\n"
                                      "Restart the PC now?", icon="warning", default="cancel"):
            return
        # /t 0 does not force apps with unsaved work to close
        result = subprocess.run(["shutdown", "/r", "/t", "0"], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            self.say("Could not restart. Use Restart in the Start menu instead.", True)

    def get_cable(self):
        if webbrowser.open(CABLE_URL):
            self.say("Download page opened in your browser. Come back here for step 2.")
        else:
            self.say(f"Could not open the browser. Go to {CABLE_URL} yourself.", True)

    def check_cable(self):
        self.load_devices()
        if any(self.is_cable(n) for n in self.outputs):
            self.say("Virtual cable found. Click Start to use your boosted mic.")
        else:
            self.say("No virtual cable yet. If you already installed it, restart the PC.", True)

    def toggle_route(self):
        if self.engine.routing:
            self.stop_route()
            return
        name = self.output_box.get()
        if not name:
            self.say("Choose where to send the boosted mic first.", True)
            return
        if not self.is_virtual(name) and not messagebox.askokcancel(
                "Risk of loud feedback", "This looks like a speaker or headphones, not a virtual cable. "
                "With speakers, a boosted mic can squeal loudly.\n\nPut headphones on and turn the "
                "volume down first. Continue?", icon="warning", default="cancel"):
            return
        try:
            self.engine.start_output(self.outputs[name])
            self.route_button["text"] = "Stop"
            self.say("Sending the boosted mic. Keep this window open.")
        except Exception as error:
            self.say(f"Could not send to that device: {error}", True)

    def stop_route(self):
        if self.engine.routing:
            self.engine.stop_output()
            self.say("Stopped sending the boosted mic.")
        self.route_button["text"] = "Start"

    # ---- loop
    def say(self, text, problem=False):
        self.status.configure(text=text, fg=RED if problem else MUTED)

    def tick(self):
        self.drain()
        self.read_setup_news()
        if self.writer:
            seconds = self.recorded / self.engine.rate
            self.clock["text"] = f"Recording  {int(seconds // 60)}:{seconds % 60:04.1f}"
            if seconds >= MAX_RECORD_SECONDS:
                self.finish_recording()
        peak_in, peak_out, over = self.engine.levels()
        self.meter_in.update_level(peak_in)
        self.meter_out.update_level(peak_out)
        now = time.monotonic()
        if over:
            self.over_until = now + 1.5
        hold = self.meter_out.hold
        if self.meter_in.hold > -0.5:
            text = "The mic itself is overloading. Lower the system level or back away."
        elif now < self.over_until:
            text = "Too loud. Lower the boost a little."
        elif hold <= -45:
            text = "Say something to see your level."
        elif hold < -20:
            text = "Quiet. Add more boost."
        else:
            text = "Good level."
        if self.advice["text"] != text:
            self.advice["text"] = text
        self.root.after(40, self.tick)

    def close(self):
        self.finish_recording()
        self.stop_playback()
        self.engine.stop_input()
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        self.root.destroy()


def clear_old_temp():
    """Remove folders a crash left behind (over a day old)."""
    base = tempfile.gettempdir()
    for name in os.listdir(base):
        path = os.path.join(base, name)
        try:
            if name.startswith(TEMP_PREFIX) and time.time() - os.path.getmtime(path) > 86400:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def main():
    if IS_WIN:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text
        except Exception:
            pass
    clear_old_temp()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
