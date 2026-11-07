"""Basara 4 PC launcher - by Razz.

Runs Sengoku Basara 4 Sumeragi (PS4, CUSA01159) on the native runtime in bin\\ (basara4-core.exe), a fork of
SpartanPort. Free software under the GNU GPL v2 or later; the credits are in NOTICE.md.

Everything lives next to this program:
  bin\\   the runtime (basara4-core.exe) and its DLLs
  game\\  the game dump (the folder with eboot.bin); another folder can be chosen
  out\\   the prepared game image, made automatically from eboot.bin
  user\\  saves, shader cache, settings, the log
"""
import hashlib
import importlib.util
import json
import os
import re
import runpy
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)
if "SPARTAN_ROOT" in os.environ:
    ROOT = Path(os.environ["SPARTAN_ROOT"]).resolve()
elif FROZEN:
    ROOT = Path(sys.executable).resolve().parent
elif (Path.cwd() / "user").is_dir() and (Path.cwd() / "bin").is_dir():
    ROOT = Path.cwd().resolve()
else:
    ROOT = Path(__file__).resolve().parent.parent
try:
    os.chdir(str(ROOT))
except OSError:
    pass
BIN, OUT, USER, SCRIPTS = ROOT / "bin", ROOT / "out", ROOT / "user", ROOT / "scripts"
DATA = ROOT / "data"
TRANSLATION_DB = DATA / "en_translation_db.json"
PATCH_DIR = ROOT / "mods" / "english_patch"
GMD_FIX_DIR = ROOT / "mods" / "gmd_header_fix"
XBOX_PROMPT_DIR = ROOT / "mods" / "xbox_prompts"
KBM_PROMPT_DIR = ROOT / "mods" / "kbm_prompts"
OVERLAY_DIR = USER / "app0_overlay"
CONFIG = USER / "launcher.json"
INI = USER / "basara4.ini"
OLD_INI = USER / "spartanport.ini"
WINDOW_ICON = USER / "window_icon.bmp"
CORE = BIN / "basara4-core.exe"
VERSION = "1.2.0"
BRAND = "Basara 4 PC"
AUTHOR = "Razz"
FORK = "DarkTama"
FORK_ACCENT = "#e0a952"
GITHUB_REPO = f"{FORK}/basara4-native-pc"


FATAL_PATTERNS = [
    r"(STOP: .*)",
    r"(Fault: .*)",
    r"(GPU \[Debug\] <Critical> .*)",
    r"(Failed to create (?:graphics|compute|the squaring) pipeline.*)",
    r"(ASSERT_MSG.*)",
    r"(vk::Result=.*)",
    r"(VK_ERROR_\w+)",
    r"(GPU \[Render\.Vulkan\] <Error> .*)",
    r"(GPU \[Lib\.\w+\] <Error> .*)",
    r"(Runtime: open\(.*?\) -> not found)",
    r"(guest raised debug exception .*)",
    r"(cannot create \d+ MiB of guest memory .*)",
    r"(error 1455.*)",
    r"(ERROR_COMMITMENT_LIMIT.*)",
    r"(no rewrite table matches the image.*)",
    r"(missing MOVBE, BMI1, LZCNT.*)",
    r"(Failed allocating (?:image|buffer|texture) with error .*)",
    r"(Required Vulkan (?:extension|feature) unavailable: .*)",
    r"(Vulkan \d+\.\d+ is required.*)",
    r"(Failed to create (?:Vulkan logical )?device.*)",
]


def extract_crash_summary(log_path, max_context_lines=10):
    """Parses log from bottom-up and extracts fatal signatures and tail context."""
    if not log_path.is_file():
        return {"detected_errors": ["File log tidak ditemukan (game belum sempat menulis log)."], "tail_context": ""}
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        return {"detected_errors": [f"Gagal membaca log: {e}"], "tail_context": ""}
    if not lines:
        return {"detected_errors": ["Log kosong (game berhenti sebelum inisialisasi)."], "tail_context": ""}

    tail_lines = lines[-max_context_lines:]
    detected = []
    for line in reversed(lines):
        for pat in FATAL_PATTERNS:
            m = re.search(pat, line)
            if m:
                matched_str = m.group(1).strip()
                if matched_str not in detected:
                    detected.append(matched_str)
        if len(detected) >= 4:
            break
    return {
        "detected_errors": detected if detected else ["Tidak ada fatal signature terdaftar (game keluar mendadak)."],
        "tail_context": "\n".join(tail_lines),
        "total_lines": len(lines)
    }


def parse_version(tag):
    """Parses version strings like 'v1.1.2' or '1.0.6' into a comparable tuple of ints."""
    nums = re.findall(r"\d+", str(tag))
    return tuple(int(n) for n in nums) if nums else (0,)


def check_latest_release(repo=GITHUB_REPO):
    """Checks the latest GitHub release. Returns dict of asset info or None."""
    try:
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        req = urllib.request.Request(url, headers={"User-Agent": "Basara4-PC-Launcher"})
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=6, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = data.get("tag_name", "")
        if parse_version(tag) > parse_version(VERSION):
            for a in data.get("assets", []):
                name = a.get("name", "")
                if name.endswith(".zip") and ("basara4" in name.lower() or "windows" in name.lower()):
                    return {
                        "tag": tag,
                        "url": a.get("browser_download_url"),
                        "name": name,
                        "size": a.get("size", 0),
                        "body": data.get("body", ""),
                    }
            for a in data.get("assets", []):
                if a.get("name", "").endswith(".zip"):
                    return {
                        "tag": tag,
                        "url": a.get("browser_download_url"),
                        "name": name,
                        "size": a.get("size", 0),
                        "body": data.get("body", ""),
                    }
    except Exception:
        pass
    return None
LOG = USER / "last_run.log"
PREPARE_LOG = USER / "prepare.log"
MAPPING = USER / "gamepad_mapping.txt"
AUDIO_LOG = USER / "audio_debug.log"
AUDIO_WAV = USER / "audio_wav"  # SPARTAN_AUDIO_WAV_DIR: float WAV capture of the mix and of long voices
STAMP = OUT / "prepared.json"
WAV_WARNING = ("WAV capture saves the final mix and every long voice as uncompressed audio in user\\audio_wav: about 70 MB per "
               "minute, up to 3 GB for one session.\n\nUse it only to find an audio problem, and delete the files afterwards.\n\n"
               "It applies to the next game start only and switches itself off after that. It also turns on the audio debug "
               "log. Turn it on?")
PIPELINE = [("prepare.py", []), ("link_libc.py", []), ("link_modules.py", []),
            ("content_profile.py", ["--sku", "full"]),
            ("isa_rewrite.py", [])]
NO_WINDOW = 0x08000000


def wav_captures():
    """The audio captures an earlier session left in user\\audio_wav: (files, total bytes)."""
    files = sorted(AUDIO_WAV.glob("*.wav")) if AUDIO_WAV.is_dir() else []
    total = 0
    for f in files:
        try:
            total += f.stat().st_size
        except OSError:
            pass
    return files, total


def format_size(n):
    return f"{n / 2**30:.1f} GB" if n >= 2**30 else f"{n / 2**20:.0f} MB"


def check_commit_limit_mb():
    """Returns available virtual memory (page file commit limit) in MB, or None if unavailable."""
    try:
        import ctypes
        from ctypes import wintypes
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]
        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return stat.ullAvailPageFile // (1024 * 1024)
    except Exception:
        pass
    return None


def run_script_mode():
    """`launcher.exe --run-script NAME args...`: runs one of the preparation scripts in this process."""
    script = SCRIPTS / sys.argv[2]
    sys.path.insert(0, str(SCRIPTS))
    sys.argv = [str(script)] + sys.argv[3:]
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as exit_:
        code = exit_.code
        sys.exit(code if isinstance(code, int) else (0 if code is None else 1))


if len(sys.argv) > 2 and sys.argv[1] == "--run-script":
    run_script_mode()
    sys.exit(0)

import tkinter as tk  # noqa: E402  (after the script mode, which needs no window)
from tkinter import filedialog, font as tkfont, messagebox, ttk  # noqa: E402

try:
    from PIL import Image, ImageTk
except ImportError:  # still works, just without artwork
    Image = None

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import basara4_patches  # noqa: E402
import basara4_translation  # noqa: E402
import basara4_prompts  # noqa: E402
import basara4_overlay  # noqa: E402
import basara4_repatch  # noqa: E402
import basara4_gmd_fix  # noqa: E402
import game_update  # noqa: E402
import dlc  # noqa: E402
import patches  # noqa: E402
import basara4_nav as nav  # noqa: E402
import basara4_theme as theme_mod  # noqa: E402
import basara4_report as report_mod  # noqa: E402

DEFAULTS = {"language": "en", "game": "", "game_update": "", "dlc_folder": "", "display_mode": "borderless", "vsync": True, "fps_limit": 60, "rcas": False,
            "anisotropy": 0, "resolution": "native", "upscale": "off", "audio_log": False, "audio_wav": False,
            "gpu_index": -1, "keymap": {}, "mouse_camera": True, "mouse_sens": 100, "mouse_invert_x": False,
            "mouse_invert_y": False, "english_patch": False, "ps3_patch_source": "",
            "p1_control": "pad1", "p2_control": "none", "prompt_layout": "auto",
            "dual_monitor_coop": False, "launcher_theme": "yoshiteru", "crash_report_prompt": True}

DEFAULT_PC_KEYMAP = {
    "square": "Mouse Left",       # Serangan Biasa (Normal Attack)
    "triangle": "Mouse Right",    # Special Skill 1
    "cross": "Space",             # Lompat (Jump)
    "l1": "Left Shift",           # Tangkis / Guard / Evade
    "r1": "E",                    # Special Skill 2
    "r2": "Q",                    # Special Skill 3
    "circle": "F",                # Basara Attack (Ultimate)
    "l2": "R",                    # Sengoku Drive / Poise Boost
    "touchpad": "Tab",            # Taunt / Provoke
    "options": "Return",          # Pause / In-Game Menu
    "up": "Up",                   # D-Pad Up
    "down": "Down",               # D-Pad Down
    "left": "Left",               # D-Pad Left
    "right": "Right",             # D-Pad Right
    "l3": "Z",                    # L3
    "r3": "C",                    # R3
}

ACTION_DESCRIPTIONS_EN = [
    ("square", "Normal Attack", "Square"),
    ("triangle", "Special Skill 1", "Triangle"),
    ("cross", "Jump", "Cross"),
    ("circle", "Basara Attack (Ultimate)", "Circle"),
    ("l1", "Guard / Evade / Dash", "L1"),
    ("r1", "Special Skill 2", "R1"),
    ("r2", "Special Skill 3", "R2"),
    ("l2", "Sengoku Drive / Boost", "L2"),
    ("touchpad", "Taunt / Provoke", "Touchpad / Tab"),
    ("options", "Pause / In-Game Menu", "Options / Enter"),
    ("up", "D-Pad Up", "D-Pad Up"),
    ("down", "D-Pad Down", "D-Pad Down"),
    ("left", "D-Pad Left", "D-Pad Left"),
    ("right", "D-Pad Right", "D-Pad Right"),
    ("l3", "L3 Action", "L3"),
    ("r3", "R3 Action / Lock-on", "R3"),
]

ACTION_DESCRIPTIONS_ID = [
    ("square", "Serangan Biasa (Normal Attack)", "Kotak / Square"),
    ("triangle", "Skill Spesial 1 (Skill Utama)", "Segitiga / Triangle"),
    ("cross", "Lompat (Jump)", "Silang / Cross"),
    ("circle", "Serangan Basara (Ultimate)", "Lingkaran / Circle"),
    ("l1", "Tangkis / Guard / Dash", "L1"),
    ("r1", "Skill Spesial 2 (Skill Tambahan)", "R1"),
    ("r2", "Skill Spesial 3 (Skill Karakter)", "R2"),
    ("l2", "Sengoku Drive / Poise Boost", "L2"),
    ("touchpad", "Ejekan (Taunt / Provoke)", "Touchpad / Tab"),
    ("options", "Jeda / Menu Game (Pause)", "Options / Enter"),
    ("up", "D-Pad Atas (Navigasi / Perintah)", "D-Pad Atas"),
    ("down", "D-Pad Bawah (Navigasi / Perintah)", "D-Pad Bawah"),
    ("left", "D-Pad Kiri (Navigasi / Perintah)", "D-Pad Kiri"),
    ("right", "D-Pad Kanan (Navigasi / Perintah)", "D-Pad Kanan"),
    ("l3", "Aksi L3", "L3"),
    ("r3", "Aksi R3 / Lock-on", "R3"),
]
ACTION_DESCRIPTIONS = ACTION_DESCRIPTIONS_ID


def enumerate_gpus():
    """Enumerate system Vulkan GPUs using vulkan-1.dll. Returns list of (index, display_name, is_discrete)."""
    gpus = [(-1, "Auto (Prefer discrete GPU)", True)]
    try:
        import ctypes
        vulkan = ctypes.cdll.LoadLibrary("vulkan-1.dll")
        class VkApplicationInfo(ctypes.Structure):
            _fields_ = [
                ("sType", ctypes.c_uint32), ("pNext", ctypes.c_void_p),
                ("pApplicationName", ctypes.c_char_p), ("applicationVersion", ctypes.c_uint32),
                ("pEngineName", ctypes.c_char_p), ("engineVersion", ctypes.c_uint32),
                ("apiVersion", ctypes.c_uint32),
            ]
        class VkInstanceCreateInfo(ctypes.Structure):
            _fields_ = [
                ("sType", ctypes.c_uint32), ("pNext", ctypes.c_void_p),
                ("flags", ctypes.c_uint32), ("pApplicationInfo", ctypes.POINTER(VkApplicationInfo)),
                ("enabledLayerCount", ctypes.c_uint32), ("ppEnabledLayerNames", ctypes.c_void_p),
                ("enabledExtensionCount", ctypes.c_uint32), ("ppEnabledExtensionNames", ctypes.c_void_p),
            ]
        class VkPhysicalDeviceProperties(ctypes.Structure):
            _fields_ = [
                ("apiVersion", ctypes.c_uint32), ("driverVersion", ctypes.c_uint32),
                ("vendorID", ctypes.c_uint32), ("deviceID", ctypes.c_uint32),
                ("deviceType", ctypes.c_uint32), ("deviceName", ctypes.c_char * 256),
                ("pipelineCacheUUID", ctypes.c_ubyte * 16), ("limits", ctypes.c_byte * 504),
                ("sparseProperties", ctypes.c_byte * 20),
            ]
        app_info = VkApplicationInfo(sType=1, pApplicationName=b"Basara4Launcher", apiVersion=(1 << 22) | (2 << 12))
        ci = VkInstanceCreateInfo(sType=2, pApplicationInfo=ctypes.pointer(app_info))
        vulkan.vkCreateInstance.argtypes = [ctypes.POINTER(VkInstanceCreateInfo), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        vulkan.vkCreateInstance.restype = ctypes.c_int32
        vulkan.vkDestroyInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        vulkan.vkEnumeratePhysicalDevices.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p)]
        vulkan.vkEnumeratePhysicalDevices.restype = ctypes.c_int32
        vulkan.vkGetPhysicalDeviceProperties.argtypes = [ctypes.c_void_p, ctypes.POINTER(VkPhysicalDeviceProperties)]

        inst = ctypes.c_void_p()
        if vulkan.vkCreateInstance(ctypes.byref(ci), None, ctypes.byref(inst)) == 0:
            count = ctypes.c_uint32(0)
            vulkan.vkEnumeratePhysicalDevices(inst, ctypes.byref(count), None)
            if count.value > 0:
                devs = (ctypes.c_void_p * count.value)()
                vulkan.vkEnumeratePhysicalDevices(inst, ctypes.byref(count), devs)
                for i in range(count.value):
                    p = VkPhysicalDeviceProperties()
                    vulkan.vkGetPhysicalDeviceProperties(devs[i], ctypes.byref(p))
                    name = p.deviceName.decode("utf-8", errors="replace").strip("\x00")
                    is_disc = (p.deviceType == 2)
                    kind_tag = "dGPU" if is_disc else ("iGPU" if p.deviceType == 1 else "GPU")
                    gpus.append((i, f"GPU {i}: {name} ({kind_tag})", is_disc))
            vulkan.vkDestroyInstance(inst, None)
    except Exception:
        pass
    return gpus


SYSTEM_GPUS = enumerate_gpus()


def detect_connected_gamepads():
    """Detects connected gamepads using bin/SDL3.dll via ctypes (with native XInput fallback). Returns list of pad names."""
    gamepads = []
    sdl_dll = BIN / "SDL3.dll"
    if sdl_dll.is_file():
        try:
            import ctypes
            sdl = ctypes.CDLL(str(sdl_dll))
            SDL_INIT_GAMEPAD = 0x00002000
            SDL_INIT_JOYSTICK = 0x00000200
            if hasattr(sdl, "SDL_SetHint"):
                sdl.SDL_SetHint.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
                sdl.SDL_SetHint.restype = ctypes.c_bool
                sdl.SDL_SetHint(b"SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", b"1")
            if hasattr(sdl, "SDL_InitSubSystem"):
                sdl.SDL_InitSubSystem.restype = ctypes.c_bool
                sdl.SDL_InitSubSystem.argtypes = [ctypes.c_uint32]
                sdl.SDL_InitSubSystem(SDL_INIT_GAMEPAD | SDL_INIT_JOYSTICK)
            if hasattr(sdl, "SDL_UpdateGamepads"):
                sdl.SDL_UpdateGamepads()
            if hasattr(sdl, "SDL_PumpEvents"):
                sdl.SDL_PumpEvents()

            if hasattr(sdl, "SDL_GetGamepads"):
                sdl.SDL_GetGamepads.restype = ctypes.POINTER(ctypes.c_uint32)
                sdl.SDL_GetGamepads.argtypes = [ctypes.POINTER(ctypes.c_int)]
                count = ctypes.c_int(0)
                pads = sdl.SDL_GetGamepads(ctypes.byref(count))
                if pads and count.value > 0:
                    if hasattr(sdl, "SDL_GetGamepadNameForID"):
                        sdl.SDL_GetGamepadNameForID.restype = ctypes.c_char_p
                        sdl.SDL_GetGamepadNameForID.argtypes = [ctypes.c_uint32]
                    for i in range(count.value):
                        name_bytes = sdl.SDL_GetGamepadNameForID(pads[i]) if hasattr(sdl, "SDL_GetGamepadNameForID") else None
                        name = name_bytes.decode("utf-8", errors="replace").strip() if name_bytes else f"Controller {i + 1}"
                        gamepads.append(name)
                    if hasattr(sdl, "SDL_free"):
                        sdl.SDL_free(pads)

            if not gamepads and hasattr(sdl, "SDL_GetJoysticks"):
                sdl.SDL_GetJoysticks.restype = ctypes.POINTER(ctypes.c_uint32)
                sdl.SDL_GetJoysticks.argtypes = [ctypes.POINTER(ctypes.c_int)]
                jcount = ctypes.c_int(0)
                joys = sdl.SDL_GetJoysticks(ctypes.byref(jcount))
                if joys and jcount.value > 0:
                    if hasattr(sdl, "SDL_GetJoystickNameForID"):
                        sdl.SDL_GetJoystickNameForID.restype = ctypes.c_char_p
                        sdl.SDL_GetJoystickNameForID.argtypes = [ctypes.c_uint32]
                    for i in range(jcount.value):
                        name_bytes = sdl.SDL_GetJoystickNameForID(joys[i]) if hasattr(sdl, "SDL_GetJoystickNameForID") else None
                        name = name_bytes.decode("utf-8", errors="replace").strip() if name_bytes else f"Joystick {i + 1}"
                        gamepads.append(name)
                    if hasattr(sdl, "SDL_free"):
                        sdl.SDL_free(joys)
        except Exception:
            pass

    # Windows native XInput fallback if SDL3 enumeration returned empty
    if not gamepads:
        try:
            import ctypes
            for dll_name in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
                try:
                    xi = ctypes.windll.LoadLibrary(dll_name)
                    class XINPUT_STATE(ctypes.Structure):
                        _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("wButtons", ctypes.c_ushort),
                                    ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                                    ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short),
                                    ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]
                    for slot in range(4):
                        state = XINPUT_STATE()
                        if xi.XInputGetState(slot, ctypes.byref(state)) == 0:
                            gamepads.append(f"Xbox Controller (Slot {slot + 1})")
                    if gamepads:
                        break
                except Exception:
                    continue
        except Exception:
            pass

    return gamepads


DISPLAY_MODES_EN = [("Windowed", "windowed"), ("Borderless", "borderless"), ("Exclusive", "fullscreen")]
DISPLAY_MODES_ID = [("Jendela", "windowed"), ("Tanpa Batas", "borderless"), ("Layar Penuh", "fullscreen")]

FPS_LIMITS_EN = [("60 (game default)", 60), ("90", 90), ("120", 120), ("144", 144), ("165", 165),
                 ("240", 240), ("Unlimited", 0)]
FPS_LIMITS_ID = [("60 (standar game)", 60), ("90", 90), ("120", 120), ("144", 144), ("165", 165),
                 ("240", 240), ("Tanpa Batas", 0)]

RESOLUTIONS_EN = [("1920 x 1080  (native)", "native"), ("1280 x 720", "720p"), ("1600 x 900", "900p"),
                  ("2560 x 1440", "1440p"), ("3200 x 1800", "1800p"), ("3840 x 2160  (4K)", "4K"),
                  ("3840 x 1080  (Dual 1080p)", "3840x1080")]
RESOLUTIONS_ID = [("1920 x 1080  (asli)", "native"), ("1280 x 720", "720p"), ("1600 x 900", "900p"),
                  ("2560 x 1440", "1440p"), ("3200 x 1800", "1800p"), ("3840 x 2160  (4K)", "4K"),
                  ("3840 x 1080  (Dual 1080p)", "3840x1080")]

UPSCALERS_EN = [("Off (Native 1080p)", "off"), ("FSR 1 (Spatial Sharpening)", "fsr1"),
                ("FSR 3.1 (Temporal Reconstruction)", "fsr3"), ("DLSS (NVIDIA RTX)", "dlss")]
UPSCALERS_ID = [("Nonaktif (Native 1080p)", "off"), ("FSR 1 (Penajaman Spasial)", "fsr1"),
                ("FSR 3.1 (Rekonstruksi Temporal)", "fsr3"), ("DLSS (Khusus NVIDIA RTX)", "dlss")]

P1_CONTROLS_EN = [
    ("Gamepad 1 (Primary / First detected)", "pad1"),
    ("Gamepad 2 (Secondary)", "pad2"),
    ("Keyboard & Mouse Only", "kbm"),
]
P1_CONTROLS_ID = [
    ("Gamepad 1 (Stik Utama / Terdeteksi Pertama)", "pad1"),
    ("Gamepad 2 (Stik Kedua)", "pad2"),
    ("Keyboard & Mouse Saja", "kbm"),
]

P2_CONTROLS_EN = [
    ("None (Disabled / Single Player)", "none"),
    ("Gamepad 2 (Secondary)", "pad2"),
    ("Gamepad 1 (Co-op with P1 on KBM)", "pad1"),
    ("Keyboard & Mouse", "kbm"),
]
P2_CONTROLS_ID = [
    ("Tidak Ada (Nonaktif / Single Player)", "none"),
    ("Gamepad 2 (Stik Kedua)", "pad2"),
    ("Gamepad 1 (Co-op dengan P1 pakai KBM)", "pad1"),
    ("Keyboard & Mouse", "kbm"),
]

P1_CONTROL_MAP = {n: v for n, v in P1_CONTROLS_EN + P1_CONTROLS_ID}
P1_CONTROL_MAP.update({"pad1": "pad1", "pad2": "pad2", "kbm": "kbm"})

P2_CONTROL_MAP = {n: v for n, v in P2_CONTROLS_EN + P2_CONTROLS_ID}
P2_CONTROL_MAP.update({"none": "none", "pad2": "pad2", "pad1": "pad1", "kbm": "kbm"})

PROMPT_LAYOUTS_EN = [
    ("Auto (Xbox on Gamepad, KBM on Keyboard)", "auto"),
    ("Xbox (A / B / X / Y)", "xbox"),
    ("Keyboard & Mouse", "kbm"),
    ("PlayStation (✕ / ◯ / △ / □)", "ps"),
]
PROMPT_LAYOUTS_ID = [
    ("Otomatis (Sesuai Controller P1)", "auto"),
    ("Xbox (A / B / X / Y)", "xbox"),
    ("Keyboard & Mouse", "kbm"),
    ("PlayStation (✕ / ◯ / △ / □)", "ps"),
]

PROMPT_LAYOUT_MAP = {n: v for n, v in PROMPT_LAYOUTS_EN + PROMPT_LAYOUTS_ID}
PROMPT_LAYOUT_MAP.update({"auto": "auto", "xbox": "xbox", "kbm": "kbm", "ps": "ps"})

ANISO_EN = [("Off", 0), ("2x", 2), ("4x", 4), ("8x", 8), ("16x", 16)]
ANISO_ID = [("Nonaktif", 0), ("2x", 2), ("4x", 4), ("8x", 8), ("16x", 16)]

FPS_LIMIT_MAP = {
    "60 (game default)": 60, "60 (standar game)": 60, "60": 60,
    "90": 90, "120": 120, "144": 144, "165": 165, "240": 240,
    "Unlimited": 0, "Tanpa Batas": 0, "0": 0
}

UPSCALER_MAP = {
    "Off (Native 1080p)": "off", "Nonaktif (Native 1080p)": "off",
    "Off  (plain scaling)": "off", "Nonaktif  (skala standar)": "off", "Off": "off", "Nonaktif": "off",
    "FSR 1 (Spatial Sharpening)": "fsr1", "FSR 1 (Penajaman Spasial)": "fsr1",
    "FSR 1  (sharper)": "fsr1", "FSR 1  (lebih tajam)": "fsr1", "fsr1": "fsr1", "off": "off",
    "FSR 3.1 (Temporal Reconstruction)": "fsr3", "FSR 3.1 (Rekonstruksi Temporal)": "fsr3", "fsr3": "fsr3",
    "DLSS (NVIDIA RTX)": "dlss", "DLSS (Khusus NVIDIA RTX)": "dlss", "dlss": "dlss",
}

ANISO_MAP = {
    "Off": 0, "Nonaktif": 0, "0": 0,
    "2x": 2, "4x": 4, "8x": 8, "16x": 16,
    2: 2, 4: 4, 8: 8, 16: 16, 0: 0
}

RESOLUTION_MAP = {
    "1920 x 1080  (native)": "native", "1920 x 1080  (asli)": "native", "native": "native",
    "1280 x 720": "720p", "720p": "720p",
    "1600 x 900": "900p", "900p": "900p",
    "2560 x 1440": "1440p", "1440p": "1440p",
    "3200 x 1800": "1800p", "1800p": "1800p",
    "3840 x 2160  (4K)": "4K", "4K": "4K",
    "3840 x 1080  (Dual 1080p)": "3840x1080", "3840x1080": "3840x1080"
}

