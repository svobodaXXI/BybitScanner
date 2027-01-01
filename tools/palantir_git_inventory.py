"""Read-only local Git summary. No network or runtime operations."""
import os
from pathlib import Path
import subprocess
import time
import sys
import signal

from tools.windows_release import ORIGINS, SHA

TRACKING = "refs/remotes/origin/stable/adfb50b-forward"


MAX_OUTPUT = 4 * 1024 * 1024



class _InventoryJob:
    def __init__(self, kernel32, handle):
        self.kernel32 = kernel32
        self.handle = handle

    def close(self):
        if self.handle:
            import ctypes

            if not self.kernel32.CloseHandle(self.handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self.handle = None

    def terminate(self):
        import ctypes

        if not self.kernel32.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())


def _bind_inventory_job(process):
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_ulonglong * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    job = _InventoryJob(kernel32, handle)
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000
    process_handle = getattr(process, "_handle", None)
    if (process_handle is None
            or not kernel32.SetInformationJobObject(
                handle, 9, ctypes.byref(info), ctypes.sizeof(info))
            or not kernel32.AssignProcessToJobObject(handle, int(process_handle))):
        error = ctypes.get_last_error()
        job.close()
        raise ctypes.WinError(error)
    return job



def _read_available(stream, limit):
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
        peek.argtypes = (
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        )
        peek.restype = wintypes.BOOL
        available = wintypes.DWORD()
        handle = msvcrt.get_osfhandle(stream.fileno())
        if not peek(handle, None, 0, None, ctypes.byref(available), None):
            error = ctypes.get_last_error()
            if error == 109:
                return b""
            raise ctypes.WinError(error)
        if not available.value:
            return None
        return os.read(stream.fileno(), min(limit, available.value))
    try:
        return os.read(stream.fileno(), limit)
    except BlockingIOError:
        return None


def bounded_run(args, *, env, stdin, capture_output, timeout, check):
    """Bound stdout and observation time without a blocking reader thread."""
    deadline = time.monotonic() + timeout
    job = None
    windows = os.name == "nt"
    command = args
    if windows:
        command = [
            sys.executable, "-I", "-S", "-c",
            "import sys, subprocess; "
            "token = sys.stdin.buffer.read(1); "
            "sys.exit(subprocess.call(sys.argv[1:], "
            "stdin=subprocess.DEVNULL) if token == b'G' else 125)",
            *args,
        ]
    process = subprocess.Popen(
        command, env=env,
        stdin=subprocess.PIPE if windows else stdin,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        bufsize=0, start_new_session=not windows,
    )
    output = bytearray()
    try:
        if windows:
            job = _bind_inventory_job(process)
            process.stdin.write(b"G")
            process.stdin.close()
        if os.name != "nt":
            os.set_blocking(process.stdout.fileno(), False)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            chunk = _read_available(
                process.stdout,
                min(65536, MAX_OUTPUT + 1 - len(output)),
            )
            if chunk is None:
                time.sleep(min(0.01, remaining))
                continue
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > MAX_OUTPUT:
                raise ValueError("Git output unproven")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        code = process.wait(timeout=remaining)
        return subprocess.CompletedProcess(args, code, bytes(output), b"")
    finally:
        try:
            if job is not None:
                try:
                    job.terminate()
                finally:
                    job.close()
            elif not windows:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)
        finally:
            if windows:
                process.stdin.close()
            process.stdout.close()


def read_inventory(root, *, runner=bounded_run):
    try:
        root = Path(root).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return {"state": "UNPROVEN"}
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    # Do not inherit system/global filters, helpers or URL rewrites.
    # Local/worktree configuration is still inspected and rejected below.
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               GIT_NO_LAZY_FETCH="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    prefix = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
              "-c", "core.untrackedCache=false", "-C", str(root)]

    def git(*args):
        result = runner(prefix + list(args), env=env, stdin=subprocess.DEVNULL,
                        capture_output=True, timeout=15, check=False)
        if result.returncode != 0 or len(result.stdout) > 4 * 1024 * 1024:
            raise ValueError("Git observation unproven")
        return result.stdout

    def revision(ref):
        value = git("rev-parse", "--verify", ref).decode("ascii").strip()
        if not SHA.fullmatch(value):
            raise ValueError("Git revision unproven")
        return value

    def git_path(*args):
        path = Path(os.fsdecode(git("rev-parse", *args).rstrip(b"\r\n")))
        if not path.is_absolute():
            raise ValueError("relative Git identity")
        return path.resolve(strict=True)

    def identity():
        private = git_path("--absolute-git-dir")
        common = git_path("--path-format=absolute", "--git-common-dir")
        marker = root / ".git"
        if marker.is_symlink() or not private.is_dir() or not common.is_dir():
            raise ValueError("ambiguous Git identity")
        if marker.is_dir():
            if private != marker.resolve(strict=True) or common != private:
                raise ValueError("wrong primary Git directory")
        elif marker.is_file():
            if private.parent != common / "worktrees":
                raise ValueError("wrong linked Git directory")
            backlink = private / "gitdir"
            if backlink.is_symlink():
                raise ValueError("ambiguous worktree backlink")
            with backlink.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("oversized worktree backlink")
            target = Path(os.fsdecode(raw.rstrip(b"\r\n")))
            if not target.is_absolute() or target.resolve(strict=True) != marker:
                raise ValueError("wrong worktree backlink")
        else:
            raise ValueError("missing Git marker")
        return private, common

    try:
        if git_path("--path-format=absolute", "--show-toplevel") != root:
            raise ValueError("wrong worktree")
        if git("remote", "get-url", "origin").decode("ascii").strip() not in ORIGINS:
            raise ValueError("wrong origin")
        # Config inspection itself does not invoke worktree filters.
        keys = git("config", "--null", "--name-only", "--list").split(b"\0")
        if keys[-1] != b"" or any(
                key.lower().startswith((b"filter.", b"diff.", b"credential."))
                or key.lower() in (b"core.hookspath", b"core.sshcommand",
                                   b"core.alternaterefscommand")
                for key in keys[:-1]):
            raise ValueError("external Git handler unproven")
        directories = identity()
        head, stable = revision("HEAD"), revision(TRACKING)
        def observe():
            return (
                git("status", "--porcelain=v1", "-z", "--untracked-files=all",
                    "--ignore-submodules=all", "--no-renames"),
                git("worktree", "list", "--porcelain", "-z"),
                git("stash", "list", "--format=%H"),
                git("show-ref"),
            )

        first = observe()
        if first != observe():
            raise ValueError("Git observation changed")
        records = first[0].split(b"\0")
        if records[-1] != b"" or any(len(row) < 4 or row[2:3] != b" " for row in records[:-1]):
            raise ValueError("invalid status")
        rows = records[:-1]
        untracked = sum(row.startswith(b"?? ") for row in rows)
        worktrees = sum(row.startswith(b"worktree ") for row in first[1].split(b"\0"))
        stashes = len(first[2].splitlines())
        if directories != identity() or (head, stable) != (revision("HEAD"), revision(TRACKING)):
            raise ValueError("revision changed")
        return {"state": "OBSERVED", "head": head, "stable_cached": stable,
                "tracked_dirty": len(rows) - untracked, "untracked": untracked,
                "worktrees": worktrees, "stashes": stashes, "truncated": True}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"state": "UNPROVEN"}
