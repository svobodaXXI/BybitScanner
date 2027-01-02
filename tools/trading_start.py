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
                "ALL", require_telegram=True, expected_build_sha=sha,
            )
            if (not result.ok or not isinstance(result.process_instance_id, str)
                    or not result.process_instance_id):
                return 2

            return component_control.run(
                "autopilot-paper-auto",
                sha=sha, root=root, env=env,
                expected_instance=result.process_instance_id,
            )
    except Exception:
        return 2


def main(argv=None):
    import sys
    args = sys.argv[1:] if argv is None else argv
    if args != ["--confirm-paper-auto"]:
        print("TRADING_START_BLOCKED: explicit confirmation required")
        return 2
    result = start_trading(
        root=Path(__file__).resolve().parents[1], authorized=True,
    )
    if result == 0:
        print("COMPONENT_POSTCONDITION=trading-start", flush=True)
    else:
        print("TRADING_START_UNPROVEN; no retry", flush=True)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