def sync_color_constants(theme):
    global BG, PANEL, FG, MUTED, GOLD, RED, FIELD, EDGE, LINE, RULE, HOVER, OK
    BG = theme["bg_main"]
    PANEL = theme["bg_card"]
    FG = theme["fg_primary"]
    MUTED = theme["fg_muted"]
    GOLD = theme["accent_primary"]
    RED = theme["play_bg"]
    FIELD = theme["bg_control"]
    EDGE = theme["border_card"]
    LINE = theme["border_card"]
    RULE = theme["border_card"]
    HOVER = theme["bg_hover"]
    OK = theme.get("ok", "#7da36b")


_init_theme = theme_mod.get_theme("yoshiteru")
BG, PANEL, FG, MUTED, GOLD, RED = (
    _init_theme["bg_main"],
    _init_theme["bg_card"],
    _init_theme["fg_primary"],
    _init_theme["fg_muted"],
    _init_theme["accent_primary"],
    _init_theme["play_bg"],
)
RAZZ = "#e0526a"  # the accent of the by-Razz mark
FIELD, EDGE, LINE, RULE, HOVER, OK = (
    _init_theme["bg_control"],
    _init_theme["border_card"],
    _init_theme["border_card"],
    _init_theme["border_card"],
    _init_theme["bg_hover"],
    _init_theme["ok"],
)
theme_mod.REGISTRY.register_callback(sync_color_constants)


def pick_font_family(candidates, fallback="Segoe UI"):
    try:
        fams = set(tkfont.families())
        for cand in candidates:
            if cand in fams:
                return cand
    except Exception:
        pass
    return fallback


FONT, FONT_SMALL = ("Segoe UI", 10), ("Segoe UI", 8)
JP_TITLE_FONT = ("Yu Mincho", 17, "bold")
CHEAT_HINT_EN = "Can also be toggled in game (Insert / R3+L2)"
CHEAT_HINT_ID = "Dapat diatur juga di dalam game (Insert / R3+L2)"
CHEAT_COINS_HINT_EN = "Sets special coins (小判) directly to 999,999. Applies the next time coins are added."
CHEAT_COINS_HINT_ID = "Mengatur koin spesial (小判) langsung ke 999.999. Berlaku saat koin bertambah berikutnya."
CHEAT_RUNNING_HINT_EN = "Game is running: use the in-game menu (Insert / R3+L2) to toggle cheats."
CHEAT_RUNNING_HINT_ID = "Game sedang berjalan: gunakan menu dalam game (Insert / R3+L2) untuk mengatur cheat."
CHEAT_KEYS = ["cheat_gold", "cheat_coins", "cheat_growth_points", "cheat_weapon_points", "cheat_weapon_rank"]

NAV_EN = [("game", "Game"), ("display", "Display"), ("controls", "Controls"), ("mods", "Mods & Cheats"), ("tools", "Tools")]
NAV_ID = [("game", "Game"), ("display", "Tampilan"), ("controls", "Kontrol"), ("mods", "Mod & Cheat"), ("tools", "Alat")]

PAGE_SUBTITLE_EN = {"display": "Applied the next time you press PLAY."}
PAGE_SUBTITLE_ID = {"display": "Diterapkan saat Anda menekan tombol PLAY berikutnya."}

PAGE_HINT_EN = {
    "game": "The game image is made on the first start (about a minute).",
    "display": "In-game menu: Insert, or R3 + L2 on the pad (it changes these too).",
    "controls": "Controller management, routing (P1 / P2 co-op), button mapping, and KBM settings.",
    "mods": "Import needs your own PS3 patch files. Cheats can also be toggled in game.",
    "tools": "Open log: the launcher and runtime log of the last run.",
}
PAGE_HINT_ID = {
    "game": "Game image dibuat saat pertama kali mulai (sekitar satu menit).",
    "display": "Menu dalam game: Insert, atau R3 + L2 pada stick (bisa diubah di sana juga).",
    "controls": "Manajemen controller: deteksi gamepad, routing (P1 / P2 co-op), pemetaan tombol, dan KBM.",
    "mods": "Impor memerlukan file patch PS3 Anda sendiri. Cheat juga dapat diaktifkan di dalam game.",
    "tools": "Buka log: log launcher dan runtime dari sesi permainan terakhir.",
}

GROUP_EN = {"translation": "Translation", "cheats": "Cheats", "controller": "Controller Management", "kbm": "Keyboard & Mouse Controls", "appearance": "Appearance"}
GROUP_ID = {"translation": "Terjemahan", "cheats": "Cheat", "controller": "Manajemen Controller", "kbm": "Kontrol Keyboard & Mouse", "appearance": "Tampilan"}

ROW_EN = {
    "game_folder": ("Game folder", "The folder that holds eboot.bin."),
    "game_image": ("Game image", "Made from eboot.bin on the first start; again if eboot.bin changes."),
    "game_update": ("Game update folder", "Separate update dump, e.g. CUSA01159-patch (v01.02). Your dump is not modified."),
    "dlc_folder": ("DLC folder", "Folder holding extracted add-ons: <root>/CUSA01159/<entitlement>/"),
    "language": ("Language", "Choose the launcher interface language."),
    "display_mode": ("Display mode", "Windowed, borderless fullscreen or exclusive fullscreen."),
    "gpu": ("Graphics card", "Auto picks the discrete GPU when there is one."),
    "resolution": ("Window size", "The game draws at 1080p. Window size sets windowed mode."),
    "fps": ("Frame limit", "Above 60 turns off the game's own limiter. VSync still caps at monitor refresh."),
    "upscale": ("Upscaling", "FSR 1 spatial sharpening or FSR 3.1 temporal reconstruction / DLSS for higher clarity."),
    "aniso": ("Anisotropic", "Texture filtering: sharper at a slant, costs a little speed."),
    "vsync": ("VSync", "Caps the frame rate at the monitor refresh."),
    "rcas": ("Sharpening (RCAS)", "Sharpens the final image."),
    "dual_monitor_coop": ("Dual-monitor co-op (experimental)", "Experimental 1920x2160 tall canvas for dual 1080p monitors (3840x1080 borderless)."),
    "pad_detect": ("Connected Gamepads", "Lists controllers detected via SDL3. Click Refresh to scan again."),
    "p1_control": ("Player 1 Control", "Assign input device for Player 1. Falls back to Keyboard & Mouse if unplugged."),
    "p2_control": ("Player 2 Control", "Assign input device for Player 2 (local co-op) or disable for single player."),
    "prompt_layout": ("Button Prompts", "In-game HUD button prompt style: Xbox (A/B/X/Y) or PlayStation default."),
    "pad": ("Gamepad Mapping", "Custom controller mapping state (gamepad_mapping.txt vs default)."),
    "pad_actions": ("Mapping Actions", "Configure gamepad buttons/sticks or reset back to default database."),
    "map_pad": ("Map All Buttons", "Press each gamepad button when prompted in the mapper window."),
    "map_sticks": ("Map sticks only", "Maps only the two sticks; the buttons stay as they are."),
    "reset_map": ("Reset mapping", "Deletes the saved controller mapping (a .bak copy is kept)."),
    "keymap": ("Keyboard & Mouse controls", "Choose the key and mouse bindings and the mouse camera."),
    "mouse_camera": ("Enable Mouse Camera", "Free camera look using mouse movement."),
    "mouse_sens": ("Mouse Camera Sensitivity", "Mouse camera rotation sensitivity (20% - 300%, default 100%)."),
    "mouse_invert_x": ("Invert X", "Invert mouse horizontal camera axis (SPARTAN_MOUSE_INVERT_X=1)."),
    "mouse_invert_y": ("Invert Y", "Invert mouse vertical camera axis (SPARTAN_MOUSE_INVERT_Y=1)."),
    "english": ("English Translation Patch", "PS3 v0.85 port. Needs an imported patch; applied when you press PLAY."),
    "import_patch": ("Import PS3 English Patch", "Pick your own PS3 (BLJM61248) English patch folder."),
    "rebuild_patch": ("Rebuild Translation Patch", "Builds the patch again from the imported files."),
    "cheat_gold": ("Gold won't decrease", CHEAT_HINT_EN),
    "cheat_coins": ("Special Coins: max (999,999)", CHEAT_COINS_HINT_EN),
    "cheat_growth_points": ("Growth points won't decrease", CHEAT_HINT_EN),
    "cheat_weapon_points": ("Weapon points won't decrease", CHEAT_HINT_EN),
    "cheat_weapon_rank": ("Weapon rank points won't decrease", CHEAT_HINT_EN),
    "open_log": ("Open log", "The launcher and runtime log of the last run."),
    "open_audio_log": ("Open audio log", "Needs \"Audio debug log\" on, then a game start."),
    "open_saves": ("Open saves", "Opens user\\savedata in Explorer."),
    "audio_log": ("Audio debug log", "One timestamped line per audio event, for bug reports."),
    "audio_wav": ("WAV capture (up to 3 GB)", "Next game start only; about 70 MB per minute. Turns the audio log on."),
    "launcher_theme": ("Launcher theme", "Colors of the launcher. Applies immediately and is remembered."),
    "report_problem": ("Report a problem", "Send an anonymous bug report, feature request or crash report to CrashPulse."),
}

ROW_ID = {
    "game_folder": ("Folder game", "Folder yang berisi file eboot.bin."),
    "game_image": ("Game image", "Dibuat dari eboot.bin saat awal mulai; diperbarui jika eboot.bin berubah."),
    "game_update": ("Folder update game", "Dump update terpisah, cth. CUSA01159-patch (v01.02). Dump asli tidak diubah."),
    "dlc_folder": ("Folder DLC", "Folder berisi add-on yang diekstrak: <root>/CUSA01159/<entitlement>/"),
    "language": ("Bahasa", "Pilih bahasa antarmuka untuk launcher."),
    "display_mode": ("Mode tampilan", "Jendela (Windowed), Tanpa Batas (Borderless), atau Layar Penuh (Exclusive)."),
    "gpu": ("Kartu grafis (GPU)", "Otomatis memilih GPU diskrit jika tersedia."),
    "resolution": ("Ukuran jendela", "Game dirender pada 1080p. Ukuran jendela mengatur resolusi tampilan."),
    "fps": ("Batas FPS", "Di atas 60 mematikan pembatas bawaan game. VSync tetap membatasi ke refresh monitor."),
    "upscale": ("Upscaling", "FSR 1 penajaman spasial atau FSR 3.1 rekonstruksi temporal / DLSS untuk gambar lebih jernih."),
    "aniso": ("Anisotropik", "Penyaringan tekstur: lebih tajam pada sudut miring, sedikit beban performa."),
    "vsync": ("VSync", "Membatasi frame rate sesuai refresh rate monitor."),
    "rcas": ("Penajaman (RCAS)", "Mempertajam kualitas gambar akhir."),
    "dual_monitor_coop": ("Co-op dual monitor (eksperimental)", "Canvas 1920x2160 eksperimental untuk dua monitor 1080p (borderless 3840x1080)."),
    "pad_detect": ("Gamepad Terdeteksi", "Daftar controller yang terdeteksi via SDL3. Klik Deteksi Ulang untuk memindai ulang."),
    "p1_control": ("Kontrol Player 1", "Pilih perangkat input untuk Player 1. Otomatis ke Keyboard & Mouse jika stik dilepas."),
    "p2_control": ("Kontrol Player 2", "Pilih perangkat input untuk Player 2 (co-op lokal) atau nonaktifkan untuk single player."),
    "prompt_layout": ("Simbol Tombol HUD", "Tampilan tombol panduan in-game: Xbox (A/B/X/Y) atau PlayStation bawaan."),
    "pad": ("Pemetaan Gamepad", "Status pemetaan controller kustom (gamepad_mapping.txt vs default)."),
    "pad_actions": ("Aksi Pemetaan", "Konfigurasi tombol/analog stick controller atau reset ke database default."),
    "map_pad": ("Atur Semua Tombol", "Tekan setiap tombol stick saat diminta di jendela mapper."),
    "map_sticks": ("Atur analog saja", "Hanya mengatur kedua analog stick; tombol lainnya tetap."),
    "reset_map": ("Reset pemetaan", "Menghapus pemetaan controller yang tersimpan (salinan .bak disimpan)."),
    "keymap": ("Kontrol Keyboard & Mouse", "Atur tombol keyboard, mouse, dan kamera mouse."),
    "mouse_camera": ("Aktifkan Kamera Mouse (Mouse Look)", "Kontrol kamera bebas menggunakan pergerakan mouse."),
    "mouse_sens": ("Sensitivitas Kamera Mouse", "Sensitivitas rotasi kamera mouse (20% - 300%, default 100%)."),
    "mouse_invert_x": ("Invert X", "Membalik arah horizontal kamera mouse (SPARTAN_MOUSE_INVERT_X=1)."),
    "mouse_invert_y": ("Invert Y", "Membalik arah vertikal kamera mouse (SPARTAN_MOUSE_INVERT_Y=1)."),
    "english": ("Patch Terjemahan Inggris", "Port PS3 v0.85. Memerlukan patch impor; diterapkan saat klik PLAY."),
    "import_patch": ("Impor Patch PS3 Inggris", "Pilih folder patch Bahasa Inggris PS3 (BLJM61248) milik Anda."),
    "rebuild_patch": ("Bangun Ulang Patch", "Membangun ulang patch dari file yang diimpor."),
    "cheat_gold": ("Gold tidak berkurang", CHEAT_HINT_ID),
    "cheat_coins": ("Koin Spesial: maks (999.999)", CHEAT_COINS_HINT_ID),
    "cheat_growth_points": ("Poin Growth tidak berkurang", CHEAT_HINT_ID),
    "cheat_weapon_points": ("Poin Weapon tidak berkurang", CHEAT_HINT_ID),
    "cheat_weapon_rank": ("Poin Rank Weapon tidak berkurang", CHEAT_HINT_ID),
    "open_log": ("Buka log", "Log launcher dan runtime dari sesi permainan terakhir."),
    "open_audio_log": ("Buka log audio", "Memerlukan \"Log debug audio\" aktif, lalu jalankan game."),
    "open_saves": ("Buka savedata", "Membuka folder user\\savedata di Explorer."),
    "audio_log": ("Log debug audio", "Satu baris bertanda waktu per peristiwa audio, untuk laporan bug."),
    "audio_wav": ("Perekaman WAV (hingga 3 GB)", "Hanya untuk sesi mulai berikutnya; ~70 MB per menit. Mengaktifkan log audio."),
    "launcher_theme": ("Tema launcher", "Warna tema launcher. Berlaku langsung dan tersimpan."),
    "report_problem": ("Laporkan masalah", "Kirim laporan bug, permintaan fitur, atau masukan secara anonim ke CrashPulse."),
}

UI_STRINGS_EN = {
    "check_updates": "Check for updates",
    "ready": "Ready",
    "play": "PLAY",
    "stop": "Stop game",
    "browse": "Browse…",
    "clear": "Clear",
    "map": "Map…",
    "map_sticks": "Map sticks…",
    "reset": "Reset",
    "edit": "Edit…",
    "import": "Import…",
    "rebuild": "Rebuild",
    "open": "Open",
    "on": "On",
    "pad_custom": "Custom Map active (gamepad_mapping.txt)",
    "pad_default": "Default XInput / SDL Database active",
    "image_no_eboot": "No eboot.bin in this folder.",
    "image_ready": "Game image ready.",
    "image_needed": "The game image is made on the first start (about a minute); again if eboot.bin changes.",
    "preparing": "Preparing game image…",
    "starting": "Starting…",
    "running": "Running",
    "closed": "Game closed.",
    "press_key": "[ PRESS A KEY... ]",
    "keymap_title": "Keyboard & Mouse Controls — Custom Keymap",
    "keymap_header": "⚙️ Keyboard & Mouse Controls Settings",
    "keymap_sub": "Click a button to change key mapping. Press any Keyboard key or Mouse button to bind.",
    "keymap_cam": "Enable Mouse Camera (Mouse Look)",
    "keymap_sens": "Sensitivity: ",
    "keymap_notice": "ℹ️ Character movement is bound to W, A, S, D (PC Standard). Mouse camera controls the right analog stick.",
    "keymap_reset": "🔄 Reset to PC Defaults",
    "keymap_cancel": "Cancel",
    "keymap_save": "💾 Save Settings",
    "keymap_reset_msg": "Control settings reset to default PC preset!",
    "keymap_save_msg": "Keyboard & Mouse control settings saved successfully!",
    "keymap_saved_title": "Saved",
}

UI_STRINGS_ID = {
    "check_updates": "Periksa Pembaruan",
    "ready": "Siap",
    "play": "PLAY",
    "stop": "Hentikan Game",
    "browse": "Telusuri…",
    "clear": "Hapus",
    "map": "Atur…",
    "map_sticks": "Atur analog…",
    "reset": "Reset",
    "edit": "Ubah…",
    "import": "Impor…",
    "rebuild": "Bangun Ulang",
    "open": "Buka",
    "on": "Aktif",
    "pad_custom": "Custom Map aktif (gamepad_mapping.txt)",
    "pad_default": "Default XInput / SDL Database aktif",
    "image_no_eboot": "Tidak ada eboot.bin di folder ini.",
    "image_ready": "Game image siap.",
    "image_needed": "Game image dibuat saat pertama kali mulai (sekitar satu menit); diperbarui jika eboot.bin berubah.",
    "preparing": "Menyiapkan image game…",
    "starting": "Memulai…",
    "running": "Sedang berjalan",
    "closed": "Game ditutup.",
    "press_key": "[ TEKAN TOMBOL... ]",
    "keymap_title": "Kontrol Keyboard & Mouse — Pemetaan Kustom",
    "keymap_header": "⚙️ Pengaturan Kontrol Keyboard & Mouse",
    "keymap_sub": "Klik tombol untuk mengubah pemetaan. Tekan tombol Keyboard atau Mouse untuk mengikat.",
    "keymap_cam": "Aktifkan Kamera Mouse (Mouse Look)",
    "keymap_sens": "Sensitivitas: ",
    "keymap_notice": "ℹ️ Pergerakan Karakter otomatis terikat pada W, A, S, D (Standar PC). Kamera mouse mengontrol analog kanan.",
    "keymap_reset": "🔄 Reset ke Default PC",
    "keymap_cancel": "Batal",
    "keymap_save": "💾 Simpan Pengaturan",
    "keymap_reset_msg": "Pengaturan kontrol berhasil dikembalikan ke Preset Default PC!",
    "keymap_save_msg": "Pengaturan kontrol Keyboard & Mouse berhasil disimpan!",
    "keymap_saved_title": "Tersimpan",
}

DISPLAY_MODES = DISPLAY_MODES_EN
FPS_LIMITS = FPS_LIMITS_EN
RESOLUTIONS = RESOLUTIONS_EN
UPSCALERS = UPSCALERS_EN
P1_CONTROLS = P1_CONTROLS_EN
P2_CONTROLS = P2_CONTROLS_EN
ANISO = ANISO_EN
ROW = ROW_EN
NAV = NAV_EN
PAGE_HINT = PAGE_HINT_EN
PAGE_SUBTITLE = PAGE_SUBTITLE_EN
GROUP_EN = {"translation": "Translation", "cheats": "Cheats", "controller": "Controller Management", "kbm": "Keyboard & Mouse Controls", "appearance": "Appearance"}
GROUP_ID = {"translation": "Terjemahan", "cheats": "Cheat", "controller": "Manajemen Controller", "kbm": "Kontrol Keyboard & Mouse", "appearance": "Tampilan"}
GROUP = GROUP_EN
THEME_OPTIONS = [
    ("Ashikaga Yoshiteru", "yoshiteru"),
    ("Matsunaga Hisahide", "hisahide"),
]
CHEAT_HINT = CHEAT_HINT_EN

ENGLISH_PATCH_DISCLAIMER = (
    "Note: the English patch is a community port of the PS3 (BLJM61248) English patch v0.85 "
    "and is not 100% complete. Some text is still in Japanese, and some menus and textures "
    "may look different from the original or show minor mismatches."
)


def find_game():
    """The first folder under game\\ that holds an eboot.bin."""
    base = ROOT / "game"
    if (base / "eboot.bin").is_file():
        return str(base)
    for child in sorted(base.iterdir()) if base.is_dir() else []:
        if (child / "eboot.bin").is_file():
            return str(child)
    return ""


def load_config():
    cfg = dict(DEFAULTS)
    raw = {}
    try:
        raw = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        cfg.update(raw)
    except (OSError, ValueError):
        pass
    legacy_routing = raw.get("pad_routing") or raw.get("gamepad_routing")
    if legacy_routing == "p2" and "p1_control" not in raw and "p2_control" not in raw:
        cfg["p1_control"] = "kbm"
        cfg["p2_control"] = "pad1"
    cfg.pop("pad_routing", None)
    cfg.pop("gamepad_routing", None)
    if "vertical_splitscreen" in raw:
        if raw.get("vertical_splitscreen"):
            cfg["dual_monitor_coop"] = True
        cfg.pop("vertical_splitscreen", None)
    if cfg.get("p1_control") not in ("pad1", "pad2", "kbm"):
        cfg["p1_control"] = "pad1"
    if cfg.get("p2_control") not in ("none", "pad2", "pad1", "kbm"):
        cfg["p2_control"] = "none"
    if cfg.get("language") not in ("id", "en"):
        cfg["language"] = "id"
    if cfg.get("launcher_theme") not in ("yoshiteru", "hisahide"):
        cfg["launcher_theme"] = "yoshiteru"
    if not cfg["game"] or not (Path(cfg["game"]) / "eboot.bin").is_file():
        cfg["game"] = find_game()
    return cfg


def save_config(cfg):
    USER.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def patch_needs_rebuild(game: Path, db_path: Path, patch_dir: Path) -> bool:
    manifest_file = patch_dir / "manifest.json"
    if not manifest_file.is_file():
        return True
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True

    # If patch was imported from PS3 patch, do not clobber it with DB rebuild
    if manifest.get("mode") == "ps3_import":
        return False

    # Check DB sha256
    try:
        db_bytes = db_path.read_bytes()
        db_hash = hashlib.sha256(db_bytes).hexdigest()
        if manifest.get("db_sha256") != db_hash:
            return True
    except OSError:
        return True

    # Check written_arcs source arc size/mtime
    written_arcs = manifest.get("written_arcs", [])
    if not written_arcs:
        return True

    _, rom_dir = basara4_translation.resolve_game_paths(game)
    for entry in written_arcs:
        rel = entry.get("relative_path")
        if not rel:
            return True
        src_arc = rom_dir / rel
        if not src_arc.is_file():
            return True
        st = src_arc.stat()
        if entry.get("source_size") != st.st_size:
            return True
        if abs(entry.get("source_mtime", 0) - st.st_mtime) > 1e-4:
            return True
        out_arc = patch_dir / "nativePS4" / "rom" / rel
        if not out_arc.is_file():
            return True

    return False


def read_ini(path):
    values = {}
    try:
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                key, value = line.strip().split("=", 1)
                values[key] = value
    except OSError:
        pass
    return values


def write_ini(path, updates):
    """Update only the given keys; every other line the runtime wrote stays as it was."""
    path = Path(path)
    lines, seen = [], set()
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key = line.split("=", 1)[0] if "=" in line else None
            if key in updates:
                lines.append(f"{key}={updates[key]}")
                seen.add(key)
            else:
                lines.append(line)
    except OSError:
        pass
    lines += [f"{k}={v}" for k, v in updates.items() if k not in seen]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def image_ready(game):
    """Whether out\\ holds an image made from this game's current eboot.bin."""
    try:
        stamp = json.loads(STAMP.read_text(encoding="utf-8-sig"))
        return (stamp.get("eboot_sha256") == file_sha256(Path(game) / "eboot.bin")
                and all((OUT / name).is_file() for name in ("boot-linked.bin", "content.bin", "eboot.elf")))
    except (OSError, ValueError):
        return False


