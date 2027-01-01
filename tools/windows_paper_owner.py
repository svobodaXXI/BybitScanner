"""Canonical local PAPER checkout binding, independent of GUI and responder."""
import os
from pathlib import Path

PAPER_ROOT_BINDING = "paper-runtime-root.txt"

def local_paper_root(env=None) -> Path:
    """Read the explicit owner binding written by the shortcut cutover.

    No workspace/executable-directory fallback: a GUI build and a trading
    checkout are independent installations (including versioned GUI installs).
    """
    env = os.environ if env is None else env
    appdata = env.get("LOCALAPPDATA")
    if not appdata or not Path(appdata).is_absolute():
        raise ValueError("PC_PAPER_OWNER_UNBOUND")
    binding = Path(appdata) / "BybitScanner" / "VPSManager" / PAPER_ROOT_BINDING
    try:
        if binding.is_symlink() or not binding.is_file():
            raise ValueError("PC_PAPER_OWNER_UNBOUND")
        with binding.open("rb") as stream:
            raw = stream.read(4097)
        if not raw or len(raw) > 4096:
            raise ValueError("PC_PAPER_OWNER_UNPROVEN")
        value = raw.decode("utf-8")
        # A local path passed to cmd.exe must not contain shell expansions
        # or control characters; no relative, UNC or device paths.
        if (any(ord(c) < 32 or c in '"%&|<>^()!' for c in value)
                or value.startswith(("\\", "//"))):
            raise ValueError("PC_PAPER_OWNER_UNPROVEN")
        root = Path(value)
        if (not root.is_absolute() or root.resolve(strict=True) != root
                or not root.is_dir() or not (root / ".git").exists()
                or not all((root / name).is_file() and not (root / name).is_symlink()
                           for name in ("start_robot_runtime.bat", "stop_robot_runtime.bat"))):
            raise ValueError("PC_PAPER_OWNER_UNPROVEN")
        return root
    except (OSError, UnicodeError, RuntimeError) as exc:
        raise ValueError("PC_PAPER_OWNER_UNPROVEN") from exc

