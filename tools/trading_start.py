"""Shared Windows PAPER trading-start orchestration.

Callers own explicit authorization and target selection.
No transport, deployment, retry or independent runtime ownership.
"""
import os
import subprocess
from pathlib import Path

from tools import component_control, runtime_intent
from tools.windows_lifecycle import lifecycle_lock


def start_trading(*, root: Path, authorized: bool) -> int:
    if authorized is not True or os.name != "nt":
        return 2

    root = root.resolve()
    if root != Path(__file__).resolve().parents[1]:
        return 2

    try:
        with lifecycle_lock(root):
            env = dict(os.environ)
            if len(env.get("BYBITSCANNER_AUTOPILOT_OWNER_TOKEN", "").strip()) < 32:
                return 2
            if any(
                env.get(key, "").strip().lower()
                not in ("", "0", "false", "no", "off")
                for key in (
                    "BYBITSCANNER_MIRROR_STANDALONE_ROBOT",
                    "BYBITSCANNER_MIRROR_RETEST_ROBOT",
                )
            ):
                return 2

            sha = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                text=True, timeout=5,
            ).strip()

            result = runtime_intent.execute_runtime_intent(
                "ALL", require_telegram=True,
            )
            if not result.ok:
                return 2

            return component_control.run(
                "autopilot-paper-auto",
                sha=sha, root=root, env=env,
            )
    except Exception:
        return 2
