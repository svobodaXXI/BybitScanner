"""Local-only read of the existing PAPER Diary Finrez HTTP projection.

This is not a VPS diagnostic operation or a trading/runtime control.
The running backend already owns the account, provenance, closed-trade
reconstruction and exact Robot pattern proof.
"""
from __future__ import annotations

import json
from urllib.request import ProxyHandler, build_opener

from terminal.diary.palantir_closed_trade_selection import (
    select_profitable_robot_replay_examples,
)

_FINREZ_URL = (
    "http://127.0.0.1:8765/api/diary/ticker-finrez"
    "?account_id=paper&owner=ROBOT&period=ALL"
)
_MAX_BYTES = 4_000_000


def find_local_paper_replay_examples(*, limit: int = 10, opener=None):
    """Reuse the current localhost Finrez reader, without accessing files or mutating state."""
    # Do not let a configured system proxy redirect the localhost read.
    client = opener if opener is not None else build_opener(ProxyHandler({}))
    with client.open(_FINREZ_URL, timeout=3) as response:
        if response.status != 200:
            raise ValueError("local PAPER Diary unavailable")
        raw = response.read(_MAX_BYTES + 1)
    if not raw or len(raw) > _MAX_BYTES:
        raise ValueError("local PAPER Diary response unavailable or oversized")
    data = json.loads(raw)
    if type(data) is not dict or data.get("ok") is not True:
        raise ValueError("local PAPER Diary evidence unavailable")
    return select_profitable_robot_replay_examples(data, limit=limit)


def main() -> int:
    try:
        # Fixed localhost scope; no arbitrary URL, file path, database or SQL input.
        print(json.dumps(find_local_paper_replay_examples(), ensure_ascii=False))
        return 0
    except (OSError, ValueError, UnicodeError) as exc:
        # Do not confuse an inaccessible backend with zero qualifying trades.
        print(json.dumps({"state": "UNKNOWN", "reason": type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