def prepare_image(game, progress):
    """Runs the preparation scripts on the game's eboot.bin. Returns an error text or None."""
    OUT.mkdir(parents=True, exist_ok=True)
    USER.mkdir(parents=True, exist_ok=True)
    with open(PREPARE_LOG, "w", encoding="utf-8", errors="replace") as log:
        for index, (name, extra) in enumerate(PIPELINE, 1):
            progress(f"Preparing the game image ({index}/{len(PIPELINE)}): {name[:-3]}…")
            script = [sys.executable, "--run-script", name] if FROZEN else [sys.executable, str(SCRIPTS / name)]
            result = subprocess.run(script + [str(game), "--out", str(OUT)] + extra, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
            if result.returncode:
                return f"{name} failed (exit {result.returncode}). See user\\prepare.log"
    STAMP.write_text(json.dumps({"eboot_sha256": file_sha256(Path(game) / "eboot.bin"), "game": str(game)}),
                     encoding="utf-8")
    return None


class ToggleSwitch(tk.Canvas):
    """Canvas-based toggle switch (40x22 pill track with knob) matching redesign mockup."""

    def __init__(self, parent, variable=None, command=None, bg=None):
        super().__init__(parent, width=40, height=22, bd=0, highlightthickness=1, cursor="hand2")
        self._is_toggle = True
        self._state = "normal"
        self.variable = variable or tk.BooleanVar(value=False)
        self.command = command
        theme = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
        self._bg_color = bg or theme["bg_card"]
        self.configure(bg=self._bg_color, highlightbackground=self._bg_color, highlightcolor=theme.get("accent_primary", "#E8B949"))

        self.bind("<Button-1>", lambda _e: self.invoke())
        self.bind("<Return>", lambda _e: self.invoke())
        self.bind("<space>", lambda _e: self.invoke())
        self.configure(takefocus=1)

        try:
            self.variable.trace_add("write", lambda *_: self._redraw())
        except Exception:
            pass

        theme_mod.REGISTRY.register_callback(self._on_theme_changed)
        self._redraw()

    def invoke(self):
        if self._state == "disabled":
            return
        self.variable.set(not self.variable.get())
        self._redraw()
        if callable(self.command):
            self.command()

    def set_bg(self, bg_color):
        self._bg_color = bg_color
        try:
            super().configure(bg=bg_color, highlightbackground=bg_color)
        except Exception:
            pass
        self._redraw()

    def config(self, **kwargs):
        if "state" in kwargs:
            self._state = kwargs.pop("state")
            super().configure(cursor="" if self._state == "disabled" else "hand2")
        if kwargs:
            super().configure(**kwargs)
        self._redraw()

    def configure(self, **kwargs):
        self.config(**kwargs)

    def cget(self, key):
        if key == "state":
            return self._state
        return super().cget(key)

    def state(self, statespec=None):
        if statespec is None:
            return ("disabled",) if self._state == "disabled" else ()
        for s in statespec:
            if s == "disabled":
                self.config(state="disabled")
            elif s in ("!disabled", "normal"):
                self.config(state="normal")
            elif s == "selected":
                self.variable.set(True)
            elif s == "!selected":
                self.variable.set(False)
        return self.state()

    def instate(self, statespec, callback=None, *args, **kwargs):
        cur = self.state()
        match = True
        for s in statespec:
            if s.startswith("!"):
                if s[1:] in cur:
                    match = False
                    break
            else:
                if s not in cur:
                    match = False
                    break
        if match and callable(callback):
            return callback(*args, **kwargs)
        return match

    def _on_theme_changed(self, theme):
        if isinstance(theme, dict) and "bg_card" in theme:
            self._bg_color = theme["bg_card"]
            try:
                super().configure(bg=self._bg_color, highlightbackground=self._bg_color, highlightcolor=theme.get("accent_primary", "#E8B949"))
            except Exception:
                pass
        self._redraw()

    def _redraw(self):
        self.delete("all")
        theme = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
        on = bool(self.variable.get())
        if self._state == "disabled":
            track_fill = theme["toggle_track_off"]
            track_border = theme["border_card"]
            knob_fill = theme["border_card"]
        else:
            track_fill = theme["toggle_track_on"] if on else theme["toggle_track_off"]
            track_border = theme["toggle_track_on"] if on else theme["border_card"]
            knob_fill = theme["toggle_knob_on"] if on else theme["fg_muted"]

        self.create_oval(1, 1, 21, 21, fill=track_fill, outline=track_border)
        self.create_oval(19, 1, 39, 21, fill=track_fill, outline=track_border)
        self.create_rectangle(11, 1, 29, 21, fill=track_fill, outline=track_border)

        if on:
            self.create_oval(22, 4, 36, 18, fill=knob_fill, outline="")
        else:
            self.create_oval(4, 4, 18, 18, fill=knob_fill, outline="")


class LauncherDialog(tk.Toplevel):
    """Theme-consistent modal dialog supporting keyboard and gamepad navigation matching mockup."""

    def __init__(self, parent, title, msg, kind="yesno", default_yes=True, is_id=False):
        super().__init__(parent)
        self.parent = parent
        self.title(title)
        theme = theme_mod.get_theme(getattr(parent, "cfg", {}).get("launcher_theme", "yoshiteru"))
        self.configure(bg=theme["bg_main"])
        self.resizable(False, False)
        self.transient(parent)
        self.result = False
        self.is_id = is_id
        self.kind = kind
        self.theme = theme

        # 1px accent_primary border frame
        outer = tk.Frame(
            self,
            bg=theme["bg_card"],
            highlightbackground=theme["accent_primary"],
            highlightthickness=1,
            bd=0,
        )
        outer.pack(fill="both", expand=True)

        # Header: bg_dock, border-bottom border_card
        header = tk.Frame(outer, bg=theme["bg_dock"], padx=20, pady=12)
        header.pack(fill="x")
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")

        # Badge in header if experimental
        is_exp = "experimental" in title.lower() or "eksperimental" in title.lower()
        if is_exp:
            exp_txt = "EKSPERIMENTAL" if is_id else "EXPERIMENTAL"
            badge = tk.Label(
                header,
                text=exp_txt,
                bg=theme["accent_secondary"],
                fg=theme["bg_main"],
                font=("Segoe UI", 8, "bold"),
                padx=6,
                pady=1,
            )
            badge.pack(side="left", padx=(0, 10))

        tk.Label(
            header,
            text=title,
            bg=theme["bg_dock"],
            fg=theme["fg_primary"],
            font=("Segoe UI Semibold", 12),
        ).pack(side="left")

        # Body: bg_card
        body = tk.Frame(outer, bg=theme["bg_card"], padx=20, pady=14)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text=msg,
            bg=theme["bg_card"],
            fg=theme["fg_primary"],
            font=("Segoe UI", 9),
            wraplength=480,
            justify="left",
        ).pack(anchor="w")

        # Button box: bg_card
        btn_box = tk.Frame(outer, bg=theme["bg_card"], padx=20, pady=10)
        btn_box.pack(fill="x")

        self.buttons = []
        if kind == "yesno":
            yes_txt = "Ya" if is_id else "Yes"
            no_txt = "Tidak" if is_id else "No"
            b_yes = self._create_dialog_button(btn_box, yes_txt, is_primary=True, command=self._on_yes)
            b_no = self._create_dialog_button(btn_box, no_txt, is_primary=False, command=self._on_no)
            b_yes.pack(side="right", padx=(10, 0))
            b_no.pack(side="right")
            self.buttons = [b_yes, b_no]
            self.focused_idx = 0 if default_yes else 1
        else:
            b_ok = self._create_dialog_button(btn_box, "OK", is_primary=True, command=self._on_yes)
            b_ok.pack(side="right")
            self.buttons = [b_ok]
            self.focused_idx = 0

        # Footer: bg_dock with hint strip
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")
        footer = tk.Frame(outer, bg=theme["bg_dock"], padx=20, pady=7)
        footer.pack(fill="x")
        self.hint_label = tk.Label(
            footer, text="", bg=theme["bg_dock"], fg=theme["fg_muted"], font=("Segoe UI", 8), anchor="w"
        )
        self.hint_label.pack(fill="x")
        self._update_hint()

        # Keyboard shortcuts
        self.bind("<Left>", lambda _e: self._cycle_button(-1))
        self.bind("<Right>", lambda _e: self._cycle_button(1))
        self.bind("<Up>", lambda _e: self._cycle_button(-1))
        self.bind("<Down>", lambda _e: self._cycle_button(1))
        self.bind("<Tab>", lambda _e: self._cycle_button(1))
        self.bind("<Return>", lambda _e: self._invoke_focused())
        self.bind("<space>", lambda _e: self._invoke_focused())
        self.bind("<Escape>", lambda _e: self._on_no() if kind == "yesno" else self._on_yes())
        self.bind("<Key>", lambda _e: self._on_key())
        self.protocol("WM_DELETE_WINDOW", self._on_no)

    def _create_dialog_button(self, parent, text, is_primary, command):
        """Creates a styled dialog button matching mockup specifications."""
        theme = self.theme
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            font=("Segoe UI Semibold" if is_primary else "Segoe UI", 9),
            padx=16,
            pady=4,
            relief="flat",
            bd=0,
            cursor="hand2",
            takefocus=1,
        )
        if is_primary:
            btn.config(
                bg=theme["play_bg"],
                fg="#ffffff",
                highlightthickness=2,
                highlightbackground=theme["play_border"],
                highlightcolor=theme["play_border"],
            )
            def on_enter(_e):
                btn.config(bg=theme["play_hover"])
            def on_leave(_e):
                btn.config(bg=theme["play_bg"])
        else:
            btn.config(
                bg=theme["bg_control"],
                fg=theme["fg_primary"],
                highlightthickness=1,
                highlightbackground=theme["border_card"],
                highlightcolor=theme["accent_primary"],
            )
            def on_enter(_e):
                btn.config(bg=theme["bg_hover"])
            def on_leave(_e):
                btn.config(bg=theme["bg_control"])

        def on_focus_in(_e):
            btn.config(highlightthickness=2, highlightbackground=theme["accent_primary"])
        def on_focus_out(_e):
            if is_primary:
                btn.config(highlightthickness=2, highlightbackground=theme["play_border"])
            else:
                btn.config(highlightthickness=1, highlightbackground=theme["border_card"])

        btn.bind("<Enter>", on_enter)
        btn.bind("<Leave>", on_leave)
        btn.bind("<FocusIn>", on_focus_in)
        btn.bind("<FocusOut>", on_focus_out)
        return btn

    def _on_key(self):
        if hasattr(self.parent, "_set_last_input_device"):
            self.parent._set_last_input_device("keyboard")
        self._update_hint()

    def _update_hint(self):
        dev = getattr(self.parent, "_last_input_device", "keyboard")
        lang = "id" if self.is_id else "en"
        self.hint_label.config(text=nav.get_dialog_hints(device=dev, lang=lang))

    def _cycle_button(self, delta):
        if hasattr(self.parent, "_set_last_input_device"):
            self.parent._set_last_input_device("keyboard")
        self._update_hint()
        self.focused_idx = (self.focused_idx + delta) % len(self.buttons)
        self.buttons[self.focused_idx].focus_set()

    def _invoke_focused(self):
        if 0 <= self.focused_idx < len(self.buttons):
            self.buttons[self.focused_idx].invoke()

    def handle_pad(self, action: str):
        self._update_hint()
        if action in ("left", "up"):
            self.focused_idx = (self.focused_idx - 1) % len(self.buttons)
            self.buttons[self.focused_idx].focus_set()
        elif action in ("right", "down"):
            self.focused_idx = (self.focused_idx + 1) % len(self.buttons)
            self.buttons[self.focused_idx].focus_set()
        elif action == "a":
            self._invoke_focused()
        elif action in ("b", "escape"):
            if len(self.buttons) > 1:
                self._on_no()
            else:
                self._on_yes()
        elif action == "start":
            self._on_yes()

    def _on_yes(self):
        self.result = True
        self.destroy()

    def _on_no(self):
        self.result = False
        self.destroy()

    def show(self):
        self.update_idletasks()
        w = max(520, self.winfo_reqwidth())
        h = max(240, self.winfo_reqheight())
        px = self.parent.winfo_rootx()
        py = self.parent.winfo_rooty()
        pw = self.parent.winfo_width()
        ph = self.parent.winfo_height()
        x = px + max(0, (pw - w) // 2)
        y = py + max(0, (ph - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.parent._active_dialog = self
        self.buttons[self.focused_idx].focus_set()
        self.grab_set()
        self.wait_window()
        self.parent._active_dialog = None
        return self.result


def make_dialog_button(parent, text, is_primary, command, theme):
    """Creates a styled dialog button matching theme specifications."""
    btn = tk.Button(
        parent,
        text=text,
        command=command,
        font=("Segoe UI Semibold" if is_primary else "Segoe UI", 9),
        padx=14,
        pady=3,
        relief="flat",
        bd=0,
        cursor="hand2",
        takefocus=1,
    )
    if is_primary:
        btn.config(
            bg=theme["play_bg"],
            fg="#ffffff",
            highlightthickness=2,
            highlightbackground=theme["play_border"],
            highlightcolor=theme["play_border"],
        )
        def on_enter(_e):
            btn.config(bg=theme["play_hover"])
        def on_leave(_e):
            btn.config(bg=theme["play_bg"])
    else:
        btn.config(
            bg=theme["bg_control"],
            fg=theme["fg_primary"],
            highlightthickness=1,
            highlightbackground=theme["border_card"],
            highlightcolor=theme["accent_primary"],
        )
        def on_enter(_e):
            btn.config(bg=theme["bg_hover"])
        def on_leave(_e):
            btn.config(bg=theme["bg_control"])

    def on_focus_in(_e):
        btn.config(highlightthickness=2, highlightbackground=theme["accent_primary"])
    def on_focus_out(_e):
        if is_primary:
            btn.config(highlightthickness=2, highlightbackground=theme["play_border"])
        else:
            btn.config(highlightthickness=1, highlightbackground=theme["border_card"])

    btn.bind("<Enter>", on_enter)
    btn.bind("<Leave>", on_leave)
    btn.bind("<FocusIn>", on_focus_in)
    btn.bind("<FocusOut>", on_focus_out)
    return btn


class ReportPreviewDialog(tk.Toplevel):
    """Modal viewer displaying the exact sanitized payload sent to CrashPulse."""

    def __init__(self, parent, payload_dict, is_id=False):
        super().__init__(parent)
        self.parent = parent
        self.is_id = is_id
        theme = theme_mod.get_theme(getattr(parent, "cfg", {}).get("launcher_theme", "yoshiteru"))
        self.theme = theme
        self.title("Report Preview" if not is_id else "Pratinjau Laporan")
        self.configure(bg=theme["bg_main"])
        self.transient(parent)

        outer = tk.Frame(self, bg=theme["bg_card"], highlightbackground=theme["accent_primary"],
                         highlightthickness=1, bd=0)
        outer.pack(fill="both", expand=True)

        header = tk.Frame(outer, bg=theme["bg_dock"], padx=16, pady=10)
        header.pack(fill="x")
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")

        tk.Label(
            header,
            text="PREVIEW" if not is_id else "PRATINJAU",
            bg=theme["accent_secondary"],
            fg=theme["bg_main"],
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=1,
        ).pack(side="left", padx=(0, 10))

        tk.Label(
            header,
            text="Sanitized Report Payload" if not is_id else "Payload Laporan (Telah Disanitasi)",
            bg=theme["bg_dock"],
            fg=theme["fg_primary"],
            font=("Segoe UI Semibold", 11),
        ).pack(side="left")

        body = tk.Frame(outer, bg=theme["bg_card"], padx=16, pady=10)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text=("The following sanitized data will be sent anonymously to CrashPulse:"
                  if not is_id else "Data terverifikasi berikut akan dikirim secara anonim ke CrashPulse:"),
            bg=theme["bg_card"],
            fg=theme["fg_muted"],
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(fill="x", pady=(0, 6))

        txt_frame = tk.Frame(body, bg=theme["bg_control"], highlightthickness=1, highlightbackground=theme["border_card"])
        txt_frame.pack(fill="both", expand=True)
        txt = tk.Text(
            txt_frame,
            bg=theme["bg_control"],
            fg=theme["fg_primary"],
            font=("Consolas", 9),
            relief="flat",
            wrap="none",
            padx=8,
            pady=8,
        )
        scroll_y = ttk.Scrollbar(txt_frame, orient="vertical", command=txt.yview)
        scroll_x = ttk.Scrollbar(txt_frame, orient="horizontal", command=txt.xview)
        txt.configure(xscrollcommand=scroll_x.set, yscrollcommand=scroll_y.set)
        scroll_y.pack(side="right", fill="y")
        scroll_x.pack(side="bottom", fill="x")
        txt.pack(side="left", fill="both", expand=True)

        pretty_json = json.dumps(payload_dict, indent=2, ensure_ascii=False)
        txt.insert("1.0", pretty_json)
        txt.config(state="disabled")

        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")
        footer = tk.Frame(outer, bg=theme["bg_dock"], padx=16, pady=8)
        footer.pack(fill="x")

        self.close_btn = make_dialog_button(footer, "Close" if not is_id else "Tutup", is_primary=True,
                                            command=self._close, theme=theme)
        self.close_btn.pack(side="right")

        self.bind("<Escape>", lambda _e: self._close())
        self.bind("<Return>", lambda _e: self._close())
        self.protocol("WM_DELETE_WINDOW", self._close)

        self.update_idletasks()
        w, h = 640, 480
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        x = px + max(0, (pw - w) // 2)
        y = py + max(0, (ph - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self._prev_active = getattr(parent, "_active_dialog", None)
        parent._active_dialog = self
        self.close_btn.focus_set()
        self.grab_set()

    def handle_pad(self, action: str):
        if action in ("a", "b", "escape", "start"):
            self._close()

    def _close(self):
        self.parent._active_dialog = self._prev_active
        self.destroy()


class ReportProblemDialog(tk.Toplevel):
    """Themed modal dialog for submitting bug reports, feature requests, or general feedback."""

    def __init__(self, parent):
        super().__init__(parent)
        self.parent = parent
        self.is_id = getattr(parent, "cfg", {}).get("language") == "id"
        theme = theme_mod.get_theme(getattr(parent, "cfg", {}).get("launcher_theme", "yoshiteru"))
        self.theme = theme

        title_txt = "Laporkan Masalah" if self.is_id else "Report a problem"
        self.title(title_txt)
        self.configure(bg=theme["bg_main"])
        self.transient(parent)
        self.resizable(False, False)

        self.key, self.url = report_mod.load_crashpulse_config()
        self.category_var = tk.StringVar(value="Bug Report")
        self.attach_diag_var = tk.BooleanVar(value=True)

        outer = tk.Frame(self, bg=theme["bg_card"], highlightbackground=theme["accent_primary"],
                         highlightthickness=1, bd=0)
        outer.pack(fill="both", expand=True)

        # Header
        header = tk.Frame(outer, bg=theme["bg_dock"], padx=18, pady=10)
        header.pack(fill="x")
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")

        tk.Label(
            header,
            text="MASUKAN" if self.is_id else "FEEDBACK",
            bg=theme["accent_secondary"],
            fg=theme["bg_main"],
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=1,
        ).pack(side="left", padx=(0, 10))

        tk.Label(
            header,
            text="Kirim Masukan Anonim" if self.is_id else "Send Anonymous Report",
            bg=theme["bg_dock"],
            fg=theme["fg_primary"],
            font=("Segoe UI Semibold", 11),
        ).pack(side="left")

        # Body
        body = tk.Frame(outer, bg=theme["bg_card"], padx=18, pady=12)
        body.pack(fill="both", expand=True)

        # Warning banner if key is not configured in this build
        if not self.key:
            warn_box = tk.Frame(body, bg=theme["bg_control"], padx=10, pady=6,
                                highlightthickness=1, highlightbackground=theme["accent_primary"])
            warn_box.pack(fill="x", pady=(0, 10))
            warn_msg = (
                "⚠️ Pelaporan langsung belum dikonfigurasi pada build ini.\n"
                "Anda tetap dapat membuat issue secara langsung di GitHub."
                if self.is_id else
                "⚠️ Direct reporting is unavailable in this build (no CrashPulse project key).\n"
                "You can still submit an issue directly on GitHub."
            )
            tk.Label(warn_box, text=warn_msg, bg=theme["bg_control"], fg=theme["accent_primary"],
                     font=("Segoe UI", 8), justify="left").pack(anchor="w")

        # Category selection
        cat_frame = tk.Frame(body, bg=theme["bg_card"])
        cat_frame.pack(fill="x", pady=(0, 8))
        tk.Label(cat_frame, text="Kategori:" if self.is_id else "Category:",
                 bg=theme["bg_card"], fg=theme["fg_primary"], font=("Segoe UI Semibold", 9)).pack(anchor="w", pady=(0, 4))

        cat_btn_box = tk.Frame(cat_frame, bg=theme["bg_card"])
        cat_btn_box.pack(fill="x")

        self.cat_buttons = []
        categories = [
            ("Bug Report", "Laporan Bug" if self.is_id else "Bug report"),
            ("Feature Request", "Permintaan Fitur" if self.is_id else "Feature request"),
            ("Other", "Lainnya" if self.is_id else "Other"),
        ]
        for key_cat, label_cat in categories:
            b = tk.Button(
                cat_btn_box,
                text=label_cat,
                command=lambda k=key_cat: self._set_category(k),
                font=("Segoe UI", 9),
                padx=10,
                pady=3,
                relief="flat",
                bd=0,
                cursor="hand2",
                takefocus=1,
            )
            b.pack(side="left", padx=(0, 6))
            self.cat_buttons.append((key_cat, b))
        self._update_cat_buttons_style()

        # Description text
        desc_hdr = tk.Frame(body, bg=theme["bg_card"])
        desc_hdr.pack(fill="x", pady=(4, 2))
        tk.Label(desc_hdr, text="Deskripsi (wajib, min 10 karakter):" if self.is_id else "Description (required, min 10 chars):",
                 bg=theme["bg_card"], fg=theme["fg_primary"], font=("Segoe UI Semibold", 9)).pack(side="left")
        tk.Label(desc_hdr, text="(Mengetik memerlukan keyboard)" if self.is_id else "(Typing requires keyboard)",
                 bg=theme["bg_card"], fg=theme["fg_muted"], font=("Segoe UI", 8, "italic")).pack(side="left", padx=(6, 0))

        self.char_count_lbl = tk.Label(desc_hdr, text="0 / 4000", bg=theme["bg_card"], fg=theme["fg_muted"],
                                       font=("Segoe UI", 8))
        self.char_count_lbl.pack(side="right")

        txt_frame = tk.Frame(body, bg=theme["bg_control"], highlightthickness=1, highlightbackground=theme["border_card"])
        txt_frame.pack(fill="x", pady=(0, 8))
        self.desc_text = tk.Text(
            txt_frame,
            bg=theme["bg_control"],
            fg=theme["fg_primary"],
            insertbackground=theme["accent_primary"],
            font=("Segoe UI", 9),
            height=5,
            wrap="word",
            relief="flat",
            padx=6,
            pady=6,
            takefocus=1,
        )
        self.desc_text.pack(fill="x")
        self.desc_text.bind("<KeyRelease>", lambda _e: self._on_text_change())

        # Contact field
        contact_frame = tk.Frame(body, bg=theme["bg_card"])
        contact_frame.pack(fill="x", pady=(0, 8))
        tk.Label(contact_frame, text="Kontak (opsional — email atau Discord):" if self.is_id else "Contact (optional — email or Discord):",
                 bg=theme["bg_card"], fg=theme["fg_primary"], font=("Segoe UI Semibold", 9)).pack(anchor="w", pady=(0, 2))

        entry_frame = tk.Frame(contact_frame, bg=theme["bg_control"], highlightthickness=1, highlightbackground=theme["border_card"])
        entry_frame.pack(fill="x")
        self.contact_entry = tk.Entry(
            entry_frame,
            bg=theme["bg_control"],
            fg=theme["fg_primary"],
            insertbackground=theme["accent_primary"],
            font=("Segoe UI", 9),
            relief="flat",
            bd=0,
            takefocus=1,
        )
        self.contact_entry.pack(fill="x", padx=6, pady=4)

        # Toggle attach system info & log
        toggle_frame = tk.Frame(body, bg=theme["bg_card"])
        toggle_frame.pack(fill="x", pady=(0, 8))
        self.attach_toggle = ToggleSwitch(toggle_frame, variable=self.attach_diag_var)
        self.attach_toggle.pack(side="left")
        self.attach_lbl = tk.Label(
            toggle_frame,
            text="Sertakan info sistem & log sesi terakhir" if self.is_id else "Attach system info and the last game log",
            bg=theme["bg_card"],
            fg=theme["fg_primary"],
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self.attach_lbl.pack(side="left", padx=(8, 0))
        self.attach_lbl.bind("<Button-1>", lambda _e: self.attach_toggle.invoke())

        # Status / Feedback label
        self.status_lbl = tk.Label(body, text="", bg=theme["bg_card"], fg=theme["fg_muted"],
                                   font=("Segoe UI", 8), anchor="w")
        self.status_lbl.pack(fill="x", pady=(0, 4))

        # Bottom buttons: Preview, Send, Cancel
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")
        btn_bar = tk.Frame(outer, bg=theme["bg_card"], padx=18, pady=8)
        btn_bar.pack(fill="x")

        self.preview_btn = make_dialog_button(btn_bar, "Pratinjau" if self.is_id else "Preview", is_primary=False,
                                              command=self._preview, theme=theme)
        self.preview_btn.pack(side="left")

        self.cancel_btn = make_dialog_button(btn_bar, "Batal" if self.is_id else "Cancel", is_primary=False,
                                             command=self._close, theme=theme)
        self.cancel_btn.pack(side="right", padx=(8, 0))

        send_txt = "Kirim" if self.is_id else "Send"
        self.send_btn = make_dialog_button(btn_bar, send_txt, is_primary=True, command=self._send, theme=theme)
        self.send_btn.pack(side="right")
        if not self.key:
            self.send_btn.config(state="disabled")

        # GitHub issues link bar
        link_bar = tk.Frame(outer, bg=theme["bg_card"], padx=18, pady=4)
        link_bar.pack(fill="x", pady=(0, 8))
        gh_lbl_txt = "Lebih suka GitHub? Buka issue" if self.is_id else "Prefer GitHub? Open an issue"
        self.github_link = tk.Label(
            link_bar,
            text=f"↗ {gh_lbl_txt}",
            bg=theme["bg_card"],
            fg=theme["accent_primary"],
            font=("Segoe UI", 9, "underline"),
            cursor="hand2",
            takefocus=1,
        )
        self.github_link.pack(side="left")
        self.github_link.bind("<Button-1>", lambda _e: self._open_github())
        self.github_link.bind("<Return>", lambda _e: self._open_github())

        # Footer hint strip
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")
        footer = tk.Frame(outer, bg=theme["bg_dock"], padx=18, pady=6)
        footer.pack(fill="x")
        self.hint_label = tk.Label(footer, text="", bg=theme["bg_dock"], fg=theme["fg_muted"],
                                   font=("Segoe UI", 8), anchor="w")
        self.hint_label.pack(fill="x")
        self._update_hint()

        # Keyboard & Navigation bindings
        self.bind("<Escape>", lambda _e: self._close())
        self.bind("<Key>", lambda _e: self._on_key())

        # Nav focus list
        self.interactive_items = [
            self.cat_buttons[0][1],
            self.desc_text,
            self.contact_entry,
            self.attach_toggle,
            self.preview_btn,
            self.send_btn,
            self.cancel_btn,
            self.github_link,
        ]
        self.focused_idx = 1

        # Center dialog
        self.update_idletasks()
        w = max(540, self.winfo_reqwidth())
        h = max(520, self.winfo_reqheight())
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        x = px + max(0, (pw - w) // 2)
        y = py + max(0, (ph - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")

        self._prev_active = getattr(parent, "_active_dialog", None)
        parent._active_dialog = self
        self.desc_text.focus_set()
        self.grab_set()

    def _set_category(self, cat):
        self.category_var.set(cat)
        if cat == "Bug Report":
            self.attach_diag_var.set(True)
        else:
            self.attach_diag_var.set(False)
        self._update_cat_buttons_style()

    def _update_cat_buttons_style(self):
        cur = self.category_var.get()
        for k, btn in self.cat_buttons:
            if k == cur:
                btn.config(bg=self.theme["accent_primary"], fg=self.theme["bg_main"],
                           font=("Segoe UI Semibold", 9))
            else:
                btn.config(bg=self.theme["bg_control"], fg=self.theme["fg_muted"],
                           font=("Segoe UI", 9))

    def _cycle_category(self, delta):
        cur = self.category_var.get()
        keys = [k for k, _ in self.cat_buttons]
        idx = keys.index(cur) if cur in keys else 0
        new_cat = keys[(idx + delta) % len(keys)]
        self._set_category(new_cat)

    def _on_text_change(self):
        desc = self.desc_text.get("1.0", "end-1c")
        n = len(desc)
        self.char_count_lbl.config(
            text=f"{n} / 4000",
            fg=self.theme["play_bg"] if (n < 10 or n > 4000) else self.theme["fg_muted"],
        )

    def _build_payload(self):
        desc = self.desc_text.get("1.0", "end-1c").strip()
        contact = self.contact_entry.get().strip()
        cat = self.category_var.get()
        attach = self.attach_diag_var.get()

        log_tail = ""
        if attach:
            log_tail = report_mod.get_sanitized_log_tail(LOG, max_lines=40)

        gpu_name = ""
        try:
            if SYSTEM_GPUS:
                gpu_name = SYSTEM_GPUS[0][1]
        except Exception:
            pass

        settings = {
            "display_mode": self.parent.cfg.get("display_mode", "borderless"),
            "resolution": self.parent.cfg.get("resolution", "native"),
            "dual_monitor_coop": self.parent.cfg.get("dual_monitor_coop", False),
            "english_patch": self.parent.cfg.get("english_patch", False),
            "upscaler": self.parent.cfg.get("upscale", "off"),
            "fps_limit": self.parent.cfg.get("fps_limit", 60),
        }

        import platform
        return report_mod.build_feedback_payload(
            category=cat,
            description=desc,
            contact=contact,
            app_version=VERSION,
            os_info=f"{platform.system()} {platform.release()} (Build {platform.version()})",
            attach_diagnostics=attach,
            settings_summary=settings,
            gpu_name=gpu_name,
            log_tail=log_tail,
        )

    def _preview(self):
        payload = self._build_payload()
        ReportPreviewDialog(self, payload, is_id=self.is_id)

    def _send(self):
        if not self.key:
            import webbrowser
            webbrowser.open(report_mod.GITHUB_ISSUES_URL)
            return

        desc = self.desc_text.get("1.0", "end-1c").strip()
        if len(desc) < report_mod.MIN_DESCRIPTION_LENGTH:
            msg = ("Deskripsi minimal 10 karakter." if self.is_id
                   else "Please provide at least 10 characters in the description.")
            self.status_lbl.config(text=f"⚠️ {msg}", fg=self.theme["accent_primary"])
            self.desc_text.focus_set()
            return
        if len(desc) > report_mod.MAX_DESCRIPTION_LENGTH:
            msg = ("Deskripsi melebihi batas 4000 karakter." if self.is_id
                   else "Description exceeds maximum of 4000 characters.")
            self.status_lbl.config(text=f"⚠️ {msg}", fg=self.theme["accent_primary"])
            return

        self.send_btn.config(state="disabled")
        sending_txt = "Mengirim…" if self.is_id else "Sending…"
        self.status_lbl.config(text=f"⏳ {sending_txt}", fg=self.theme["fg_muted"])
        payload = self._build_payload()

        def worker():
            success, result_msg = report_mod.send_report(
                payload, key=self.key, url=self.url, timeout=10.0
            )
            self.after(0, lambda: self._on_send_done(success, result_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_send_done(self, success, result_msg):
        if not self.winfo_exists():
            return
        if success:
            ok_txt = "Laporan berhasil dikirim. Terima kasih!" if self.is_id else "Report sent successfully. Thank you!"
            self.status_lbl.config(text=f"✓ {ok_txt}", fg=self.theme["ok"])
            self.after(1600, self._close)
        else:
            self.send_btn.config(state="normal")
            self.status_lbl.config(text=f"✕ {result_msg}", fg=self.theme["play_bg"])

    def _open_github(self):
        import webbrowser
        webbrowser.open(report_mod.GITHUB_ISSUES_URL)

    def _on_key(self):
        if hasattr(self.parent, "_set_last_input_device"):
            self.parent._set_last_input_device("keyboard")
        self._update_hint()

    def _update_hint(self):
        dev = getattr(self.parent, "_last_input_device", "keyboard")
        if dev == "pad":
            hints = ("[A] Pilih/Beralih   [B] Batal   [Kiri/Kanan] Kategori   [Start] Kirim   (Ketik butuh keyboard)"
                     if self.is_id else
                     "[A] Select/Toggle   [B] Cancel   [Left/Right] Category   [Start] Send   (Typing needs keyboard)")
        else:
            hints = ("Tab/Panah Navigasi   Enter Pilih   Esc Tutup"
                     if self.is_id else
                     "Tab/Arrow Navigate   Enter Select   Esc Close")
        self.hint_label.config(text=hints)

    def _cycle_focus(self, delta):
        self.focused_idx = (self.focused_idx + delta) % len(self.interactive_items)
        target = self.interactive_items[self.focused_idx]
        try:
            target.focus_set()
        except Exception:
            pass

    def _invoke_focused(self):
        item = self.interactive_items[self.focused_idx]
        if item == self.attach_toggle:
            self.attach_toggle.invoke()
        elif isinstance(item, tk.Button):
            item.invoke()
        elif item == self.github_link:
            self._open_github()

    def handle_pad(self, action: str):
        if hasattr(self.parent, "_set_last_input_device"):
            self.parent._set_last_input_device("pad")
        self._update_hint()
        if action in ("b", "escape"):
            self._close()
        elif action == "up":
            self._cycle_focus(-1)
        elif action == "down":
            self._cycle_focus(1)
        elif action == "left":
            if self.focused_idx == 0:
                self._cycle_category(-1)
            elif self.focused_idx in (4, 5, 6):
                self._cycle_focus(-1)
        elif action == "right":
            if self.focused_idx == 0:
                self._cycle_category(1)
            elif self.focused_idx in (4, 5, 6):
                self._cycle_focus(1)
        elif action == "a":
            self._invoke_focused()
        elif action == "start":
            self._send()

    def _close(self):
        self.parent._active_dialog = self._prev_active
        self.destroy()


class CrashPromptDialog(tk.Toplevel):
    """Themed modal prompt shown when the game crashes or writes a minidump."""

    def __init__(self, parent, code=None, minidump_present=False):
        super().__init__(parent)
        self.parent = parent
        self.code = code if code is not None else 0
        self.minidump_present = minidump_present
        self.is_id = getattr(parent, "cfg", {}).get("language") == "id"
        theme = theme_mod.get_theme(getattr(parent, "cfg", {}).get("launcher_theme", "yoshiteru"))
        self.theme = theme

        title_txt = "Game Berhenti Mendadak" if self.is_id else "Game Closed Unexpectedly"
        self.title(title_txt)
        self.configure(bg=theme["bg_main"])
        self.transient(parent)
        self.resizable(False, False)

        self.key, self.url = report_mod.load_crashpulse_config()
        self.dont_ask_var = tk.BooleanVar(value=False)

        # Extract failure summary from log
        self.failure_summary = report_mod.extract_failure_summary(LOG)
        exit_hex = f"{self.code & 0xFFFFFFFF:#x}" if isinstance(self.code, int) else "Unknown"

        outer = tk.Frame(self, bg=theme["bg_card"], highlightbackground=theme["accent_primary"],
                         highlightthickness=1, bd=0)
        outer.pack(fill="both", expand=True)

        # Header
        header = tk.Frame(outer, bg=theme["bg_dock"], padx=18, pady=10)
        header.pack(fill="x")
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")

        tk.Label(
            header,
            text="CRASH",
            bg=theme["play_bg"],
            fg="#ffffff",
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=1,
        ).pack(side="left", padx=(0, 10))

        tk.Label(
            header,
            text=title_txt,
            bg=theme["bg_dock"],
            fg=theme["fg_primary"],
            font=("Segoe UI Semibold", 11),
        ).pack(side="left")

        # Body
        body = tk.Frame(outer, bg=theme["bg_card"], padx=18, pady=12)
        body.pack(fill="both", expand=True)

        q_txt = (
            "Game berhenti secara tidak terduga. Kirim laporan crash anonim ke CrashPulse?"
            if self.is_id else
            "The game closed unexpectedly. Send an anonymous crash report to CrashPulse?"
        )
        tk.Label(body, text=q_txt, bg=theme["bg_card"], fg=theme["fg_primary"],
                 font=("Segoe UI Semibold", 9), wraplength=480, justify="left").pack(anchor="w", pady=(0, 6))

        # Details summary card
        details_box = tk.Frame(body, bg=theme["bg_control"], padx=10, pady=8,
                               highlightthickness=1, highlightbackground=theme["border_card"])
        details_box.pack(fill="x", pady=(0, 8))

        tk.Label(details_box, text=f"Exit Code: {exit_hex}", bg=theme["bg_control"], fg=theme["accent_primary"],
                 font=("Consolas", 9, "bold")).pack(anchor="w")
        if self.failure_summary:
            tk.Label(details_box, text=f"• {self.failure_summary}", bg=theme["bg_control"], fg=theme["fg_primary"],
                     font=("Consolas", 8), wraplength=460, justify="left").pack(anchor="w", pady=(2, 0))
        if self.minidump_present:
            tk.Label(details_box,
                     text="• Crash dump generated in user/crash (dump file will NOT be uploaded)",
                     bg=theme["bg_control"], fg=theme["fg_muted"], font=("Segoe UI", 8, "italic")).pack(anchor="w", pady=(2, 0))

        # Optional user comment
        tk.Label(body, text="Komentar opsional (apa yang sedang Anda lakukan?):" if self.is_id
                 else "Optional comment (what were you doing when it crashed?):",
                 bg=theme["bg_card"], fg=theme["fg_primary"], font=("Segoe UI", 8)).pack(anchor="w", pady=(2, 2))

        entry_frame = tk.Frame(body, bg=theme["bg_control"], highlightthickness=1, highlightbackground=theme["border_card"])
        entry_frame.pack(fill="x", pady=(0, 8))
        self.comment_entry = tk.Entry(
            entry_frame,
            bg=theme["bg_control"],
            fg=theme["fg_primary"],
            insertbackground=theme["accent_primary"],
            font=("Segoe UI", 9),
            relief="flat",
            bd=0,
            takefocus=1,
        )
        self.comment_entry.pack(fill="x", padx=6, pady=4)

        # "Don't ask again" toggle
        toggle_frame = tk.Frame(body, bg=theme["bg_card"])
        toggle_frame.pack(fill="x", pady=(0, 4))
        self.dont_ask_toggle = ToggleSwitch(toggle_frame, variable=self.dont_ask_var,
                                            command=self._on_dont_ask_toggled)
        self.dont_ask_toggle.pack(side="left")
        self.dont_ask_lbl = tk.Label(
            toggle_frame,
            text="Jangan tanya lagi" if self.is_id else "Don't ask again",
            bg=theme["bg_card"],
            fg=theme["fg_muted"],
            font=("Segoe UI", 8),
            cursor="hand2",
        )
        self.dont_ask_lbl.pack(side="left", padx=(8, 0))
        self.dont_ask_lbl.bind("<Button-1>", lambda _e: self.dont_ask_toggle.invoke())

        # Status label
        self.status_lbl = tk.Label(body, text="", bg=theme["bg_card"], fg=theme["fg_muted"],
                                   font=("Segoe UI", 8), anchor="w")
        self.status_lbl.pack(fill="x", pady=(2, 0))

        # Bottom buttons
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")
        btn_bar = tk.Frame(outer, bg=theme["bg_card"], padx=18, pady=8)
        btn_bar.pack(fill="x")

        self.preview_btn = make_dialog_button(btn_bar, "Pratinjau" if self.is_id else "Preview", is_primary=False,
                                              command=self._preview, theme=theme)
        self.preview_btn.pack(side="left")

        self.diag_btn = make_dialog_button(btn_bar, "Detail Log" if self.is_id else "View Log", is_primary=False,
                                           command=self._open_diagnostic, theme=theme)
        self.diag_btn.pack(side="left", padx=(6, 0))

        dont_send_txt = "Jangan Kirim" if self.is_id else "Don't Send"
        self.cancel_btn = make_dialog_button(btn_bar, dont_send_txt, is_primary=False, command=self._close, theme=theme)
        self.cancel_btn.pack(side="right", padx=(8, 0))

        send_txt = "Kirim Laporan" if self.is_id else "Send Report"
        self.send_btn = make_dialog_button(btn_bar, send_txt, is_primary=True, command=self._send, theme=theme)
        self.send_btn.pack(side="right")
        if not self.key:
            self.send_btn.config(state="disabled")

        # Footer hint strip
        tk.Frame(outer, bg=theme["border_card"], height=1).pack(fill="x")
        footer = tk.Frame(outer, bg=theme["bg_dock"], padx=18, pady=6)
        footer.pack(fill="x")
        self.hint_label = tk.Label(footer, text="", bg=theme["bg_dock"], fg=theme["fg_muted"],
                                   font=("Segoe UI", 8), anchor="w")
        self.hint_label.pack(fill="x")
        self._update_hint()

        # Keyboard & Nav
        self.bind("<Escape>", lambda _e: self._close())
        self.bind("<Key>", lambda _e: self._on_key())

        self.interactive_items = [
            self.comment_entry,
            self.dont_ask_toggle,
            self.preview_btn,
            self.diag_btn,
            self.send_btn,
            self.cancel_btn,
        ]
        self.focused_idx = 4  # Default focus on Send button

        # Center dialog
        self.update_idletasks()
        w = max(520, self.winfo_reqwidth())
        h = max(390, self.winfo_reqheight())
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        x = px + max(0, (pw - w) // 2)
        y = py + max(0, (ph - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")

        self._prev_active = getattr(parent, "_active_dialog", None)
        parent._active_dialog = self
        self.send_btn.focus_set()
        self.grab_set()

    def _on_dont_ask_toggled(self):
        self.parent.cfg["crash_report_prompt"] = not self.dont_ask_var.get()
        save_config(self.parent.cfg)

    def _build_payload(self):
        comment = self.comment_entry.get().strip()
        log_tail = report_mod.get_sanitized_log_tail(LOG, max_lines=40)
        gpu_name = ""
        try:
            if SYSTEM_GPUS:
                gpu_name = SYSTEM_GPUS[0][1]
        except Exception:
            pass

        settings = {
            "display_mode": self.parent.cfg.get("display_mode", "borderless"),
            "resolution": self.parent.cfg.get("resolution", "native"),
            "dual_monitor_coop": self.parent.cfg.get("dual_monitor_coop", False),
            "english_patch": self.parent.cfg.get("english_patch", False),
            "upscaler": self.parent.cfg.get("upscale", "off"),
            "fps_limit": self.parent.cfg.get("fps_limit", 60),
        }

        import platform
        return report_mod.build_crash_payload(
            exit_code=self.code,
            failure_summary=self.failure_summary,
            app_version=VERSION,
            os_info=f"{platform.system()} {platform.release()} (Build {platform.version()})",
            gpu_name=gpu_name,
            settings_summary=settings,
            minidump_present=self.minidump_present,
            log_tail=log_tail,
            user_comment=comment,
        )

    def _preview(self):
        payload = self._build_payload()
        ReportPreviewDialog(self, payload, is_id=self.is_id)

    def _open_diagnostic(self):
        self.parent._show_crash_dialog(self.code)

    def _send(self):
        if not self.key:
            import webbrowser
            webbrowser.open(report_mod.GITHUB_ISSUES_URL)
            return

        self.send_btn.config(state="disabled")
        sending_txt = "Mengirim…" if self.is_id else "Sending…"
        self.status_lbl.config(text=f"⏳ {sending_txt}", fg=self.theme["fg_muted"])
        payload = self._build_payload()

        def worker():
            success, result_msg = report_mod.send_report(
                payload, key=self.key, url=self.url, timeout=10.0
            )
            self.after(0, lambda: self._on_send_done(success, result_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_send_done(self, success, result_msg):
        if not self.winfo_exists():
            return
        if success:
            ok_txt = "Laporan crash terkirim. Terima kasih!" if self.is_id else "Crash report sent. Thank you!"
            self.status_lbl.config(text=f"✓ {ok_txt}", fg=self.theme["ok"])
            self.after(1500, self._close)
        else:
            self.send_btn.config(state="normal")
            self.status_lbl.config(text=f"✕ {result_msg}", fg=self.theme["play_bg"])

    def _on_key(self):
        if hasattr(self.parent, "_set_last_input_device"):
            self.parent._set_last_input_device("keyboard")
        self._update_hint()

    def _update_hint(self):
        dev = getattr(self.parent, "_last_input_device", "keyboard")
        if dev == "pad":
            hints = ("[A] Konfirmasi   [B] Jangan Kirim   [Navigasi]"
                     if self.is_id else
                     "[A] Confirm   [B] Don't Send   [Navigate]")
        else:
            hints = ("Tab/Panah Navigasi   Enter Pilih   Esc Tutup"
                     if self.is_id else
                     "Tab/Arrow Navigate   Enter Select   Esc Close")
        self.hint_label.config(text=hints)

    def _cycle_focus(self, delta):
        self.focused_idx = (self.focused_idx + delta) % len(self.interactive_items)
        target = self.interactive_items[self.focused_idx]
        try:
            target.focus_set()
        except Exception:
            pass

    def _invoke_focused(self):
        item = self.interactive_items[self.focused_idx]
        if item == self.dont_ask_toggle:
            self.dont_ask_toggle.invoke()
        elif isinstance(item, tk.Button):
            item.invoke()

    def handle_pad(self, action: str):
        if hasattr(self.parent, "_set_last_input_device"):
            self.parent._set_last_input_device("pad")
        self._update_hint()
        if action in ("b", "escape"):
            self._close()
        elif action == "up":
            self._cycle_focus(-1)
        elif action == "down":
            self._cycle_focus(1)
        elif action in ("left", "right"):
            delta = -1 if action == "left" else 1
            self._cycle_focus(delta)
        elif action == "a":
            self._invoke_focused()
        elif action == "start":
            self._send()

    def _close(self):
        self.parent._active_dialog = self._prev_active
        self.destroy()


class Launcher(tk.Tk):
    def __init__(self, play_now=False):
        super().__init__()
        self.cfg = load_config()
        current_theme = self.cfg.get("launcher_theme", "yoshiteru")
        theme_mod.REGISTRY.current_theme = current_theme
        sync_color_constants(theme_mod.get_theme(current_theme))
        self.proc = None
        self.busy = False
        self.user_stopped = False
        self.pending = None
        self.play_now = play_now
        self.title("Sengoku Basara 4 Sumeragi - Basara 4 PC")
        self.configure(bg=BG)
        self.geometry("1000x650")
        self.resizable(False, False)
        icon = Path(__file__).resolve().parent / "basara4.ico"
        if icon.is_file():
            try:
                self.iconbitmap(str(icon))
            except tk.TclError:
                pass
        self._style()
        self._art()
        self._build()
        self._load_ini_into_ui()
        self._refresh_image_label()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(500, self._poll)
        self.update_info = None
        self.update_btn = None
        if play_now:
            self.iconify()
            self.after(300, self.on_play)
        else:
            self.after(700, self._check_wav_leftovers)
            self.after(1200, lambda: threading.Thread(target=self._check_update_thread, daemon=True).start())

    # ---- look ----
    def _style(self):
        if not hasattr(self, "style"):
            self.style = ttk.Style(self)
        theme_name = self.cfg.get("launcher_theme", "yoshiteru")
        theme_mod.apply_ttk_theme(self.style, theme_name, self)

    def _art(self):
        self.cover = None
        if Image is None:
            return
        art_path = Path(__file__).resolve().parent / "assets" / "cover_art.jpg"
        if not art_path.is_file():
            game = self.cfg.get("game")
            art_path = (Path(game) / "sce_sys" / "icon0.png") if game else None
        if not art_path or not Path(art_path).is_file():
            return
        try:
            im = Image.open(art_path).convert("RGB")
            dock_w = 208
            w, h = im.size
            if w > 0:
                new_h = int(round(h * (dock_w / w)))
                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", getattr(Image, "LANCZOS", 1))
                im = im.resize((dock_w, new_h), resample)
                self.cover = ImageTk.PhotoImage(im, master=self)
        except OSError:
            pass

    # ---- layout ----
    def _build(self):
        self._font = tkfont.Font(self, font=FONT)
        self.game_var = tk.StringVar(value=self.cfg.get("game", ""))
        self.game_update_var = tk.StringVar(value=self.cfg.get("game_update", ""))
        self.dlc_var = tk.StringVar(value=self.cfg.get("dlc_folder", ""))
        self.update_view = None
        self.mode_var = tk.StringVar(value=self.cfg["display_mode"])
        self.theme_var = tk.StringVar(value=self.cfg.get("launcher_theme", "yoshiteru"))
        self.gpu_var, self.fps_var, self.aniso_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.res_var, self.up_var = tk.StringVar(), tk.StringVar()
        self.vsync_var = tk.BooleanVar(value=self.cfg["vsync"])
        self.rcas_var = tk.BooleanVar(value=self.cfg["rcas"])
        self.dual_monitor_coop_var = tk.BooleanVar(value=self.cfg.get("dual_monitor_coop", False))
        self.audio_var = tk.BooleanVar(value=self.cfg.get("audio_log", False))
        self.wav_var = tk.BooleanVar(value=False)
        self.english_var = tk.BooleanVar(value=self.cfg.get("english_patch", False))
        self.mouse_camera_var = tk.BooleanVar(value=self.cfg.get("mouse_camera", True))
        self.mouse_sens_var = tk.IntVar(value=self.cfg.get("mouse_sens", 100))
        self.mouse_invert_x_var = tk.BooleanVar(value=self.cfg.get("mouse_invert_x", False))
        self.mouse_invert_y_var = tk.BooleanVar(value=self.cfg.get("mouse_invert_y", False))
        is_id = self.cfg.get("language") == "id"
        p1_opts = P1_CONTROLS_ID if is_id else P1_CONTROLS_EN
        p2_opts = P2_CONTROLS_ID if is_id else P2_CONTROLS_EN
        cur_p1 = self.cfg.get("p1_control", "pad1")
        cur_p2 = self.cfg.get("p2_control", "none")
        prompt_opts = PROMPT_LAYOUTS_ID if is_id else PROMPT_LAYOUTS_EN
        cur_prompt = self.cfg.get("prompt_layout", "auto")
        self.p1_control_var = tk.StringVar(value=next((n for n, v in p1_opts if v == cur_p1), p1_opts[0][0]))
        self.p2_control_var = tk.StringVar(value=next((n for n, v in p2_opts if v == cur_p2), p2_opts[0][0]))
        self.prompt_layout_var = tk.StringVar(value=next((n for n, v in prompt_opts if v == cur_prompt), prompt_opts[0][0]))
        self.cheat_vars = {key: tk.BooleanVar(value=False) for key in CHEAT_KEYS}  # live in the runtime ini
        self.cheat_checkboxes = {}
        self._current_page = None
        self._pad_poll_id = None
        self.xi_manager = nav.XInputManager()
        self.repeat_tracker = nav.KeyRepeatTracker()
        self._last_input_device = "keyboard"
        self._prev_pad_buttons = {}
        self._active_dialog = None
        self._nav_pad_poll_id = None
        self.controls_canvas = None

        shell = tk.Frame(self, bg=BG)
        shell.pack(fill="both", expand=True, padx=14, pady=14)
        theme_mod.REGISTRY.register(self, bg="bg_main")
        theme_mod.REGISTRY.register(shell, bg="bg_main")
        left = tk.Frame(shell, bg=PANEL, width=240, padx=16, pady=16)
        left.pack(side="left", fill="y", padx=(0, 12))
        left.pack_propagate(False)
        theme_mod.REGISTRY.register(left, bg="bg_card")
        self._build_left(left)
        right = tk.Frame(shell, bg=PANEL)
        right.pack(side="left", fill="both", expand=True)
        theme_mod.REGISTRY.register(right, bg="bg_card")
        self._build_right(right)
        self._bind_nav_keys()
        self._update_button_hints()
        self.after(50, self._poll_gamepad_nav)
        self.after(100, self._initial_nav_focus)
        game = self.cfg["game"]
        self.show_page("display" if game and (Path(game) / "eboot.bin").is_file() else "game")

    def _build_left(self, left):
        bottom = tk.Frame(left, bg=PANEL)  # packed first so a long status can never push it out
        bottom.pack(side="bottom", fill="x")
        self.mark_frame = bottom
        theme_mod.REGISTRY.register(bottom, bg="bg_card")
        self.version_label = tk.Label(bottom, text=f"v{VERSION}", bg=PANEL, fg=MUTED, font=FONT_SMALL)
        self.version_label.pack(pady=(0, 6))
        theme_mod.REGISTRY.register(self.version_label, bg="bg_card", fg="fg_muted")
        self.check_btn = ttk.Button(bottom, text="Check for updates", command=self.check_update_manual)
        self.check_btn.pack(fill="x")
        is_id = self.cfg.get("language") == "id"
        self.report_btn = ttk.Button(
            bottom,
            text="Laporkan Masalah" if is_id else "Report a problem",
            command=self.open_report_ui,
        )
        self.report_btn.pack(fill="x", pady=(4, 0))
        credit = tk.Frame(bottom, bg=PANEL, cursor="hand2")  # clicking it opens the credits
        credit.pack(pady=(10, 0))
        theme_mod.REGISTRY.register(credit, bg="bg_card")
        c_line1 = tk.Frame(credit, bg=PANEL)
        c_line1.pack()
        theme_mod.REGISTRY.register(c_line1, bg="bg_card")
        lbl_b = tk.Label(c_line1, text=f"{BRAND} ", bg=PANEL, fg=FG, font=FONT_SMALL, bd=0)
        lbl_b.pack(side="left")
        theme_mod.REGISTRY.register(lbl_b, bg="bg_card", fg="fg_primary")
        lbl_f = tk.Label(c_line1, text=f"({FORK} Fork)", bg=PANEL, fg=FORK_ACCENT, font=("Segoe UI", 8, "bold"), bd=0)
        lbl_f.pack(side="left")
        theme_mod.REGISTRY.register(lbl_f, bg="bg_card")
        c_line2 = tk.Frame(credit, bg=PANEL)
        c_line2.pack(pady=(1, 0))
        theme_mod.REGISTRY.register(c_line2, bg="bg_card")
        lbl_o = tk.Label(c_line2, text=f"\u00b7 Original port by {AUTHOR}", bg=PANEL, fg=MUTED, font=("Segoe UI", 8, "italic"), bd=0)
        lbl_o.pack(side="left")
        theme_mod.REGISTRY.register(lbl_o, bg="bg_card", fg="fg_muted")
        for widget in [credit, c_line1, c_line2] + c_line1.winfo_children() + c_line2.winfo_children():
            widget.bind("<Button-1>", lambda _e: self.show_credits())

        if self.cover:
            frame = tk.Frame(left, bg=GOLD, padx=1, pady=1)
            frame.pack()
            theme_mod.REGISTRY.register(frame, bg="accent_primary")
            c_lbl = tk.Label(frame, image=self.cover, bd=0, bg=PANEL)
            c_lbl.pack()
            theme_mod.REGISTRY.register(c_lbl, bg="bg_card")
        lbl_jp = tk.Label(left, text="戦国BASARA4 皇", bg=PANEL, fg=GOLD, font=("Segoe UI Semibold", 12))
        lbl_jp.pack(pady=(12, 0))
        theme_mod.REGISTRY.register(lbl_jp, bg="bg_card", fg="accent_primary")
        lbl_en = tk.Label(left, text="Sengoku Basara 4 Sumeragi", bg=PANEL, fg=FG, font=FONT)
        lbl_en.pack()
        theme_mod.REGISTRY.register(lbl_en, bg="bg_card", fg="fg_primary")
        lbl_tid = tk.Label(left, text="CUSA01159", bg=PANEL, fg=MUTED, font=("Segoe UI", 9))
        lbl_tid.pack()
        theme_mod.REGISTRY.register(lbl_tid, bg="bg_card", fg="fg_muted")
        self.status = tk.Label(left, text="Ready", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), wraplength=208)
        self.status.pack(pady=(14, 8))
        theme_mod.REGISTRY.register(self.status, bg="bg_card", fg="fg_muted")
        self.play = ttk.Button(left, text="PLAY", style="Play.TButton", command=self.on_play)
        self.play.pack(fill="x", pady=(0, 6))
        self.stop = ttk.Button(left, text="Stop game", style="Stop.TButton", command=self.on_stop, state="disabled")
        self.stop.pack(fill="x")

    def _build_right(self, right):
        nav = tk.Frame(right, bg=PANEL, width=150, pady=14)
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        tk.Frame(right, bg=LINE, width=1).pack(side="left", fill="y")
        self.nav = {}
        for key, text in NAV:
            item = tk.Frame(nav, bg=PANEL)
            item.pack(fill="x")
            bar = tk.Frame(item, bg=PANEL, width=3)
            bar.pack(side="left", fill="y")
            label = tk.Label(item, text=text, bg=PANEL, fg=MUTED, font=("Segoe UI", 11), anchor="w", padx=13,
                             pady=9, cursor="hand2", takefocus=1, highlightthickness=1, highlightbackground=PANEL,
                             highlightcolor=GOLD)
            label.pack(side="left", fill="x", expand=True)
            for widget in (item, bar, label):
                widget.bind("<Button-1>", lambda _e, k=key: self.show_page(k))
            label.bind("<Return>", lambda _e, k=key: self.show_page(k))
            label.bind("<space>", lambda _e, k=key: self.show_page(k))
            label.bind("<FocusIn>", lambda _e, k=key: self._on_nav_focus_in(k))
            label.bind("<FocusOut>", lambda _e, k=key: self._on_nav_focus_out(k))
            self.nav[key] = (item, bar, label)

        content = tk.Frame(right, bg=PANEL)
        content.pack(side="left", fill="both", expand=True)
        theme_mod.REGISTRY.register(content, bg="bg_card")
        hint_bar = tk.Frame(content, bg=PANEL, height=28)  # on-screen button hints strip
        hint_bar.pack(side="bottom", fill="x")
        hint_bar.pack_propagate(False)
        theme_mod.REGISTRY.register(hint_bar, bg="bg_card")
        hb_line = tk.Frame(hint_bar, bg=LINE, height=1)
        hb_line.pack(fill="x")
        theme_mod.REGISTRY.register(hb_line, bg="border_card")
        self.button_hints_label = tk.Label(
            hint_bar, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w", padx=20
        )
        self.button_hints_label.pack(side="left", fill="both", expand=True)
        theme_mod.REGISTRY.register(self.button_hints_label, bg="bg_card", fg="fg_muted")

        tip = tk.Frame(content, bg=PANEL, height=35)  # the docked hint bar
        tip.pack(side="bottom", fill="x")
        tip.pack_propagate(False)
        theme_mod.REGISTRY.register(tip, bg="bg_card")
        tip_line = tk.Frame(tip, bg=LINE, height=1)
        tip_line.pack(fill="x")
        theme_mod.REGISTRY.register(tip_line, bg="border_card")
        q_lbl = tk.Label(tip, text="?", bg=PANEL, fg=GOLD, font=("Segoe UI Semibold", 9))
        q_lbl.pack(side="left", padx=(20, 6))
        theme_mod.REGISTRY.register(q_lbl, bg="bg_card", fg="accent_primary")
        self.hint = tk.Label(tip, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w")
        self.hint.pack(side="left", fill="x", expand=True)
        theme_mod.REGISTRY.register(self.hint, bg="bg_card", fg="fg_muted")
        host = tk.Frame(content, bg=PANEL)
        host.pack(side="top", fill="both", expand=True, padx=20, pady=(16, 0))
        theme_mod.REGISTRY.register(host, bg="bg_card")
        self.pages, self._lit_bar = {}, None
        for key, name in NAV:
            page = self.pages[key] = tk.Frame(host, bg=PANEL)
            theme_mod.REGISTRY.register(page, bg="bg_card")
            title = tk.Frame(page, bg=PANEL)
            title.pack(fill="x", pady=(0, 8))
            theme_mod.REGISTRY.register(title, bg="bg_card")
            t_lbl = tk.Label(title, text=name, bg=PANEL, fg=GOLD, font=("Segoe UI Semibold", 14))
            t_lbl.pack(side="left")
            theme_mod.REGISTRY.register(t_lbl, bg="bg_card", fg="accent_primary")
            if key in PAGE_SUBTITLE:
                sub_lbl = tk.Label(title, text=PAGE_SUBTITLE[key], bg=PANEL, fg=MUTED, font=("Segoe UI", 9))
                sub_lbl.pack(side="left", padx=12, pady=(4, 0))
                theme_mod.REGISTRY.register(sub_lbl, bg="bg_card", fg="fg_muted")
        self._page_game(self.pages["game"])
        self._page_display(self.pages["display"])
        self._page_controls(self.pages["controls"])
        self._page_mods(self.pages["mods"])
        self._page_tools(self.pages["tools"])

    def show_page(self, key):
        self._current_page = key
        theme = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
        for name, page in self.pages.items():
            page.pack_forget()
            item, bar, label = self.nav[name]
            on = name == key
            fill = theme["bg_card"] if on else theme["bg_main"]
            item.config(bg=fill)
            is_focused = (self.focus_get() == label)
            hi_bg = theme["accent_primary"] if is_focused else fill
            hi_th = 2 if is_focused else 1
            label.config(bg=fill, fg=theme["accent_primary"] if on else theme["fg_muted"],
                         highlightbackground=hi_bg,
                         highlightthickness=hi_th,
                         font=("Segoe UI Semibold" if on else "Segoe UI", 11))
            bar.config(bg=theme["accent_primary"] if on else fill)
        self.pages[key].pack(fill="both", expand=True)
        self._light(None)
        self._light(None)
        if key == "mods" and self._is_game_running():
            self.hint.config(text=self._running_cheat_hint())
        else:
            self.hint.config(text=PAGE_HINT[key])
        if hasattr(self, "_pad_poll_id") and self._pad_poll_id:
            try:
                self.after_cancel(self._pad_poll_id)
            except Exception:
                pass
            self._pad_poll_id = None
        if key == "controls":
            self._refresh_gamepads()
            self._pad_text()
            self._schedule_pad_poll()

    def _schedule_pad_poll(self):
        if getattr(self, "_current_page", None) == "controls":
            self._refresh_gamepads()
            self._pad_poll_id = self.after(1500, self._schedule_pad_poll)

    # ---- settings rows ----
    def _light(self, bar, row=None):
        """The accent bar and focus outline of the row being hovered or focused (None: no row)."""
        theme = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
        if hasattr(self, "_lit_bar") and self._lit_bar is not None and self._lit_bar.winfo_exists():
            try:
                self._lit_bar.config(bg=self._lit_bar.master.cget("bg"))
            except Exception:
                pass
        if hasattr(self, "_lit_row") and self._lit_row is not None and self._lit_row.winfo_exists():
            try:
                self._lit_row.config(highlightbackground=theme["border_card"])
            except Exception:
                pass
        self._lit_bar = bar
        self._lit_row = row
        if bar is not None and bar.winfo_exists():
            try:
                bar.config(bg=theme["accent_primary"])
            except Exception:
                pass
        if row is not None and row.winfo_exists():
            try:
                row.config(highlightbackground=theme["accent_primary"])
            except Exception:
                pass

    def _row(self, page, key, make, width=250, sub=False, stack=False, height=30, badge=None):
        """One card row: label left, control right. Card has border_card outline, hover bg_hover."""
        label, hint = ROW[key]
        theme = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
        row = tk.Frame(page, bg=theme["bg_card"], highlightthickness=1,
                       highlightbackground=theme["border_card"], padx=10, pady=4)
        row.pack(fill="x", pady=2)
        row.columnconfigure(1, weight=1)
        row.rowconfigure(0, minsize=32)
        theme_mod.REGISTRY.register(row, bg="bg_card")
        bar = tk.Frame(row, bg=theme["bg_card"], width=4)
        bar.grid(row=0, column=0, sticky="ns", padx=(0, 6))
        theme_mod.REGISTRY.register(bar, bg="bg_card")

        lbl_box = tk.Frame(row, bg=theme["bg_card"])
        lbl_box.grid(row=0, column=1, sticky="w", padx=(4 + (20 if sub else 0), 0))
        theme_mod.REGISTRY.register(lbl_box, bg="bg_card")
        lbl = tk.Label(lbl_box, text=label, bg=theme["bg_card"], fg=theme["fg_primary"], font=FONT)
        lbl.pack(side="left")
        theme_mod.REGISTRY.register(lbl, bg="bg_card", fg="fg_primary")

        if badge:
            badge_lbl = tk.Label(
                lbl_box,
                text=badge,
                bg=theme["accent_secondary"],
                fg=theme["bg_main"],
                font=("Segoe UI", 7, "bold"),
                padx=5,
                pady=1,
            )
            badge_lbl.pack(side="left", padx=(8, 0))
            theme_mod.REGISTRY.register(badge_lbl, bg="accent_secondary", fg="bg_main")

        holder = tk.Frame(row, bg=theme["bg_card"])
        theme_mod.REGISTRY.register(holder, bg="bg_card")
        if stack:  # a value too long for the right column gets the full width under its label
            holder.grid(row=1, column=0, columnspan=3, sticky="ew", padx=(10, 6), pady=(4, 6))
        else:
            holder.grid(row=0, column=2, sticky="e", padx=(0, 6))
        if width and not stack:
            holder.config(width=width, height=height)
            holder.pack_propagate(False)
        make(holder)

        def set_card_hover(hovering):
            cur_th = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
            col = cur_th["bg_hover"] if hovering else cur_th["bg_card"]
            row.config(bg=col)
            lbl_box.config(bg=col)
            lbl.config(bg=col)
            holder.config(bg=col)
            if hasattr(self, "_lit_row") and self._lit_row == row:
                bar.config(bg=cur_th["accent_primary"])
            else:
                bar.config(bg=col)
            for child in holder.winfo_children():
                if hasattr(child, "set_bg"):
                    child.set_bg(col)
                elif isinstance(child, (tk.Label, tk.Frame)):
                    try:
                        child.config(bg=col)
                    except Exception:
                        pass

        def on_enter(_event=None):
            set_card_hover(True)
            self._light(bar, row)
            self._scroll_into_view(row)
            if key in CHEAT_KEYS and self._is_game_running():
                self.hint.config(text=self._running_cheat_hint())
            else:
                self.hint.config(text=hint)

        def on_leave(_event=None):
            try:
                x, y = row.winfo_pointerxy()
                rx = row.winfo_rootx()
                ry = row.winfo_rooty()
                rw = row.winfo_width()
                rh = row.winfo_height()
                if not (rx <= x < rx + rw and ry <= y < ry + rh):
                    set_card_hover(False)
            except Exception:
                set_card_hover(False)

        def on_focus_in(_event=None):
            self._light(bar, row)
            self._scroll_into_view(row)
            if key in CHEAT_KEYS and self._is_game_running():
                self.hint.config(text=self._running_cheat_hint())
            else:
                self.hint.config(text=hint)

        def wire(widget):
            widget.bind("<Enter>", on_enter, add="+")
            widget.bind("<Leave>", on_leave, add="+")
            widget.bind("<FocusIn>", on_focus_in, add="+")
            for child in widget.winfo_children():
                wire(child)
        wire(row)
        return row

    def _group(self, page, key):
        motif = theme_mod.get_theme(self.cfg.get("launcher_theme", "yoshiteru")).get("motif", "")
        txt = f"{motif} {GROUP[key].upper()}" if motif else GROUP[key].upper()
        lbl = tk.Label(page, text=txt, bg=PANEL, fg=GOLD, font=("Segoe UI Semibold", 9),
                       anchor="w")
        lbl.pack(fill="x", padx=13, pady=(14, 2))
        def update_grp(t):
            m = t.get("motif", "")
            lbl.config(text=f"{m} {GROUP[key].upper()}" if m else GROUP[key].upper(), bg=t["bg_card"], fg=t["accent_primary"])
        theme_mod.REGISTRY.register_callback(update_grp)

    def _combo_row(self, page, key, var, values):
        need = max(self._font.measure(v) for v in values) + 48  # text + arrow + padding: nothing truncated
        def make_cb(h):
            cb = ttk.Combobox(h, textvariable=var, state="readonly", values=values)
            cb.pack(fill="both", expand=True)
            cb.bind("<Left>", lambda _e: (self._cycle_combobox(cb, -1), "break")[1])
            cb.bind("<Right>", lambda _e: (self._cycle_combobox(cb, 1), "break")[1])
            return cb
        self._row(page, key, make_cb, width=max(250, need), stack=need > 330)

    def _check_row(self, page, key, var, command=None, sub=False, badge=None):
        btn = None
        def make(h):
            nonlocal btn
            btn = ToggleSwitch(h, variable=var, command=command)
            btn.pack(side="left")
            lbl = tk.Label(h, text="On" if var.get() else "Off", bg=PANEL, fg=MUTED, font=FONT_SMALL, width=3, anchor="w", cursor="hand2")
            lbl.pack(side="left", padx=(8, 0))
            lbl.bind("<Button-1>", lambda _e: btn.invoke())
            def update_lbl(*_):
                lbl.config(text="On" if var.get() else "Off")
            var.trace_add("write", update_lbl)
            theme_mod.REGISTRY.register(lbl, bg="bg_card", fg="fg_muted")
        self._row(page, key, make, sub=sub, badge=badge)
        return btn

    def _slider_row(self, page, key, var, from_, to):
        def make(holder):
            lbl = ttk.Label(holder, text=f"{int(var.get())}%", style="Panel.TLabel", width=5)
            lbl.pack(side="right")
            def on_scroll(val):
                lbl.config(text=f"{int(float(val))}%")
            scale = ttk.Scale(holder, from_=from_, to=to, variable=var, command=on_scroll, length=120)
            scale.pack(side="right", padx=6)
        self._row(page, key, make, width=200)

    def _button_row(self, page, key, text, command, attr=None):
        def make(holder):
            button = ttk.Button(holder, text=text, command=command)
            button.pack(fill="both", expand=True)
            if attr:
                setattr(self, attr, button)
        self._row(page, key, make, height=34)

    def _page_game(self, page):
        def folder(holder):
            ttk.Button(holder, text="Browse…", command=self._browse).pack(side="right", padx=(6, 0))
            entry = ttk.Entry(holder, textvariable=self.game_var)
            entry.pack(side="left", fill="both", expand=True)
            entry.bind("<Map>", lambda _e: entry.xview_moveto(1))  # the folder name matters more than the drive
        self._row(page, "game_folder", folder, width=340)

        def image(holder):
            self.image_label = tk.Label(holder, bg=PANEL, fg=MUTED, font=("Segoe UI", 9), wraplength=330,
                                        justify="right", anchor="e")
            self.image_label.pack(side="right")
        self._row(page, "game_image", image, width=None)
        self.game_var.trace_add("write", lambda *_: self._refresh_image_label())

        def update_folder(holder):
            ttk.Button(holder, text="Clear", command=self._clear_update).pack(side="right", padx=(4, 0))
            ttk.Button(holder, text="Browse…", command=self._browse_update).pack(side="right", padx=(6, 0))
            entry = ttk.Entry(holder, textvariable=self.game_update_var)
            entry.pack(side="left", fill="both", expand=True)
            entry.bind("<Map>", lambda _e: entry.xview_moveto(1))
        self._row(page, "game_update", update_folder, width=340)
        self.game_update_var.trace_add("write", lambda *_: self._refresh_image_label())

        def dlc_folder(holder):
            ttk.Button(holder, text="Clear", command=self._clear_dlc).pack(side="right", padx=(4, 0))
            ttk.Button(holder, text="Browse…", command=self._browse_dlc).pack(side="right", padx=(6, 0))
            entry = ttk.Entry(holder, textvariable=self.dlc_var)
            entry.pack(side="left", fill="both", expand=True)
            entry.bind("<Map>", lambda _e: entry.xview_moveto(1))
        self._row(page, "dlc_folder", dlc_folder, width=340)

    def _page_display(self, page):
        def modes(holder):
            for label, key in DISPLAY_MODES:
                ttk.Radiobutton(holder, text=label, value=key, variable=self.mode_var, style="Seg.Toolbutton").pack(
                    side="left", fill="both", expand=True, padx=1)
        self._row(page, "display_mode", modes, width=340)
        self._combo_row(page, "gpu", self.gpu_var, [name for _, name, _ in SYSTEM_GPUS])
        self._combo_row(page, "resolution", self.res_var, [n for n, _ in RESOLUTIONS])
        self._combo_row(page, "fps", self.fps_var, [n for n, _ in FPS_LIMITS])
        self._combo_row(page, "upscale", self.up_var, [n for n, _ in UPSCALERS])
        self._combo_row(page, "aniso", self.aniso_var, [n for n, _ in ANISO])
        self._check_row(page, "vsync", self.vsync_var)
        self._check_row(page, "rcas", self.rcas_var)
        self._check_row(page, "dual_monitor_coop", self.dual_monitor_coop_var,
                        command=self._on_dual_monitor_coop_toggled, badge="EXPERIMENTAL")

    def _on_dual_monitor_coop_toggled(self):
        if not self.dual_monitor_coop_var.get():
            return
        is_id = self.cfg.get("language") == "id"
        title = "Co-op dual monitor (eksperimental)" if is_id else "Dual-monitor co-op (experimental)"
        msg = (
            "Co-op dual monitor adalah fitur eksperimental.\n\n"
            "Masalah yang diketahui:\n"
            "• Menu dan cutscene terlihat pipih/tertekan (tekan F8 untuk beralih mirror/split).\n"
            "• Banner layar penuh terpotong di batas pertemuan monitor.\n"
            "• Roda roulette terdistorsi.\n"
            "• Minimap terbelah dan tanda petunjuk hilang di layar kedua.\n"
            "• Beban GPU tinggi: merender pada 1920x2160 (2x piksel; disarankan VRAM 6 GB+).\n\n"
            "Membutuhkan dua monitor 1920x1080 berdampingan dalam mode jendela borderless 3840x1080.\n"
            "Laporkan masalah melalui tombol \"Laporkan masalah\" di menu Alat.\n\n"
            "Aktifkan co-op dual monitor dan atur ukuran jendela ke 3840x1080 borderless?"
            if is_id else
            "Dual-monitor co-op is an experimental feature.\n\n"
            "Known issues:\n"
            "• Menus and cutscenes look squashed (press F8 to toggle mirror/split).\n"
            "• Fullscreen banners are cut at the monitor seam.\n"
            "• Roulette wheel is distorted.\n"
            "• Minimap split and objective markers missing on second screen.\n"
            "• High GPU cost: renders at 1920x2160 (2x pixels; 6 GB+ VRAM recommended).\n\n"
            "Requires two side-by-side 1920x1080 monitors configured as a 3840x1080 borderless window.\n"
            "Report issues via \"Report a problem\" in Tools.\n\n"
            "Enable dual-monitor co-op and switch window to 3840x1080 borderless?"
        )
        if self.ask_yes_no(title, msg):
            self.mode_var.set("borderless")
            self.res_var.set(next((n for n, v in RESOLUTIONS if v == "3840x1080"), "3840 x 1080  (Dual 1080p)"))
            self.cfg["display_mode"] = "borderless"
            self.cfg["resolution"] = "3840x1080"
        else:
            self.dual_monitor_coop_var.set(False)

    def _page_controls(self, page):
        cur_th = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
        canvas = tk.Canvas(page, bg=cur_th["bg_main"], highlightthickness=0, bd=0)
        theme_mod.REGISTRY.register(canvas, bg="bg_main")
        self.controls_canvas = canvas
        scrollbar = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        content = tk.Frame(canvas, bg=cur_th["bg_main"])
        theme_mod.REGISTRY.register(content, bg="bg_main")
        content.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        cwin = canvas.create_window((0, 0), window=content, anchor="nw")

        def on_canvas_configure(e):
            canvas.itemconfig(cwin, width=e.width)

        canvas.bind("<Configure>", on_canvas_configure)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def _on_mousewheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")

        def _bind_mw(w):
            w.bind("<MouseWheel>", _on_mousewheel, add="+")
            for c in w.winfo_children():
                _bind_mw(c)

        self._group(content, "controller")

        is_id = self.cfg.get("language") == "id"

        # 1. Controller Detection & Live Status Card (per slot)
        def pad_detect(holder):
            status_card = tk.Frame(holder, bg=FIELD, highlightbackground=EDGE, highlightthickness=1, padx=10, pady=6)
            status_card.pack(fill="x", expand=True)
            refresh_txt = "Deteksi Ulang" if is_id else "Refresh"
            btn = ttk.Button(status_card, text=refresh_txt, command=self._refresh_gamepads)
            btn.pack(side="right", padx=(8, 0))
            slots_box = tk.Frame(status_card, bg=FIELD)
            slots_box.pack(side="left", fill="x", expand=True)
            self.pad_slot_labels = []
            for _ in range(2):
                lbl = tk.Label(slots_box, text="", bg=FIELD, fg=MUTED, font=("Segoe UI", 9),
                               justify="left", anchor="w")
                lbl.pack(fill="x", anchor="w", pady=1)
                self.pad_slot_labels.append(lbl)
            self._refresh_gamepads()

        self._row(content, "pad_detect", pad_detect, stack=True)

        # 2. Player 1 & Player 2 Control Assignment
        p1_opts = P1_CONTROLS_ID if is_id else P1_CONTROLS_EN
        p2_opts = P2_CONTROLS_ID if is_id else P2_CONTROLS_EN
        prompt_opts = PROMPT_LAYOUTS_ID if is_id else PROMPT_LAYOUTS_EN
        self._combo_row(content, "p1_control", self.p1_control_var, [n for n, _ in p1_opts])
        self._combo_row(content, "p2_control", self.p2_control_var, [n for n, _ in p2_opts])
        self._combo_row(content, "prompt_layout", self.prompt_layout_var, [n for n, _ in prompt_opts])

        # 3. Controller Mapping & Visual Layout Indicators
        def pad_status(holder):
            self.pad_label = tk.Label(holder, bg=PANEL, fg=MUTED, font=("Segoe UI", 9), wraplength=340,
                                      justify="right", anchor="e")
            self.pad_label.pack(side="right")

        self._row(content, "pad", pad_status, width=None)
        self._pad_text()

        def pad_actions(holder):
            ttk.Button(holder, text="Map All Buttons…", command=lambda: self.map_pad([])).pack(
                side="left", padx=2, fill="x", expand=True)
            ttk.Button(holder, text="Map Sticks Only…", command=lambda: self.map_pad(["--sticks"])).pack(
                side="left", padx=2, fill="x", expand=True)
            ttk.Button(holder, text="Reset Custom Mapping", command=self.reset_map).pack(
                side="left", padx=2, fill="x", expand=True)

        self._row(content, "pad_actions", pad_actions, width=380)

        # Interactive Visual Layout Guide Card
        card = tk.Frame(content, bg=FIELD, highlightbackground=EDGE, highlightthickness=1)
        card.pack(fill="x", padx=10, pady=(8, 6))

        top_bar = tk.Frame(card, bg=FIELD)
        top_bar.pack(fill="x", padx=10, pady=(6, 4))
        guide_title = "🎮 Layout Aksi Controller" if is_id else "🎮 Controller Layout & Action Guide"
        tk.Label(top_bar, text=guide_title, bg=FIELD, fg=GOLD, font=("Segoe UI Semibold", 9)).pack(side="left")

        btn_ps = tk.Button(top_bar, text="PlayStation", font=("Segoe UI", 8), bd=0, padx=8, pady=2, cursor="hand2")
        btn_xbox = tk.Button(top_bar, text="Xbox (XInput)", font=("Segoe UI", 8), bd=0, padx=8, pady=2, cursor="hand2")
        btn_ps.pack(side="right", padx=2)
        btn_xbox.pack(side="right", padx=2)

        diag_frame = tk.Frame(card, bg=FIELD)
        diag_frame.pack(fill="x", padx=10, pady=(2, 6))

        if is_id:
            xbox_data = [
                (("LS", "Gerak Karakter"), ("RS", "Putar Kamera")),
                (("D-Pad", "Perintah Sekutu"), ("X", "Serangan Biasa")),
                (("LB", "Tangkis / Evade"), ("Y", "Skill Spesial 1")),
                (("LT", "Sengoku Drive"), ("A", "Lompat / Konfirmasi")),
                (("Back", "Ejekan (Taunt)"), ("B", "Serangan Basara")),
                (("Start", "Menu Jeda / Pause"), ("RB / RT", "Skill 2 / Skill 3")),
            ]
            ps_data = [
                (("LS / L3", "Gerak Karakter"), ("RS / R3", "Putar Kamera")),
                (("D-Pad", "Perintah Sekutu"), ("Kotak (□)", "Serangan Biasa")),
                (("L1", "Tangkis / Evade"), ("Segitiga (△)", "Skill Spesial 1")),
                (("L2", "Sengoku Drive"), ("Silang (✕)", "Lompat / Konfirmasi")),
                (("Touchpad", "Ejekan (Taunt)"), ("Lingkaran (◯)", "Serangan Basara")),
                (("Options", "Menu Jeda / Pause"), ("R1 / R2", "Skill 2 / Skill 3")),
            ]
        else:
            xbox_data = [
                (("LS", "Move Character"), ("RS", "Camera Look")),
                (("D-Pad", "Ally Orders"), ("X", "Normal Attack")),
                (("LB", "Guard / Evade"), ("Y", "Special Skill 1")),
                (("LT", "Sengoku Drive"), ("A", "Jump / Confirm")),
                (("Back", "Taunt / Provoke"), ("B", "Basara Attack")),
                (("Start", "Pause Menu"), ("RB / RT", "Skill 2 / Skill 3")),
            ]
            ps_data = [
                (("LS / L3", "Move Character"), ("RS / R3", "Camera Look")),
                (("D-Pad", "Ally Orders"), ("Square (□)", "Normal Attack")),
                (("L1", "Guard / Evade"), ("Triangle (△)", "Special Skill 1")),
                (("L2", "Sengoku Drive"), ("Cross (✕)", "Jump / Confirm")),
                (("Touchpad", "Taunt / Provoke"), ("Circle (◯)", "Basara Attack")),
                (("Options", "Pause Menu"), ("R1 / R2", "Skill 2 / Skill 3")),
            ]

        rows_widgets = []
        for r in range(6):
            f_l = tk.Frame(diag_frame, bg=FIELD)
            f_l.grid(row=r, column=0, sticky="w", pady=1, padx=(0, 10))
            b_l = tk.Label(f_l, text="", bg="#25211c", fg=GOLD, font=("Segoe UI", 8, "bold"), width=12, anchor="center")
            b_l.pack(side="left")
            a_l = tk.Label(f_l, text="", bg=FIELD, fg=FG, font=("Segoe UI", 8))
            a_l.pack(side="left", padx=(4, 0))

            f_r = tk.Frame(diag_frame, bg=FIELD)
            f_r.grid(row=r, column=1, sticky="w", pady=1)
            b_r = tk.Label(f_r, text="", bg="#25211c", fg=GOLD, font=("Segoe UI", 8, "bold"), width=12, anchor="center")
            b_r.pack(side="left")
            a_r = tk.Label(f_r, text="", bg=FIELD, fg=FG, font=("Segoe UI", 8))
            a_r.pack(side="left", padx=(4, 0))

            rows_widgets.append(((b_l, a_l), (b_r, a_r)))

        def show_layout(mode):
            data = xbox_data if mode == "xbox" else ps_data
            for i, ((btn1, act1), (btn2, act2)) in enumerate(data):
                (b_l, a_l), (b_r, a_r) = rows_widgets[i]
                b_l.config(text=btn1)
                a_l.config(text=act1)
                b_r.config(text=btn2)
                a_r.config(text=act2)
            if mode == "xbox":
                btn_xbox.config(bg=GOLD, fg=BG, font=("Segoe UI", 8, "bold"))
                btn_ps.config(bg="#26211d", fg=MUTED, font=("Segoe UI", 8))
            else:
                btn_ps.config(bg=GOLD, fg=BG, font=("Segoe UI", 8, "bold"))
                btn_xbox.config(bg="#26211d", fg=MUTED, font=("Segoe UI", 8))

        btn_xbox.config(command=lambda: show_layout("xbox"))
        btn_ps.config(command=lambda: show_layout("ps"))
        show_layout("xbox")

        # 4. Keyboard & Mouse Controls Settings
        self._group(content, "kbm")
        self._button_row(content, "keymap", "Edit Custom Keymap…", self.open_keymap_ui)
        self._check_row(content, "mouse_camera", self.mouse_camera_var)
        self._slider_row(content, "mouse_sens", self.mouse_sens_var, 20, 300)
        self._check_row(content, "mouse_invert_x", self.mouse_invert_x_var)
        self._check_row(content, "mouse_invert_y", self.mouse_invert_y_var)

        _bind_mw(canvas)
        _bind_mw(content)

    def _page_mods(self, page):
        self._group(page, "translation")
        self._check_row(page, "english", self.english_var)
        self._button_row(page, "import_patch", "Import…", self.on_import_ps3_patch, "import_patch_btn")
        self._button_row(page, "rebuild_patch", "Rebuild", self.on_rebuild_patch, "rebuild_patch_btn")
        tk.Label(
            page,
            text=ENGLISH_PATCH_DISCLAIMER,
            bg=PANEL,
            fg=MUTED,
            font=("Segoe UI", 9),
            wraplength=480,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=13, pady=(4, 6))
        self._group(page, "cheats")
        self.cheat_checkboxes = {}
        is_running = self._is_game_running()
        for key in CHEAT_KEYS:
            cb = self._check_row(page, key, self.cheat_vars[key])
            if is_running and cb:
                cb.config(state="disabled")
            self.cheat_checkboxes[key] = cb

    def _page_tools(self, page):
        self._button_row(page, "open_log", "Open", self.open_log)
        self._button_row(page, "open_audio_log", "Open", self.open_audio_log)
        self._button_row(page, "open_saves", "Open", self.open_saves)
        self._button_row(page, "report_problem", "Report…", self.open_report_ui)
        self._check_row(page, "audio_log", self.audio_var, self._audio_toggled)
        self._check_row(page, "audio_wav", self.wav_var, self._wav_toggled, sub=True)
        self._group(page, "appearance")
        def themes(holder):
            for label, key in THEME_OPTIONS:
                ttk.Radiobutton(holder, text=label, value=key,
                                variable=self.theme_var, style="Seg.Toolbutton",
                                command=self._on_theme_changed).pack(
                    side="left", fill="both", expand=True, padx=1)
        self._row(page, "launcher_theme", themes, width=340)

    def _on_theme_changed(self):
        new_theme = self.theme_var.get()
        if new_theme not in ("yoshiteru", "hisahide"):
            return
        self.apply_theme(new_theme)

    def apply_theme(self, theme_name):
        if theme_name not in ("yoshiteru", "hisahide"):
            theme_name = "yoshiteru"
        self.cfg["launcher_theme"] = theme_name
        save_config(self.cfg)
        if hasattr(self, "theme_var") and self.theme_var.get() != theme_name:
            self.theme_var.set(theme_name)
        theme_mod.REGISTRY.apply_theme(theme_name, root=self, style=getattr(self, "style", None))
        self.show_page(self._current_page or "tools")
        self._update_button_hints()

    # ---- helpers ----
    def _browse(self):
        path = filedialog.askdirectory(initialdir=self.game_var.get() or str(ROOT), mustexist=True)
        if path:
            self.game_var.set(os.path.normpath(path))

    def _refresh_image_label(self):
        game = self.game_var.get().strip()
        update = self.game_update_var.get().strip() if hasattr(self, "game_update_var") else ""
        target = update if (update and (Path(update) / "eboot.bin").is_file()) else game
        if not target or not (Path(target) / "eboot.bin").is_file():
            text = "No eboot.bin in this folder."
        elif image_ready(target):
            text = "Game image ready."
        else:
            text = "The game image is made on the first start (about a minute); again if eboot.bin changes."
        self.image_label.config(text=text, fg=OK if text == "Game image ready." else MUTED)

    def _cleanup_update_view(self):
        if getattr(self, "update_view", None):
            try:
                game_update.remove_view(self.update_view)
            except Exception:
                pass
            self.update_view = None

    def _get_effective_game(self, game):
        update_dir = self.cfg.get("game_update", "").strip() if isinstance(self.cfg.get("game_update"), str) else ""
        if update_dir and game:
            update_path = Path(update_dir)
            if update_path.is_dir() and (update_path / "eboot.bin").is_file():
                self._cleanup_update_view()
                self.update_view = game_update.create_view(game, update_path, OUT)
                return self.update_view
        self._cleanup_update_view()
        return game

    def _browse_update(self):
        path = filedialog.askdirectory(initialdir=self.game_update_var.get() or self.game_var.get() or str(ROOT), mustexist=True)
        if not path:
            return
        p = Path(path).resolve()
        sfo = patches.find_sfo(p)
        if not sfo or not sfo.is_file():
            self.status.config(text="Error: missing sce_sys/param.sfo")
            return
        tid = patches.game_title_id(p)
        ver = patches.game_app_ver(p)
        if not tid:
            self.status.config(text="Error: missing TITLE_ID in update")
            return
        base_game = self.game_var.get().strip()
        if base_game and Path(base_game).is_dir():
            base_tid = patches.game_title_id(base_game)
            if base_tid and base_tid != tid:
                self.status.config(text=f"Error: title ID mismatch ({tid} vs {base_tid})")
                return
        if not (p / "eboot.bin").is_file():
            self.status.config(text="Error: missing eboot.bin in update folder")
            return
        self.game_update_var.set(os.path.normpath(str(p)))
        self._collect()
        self._cleanup_update_view()
        self._refresh_image_label()
        prefix = "" if ver and ver.lower().startswith("v") else "v"
        self.status.config(text=f"Update {prefix}{ver} found" if ver else "Update found")

    def _clear_update(self):
        self.game_update_var.set("")
        self._collect()
        self._cleanup_update_view()
        self._refresh_image_label()
        self.status.config(text="Game update cleared.")

    def _browse_dlc(self):
        path = filedialog.askdirectory(initialdir=self.dlc_var.get() or str(ROOT), mustexist=True)
        if not path:
            return
        p = Path(path).resolve()
        try:
            base_game = self.game_var.get().strip()
            tid = (patches.game_title_id(base_game) if base_game and Path(base_game).is_dir() else None) or "CUSA01159"
            addons = dlc.discover_addons(p, title_id=tid)
            if not addons:
                self.status.config(text=f"No add-ons found for {tid}")
            else:
                count = len(addons)
                self.status.config(text=f"{count} add-on{'s' if count != 1 else ''} found")
            self.dlc_var.set(os.path.normpath(str(p)))
            self._collect()
        except Exception as e:
            self.status.config(text=f"DLC error: {e}")

    def _is_game_running(self):
        return self.proc is not None and self.proc.poll() is None

    def _running_cheat_hint(self):
        is_id = self.cfg.get("language") == "id"
        return CHEAT_RUNNING_HINT_ID if is_id else CHEAT_RUNNING_HINT_EN

    def _update_cheats_state(self, running=None):
        if running is None:
            running = self._is_game_running()
        state = "disabled" if running else "normal"
        for cb in getattr(self, "cheat_checkboxes", {}).values():
            if cb:
                try:
                    cb.config(state=state)
                except Exception:
                    pass
        if getattr(self, "_current_page", None) == "mods":
            if running:
                self.hint.config(text=self._running_cheat_hint())
            else:
                self.hint.config(text=PAGE_HINT["mods"])
        if not running:
            ini = read_ini(self._ini())
            for key, var in self.cheat_vars.items():
                var.set(ini.get(key) == "1")

    def _clear_dlc(self):
        self.dlc_var.set("")
        self._collect()
        self.status.config(text="DLC folder cleared.")

    def _ini(self):
        if OLD_INI.exists() and not INI.exists():
            os.replace(OLD_INI, INI)  # settings made before the runtime was renamed
        return INI

    def _load_ini_into_ui(self):
        ini = read_ini(self._ini())
        mode = ini.get("display_mode", self.cfg["display_mode"])
        if mode in {k for _, k in DISPLAY_MODES}:
            self.mode_var.set(mode)
        if "vsync" in ini:
            self.vsync_var.set(ini["vsync"] == "1")
        if "rcas" in ini:
            self.rcas_var.set(ini["rcas"] == "1")
        res = ini.get("render_resolution", self.cfg["resolution"])
        self.res_var.set(next((n for n, v in RESOLUTIONS if v == res), RESOLUTIONS[0][0]))
        upscaler_val = ini.get("upscaler")
        fsr1_val = ini.get("fsr1")
        if upscaler_val == "fsr3":
            up = "fsr3"
        elif upscaler_val == "dlss":
            up = "dlss"
        elif fsr1_val == "1":
            up = "fsr1"
        elif upscaler_val is not None or fsr1_val is not None:
            up = "off"
        else:
            up = self.cfg.get("upscale", "off")
        self.up_var.set(next((n for n, v in UPSCALERS if v == up), UPSCALERS[0][0]))
        fps = int(self.cfg["fps_limit"])
        self.fps_var.set(next((n for n, v in FPS_LIMITS if v == fps), FPS_LIMITS[0][0]))
        an = int(ini["anisotropy"]) if ini.get("anisotropy", "").isdigit() else self.cfg["anisotropy"]
        self.aniso_var.set(next((n for n, v in ANISO if v == an), "Off"))
        for key, var in self.cheat_vars.items():  # the in-game menu writes these too
            var.set(ini.get(key) == "1")
        saved_gpu = self.cfg.get("gpu_index", -1)
        self.gpu_var.set(next((name for idx, name, _ in SYSTEM_GPUS if idx == saved_gpu), SYSTEM_GPUS[0][1]))

    def _audio_toggled(self):
        if not self.audio_var.get():
            self.wav_var.set(False)  # the capture belongs to the log

    def _wav_toggled(self):
        if not self.wav_var.get():
            return
        if messagebox.askyesno("WAV capture", WAV_WARNING, icon="warning", default="no", parent=self):
            self.audio_var.set(True)
        else:
            self.wav_var.set(False)

    def _check_wav_leftovers(self):
        files, total = wav_captures()
        if not files or total < 50 * 2**20:
            return
        if self.ask_yes_no("Audio captures", f"user\\audio_wav holds {format_size(total)} of audio captures "
                           f"({len(files)} files) from an earlier session.\n\nDelete them to free the space?",
                           default=False):
            for f in files:
                try:
                    f.unlink()
                except OSError:
                    pass

    def _pad_text(self):
        if hasattr(self, "pad_label"):
            is_id = self.cfg.get("language") == "id"
            if MAPPING.exists():
                txt = "Status: Pemetaan Kustom aktif (gamepad_mapping.txt)" if is_id else "Status: Custom mapping active (gamepad_mapping.txt)"
                self.pad_label.config(text=txt, fg=GOLD)
            else:
                txt = "Status: Default XInput / SDL Database aktif" if is_id else "Status: Default XInput / SDL Database active"
                self.pad_label.config(text=txt, fg=MUTED)

    def _refresh_gamepads(self):
        pads = detect_connected_gamepads()
        is_id = self.cfg.get("language") == "id"
        not_detected = (
            "(Belum terhubung)"
            if is_id
            else "(Not connected)"
        )
        if hasattr(self, "pad_slot_labels"):
            for idx, lbl in enumerate(self.pad_slot_labels):
                if idx < len(pads):
                    lbl.config(text=f"🎮 Gamepad {idx + 1}: {pads[idx]}", fg=GOLD)
                else:
                    lbl.config(text=f"🎮 Gamepad {idx + 1}: {not_detected}", fg=MUTED)

    def _collect(self):
        selected_gpu_name = self.gpu_var.get()
        selected_gpu_idx = next((idx for idx, name, _ in SYSTEM_GPUS if name == selected_gpu_name), -1)
        p1_str = self.p1_control_var.get() if hasattr(self, "p1_control_var") else "pad1"
        p2_str = self.p2_control_var.get() if hasattr(self, "p2_control_var") else "none"
        prompt_str = self.prompt_layout_var.get() if hasattr(self, "prompt_layout_var") else "auto"
        p1_val = P1_CONTROL_MAP.get(p1_str, "pad1")
        p2_val = P2_CONTROL_MAP.get(p2_str, "none")
        prompt_val = PROMPT_LAYOUT_MAP.get(prompt_str, "auto")
        coop_enabled = self.dual_monitor_coop_var.get()
        if coop_enabled:
            # Force 3840x1080 borderless window for dual-monitor co-op
            self.mode_var.set("borderless")
            self.res_var.set(next((n for n, v in RESOLUTIONS if v == "3840x1080"), "3840 x 1080  (Dual 1080p)"))
        self.cfg.update(
            game=self.game_var.get().strip(),
            game_update=self.game_update_var.get().strip() if hasattr(self, "game_update_var") else "",
            dlc_folder=self.dlc_var.get().strip() if hasattr(self, "dlc_var") else "",
            display_mode="borderless" if coop_enabled else self.mode_var.get(),
            vsync=self.vsync_var.get(),
            rcas=self.rcas_var.get(),
            dual_monitor_coop=coop_enabled,
            fps_limit=dict(FPS_LIMITS)[self.fps_var.get()],
            resolution="3840x1080" if coop_enabled else dict(RESOLUTIONS)[self.res_var.get()],
            upscale=dict(UPSCALERS).get(self.up_var.get(), "off"),
            anisotropy=dict(ANISO)[self.aniso_var.get()], audio_log=self.audio_var.get(),
            audio_wav=self.audio_var.get() and self.wav_var.get(),
            gpu_index=selected_gpu_idx,
            english_patch=self.english_var.get(),
            mouse_camera=self.mouse_camera_var.get(),
            mouse_sens=int(self.mouse_sens_var.get()),
            mouse_invert_x=self.mouse_invert_x_var.get(),
            mouse_invert_y=self.mouse_invert_y_var.get(),
            p1_control=p1_val,
            p2_control=p2_val,
            prompt_layout=prompt_val)
        save_config(self.cfg)

        up_val = self.cfg.get("upscale", "off")
        if up_val == "fsr1":
            fsr1_val, upscaler_val = 1, "off"
        elif up_val == "fsr3":
            fsr1_val, upscaler_val = 0, "fsr3"
        elif up_val == "dlss":
            fsr1_val, upscaler_val = 0, "dlss"
        else:
            fsr1_val, upscaler_val = 0, "off"

        write_ini(self._ini(), {
            "display_mode": self.cfg["display_mode"], "vsync": int(self.cfg["vsync"]),
            "fps_limit": self.cfg["fps_limit"], "rcas": int(self.cfg["rcas"]),
            "anisotropy": self.cfg["anisotropy"], "render_resolution": self.cfg["resolution"],
            "fsr1": fsr1_val,
            "upscaler": upscaler_val,
            "gpu_id": self.cfg.get("gpu_index", -1),
            **{key: int(var.get()) for key, var in self.cheat_vars.items()}})

    def _env(self):
        env = os.environ.copy()
        env["PATH"] = str(BIN) + os.pathsep + env.get("PATH", "")
        env["SPARTAN_GPU_USER_DIR"] = str(USER)
        env["SPARTAN_CONFIG"] = str(self._ini())
        env["SPARTAN_WINDOW_TITLE"] = "Sengoku Basara 4 Sumeragi - Basara 4 PC"
        gpu_idx = self.cfg.get("gpu_index", -1)
        if gpu_idx != -1:
            env["SPARTAN_GPU_ID"] = str(gpu_idx)
        else:
            # Auto: If discrete GPU exists, prioritize it automatically
            disc_idx = next((idx for idx, _, is_disc in SYSTEM_GPUS if is_disc and idx >= 0), None)
            if disc_idx is not None:
                env["SPARTAN_GPU_ID"] = str(disc_idx)
            else:
                env.pop("SPARTAN_GPU_ID", None)
        if self.cfg.get("dual_monitor_coop", False):
            env["SPARTAN_INTERNAL_HEIGHT"] = "2160"
            env["SPARTAN_INTERNAL_WIDTH"] = "1920"
            # 1920x2160 doubles render targets; provide 6 GiB direct memory pool (no low-memory cap)
            env["SPARTAN_DMEM_MB"] = "6144"
        else:
            avail_mb = check_commit_limit_mb()
            if avail_mb is not None and avail_mb < 3200:
                env["SPARTAN_DMEM_MB"] = "2048"
            elif avail_mb is not None and avail_mb < 4608:
                env["SPARTAN_DMEM_MB"] = "2560"
        if WINDOW_ICON.exists():
            env["SPARTAN_WINDOW_ICON"] = str(WINDOW_ICON)
        if MAPPING.exists():
            env["SDL_GAMECONTROLLERCONFIG_FILE"] = str(MAPPING)
        p1_ctrl = self.cfg.get("p1_control", "pad1")
        p2_ctrl = self.cfg.get("p2_control", "none")
        env["SPARTAN_PAD_P1"] = p1_ctrl
        env["SPARTAN_PAD_P2"] = p2_ctrl
        if p1_ctrl == "kbm" and p2_ctrl == "pad1":
            env["SPARTAN_COOP_PAD_TO_P2"] = "1"
        else:
            env.pop("SPARTAN_COOP_PAD_TO_P2", None)
        if self.cfg.get("audio_log"):  # one timestamped line per audio event, for bug reports
            env["SPARTAN_AUDIO_DEBUG"] = str(AUDIO_LOG)
        if self.cfg.get("audio_log") and self.cfg.get("audio_wav"):  # needs about 70 MB per minute
            env["SPARTAN_AUDIO_WAV_DIR"] = str(AUDIO_WAV)
        if self.cfg["fps_limit"] != 60:  # uncapped: 480 Hz vblank, the present thread paces to the limit
            env["SPARTAN_VBLANK_HZ"] = "0"
            env["SPARTAN_FPS_LIMIT"] = str(self.cfg["fps_limit"])

        # Keyboard & Mouse Control Mapping
        user_keymap = dict(DEFAULT_PC_KEYMAP)
        user_keymap.update(self.cfg.get("keymap", {}))
        # Format spec: button=name,button=name,...
        spec_parts = [f"{btn}={src}" for btn, src in user_keymap.items() if src]
        if spec_parts:
            env["SPARTAN_KEY_MAP"] = ",".join(spec_parts)

        if self.cfg.get("mouse_camera", True):
            env["SPARTAN_MOUSE_LOCK"] = "1"
            env["SPARTAN_MOUSE_AIM_STYLE"] = "0"  # 0: relative / free camera rotation
            sens = int(self.cfg.get("mouse_sens", 100))
            env["SPARTAN_MOUSE_AIM_SENSITIVITY"] = str(sens)
            if self.cfg.get("mouse_invert_x", False):
                env["SPARTAN_MOUSE_INVERT_X"] = "1"
            if self.cfg.get("mouse_invert_y", False):
                env["SPARTAN_MOUSE_INVERT_Y"] = "1"
        else:
            env["SPARTAN_MOUSE_LOCK"] = "0"

        return env

    # ---- starting the game ----
    def on_play(self):
        if self.busy or self.proc:
            return
        self.user_stopped = False
        self._collect()
        game = Path(self.cfg["game"]) if self.cfg["game"] else None
        exe = CORE
        if not game or not (game / "eboot.bin").is_file():
            self._deiconify()
            messagebox.showerror("Cannot start", "Choose the game folder (the one with eboot.bin).")
            return
        if not exe.is_file():
            self._deiconify()
            messagebox.showerror("Cannot start", f"Runtime not found: {exe}")
            return
        avail_mb = check_commit_limit_mb()
        if avail_mb is not None and avail_mb < 2560:
            if not self.ask_yes_no(
                "Virtual Memory Sangat Rendah",
                f"Sisa alokasi memori virtual Windows Anda hanya ~{avail_mb} MB.\n"
                "Game membutuhkan setidaknya ~3584 MB (3.5 GB) virtual memory.\n\n"
                "Jika game crash dengan Error 1455, pastikan Virtual Memory (Paging File) aktif di Windows.\n\n"
                "Tetap jalankan game?"):
                return
        self.busy = True
        self.play.config(state="disabled")
        self.pending = None
        threading.Thread(target=self._prepare_then_launch, args=(game, exe), daemon=True).start()
        self.after(200, self._wait_prepare)

    def on_import_ps3_patch(self):
        if self.busy or self.proc:
            return
        game = Path(self.cfg["game"]) if self.cfg.get("game") else None
        if not game or not (game / "eboot.bin").is_file():
            messagebox.showerror("Cannot import patch", "Choose the game folder (the one with eboot.bin) first.")
            return

        initial_dir = self.cfg.get("ps3_patch_source") or str(ROOT / "mods")
        src_dir = filedialog.askdirectory(title="Select the PS3 (BLJM61248) English patch folder", initialdir=initial_dir)
        if not src_dir:
            return

        self.cfg["ps3_patch_source"] = src_dir
        save_config(self.cfg)
        self._run_ps3_repatch(Path(src_dir), game)

    def _run_ps3_repatch(self, src_path: Path, game: Path):
        self.busy = True
        self.play.config(state="disabled")
        if hasattr(self, "import_patch_btn"):
            self.import_patch_btn.config(state="disabled")
        if hasattr(self, "rebuild_patch_btn"):
            self.rebuild_patch_btn.config(state="disabled")
        self.status.config(text="Importing PS3 English patch (GMD + TEX)…")

        def _worker():
            err = None
            res = None
            view = None
            try:
                update_dir = self.cfg.get("game_update", "").strip() if isinstance(self.cfg.get("game_update"), str) else ""
                effective_game = game
                if update_dir:
                    update_path = Path(update_dir)
                    if update_path.is_dir() and (update_path / "eboot.bin").is_file():
                        self.after(0, lambda: self.status.config(text="Applying game update…"))
                        view = game_update.create_view(game, update_path, OUT)
                        effective_game = view

                self.after(0, lambda: self.status.config(text="Importing PS3 English patch (GMD + TEX)…"))
                def _prog(cur, tot, msg):
                    self.after(0, lambda c=cur, t=tot, m=msg: self.status.config(
                        text=f"Importing PS3 patch… {c}/{t} ({m[:30]})"
                    ))
                res = basara4_repatch.repatch(
                    src_path, effective_game, PATCH_DIR, progress=_prog
                )
                try:
                    basara4_gmd_fix.repair_layer_in_place(PATCH_DIR, Path(game))
                except Exception:
                    pass
                if OVERLAY_DIR.exists():
                    try:
                        basara4_overlay._safe_remove_tree(OVERLAY_DIR)
                    except Exception:
                        pass
            except BaseException as e:
                err = str(e)
            finally:
                if view:
                    try:
                        game_update.remove_view(view)
                    except Exception:
                        pass

            def _done():
                self.busy = False
                self.play.config(state="normal")
                if hasattr(self, "import_patch_btn"):
                    self.import_patch_btn.config(state="normal")
                if hasattr(self, "rebuild_patch_btn"):
                    self.rebuild_patch_btn.config(state="normal")
                if err:
                    self.status.config(text=f"PS3 patch import failed: {err}")
                    messagebox.showerror("PS3 Patch Import Failed", err, parent=self)
                else:
                    self.status.config(text="PS3 English patch imported successfully.")
                    s = res["stats"] if res else {}
                    v = res["verification"] if res else {}
                    summary = (
                        f"PS3 English patch imported successfully!\n\n"
                        f"Verification: {v.get('total_matched', 0)} files matched\n"
                        f"Archives patched: {s.get('arcs_written', 0)}\n"
                        f"GMD strings replaced: {s.get('gmd_strings_replaced', 0)}\n"
                        f"Textures translated: {s.get('textures_translated', 0)}\n"
                        f"Textures kept (native): {s.get('textures_kept', 0)}\n"
                        f"Elapsed: {s.get('elapsed_seconds', 0)}s\n"
                        f"Output location: {PATCH_DIR}\n\n"
                        f"{ENGLISH_PATCH_DISCLAIMER}"
                    )
                    messagebox.showinfo("PS3 Patch Import Complete", summary, parent=self)

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def on_rebuild_patch(self):
        if self.busy or self.proc:
            return
        game = Path(self.cfg["game"]) if self.cfg.get("game") else None
        if not game or not (game / "eboot.bin").is_file():
            messagebox.showerror("Cannot build patch", "Choose the game folder (the one with eboot.bin) first.")
            return

        ps3_src = self.cfg.get("ps3_patch_source")
        if ps3_src and Path(ps3_src).exists():
            self._run_ps3_repatch(Path(ps3_src), game)
            return

        if not TRANSLATION_DB.is_file():
            messagebox.showerror(
                "Cannot build patch",
                'No English patch yet: click "Import PS3 English Patch…" and select your PS3 (BLJM61248) English patch folder.',
                parent=self,
            )
            return
        self.busy = True
        self.play.config(state="disabled")
        if hasattr(self, "import_patch_btn"):
            self.import_patch_btn.config(state="disabled")
        if hasattr(self, "rebuild_patch_btn"):
            self.rebuild_patch_btn.config(state="disabled")
        self.status.config(text="Building English patch…")

        def _worker():
            err = None
            stats = None
            view = None
            try:
                update_dir = self.cfg.get("game_update", "").strip() if isinstance(self.cfg.get("game_update"), str) else ""
                effective_game = game
                if update_dir:
                    update_path = Path(update_dir)
                    if update_path.is_dir() and (update_path / "eboot.bin").is_file():
                        self.after(0, lambda: self.status.config(text="Applying game update…"))
                        view = game_update.create_view(game, update_path, OUT)
                        effective_game = view

                self.after(0, lambda: self.status.config(text="Building English patch…"))
                def _prog(cur, tot, msg):
                    self.after(0, lambda c=cur, t=tot: self.status.config(text=f"Building English patch… {c + 1}/{tot}"))
                stats = basara4_translation.build_patch(
                    effective_game, TRANSLATION_DB, PATCH_DIR, progress=_prog
                )
                try:
                    basara4_gmd_fix.repair_layer_in_place(PATCH_DIR, Path(game))
                except Exception:
                    pass
                if OVERLAY_DIR.exists():
                    try:
                        basara4_overlay._safe_remove_tree(OVERLAY_DIR)
                    except Exception:
                        pass
            except BaseException as e:
                err = str(e)
            finally:
                if view:
                    try:
                        game_update.remove_view(view)
                    except Exception:
                        pass

            def _done():
                self.busy = False
                self.play.config(state="normal")
                if hasattr(self, "import_patch_btn"):
                    self.import_patch_btn.config(state="normal")
                if hasattr(self, "rebuild_patch_btn"):
                    self.rebuild_patch_btn.config(state="normal")
                if err:
                    self.status.config(text=f"English patch build failed: {err}")
                    messagebox.showerror("English Patch Build Failed", err, parent=self)
                else:
                    self.status.config(text="English patch built successfully.")
                    s = stats.get("stats", {}) if stats else {}
                    summary = (
                        f"English translation patch built successfully!\n\n"
                        f"Archives patched: {s.get('arcs_written', 0)} / {s.get('arcs_found', 0)}\n"
                        f"GMD files modified: {s.get('gmds_modified', 0)}\n"
                        f"Strings replaced: {s.get('strings_replaced', 0)}\n"
                        f"Output location: {PATCH_DIR}\n\n"
                        f"{ENGLISH_PATCH_DISCLAIMER}"
                    )
                    messagebox.showinfo("English Patch Complete", summary, parent=self)

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _progress(self, text):
        self.pending_text = text

    def _prepare_then_launch(self, game, exe):
        self.pending_text = "Starting…"
        error = None
        update_dir = self.cfg.get("game_update", "").strip() if isinstance(self.cfg.get("game_update"), str) else ""
        effective_game = game
        if update_dir:
            update_path = Path(update_dir)
            if not update_path.is_dir() or not (update_path / "eboot.bin").is_file():
                self.pending = (f"Invalid update folder: {update_dir}", game, exe, [], "", game)
                return
            try:
                self._progress("Applying game update…")
                if hasattr(self, "_cleanup_update_view"):
                    self._cleanup_update_view()
                elif getattr(self, "update_view", None):
                    try:
                        game_update.remove_view(self.update_view)
                    except Exception:
                        pass
                    self.update_view = None
                view = game_update.create_view(game, update_path, OUT)
                if hasattr(self, "update_view"):
                    self.update_view = view
                effective_game = view
            except Exception as e:
                self.pending = (f"Failed to create update view: {e}", game, exe, [], "", game)
                return
        else:
            if hasattr(self, "_cleanup_update_view"):
                self._cleanup_update_view()
            elif getattr(self, "update_view", None):
                try:
                    game_update.remove_view(self.update_view)
                except Exception:
                    pass
                self.update_view = None
            effective_game = game

        if not image_ready(effective_game):
            error = prepare_image(effective_game, self._progress)
        patch_args, notice = [], ""
        fps_unlimited = self.cfg.get("fps_limit", 60) != 60
        dual_monitor = self.cfg.get("dual_monitor_coop", False)
        if not error and (fps_unlimited or dual_monitor):
            try:
                writes, notes = basara4_patches.build(
                    OUT / "eboot.elf", OUT / "patches.bin", fps_unlimited, tall_canvas_coop=dual_monitor
                )
            except OSError:
                writes = []
                notes = []
            if writes:
                patch_args = ["--patches", str(OUT / "patches.bin")]
            if fps_unlimited and any(n.startswith("unlimited fps skipped") for n in notes):
                self.cfg["fps_limit"] = 60
                notice = "Frame limiter not found in this eboot.bin: staying at 60.  "
            if dual_monitor and any(n.startswith("tall canvas co-op skipped") for n in notes):
                notice += "Tall canvas co-op patch not found in this eboot.bin: skipped.  "

        app0 = effective_game
        active_patches: list[Path] = []

        if not error:
            try:
                gmd_fixes = basara4_gmd_fix.ensure_gmd_header_fix(
                    Path(game), Path(effective_game), GMD_FIX_DIR
                )
                if gmd_fixes or any(GMD_FIX_DIR.glob("**/*.arc")):
                    active_patches.append(GMD_FIX_DIR)
            except Exception as e:
                print(f"Warning: could not prepare GMD header fix: {e}")

        if not error and self.cfg.get("english_patch"):
            manifest_file = PATCH_DIR / "manifest.json"
            is_ps3_import = False
            if manifest_file.is_file():
                try:
                    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
                    is_ps3_import = (manifest_data.get("mode") == "ps3_import")
                except (OSError, ValueError):
                    pass

            if is_ps3_import:
                active_patches.append(PATCH_DIR)
                if basara4_repatch.patch_format(PATCH_DIR) < basara4_repatch.PATCH_FORMAT:
                    notice += ("English patch was built by an older version (texture colour noise): "
                               "click Rebuild Translation Patch in Mods.  ")
            elif TRANSLATION_DB.is_file():
                try:
                    if patch_needs_rebuild(effective_game, TRANSLATION_DB, PATCH_DIR):
                        def _prog(cur, tot, msg):
                            self._progress(f"Building English patch… {cur + 1}/{tot}")
                        basara4_translation.build_patch(
                            effective_game, TRANSLATION_DB, PATCH_DIR, progress=_prog
                        )
                    active_patches.append(PATCH_DIR)
                except Exception as e:
                    error = f"Failed to build English patch: {e}"
            else:
                error = 'No English patch yet: click "Import PS3 English Patch…" and select your PS3 (BLJM61248) English patch folder.'

            if not error and PATCH_DIR in active_patches and PATCH_DIR.is_dir():
                try:
                    basara4_gmd_fix.repair_layer_in_place(PATCH_DIR, Path(game))
                except Exception as e:
                    print(f"Warning: could not repair English patch GMD headers: {e}")

        prompt_setting = self.cfg.get("prompt_layout", "auto")
        p1_ctrl = self.cfg.get("p1_control", "pad1")
        wants_kbm = (prompt_setting == "kbm") or (prompt_setting == "auto" and p1_ctrl == "kbm")
        wants_xbox = (prompt_setting == "xbox") or (prompt_setting == "auto" and p1_ctrl in ("pad1", "pad2"))

        if not error and wants_kbm:
            try:
                basara4_prompts.ensure_kbm_prompts(Path(effective_game), KBM_PROMPT_DIR, list(active_patches))
                basara4_gmd_fix.repair_layer_in_place(KBM_PROMPT_DIR, Path(game))
                active_patches.append(KBM_PROMPT_DIR)
            except Exception as e:
                print(f"Warning: could not prepare KBM button prompts: {e}")
        elif not error and wants_xbox:
            try:
                basara4_prompts.ensure_xbox_prompts(Path(effective_game), XBOX_PROMPT_DIR, list(active_patches))
                basara4_gmd_fix.repair_layer_in_place(XBOX_PROMPT_DIR, Path(game))
                active_patches.append(XBOX_PROMPT_DIR)
            except Exception as e:
                print(f"Warning: could not prepare Xbox button prompts: {e}")

        if not error and active_patches:
            try:
                app0 = basara4_overlay.build_overlay(effective_game, active_patches, OVERLAY_DIR)
            except Exception as e:
                error = f"Failed to build game overlay: {e}"
        else:
            app0 = effective_game

        addons_args = []
        dlc_dir = self.cfg.get("dlc_folder", "").strip() if isinstance(self.cfg.get("dlc_folder"), str) else ""
        if not error and dlc_dir:
            dlc_path = Path(dlc_dir)
            if not dlc_path.is_dir():
                error = f"DLC folder does not exist: {dlc_dir}"
            else:
                self._progress("Generating DLC manifest…")
                dlc_script = [sys.executable, "--run-script", "dlc.py"] if FROZEN else [sys.executable, str(SCRIPTS / "dlc.py")]
                res = subprocess.run(
                    dlc_script + [str(dlc_path), "--out", str(OUT)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    creationflags=NO_WINDOW
                )
                addons_bin = OUT / "addons.bin"
                if res.returncode == 0 and addons_bin.is_file():
                    addons_args = ["--addons", str(addons_bin)]
                else:
                    error = f"Failed to generate DLC manifest: {res.stdout.decode('utf-8', errors='replace').strip()}"

        self.pending = (error, game, exe, addons_args + patch_args, notice, app0)

    def _wait_prepare(self):
        if self.pending is None:
            self.status.config(text=getattr(self, "pending_text", "Starting…"))
            self.after(200, self._wait_prepare)
            return
        error, game, exe, patch_args, notice, app0 = self.pending
        self.busy = False
        if error:
            self.play.config(state="normal")
            self._deiconify()
            self.status.config(text=error)
            messagebox.showerror("Cannot prepare the game", error)
            return
        if self.cfg["fps_limit"] == 60:
            self.fps_var.set(FPS_LIMITS[0][0])
        USER.mkdir(parents=True, exist_ok=True)
        self._make_window_icon(game)
        if self.cfg.get("audio_log") and AUDIO_LOG.exists():  # keep the previous run's log
            try:
                os.replace(AUDIO_LOG, AUDIO_LOG.with_name("audio_debug.previous.log"))
            except OSError:
                pass
        if self.cfg.get("audio_log") and self.cfg.get("audio_wav"):  # only this run's captures stay
            AUDIO_WAV.mkdir(parents=True, exist_ok=True)
            for old in AUDIO_WAV.glob("*.wav"):
                try:
                    old.unlink()
                except OSError:
                    pass
        extra_args = []
        isa_table = OUT / "isa-rewrite.bin"
        if isa_table.is_file():
            extra_args = ["--isa-rewrite", str(isa_table)]

        crash_dir = USER / "crash"
        try:
            self._pre_launch_dumps = set(crash_dir.iterdir()) if crash_dir.is_dir() else set()
        except Exception:
            self._pre_launch_dumps = set()

        log = open(LOG, "wb")
        self.proc = subprocess.Popen(
            [str(exe), str(OUT / "boot-linked.bin"), "--content-profile", str(OUT / "content.bin"),
             "--app0", str(app0), "--user", str(USER), "--no-game-hooks", "--cheats"] + extra_args + patch_args,
            env=self._env(), cwd=str(USER), stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        if self.cfg.get("audio_wav"):  # a one-session option: the next start has it off again
            self.cfg["audio_wav"] = False
            save_config(self.cfg)
            self.wav_var.set(False)
        self.stop.config(state="normal")
        self.status.config(text=notice + ("Running, writing user\\audio_debug.log…" if self.cfg.get("audio_log")
                                          else "Running…  (Insert opens the in-game menu)"))
        self._refresh_image_label()
        self._update_cheats_state(running=True)

    def _make_window_icon(self, game):
        if Image is None or WINDOW_ICON.exists():
            return
        try:
            Image.open(Path(game) / "sce_sys" / "icon0.png").convert("RGBA").resize((128, 128)).save(
                WINDOW_ICON, format="BMP")
        except OSError:
            pass

    def show_credits(self):
        notice = ROOT / "NOTICE.md"
        try:
            text = notice.read_text(encoding="utf-8")
        except OSError:
            text = "Credits are in NOTICE.md."
        win = tk.Toplevel(self)
        win.title(f"{BRAND} ({FORK} Fork) \u00b7 Original port by {AUTHOR} - Credits")
        win.configure(bg=BG)
        win.geometry("640x460")
        box = tk.Text(win, bg=PANEL, fg=FG, wrap="word", relief="flat", padx=14, pady=12, font=("Segoe UI", 10))
        box.insert("1.0", text)
        box.config(state="disabled")
        box.pack(fill="both", expand=True, padx=10, pady=10)

    # ---- auto update ----
    def _check_update_thread(self):
        info = check_latest_release()
        if info:
            self.update_info = info
            self.after(0, self._show_update_available)

    def _show_update_available(self):
        if not self.update_info or getattr(self, "_update_btn_shown", False):
            return
        self._update_btn_shown = True
        tag = self.update_info["tag"]
        self.version_label.config(text=f"v{VERSION}  (Update: {tag})", fg=GOLD)
        self.update_btn = tk.Button(
            self.mark_frame,
            text=f"Update ke {tag}",
            bg=GOLD,
            fg=BG,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            activebackground="#dbb458",
            activeforeground=BG,
            cursor="hand2",
            command=self.prompt_update,
        )
        self.update_btn.pack(before=self.check_btn, fill="x", pady=(0, 6), ipady=3)

    def check_update_manual(self):
        self.status.config(text="Memeriksa pembaruan...")

        def run():
            info = check_latest_release()
            if info:
                self.update_info = info
                self.after(0, lambda: (
                    self.status.config(text="Ready"),
                    self._show_update_available(),
                    self.prompt_update()
                ))
            else:
                self.after(0, lambda: (
                    self.status.config(text="Ready"),
                    messagebox.showinfo("Update", f"Anda sudah menggunakan versi terbaru (v{VERSION}).")
                ))

        threading.Thread(target=run, daemon=True).start()

    def open_report_ui(self):
        ReportProblemDialog(self)

    def prompt_update(self):
        if not self.update_info:
            return
        tag = self.update_info["tag"]
        size_mb = self.update_info["size"] / (1024 * 1024)
        if self.ask_yes_no(
            "Update Tersedia",
            f"Versi baru {tag} tersedia di GitHub!\nUkuran unduhan: ~{size_mb:.1f} MB.\n\n"
            "Launcher akan mengunduh dan menerapkan update secara otomatis.\n"
            "Data game (folder game\\) dan save data Anda (folder user\\) TIDAK akan terhapus.\n\n"
            "Unduh dan pasang update sekarang?"
        ):
            self._download_and_apply_update(self.update_info)

    def _download_and_apply_update(self, info):
        win = tk.Toplevel(self)
        win.title("Basara 4 PC - Updater")
        win.configure(bg=BG)
        win.geometry("440x180")
        win.resizable(False, False)
        win.grab_set()

        tk.Label(win, text=f"Mengunduh Pembaruan {info['tag']}...", bg=BG, fg=GOLD, font=("Segoe UI", 11, "bold")).pack(pady=(18, 8))
        status_lbl = tk.Label(win, text="Menghubungkan ke GitHub...", bg=BG, fg=FG, font=("Segoe UI", 9))
        status_lbl.pack(pady=(0, 8))

        prog = ttk.Progressbar(win, orient="horizontal", length=360, mode="determinate")
        prog.pack(pady=6)

        def worker():
            updates_dir = USER / "updates"
            updates_dir.mkdir(parents=True, exist_ok=True)
            zip_path = updates_dir / "update.zip"

            try:
                req = urllib.request.Request(info["url"], headers={"User-Agent": "Basara4-PC-Launcher"})
                ctx = ssl.create_default_context()
                with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
                    total = int(resp.headers.get("Content-Length", info["size"] or 1))
                    downloaded = 0
                    chunk_size = 64 * 1024
                    with open(zip_path, "wb") as f:
                        while True:
                            chunk = resp.read(chunk_size)
                            if not chunk:
                                break
                            f.write(chunk)
                            downloaded += len(chunk)
                            percent = int((downloaded / total) * 100) if total else 0
                            cur_mb = downloaded / (1024 * 1024)
                            tot_mb = total / (1024 * 1024)
                            win.after(0, lambda p=percent, c=cur_mb, t=tot_mb: (
                                prog.configure(value=p),
                                status_lbl.configure(text=f"Mengunduh: {c:.1f} MB / {t:.1f} MB ({p}%)")
                            ))

                win.after(0, lambda: self._apply_update_and_restart(win))
            except Exception as e:
                win.after(0, lambda err=e: (
                    win.destroy(),
                    messagebox.showerror("Gagal Mengunduh", f"Pembaruan gagal diunduh:\n{err}")
                ))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_update_and_restart(self, win):
        win.destroy()
        updater_cmd = USER / "updater.cmd"
        cmd_content = (
            "@echo off\r\n"
            "setlocal enabledelayedexpansion\r\n"
            "title Basara 4 PC - Updater\r\n"
            "cd /d \"%~dp0\"\r\n"
            "echo Menunggu launcher menutup...\r\n"
            "timeout /t 2 /nobreak >nul\r\n"
            "set \"ZIP=%~dp0updates\\update.zip\"\r\n"
            "set \"EXTRACT=%~dp0updates\\extract\"\r\n"
            "set \"DEST=%~dp0..\"\r\n"
            "if not exist \"!ZIP!\" exit /b 1\r\n"
            "echo Mengekstrak pembaruan...\r\n"
            "if exist \"!EXTRACT!\" rmdir /s /q \"!EXTRACT!\"\r\n"
            "mkdir \"!EXTRACT!\"\r\n"
            "tar -xf \"!ZIP!\" -C \"!EXTRACT!\" 2>nul\r\n"
            "if errorlevel 1 (\r\n"
            "    powershell.exe -NoProfile -Command \"Expand-Archive -Path '!ZIP!' -DestinationPath '!EXTRACT!' -Force\"\r\n"
            ")\r\n"
            "set \"SRC=!EXTRACT!\"\r\n"
            "if not exist \"!EXTRACT!\\Sengoku Basara 4.exe\" (\r\n"
            "    for /d %%D in (\"!EXTRACT!\\*\") do (\r\n"
            "        if exist \"%%~fD\\Sengoku Basara 4.exe\" set \"SRC=%%~fD\"\r\n"
            "    )\r\n"
            ")\r\n"
            "echo Menerapkan file baru...\r\n"
            "if exist \"!SRC!\\_internal\" xcopy /e /y /i \"!SRC!\\_internal\" \"!DEST!\\_internal\" >nul\r\n"
            "if exist \"!SRC!\\bin\" xcopy /e /y /i \"!SRC!\\bin\" \"!DEST!\\bin\" >nul\r\n"
            "if exist \"!SRC!\\scripts\" xcopy /e /y /i \"!SRC!\\scripts\" \"!DEST!\\scripts\" >nul\r\n"
            "if exist \"!SRC!\\launcher\" xcopy /e /y /i \"!SRC!\\launcher\" \"!DEST!\\launcher\" >nul\r\n"
            "if exist \"!SRC!\\Sengoku Basara 4.exe\" copy /y \"!SRC!\\Sengoku Basara 4.exe\" \"!DEST!\\\" >nul\r\n"
            "if exist \"!SRC!\\Play Sengoku Basara 4.cmd\" copy /y \"!SRC!\\Play Sengoku Basara 4.cmd\" \"!DEST!\\\" >nul\r\n"
            "if exist \"!SRC!\\NOTICE.md\" copy /y \"!SRC!\\NOTICE.md\" \"!DEST!\\\" >nul\r\n"
            "if exist \"!SRC!\\LICENSE\" copy /y \"!SRC!\\LICENSE\" \"!DEST!\\\" >nul\r\n"
            "rmdir /s /q \"!EXTRACT!\" 2>nul\r\n"
            "del /f /q \"!ZIP!\" 2>nul\r\n"
            "echo Memulai versi baru...\r\n"
            "start \"\" \"!DEST!\\Sengoku Basara 4.exe\"\r\n"
            "del /f /q \"%~f0\" 2>nul\r\n"
            "exit /b 0\r\n"
        )
        updater_cmd.write_text(cmd_content, encoding="ascii")
        subprocess.Popen(["cmd.exe", "/c", str(updater_cmd)], creationflags=NO_WINDOW)
        self.destroy()

    def _deiconify(self):
        self.deiconify()

    def on_stop(self):
        if self.proc and self.proc.poll() is None:
            self.user_stopped = True
            self.proc.kill()

    def _show_crash_dialog(self, code):
        data = extract_crash_summary(LOG)
        win = tk.Toplevel(self)
        win.title("Basara 4 PC — Crash Diagnostic")
        win.configure(bg=BG)
        win.geometry("740x560")
        win.minsize(680, 480)
        win.grab_set()

        # Bottom Button Bar dipack DULUAN dengan side="bottom" agar TIDAK TERDORONG KELUAR LAYAR
        btn_bar = ttk.Frame(win, style="TFrame", padding=12)
        btn_bar.pack(side="bottom", fill="x")

        # Top Header Frame
        header_frame = ttk.Frame(win, style="Panel.TFrame", padding=14)
        header_frame.pack(side="top", fill="x", padx=12, pady=(12, 6))

        exit_hex = f"{code & 0xFFFFFFFF:#x}" if isinstance(code, int) else "Unknown"
        tk.Label(
            header_frame,
            text=f"⚠️ Game Berhenti Mendadak (Exit Code {exit_hex})",
            bg=PANEL,
            fg=RED,
            font=("Segoe UI", 12, "bold")
        ).pack(anchor="w")

        tk.Label(
            header_frame,
            text="Terdeteksi indikasi error dari log permainan di bawah ini:",
            bg=PANEL,
            fg=FG,
            font=("Segoe UI", 9)
        ).pack(anchor="w", pady=(4, 6))

        for err in data["detected_errors"]:
            tk.Label(
                header_frame,
                text=f"• {err}",
                bg=PANEL,
                fg=GOLD,
                font=("Consolas", 9, "bold"),
                wraplength=680,
                justify="left"
            ).pack(anchor="w", padx=6)

        # Center Body Frame
        body_frame = ttk.Frame(win, style="TFrame")
        body_frame.pack(side="top", fill="both", expand=True, padx=12, pady=6)

        ttk.Label(body_frame, text="Cuplikan 10 Baris Log Terakhir (Raw Context):", style="Panel.TLabel").pack(anchor="w", pady=(0, 4))
        txt = tk.Text(body_frame, bg="#0d0b0a", fg="#d6cfc7", relief="flat", wrap="none", font=("Consolas", 9), padx=8, pady=8)
        txt.insert("1.0", data["tail_context"])
        txt.config(state="disabled")
        txt.pack(fill="both", expand=True)

        def copy_details():
            try:
                import platform
                import ctypes
                from ctypes import wintypes
                k = ctypes.windll.kernel32
                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                        ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                        ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                        ("ullAvailExtendedVirtual", ctypes.c_uint64),
                    ]
                mem = MEMORYSTATUSEX()
                mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
                k.GlobalMemoryStatusEx(ctypes.byref(mem))
                ram_total = f"{mem.ullTotalPhys // (1024*1024)} MB"
                ram_avail = f"{mem.ullAvailPhys // (1024*1024)} MB"
                commit_avail = f"{mem.ullAvailPageFile // (1024*1024)} MB"
            except Exception:
                ram_total = ram_avail = commit_avail = "N/A"

            gpu_list = "\n".join(f"  - {name}" for _, name, _ in SYSTEM_GPUS) if SYSTEM_GPUS else "  - None detected"

            audio_tail = ""
            if AUDIO_LOG.is_file():
                try:
                    a_lines = AUDIO_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
                    if a_lines:
                        audio_tail = "\n".join(a_lines[-6:])
                except Exception:
                    pass

            clip_text = (
                f"=== Sengoku Basara 4 PC — Crash Diagnostic Report ===\n"
                f"Version       : v{VERSION}\n"
                f"Exit Code     : {exit_hex}\n"
                f"OS            : {platform.system()} {platform.release()} (Build {platform.version()})\n"
                f"Architecture  : {platform.machine()} ({platform.processor()})\n"
                f"RAM           : Total {ram_total} | Free {ram_avail} | Available Commit {commit_avail}\n"
                f"Vulkan GPUs   :\n{gpu_list}\n"
                f"Detected Fatal Signatures:\n" + "\n".join(f"  * {e}" for e in data["detected_errors"]) + "\n\n"
                f"--- [Last 10 Log Lines (last_run.log)] ---\n"
                f"{data['tail_context']}\n"
            )
            if audio_tail:
                clip_text += f"\n--- [Recent Audio Log (audio_debug.log)] ---\n{audio_tail}\n"

            clip_text += "\n=== End of Report ==="
            self.clipboard_clear()
            self.clipboard_append(clip_text)
            messagebox.showinfo(
                "Tersalin ke Clipboard",
                "Laporan crash lengkap (spek hardware, GPU, log error, dan audio log) berhasil disalin!\n"
                "Anda tinggal Paste (Ctrl+V) langsung ke laporan GitHub untuk bantuan teknis.",
                parent=win
            )

        def open_issues():
            import webbrowser
            webbrowser.open(f"https://github.com/{GITHUB_REPO}/issues")

        ttk.Button(btn_bar, text="⚡ Laporkan ke CrashPulse", command=lambda: CrashPromptDialog(self, code=code)).pack(side="left", padx=4)
        ttk.Button(btn_bar, text="📋 Copy Error ke Clipboard", command=copy_details).pack(side="left", padx=4)
        ttk.Button(btn_bar, text="📁 Buka File Log", command=self.open_log).pack(side="left", padx=4)
        ttk.Button(btn_bar, text="Report on GitHub", command=open_issues).pack(side="left", padx=4)
        ttk.Button(btn_bar, text="Tutup", command=win.destroy).pack(side="right", padx=4)

    # ---- keyboard & mouse mapping dialog ----
    def open_keymap_ui(self):
        win = tk.Toplevel(self)
        win.title("Keyboard & Mouse Controls — Custom Keymap")
        win.configure(bg=BG)
        win.geometry("740x620")
        win.minsize(680, 520)
        win.grab_set()

        cur_map = dict(DEFAULT_PC_KEYMAP)
        cur_map.update(self.cfg.get("keymap", {}))
        mouse_cam_var = tk.BooleanVar(value=self.mouse_camera_var.get() if hasattr(self, "mouse_camera_var") else self.cfg.get("mouse_camera", True))
        mouse_sens_var = tk.IntVar(value=self.mouse_sens_var.get() if hasattr(self, "mouse_sens_var") else self.cfg.get("mouse_sens", 100))
        mouse_inv_x_var = tk.BooleanVar(value=self.mouse_invert_x_var.get() if hasattr(self, "mouse_invert_x_var") else self.cfg.get("mouse_invert_x", False))
        mouse_inv_y_var = tk.BooleanVar(value=self.mouse_invert_y_var.get() if hasattr(self, "mouse_invert_y_var") else self.cfg.get("mouse_invert_y", False))

        # Top Header
        top_frame = ttk.Frame(win, style="Panel.TFrame", padding=12)
        top_frame.pack(fill="x", padx=14, pady=(12, 6))

        tk.Label(top_frame, text="⚙️ Pengaturan Kontrol Keyboard & Mouse", bg=PANEL, fg=GOLD, font=("Segoe UI", 12, "bold")).pack(anchor="w")
        tk.Label(top_frame, text="Klik tombol untuk mengubah tombol pemetaan. Tekan tombol Keyboard atau Mouse untuk mengikat.", bg=PANEL, fg=FG, font=("Segoe UI", 9)).pack(anchor="w", pady=(2, 0))

        # Mouse Settings Bar
        mouse_bar = ttk.Frame(top_frame, style="Panel.TFrame")
        mouse_bar.pack(fill="x", pady=(10, 0))
        ttk.Checkbutton(mouse_bar, text="Aktifkan Kamera Mouse (Mouse Look)", variable=mouse_cam_var).pack(side="left")
        ttk.Checkbutton(mouse_bar, text="Invert X", variable=mouse_inv_x_var).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(mouse_bar, text="Invert Y", variable=mouse_inv_y_var).pack(side="left", padx=(6, 0))

        sens_frame = ttk.Frame(mouse_bar, style="Panel.TFrame")
        sens_frame.pack(side="right")
        ttk.Label(sens_frame, text="Sensitivitas: ", style="Panel.TLabel").pack(side="left")
        sens_lbl = ttk.Label(sens_frame, text=f"{mouse_sens_var.get()}%", style="Panel.TLabel", width=5)
        sens_lbl.pack(side="right")
        def on_sens_scroll(val):
            sens_lbl.config(text=f"{int(float(val))}%")
        scale = ttk.Scale(sens_frame, from_=20, to=300, variable=mouse_sens_var, command=on_sens_scroll, length=120)
        scale.pack(side="left", padx=6)

        # Body - Scrollable Mapping Table
        body_container = ttk.Frame(win, style="TFrame")
        body_container.pack(fill="both", expand=True, padx=14, pady=6)

        canvas = tk.Canvas(body_container, bg=BG, highlightthickness=0)
        scrollbar = ttk.Scrollbar(body_container, orient="vertical", command=canvas.yview)
        scroll_content = ttk.Frame(canvas, style="TFrame")

        scroll_content.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas_window = canvas.create_window((0, 0), window=scroll_content, anchor="nw")
        def on_canvas_configure(event):
            canvas.itemconfig(canvas_window, width=event.width)
        canvas.bind("<Configure>", on_canvas_configure)
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        btn_widgets = {}
        active_listening = [None]  # holds current button listening

        def format_binding_display(key_str):
            if not key_str:
                return "None"
            return key_str.upper() if len(key_str) <= 3 else key_str

        def finish_listen(action_name, new_key):
            if active_listening[0] == action_name:
                active_listening[0] = None
                cur_map[action_name] = new_key
                btn = btn_widgets.get(action_name)
                if btn:
                    btn.config(text=format_binding_display(new_key), bg="#2c2824", fg=GOLD)
                win.unbind("<Key>")
                win.unbind("<Button-1>")
                win.unbind("<Button-2>")
                win.unbind("<Button-3>")

        def start_listen(action_name):
            # If another was listening, reset it
            if active_listening[0]:
                old_action = active_listening[0]
                old_btn = btn_widgets.get(old_action)
                if old_btn:
                    old_btn.config(text=format_binding_display(cur_map.get(old_action, "")), bg="#2c2824", fg=GOLD)
            active_listening[0] = action_name
            btn = btn_widgets.get(action_name)
            if btn:
                btn.config(text="[ TEKAN TOMBOL... ]", bg=RED, fg="#fff")

            def on_key_event(event):
                # Translate tkinter keysym to SDL scancode name
                keysym = event.keysym
                # Special mappings
                key_map_table = {
                    "Return": "Return", "Escape": "Escape", "space": "Space",
                    "BackSpace": "Backspace", "Tab": "Tab", "Shift_L": "Left Shift",
                    "Shift_R": "Right Shift", "Control_L": "Left Ctrl", "Control_R": "Right Ctrl",
                    "Alt_L": "Left Alt", "Alt_R": "Right Alt", "Caps_Lock": "CapsLock",
                    "Up": "Up", "Down": "Down", "Left": "Left", "Right": "Right",
                    "comma": "Comma", "equal": "Equals", "period": "Period",
                    "slash": "Slash", "semicolon": "Semicolon", "minus": "Minus"
                }
                mapped_name = key_map_table.get(keysym, keysym.capitalize() if len(keysym) > 1 else keysym.upper())
                finish_listen(action_name, mapped_name)
                return "break"

            def on_mouse_event(btn_num):
                name_map = {1: "Mouse Left", 2: "Mouse Middle", 3: "Mouse Right"}
                finish_listen(action_name, name_map.get(btn_num, f"Mouse {btn_num}"))
                return "break"

            win.bind("<Key>", on_key_event)
            # Give focus to window to capture keys
            win.focus_set()
            # Allow clicking mouse buttons to bind
            win.bind("<Button-1>", lambda e: on_mouse_event(1))
            win.bind("<Button-2>", lambda e: on_mouse_event(2))
            win.bind("<Button-3>", lambda e: on_mouse_event(3))

        # Render Table Items (Styled like game interaction list)
        for row_idx, (action_key, action_label, ps_button_label) in enumerate(ACTION_DESCRIPTIONS):
            item_frame = tk.Frame(scroll_content, bg="#181512", padx=12, pady=7, highlightbackground="#25211d", highlightthickness=1)
            item_frame.pack(fill="x", pady=2, padx=4)

            # Left Label: Action name
            lbl_text = f"{action_label}"
            tk.Label(item_frame, text=lbl_text, bg="#181512", fg=FG, font=("Segoe UI Semibold", 9), anchor="w").pack(side="left", padx=(4, 0))

            # Sub-label for PS button
            tk.Label(item_frame, text=f"({ps_button_label})", bg="#181512", fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(side="left", padx=8)

            # Right: Key Box Button
            val = cur_map.get(action_key, "")
            key_btn = tk.Button(
                item_frame,
                text=format_binding_display(val),
                bg="#2c2824",
                fg=GOLD,
                activebackground=RED,
                activeforeground="#fff",
                font=("Consolas", 10, "bold"),
                width=16,
                relief="flat",
                bd=0,
                padx=8,
                pady=4,
                cursor="hand2",
                command=lambda a=action_key: start_listen(a)
            )
            key_btn.pack(side="right")
            btn_widgets[action_key] = key_btn

        # Movement Fixed Notice
        notice_frame = tk.Frame(scroll_content, bg=PANEL, padx=12, pady=6)
        notice_frame.pack(fill="x", pady=(8, 4), padx=4)
        tk.Label(
            notice_frame,
            text="ℹ️ Pergerakan Karakter otomatis terikat pada W, A, S, D (Standar PC). Kamera mouse mengontrol analog kanan.",
            bg=PANEL,
            fg=MUTED,
            font=("Segoe UI", 8, "italic")
        ).pack(anchor="w")

        # Bottom Action Bar
        bottom_bar = ttk.Frame(win, style="TFrame", padding=12)
        bottom_bar.pack(fill="x")

        def reset_defaults():
            cur_map.clear()
            cur_map.update(DEFAULT_PC_KEYMAP)
            mouse_cam_var.set(True)
            mouse_sens_var.set(100)
            mouse_inv_x_var.set(False)
            mouse_inv_y_var.set(False)
            sens_lbl.config(text="100%")
            for k, b in btn_widgets.items():
                b.config(text=format_binding_display(cur_map.get(k, "")), bg="#2c2824", fg=GOLD)
            messagebox.showinfo("Reset Preset", "Pengaturan kontrol berhasil dikembalikan ke Preset Default PC!", parent=win)

        def save_and_close():
            self.cfg["keymap"] = cur_map
            self.cfg["mouse_camera"] = mouse_cam_var.get()
            self.cfg["mouse_sens"] = int(mouse_sens_var.get())
            self.cfg["mouse_invert_x"] = mouse_inv_x_var.get()
            self.cfg["mouse_invert_y"] = mouse_inv_y_var.get()
            if hasattr(self, "mouse_camera_var"):
                self.mouse_camera_var.set(mouse_cam_var.get())
            if hasattr(self, "mouse_sens_var"):
                self.mouse_sens_var.set(int(mouse_sens_var.get()))
            if hasattr(self, "mouse_invert_x_var"):
                self.mouse_invert_x_var.set(mouse_inv_x_var.get())
            if hasattr(self, "mouse_invert_y_var"):
                self.mouse_invert_y_var.set(mouse_inv_y_var.get())
            save_config(self.cfg)
            win.destroy()
            messagebox.showinfo("Tersimpan", "Pengaturan kontrol Keyboard & Mouse berhasil disimpan!", parent=self)

        ttk.Button(bottom_bar, text="🔄 Reset ke Default PC", command=reset_defaults).pack(side="left", padx=4)
        ttk.Button(bottom_bar, text="Batal", command=win.destroy).pack(side="right", padx=4)
        ttk.Button(bottom_bar, text="💾 Simpan Pengaturan", style="Play.TButton", command=save_and_close).pack(side="right", padx=4)

    def _check_exit_error(self, code):
        if code in (0, None) or not LOG.is_file():
            return None
        if self.cfg.get("crash_report_prompt", True):
            CrashPromptDialog(self, code=code, minidump_present=False)
        else:
            self._show_crash_dialog(code)
        return f"Game crash (exit code {code & 0xFFFFFFFF:#x})."

    def _poll(self):
        if self.proc and self.proc.poll() is not None:
            code = self.proc.returncode
            self.proc = None
            self.play.config(state="normal")
            self.stop.config(state="disabled")

            crash_dir = USER / "crash"
            try:
                post_dumps = set(crash_dir.iterdir()) if crash_dir.is_dir() else set()
            except Exception:
                post_dumps = set()
            new_dump = bool(post_dumps - getattr(self, "_pre_launch_dumps", set()))

            has_crashed = (code not in (0, None) or new_dump) and not self.user_stopped
            if has_crashed:
                self._deiconify()
                if self.cfg.get("crash_report_prompt", True):
                    CrashPromptDialog(self, code=code, minidump_present=new_dump)
                else:
                    self._show_crash_dialog(code)

            if self.play_now:
                if not has_crashed:
                    self.destroy()
                return
            err_msg = f"Game exited with code {code & 0xFFFFFFFF:#x}. See the log." if has_crashed else None
            self.status.config(text=err_msg if err_msg else "Game closed.")
            self._update_cheats_state(running=False)
            self._load_ini_into_ui()
        self.after(500, self._poll)

    # ---- controller and files ----
    def map_pad(self, extra):
        exe = BIN / "basara4-pad-mapper.exe"
        if not exe.is_file():
            messagebox.showerror("Mapper missing", str(exe))
            return
        env = os.environ.copy()
        env["PATH"] = str(BIN) + os.pathsep + env.get("PATH", "")
        USER.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([str(exe), str(MAPPING)] + extra, env=env, creationflags=0x00000010)  # new console
        self.status.config(text="Follow the prompts in the mapper window, then press PLAY.")
        self.after(4000, self._pad_text)

    def reset_map(self):
        if MAPPING.exists() and self.ask_yes_no("Reset mapping", "Delete the saved controller mapping?"):
            os.replace(MAPPING, str(MAPPING) + ".bak")
            self._pad_text()

    def open_log(self):
        if LOG.exists():
            os.startfile(LOG)
        else:
            self.show_info("Log", "No log yet. Start the game first.")

    def open_audio_log(self):
        if AUDIO_LOG.exists():
            os.startfile(AUDIO_LOG)
        else:
            self.show_info("Audio log", "No audio log yet. Tick \"Audio debug log\", then start the game.")

    def open_saves(self):
        path = USER / "savedata"
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    # ---- Gamepad & Keyboard Navigation ----
    def _initial_nav_focus(self):
        try:
            if hasattr(self, "nav") and self._current_page in self.nav:
                self.nav[self._current_page][2].focus_set()
        except Exception:
            pass

    def _on_nav_focus_in(self, key):
        if hasattr(self, "nav") and key in self.nav:
            theme = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
            _item, _bar, label = self.nav[key]
            label.config(highlightbackground=theme["accent_primary"], highlightcolor=theme["accent_primary"], highlightthickness=2)
            self._light(None)
            self.hint.config(text=PAGE_HINT.get(key, ""))

    def _on_nav_focus_out(self, key):
        if hasattr(self, "nav") and key in self.nav:
            theme = theme_mod.get_theme(theme_mod.REGISTRY.current_theme)
            _item, _bar, label = self.nav[key]
            fill = theme["bg_card"] if key == self._current_page else theme["bg_main"]
            label.config(highlightbackground=fill, highlightcolor=fill, highlightthickness=1)

    def _update_button_hints(self):
        if not hasattr(self, "button_hints_label"):
            return
        lang = self.cfg.get("language", "en")
        dev = getattr(self, "_last_input_device", "keyboard")
        self.button_hints_label.config(text=nav.get_button_hints(device=dev, lang=lang))

    def _set_last_input_device(self, device: str):
        if getattr(self, "_last_input_device", None) != device:
            self._last_input_device = device
            self._update_button_hints()
            if getattr(self, "_active_dialog", None):
                self._active_dialog._update_hint()

    def _bind_nav_keys(self):
        self.bind("<Up>", lambda _e: self._nav_up("keyboard"))
        self.bind("<Down>", lambda _e: self._nav_down("keyboard"))
        self.bind("<Left>", lambda _e: self._nav_left("keyboard"))
        self.bind("<Right>", lambda _e: self._nav_right("keyboard"))
        self.bind("<Return>", lambda _e: self._nav_activate("keyboard"))
        self.bind("<space>", lambda _e: self._nav_activate("keyboard"))
        self.bind("<Escape>", lambda _e: self._nav_back("keyboard"))
        self.bind("<Prior>", lambda _e: self._nav_prev_page("keyboard"))
        self.bind("<Next>", lambda _e: self._nav_next_page("keyboard"))
        self.bind("<Key-q>", lambda _e: self._nav_prev_page("keyboard"))
        self.bind("<Key-Q>", lambda _e: self._nav_prev_page("keyboard"))
        self.bind("<Key-e>", lambda _e: self._nav_next_page("keyboard"))
        self.bind("<Key-E>", lambda _e: self._nav_next_page("keyboard"))
        self.bind("<F5>", lambda _e: self._nav_play("keyboard"))
        self.bind("<Key>", lambda _e: self._set_last_input_device("keyboard"))

    def _scroll_into_view(self, widget):
        if not hasattr(self, "controls_canvas") or not self.controls_canvas:
            return
        canvas = self.controls_canvas
        if getattr(self, "_current_page", None) != "controls":
            return
        try:
            self.update_idletasks()
            c_h = canvas.winfo_height()
            bbox = canvas.bbox("all")
            if not bbox:
                return
            tot_h = bbox[3] - bbox[1]
            if tot_h <= c_h:
                return
            wy = widget.winfo_rooty() - canvas.winfo_rooty()
            top_y = canvas.canvasy(0)
            widget_canvas_y = canvas.canvasy(wy)
            wh = widget.winfo_height()

            margin = 35
            if widget_canvas_y < top_y + margin:
                target = max(0, widget_canvas_y - margin)
                canvas.yview_moveto(target / tot_h)
            elif widget_canvas_y + wh > top_y + c_h - margin:
                target = max(0, widget_canvas_y + wh + margin - c_h)
                canvas.yview_moveto(target / tot_h)
        except Exception:
            pass

    def _cycle_combobox(self, cb, delta: int):
        values = list(cb["values"])
        if not values:
            return
        cur = cb.get()
        try:
            idx = values.index(cur)
        except ValueError:
            idx = 0
        new_idx = max(0, min(len(values) - 1, idx + delta))
        if new_idx != idx:
            cb.current(new_idx)
            cb.event_generate("<<ComboboxSelected>>")

    def _is_combobox_open(self, cb):
        try:
            p = cb.tk.eval(f"ttk::combobox::PopdownWindow {cb}")
            return cb.tk.eval(f"winfo ismapped {p}") == "1"
        except Exception:
            return False

    def _open_combobox(self, cb):
        try:
            cb.tk.eval(f"ttk::combobox::Post {cb}")
        except Exception:
            pass

    def _close_combobox(self, cb):
        try:
            cb.tk.eval(f"ttk::combobox::Unpost {cb}")
        except Exception:
            pass

    def _send_combobox_listbox_key(self, cb, keysym: str):
        try:
            p = cb.tk.eval(f"ttk::combobox::PopdownWindow {cb}")
            lb = p + ".f.l"
            self.tk.eval(f"event generate {lb} <{keysym}>")
        except Exception:
            pass

    def _get_left_buttons(self):
        btns = []
        for b in (self.play, self.stop, self.check_btn, getattr(self, "report_btn", None)):
            if b and b.winfo_exists():
                try:
                    if str(b.cget("state")) != "disabled":
                        btns.append(b)
                except Exception:
                    pass
        return btns

    def _get_nav_labels(self):
        return [self.nav[k][2] for k, _ in NAV if k in self.nav]

    def _get_page_control_rows(self, page_key: str):
        page = self.pages.get(page_key)
        if not page:
            return []
        interactive = []

        def collect(w):
            cls = w.winfo_class()
            if cls in (
                "TButton", "Button", "TCheckbutton", "Checkbutton",
                "TRadiobutton", "Radiobutton", "TCombobox", "TEntry", "Entry",
                "TScale", "Scale"
            ) or isinstance(w, ToggleSwitch) or getattr(w, "_is_toggle", False):
                try:
                    state = str(w.cget("state"))
                    if state != "disabled":
                        interactive.append(w)
                except Exception:
                    pass
            for child in w.winfo_children():
                collect(child)

        collect(page)
        if not interactive:
            return []

        rows = []
        for w in sorted(interactive, key=lambda w: w.winfo_rooty()):
            if not rows:
                rows.append([w])
            elif abs(w.winfo_rooty() - rows[-1][0].winfo_rooty()) <= 15:
                rows[-1].append(w)
            else:
                rows.append([w])

        for r in rows:
            r.sort(key=lambda w: w.winfo_rootx())

        return rows

    def _get_current_zone(self):
        focused = self.focus_get()
        if focused is None:
            return "nav", None, 0, 0
        left_btns = self._get_left_buttons()
        if focused in left_btns:
            return "left", focused, left_btns.index(focused), 0
        nav_labels = self._get_nav_labels()
        if focused in nav_labels:
            return "nav", focused, nav_labels.index(focused), 0
        rows = self._get_page_control_rows(self._current_page)
        for r_idx, r in enumerate(rows):
            if focused in r:
                return "page", focused, r_idx, r.index(focused)
        for r_idx, r in enumerate(rows):
            for c_idx, ctrl in enumerate(r):
                if focused == ctrl or str(focused).startswith(str(ctrl)):
                    return "page", ctrl, r_idx, c_idx
        cur_page_widget = self.pages.get(self._current_page)
        if cur_page_widget and str(focused).startswith(str(cur_page_widget)):
            return "page", focused, 0, 0
        return "nav", self.nav[self._current_page][2], 0, 0

    def _nav_up(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            if device == "pad":
                self._active_dialog.handle_pad("up")
            return

        focused = self.focus_get()
        if isinstance(focused, ttk.Combobox) and self._is_combobox_open(focused):
            self._send_combobox_listbox_key(focused, "Up")
            return

        zone, widget, r, c = self._get_current_zone()
        if zone == "nav":
            nav_labels = self._get_nav_labels()
            new_idx = max(0, r - 1)
            key = NAV[new_idx][0]
            self.show_page(key)
            nav_labels[new_idx].focus_set()
        elif zone == "left":
            btns = self._get_left_buttons()
            new_idx = max(0, r - 1)
            btns[new_idx].focus_set()
        elif zone == "page":
            rows = self._get_page_control_rows(self._current_page)
            if not rows:
                return
            if r > 0:
                target_row = rows[r - 1]
                target_col = nav.find_closest_column(len(target_row), c)
                target = target_row[target_col]
                target.focus_set()
                self._scroll_into_view(target)

    def _nav_down(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            if device == "pad":
                self._active_dialog.handle_pad("down")
            return

        focused = self.focus_get()
        if isinstance(focused, ttk.Combobox) and self._is_combobox_open(focused):
            self._send_combobox_listbox_key(focused, "Down")
            return

        zone, widget, r, c = self._get_current_zone()
        if zone == "nav":
            nav_labels = self._get_nav_labels()
            new_idx = min(len(nav_labels) - 1, r + 1)
            key = NAV[new_idx][0]
            self.show_page(key)
            nav_labels[new_idx].focus_set()
        elif zone == "left":
            btns = self._get_left_buttons()
            new_idx = min(len(btns) - 1, r + 1)
            btns[new_idx].focus_set()
        elif zone == "page":
            rows = self._get_page_control_rows(self._current_page)
            if not rows:
                return
            if r < len(rows) - 1:
                target_row = rows[r + 1]
                target_col = nav.find_closest_column(len(target_row), c)
                target = target_row[target_col]
                target.focus_set()
                self._scroll_into_view(target)

    def _nav_left(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            if device == "pad":
                self._active_dialog.handle_pad("left")
            return

        focused = self.focus_get()
        if isinstance(focused, ttk.Combobox) and self._is_combobox_open(focused):
            return

        zone, widget, r, c = self._get_current_zone()
        if zone == "nav":
            btns = self._get_left_buttons()
            if btns:
                btns[0].focus_set()
        elif zone == "left":
            pass
        elif zone == "page":
            if isinstance(widget, ttk.Combobox):
                self._cycle_combobox(widget, -1)
            elif isinstance(widget, (ttk.Radiobutton, tk.Radiobutton)):
                rows = self._get_page_control_rows(self._current_page)
                if rows and 0 <= r < len(rows):
                    if c > 0:
                        prev_btn = rows[r][c - 1]
                        prev_btn.focus_set()
                        prev_btn.invoke()
                    else:
                        self.nav[self._current_page][2].focus_set()
            elif isinstance(widget, (ttk.Scale, tk.Scale)):
                try:
                    from_ = float(widget.cget("from"))
                    val = float(widget.get())
                    widget.set(max(from_, val - 5))
                except Exception:
                    pass
            elif isinstance(widget, (ttk.Entry, tk.Entry)) and device == "keyboard":
                return
            else:
                rows = self._get_page_control_rows(self._current_page)
                if rows and 0 <= r < len(rows):
                    if c > 0:
                        target = rows[r][c - 1]
                        target.focus_set()
                        self._scroll_into_view(target)
                    else:
                        self.nav[self._current_page][2].focus_set()

    def _nav_right(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            if device == "pad":
                self._active_dialog.handle_pad("right")
            return

        focused = self.focus_get()
        if isinstance(focused, ttk.Combobox) and self._is_combobox_open(focused):
            return

        zone, widget, r, c = self._get_current_zone()
        if zone == "left":
            self.nav[self._current_page][2].focus_set()
        elif zone == "nav":
            rows = self._get_page_control_rows(self._current_page)
            if rows and rows[0]:
                target = rows[0][0]
                target.focus_set()
                self._scroll_into_view(target)
        elif zone == "page":
            if isinstance(widget, ttk.Combobox):
                self._cycle_combobox(widget, 1)
            elif isinstance(widget, (ttk.Radiobutton, tk.Radiobutton)):
                rows = self._get_page_control_rows(self._current_page)
                if rows and 0 <= r < len(rows) and c < len(rows[r]) - 1:
                    next_btn = rows[r][c + 1]
                    next_btn.focus_set()
                    next_btn.invoke()
            elif isinstance(widget, (ttk.Scale, tk.Scale)):
                try:
                    to_ = float(widget.cget("to"))
                    val = float(widget.get())
                    widget.set(min(to_, val + 5))
                except Exception:
                    pass
            elif isinstance(widget, (ttk.Entry, tk.Entry)) and device == "keyboard":
                return
            else:
                rows = self._get_page_control_rows(self._current_page)
                if rows and 0 <= r < len(rows) and c < len(rows[r]) - 1:
                    target = rows[r][c + 1]
                    target.focus_set()
                    self._scroll_into_view(target)

    def _nav_activate(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            if device == "pad":
                self._active_dialog.handle_pad("a")
            else:
                self._active_dialog._invoke_focused()
            return

        focused = self.focus_get()
        if isinstance(focused, ttk.Combobox):
            if self._is_combobox_open(focused):
                self._send_combobox_listbox_key(focused, "Return")
            else:
                self._open_combobox(focused)
            return

        zone, widget, r, c = self._get_current_zone()
        if zone == "nav":
            rows = self._get_page_control_rows(self._current_page)
            if rows and rows[0]:
                target = rows[0][0]
                target.focus_set()
                self._scroll_into_view(target)
        elif zone in ("left", "page"):
            if hasattr(widget, "invoke"):
                try:
                    widget.invoke()
                except Exception:
                    pass

    def _nav_back(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            if device == "pad":
                self._active_dialog.handle_pad("b")
            return

        focused = self.focus_get()
        if isinstance(focused, ttk.Combobox) and self._is_combobox_open(focused):
            self._close_combobox(focused)
            return

        zone, widget, r, c = self._get_current_zone()
        if zone in ("page", "left"):
            self.nav[self._current_page][2].focus_set()

    def _nav_prev_page(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            return
        focused = self.focus_get()
        if isinstance(focused, (ttk.Entry, tk.Entry)) and device == "keyboard":
            return
        if isinstance(focused, ttk.Combobox) and self._is_combobox_open(focused):
            self._close_combobox(focused)

        keys = [k for k, _ in NAV]
        cur_idx = keys.index(self._current_page) if self._current_page in keys else 0
        new_idx = (cur_idx - 1) % len(keys)
        self.show_page(keys[new_idx])
        self.nav[keys[new_idx]][2].focus_set()

    def _nav_next_page(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            return
        focused = self.focus_get()
        if isinstance(focused, (ttk.Entry, tk.Entry)) and device == "keyboard":
            return
        if isinstance(focused, ttk.Combobox) and self._is_combobox_open(focused):
            self._close_combobox(focused)

        keys = [k for k, _ in NAV]
        cur_idx = keys.index(self._current_page) if self._current_page in keys else 0
        new_idx = (cur_idx + 1) % len(keys)
        self.show_page(keys[new_idx])
        self.nav[keys[new_idx]][2].focus_set()

    def _nav_play(self, device="keyboard"):
        self._set_last_input_device(device)
        if getattr(self, "_active_dialog", None):
            return
        self.on_play()

    def _poll_gamepad_nav(self):
        self._nav_pad_poll_id = self.after(25, self._poll_gamepad_nav)

        try:
            if self.focus_displayof() is None:
                return
            if self.state() == "iconic":
                return
        except Exception:
            return

        if self._is_game_running():
            try:
                fg_hwnd = ctypes.windll.user32.GetForegroundWindow()
                root_hwnd = self.winfo_id()
                dialog_hwnd = self._active_dialog.winfo_id() if self._active_dialog else 0
                if fg_hwnd not in (root_hwnd, dialog_hwnd):
                    return
            except Exception:
                return

        if not self.xi_manager.is_available:
            return

        now = time.monotonic()
        for slot in range(4):
            res = self.xi_manager.poll_slot(slot)
            if res is None:
                continue
            buttons, lx, ly = res
            up, down, left, right = nav.stick_to_directions(lx, ly)
            is_up = buttons["up"] or up
            is_down = buttons["down"] or down
            is_left = buttons["left"] or left
            is_right = buttons["right"] or right

            has_any = (
                is_up or is_down or is_left or is_right
                or buttons["a"] or buttons["b"] or buttons["x"] or buttons["y"]
                or buttons["lb"] or buttons["rb"] or buttons["start"] or buttons["back"]
            )
            if has_any:
                self._set_last_input_device("pad")

            if self.repeat_tracker.update("up", is_up, now):
                self._nav_up(device="pad")
            if self.repeat_tracker.update("down", is_down, now):
                self._nav_down(device="pad")
            if self.repeat_tracker.update("left", is_left, now):
                self._nav_left(device="pad")
            if self.repeat_tracker.update("right", is_right, now):
                self._nav_right(device="pad")

            prev = self._prev_pad_buttons.get(slot, {})
            if buttons["a"] and not prev.get("a"):
                self._nav_activate(device="pad")
            if buttons["b"] and not prev.get("b"):
                self._nav_back(device="pad")
            if buttons["lb"] and not prev.get("lb"):
                self._nav_prev_page(device="pad")
            if buttons["rb"] and not prev.get("rb"):
                self._nav_next_page(device="pad")
            if buttons["start"] and not prev.get("start"):
                self._nav_play(device="pad")
            if buttons["y"] and not prev.get("y"):
                self.check_update_manual()

            self._prev_pad_buttons[slot] = buttons
            if has_any:
                break

    def ask_yes_no(self, title, msg, icon="question", default=True):
        try:
            is_id = self.cfg.get("language") == "id"
            dlg = LauncherDialog(self, title, msg, kind="yesno", default_yes=default, is_id=is_id)
            return dlg.show()
        except Exception:
            return messagebox.askyesno(title, msg, parent=self)

    def show_info(self, title, msg):
        try:
            is_id = self.cfg.get("language") == "id"
            dlg = LauncherDialog(self, title, msg, kind="info", is_id=is_id)
            return dlg.show()
        except Exception:
            return messagebox.showinfo(title, msg, parent=self)

    def show_error(self, title, msg):
        try:
            is_id = self.cfg.get("language") == "id"
            dlg = LauncherDialog(self, title, msg, kind="error", is_id=is_id)
            return dlg.show()
        except Exception:
            return messagebox.showerror(title, msg, parent=self)

    def _close(self):
        if hasattr(self, "_nav_pad_poll_id") and self._nav_pad_poll_id:
            try:
                self.after_cancel(self._nav_pad_poll_id)
            except Exception:
                pass
            self._nav_pad_poll_id = None
        self._cleanup_update_view()
        if self.proc and self.proc.poll() is None:
            if not self.ask_yes_no("Game running", "Stop the game and close the launcher?"):
                return
            self.proc.kill()
        try:
            self._collect()
        except Exception:
            pass
        self.destroy()


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    Launcher(play_now="--play" in sys.argv).mainloop()
