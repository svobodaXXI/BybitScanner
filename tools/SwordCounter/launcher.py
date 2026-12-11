"""SwordCounter S4: start MetaScalp and SwordCounter as two independent processes.

``python -m tools.SwordCounter.launcher [--dry-run] [--metascalp-exe PATH]``

- MetaScalp is started from its installed location, exactly as its own shortcuts do (no
  arguments, working folder = its folder). If it is already running it is left alone.
- SwordCounter is started with the windowless interpreter. If it is already running it is
  left alone.
- Both are detached and never waited for: closing one does not affect the other.
- Concurrent launcher invocations are refused by a short-lived per-session named mutex.
- No administrator rights, no shell, no API keys on any command line. MetaScalp receives a
  scrubbed environment without the SwordCounter key variables; SwordCounter inherits the user
  environment where its keys live.
- An unknown MetaScalp location is reported as a blocker; nothing is guessed.
- It never touches MetaScalp settings, existing shortcuts or the BybitScanner runtime.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from tools.SwordCounter import single_instance

METASCALP_ENV = "SWORDCOUNTER_METASCALP_EXE"
METASCALP_IMAGE = "MetaScalp.exe"
SECRET_ENV = ("SWORDCOUNTER_BYBIT_API_KEY", "SWORDCOUNTER_BYBIT_API_SECRET")
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
EXIT_OK, EXIT_PARTIAL, EXIT_BLOCKED = 0, 1, 2
LAUNCHER_MUTEX_NAME = "Local\\SwordCounter.Launcher"
WAVEOUT_READY_SUCCESSES = 2
WAVEOUT_PROBE_INTERVAL = 1.0
WAVEOUT_PROBE_TIMEOUT = 15.0


class MetaScalpNotFound(RuntimeError):
    """The MetaScalp executable is unknown or missing; the launcher will not guess."""


def _probe_waveout_native() -> tuple[bool, str]:
    """Open and immediately close the current WinMM default output device."""
    try:
        return _probe_waveout_native_inner()
    except Exception as error:
        return False, f"{type(error).__name__}: {error}"


def _probe_waveout_native_inner() -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "WaveOut доступен только в Windows"

    from ctypes import wintypes

    class WaveFormat(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", wintypes.WORD),
            ("nChannels", wintypes.WORD),
            ("nSamplesPerSec", wintypes.DWORD),
            ("nAvgBytesPerSec", wintypes.DWORD),
            ("nBlockAlign", wintypes.WORD),
            ("wBitsPerSample", wintypes.WORD),
            ("cbSize", wintypes.WORD),
        ]

    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    winmm.waveOutOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.UINT,
                                  ctypes.POINTER(WaveFormat), ctypes.c_size_t,
                                  ctypes.c_size_t, wintypes.DWORD]
    winmm.waveOutOpen.restype = wintypes.UINT
    winmm.waveOutClose.argtypes = [ctypes.c_void_p]
    winmm.waveOutClose.restype = wintypes.UINT
    winmm.waveOutGetErrorTextW.argtypes = [wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    winmm.waveOutGetErrorTextW.restype = wintypes.UINT

    fmt = WaveFormat(1, 1, 8000, 16000, 2, 16, 0)  # PCM mono; no sound is played.
    handle = ctypes.c_void_p()
    result = winmm.waveOutOpen(ctypes.byref(handle), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0)
    if result:
        message = ctypes.create_unicode_buffer(256)
        winmm.waveOutGetErrorTextW(result, message, len(message))
        return False, message.value or f"WaveOut error {result}"
    winmm.waveOutClose(handle)
    return True, ""


def probe_waveout(timeout: float) -> tuple[bool, str]:
    """Run the native call out of process so a stuck driver cannot exceed the deadline."""
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe" and python.with_name("python.exe").is_file():
        python = python.with_name("python.exe")
    try:
        result = subprocess.run([str(python), "-m", "tools.SwordCounter.launcher", "--waveout-probe"],
                                capture_output=True, text=True, timeout=max(timeout, 0.001),
                                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        return False, "WaveOut probe превысил общий тайм-аут"
    except Exception as error:
        return False, f"{type(error).__name__}: {error}"
    reason = (result.stdout or result.stderr or "WaveOut недоступен").strip()
    return result.returncode == 0, "" if result.returncode == 0 else reason


def wait_for_waveout(*, probe: Callable[[float], tuple[bool, str]] = probe_waveout,
                     monotonic: Callable[[], float] = time.monotonic,
                     sleep: Callable[[float], object] = time.sleep,
                     timeout: float = WAVEOUT_PROBE_TIMEOUT) -> tuple[bool, str]:
    """Require two successful probes one second apart within the bounded timeout."""
    deadline = monotonic() + timeout
    consecutive = 0
    last_reason = "аудиовыход не обнаружен"
    while monotonic() < deadline:
        try:
            ready, reason = probe(deadline - monotonic())
        except Exception as error:
            ready, reason = False, f"{type(error).__name__}: {error}"
        if ready:
            consecutive += 1
            if consecutive >= WAVEOUT_READY_SUCCESSES:
                return True, ""
        else:
            consecutive = 0
            if reason:
                last_reason = reason
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        sleep(min(WAVEOUT_PROBE_INTERVAL, remaining))
    return False, last_reason


def find_metascalp(explicit: str | None = None, environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    candidate = explicit or environ.get(METASCALP_ENV)
    if not candidate:
        local = environ.get("LOCALAPPDATA")
        if not local:
            raise MetaScalpNotFound("LOCALAPPDATA is not set and no MetaScalp path was given")
        candidate = str(Path(local) / "MetaScalp" / "current" / METASCALP_IMAGE)
    path = Path(candidate)
    if path.name.lower() != METASCALP_IMAGE.lower() or not path.is_file():
        raise MetaScalpNotFound(f"MetaScalp executable not found: {path}")
    return path


def is_metascalp_running(run: Callable = subprocess.run) -> bool | None:
    """True/False from the local process list; None when it cannot be read (never guessed)."""
    try:
        result = run(["tasklist", "/FI", f"IMAGENAME eq {METASCALP_IMAGE}", "/FO", "CSV", "/NH"],
                     capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    wanted = f'"{METASCALP_IMAGE}"'.lower()
    return any(line.strip().lower().startswith(wanted) for line in result.stdout.splitlines())


def windowless_python(python: Path) -> Path:
    python = Path(python)
    sibling = python.with_name("pythonw.exe")
    return sibling if python.name.lower() == "python.exe" and sibling.is_file() else python


@dataclass(frozen=True)
class Deps:
    metascalp_running: Callable[[], bool | None]
    swordcounter_running: Callable[[], bool]
    waveout_ready: Callable[[], tuple[bool, str]]
    popen: Callable
    environ: Mapping[str, str]


def live_deps() -> Deps:
    return Deps(metascalp_running=is_metascalp_running, swordcounter_running=single_instance.is_running,
                waveout_ready=wait_for_waveout, popen=subprocess.Popen, environ=os.environ)


def _scrubbed(environ: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in environ.items() if k.upper() not in SECRET_ENV}


def _spawn(deps: Deps, args: list, **kwargs) -> None:
    deps.popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
               close_fds=True, creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, **kwargs)


def launch(root: Path, python: Path, metascalp_exe: Path, deps: Deps, *, dry_run: bool = False,
           out: Callable[[str], object] = print) -> int:
    """Start what is not running yet. Independent steps: one failure never blocks the other."""
    problems = 0
    prefix = "DRY-RUN: " if dry_run else ""

    if deps.swordcounter_running():
        out("SwordCounter: уже запущен, второй экземпляр не запускается.\n")
    else:
        out(f"{prefix}SwordCounter: запуск {python} -m tools.SwordCounter (папка {root})\n")
        if not dry_run:
            try:
                _spawn(deps, [str(python), "-m", "tools.SwordCounter"], cwd=str(root))
            except OSError as error:
                problems += 1
                out(f"SwordCounter: не запущен ({type(error).__name__}).\n")

    running = deps.metascalp_running()
    if running is True:
        out("MetaScalp: уже запущен, второй экземпляр не запускается.\n")
    elif running is None:
        problems += 1
        out("MetaScalp: не удалось определить, запущен ли он; второй экземпляр не запускается.\n")
    else:
        ready, reason = (True, "") if dry_run else deps.waveout_ready()
        if not ready:
            problems += 1
            out(f"MetaScalp: не запущен — аудиовыход не готов за 15 секунд ({reason}).\n")
        else:
            out(f"{prefix}MetaScalp: запуск {metascalp_exe}\n")
        if ready and not dry_run:
            try:
                _spawn(deps, [str(metascalp_exe)], cwd=str(metascalp_exe.parent),
                       env=_scrubbed(deps.environ))
            except OSError as error:
                problems += 1
                out(f"MetaScalp: не запущен ({type(error).__name__}).\n")

    return EXIT_PARTIAL if problems else EXIT_OK


def _report(message: str) -> None:
    """Console when there is one, a message box for the windowless shortcut launch."""
    if sys.stdout is not None:
        sys.stdout.write(message)
        return
    if sys.platform == "win32" and message.strip():
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message.strip(), "MetaScalp + Мечи", 0x40)
        except Exception:
            pass


def main(argv: list[str] | None = None, *, guard: single_instance.SingleInstance | None = None) -> int:
    parser = argparse.ArgumentParser(prog="SwordCounter launcher")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--metascalp-exe")
    parser.add_argument("--waveout-probe", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.waveout_probe:
        ready, reason = _probe_waveout_native()
        if not ready and sys.stdout is not None:
            sys.stdout.write(reason)
        return EXIT_OK if ready else EXIT_PARTIAL
    guard = guard or single_instance.SingleInstance(LAUNCHER_MUTEX_NAME)
    if not guard.acquire():
        return EXIT_OK
    try:
        root = Path(__file__).resolve().parents[2]
        python = windowless_python(Path(sys.executable))
        messages: list[str] = []
        try:
            exe = find_metascalp(args.metascalp_exe)
        except MetaScalpNotFound as error:
            messages.append(f"БЛОКЕР: {error}\n")
            exe = None
        if exe is None:
            # Unknown MetaScalp location: report the blocker and start nothing.
            code = EXIT_BLOCKED
        else:
            code = launch(root, python, exe, live_deps(), dry_run=args.dry_run, out=messages.append)
        if code or args.dry_run:
            _report("".join(messages))
        return code
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
