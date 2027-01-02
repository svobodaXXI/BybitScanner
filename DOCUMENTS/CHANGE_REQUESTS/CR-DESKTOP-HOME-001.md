# CR-DESKTOP-HOME-001 — Unified desktop component paths

Status: Stage 1 implementation authorized by owner (2027-01-02; PR and targeted tests only).

## Stage 1 — shared path layout, no cutover

Centralize desktop Python path calculation in one dependency-free, side-effect-free
layout (`research/local_replay_viewer/component_paths.py`). The legacy product
home remains `%LOCALAPPDATA%/BybitScanner`, with exactly the same VPSManager,
MachineTime, release, environment and cache paths. Preserve existing per-caller
missing-environment behavior, native updater validation, and release-local
fallbacks. Support describing an explicit future product home without creating
or moving anything; no environment variable, configuration file, request or
installation automatically activates it. Simulator2 is a named layout path,
not a new installer or active migration target.

Keep the PowerShell installer/shortcut hard boundary, explicit PAPER root
binding, common lifecycle locks and private Palantir identity/storage
unchanged. A layout value is not a trusted owner identity. Do not follow a new
path just because it exists, infer PAPER ownership from a desktop install,
or let a shortcut or Python process switch roots independently.

Reference: platformdirs 4.3.8, MIT,
[Windows path composition](https://github.com/tox-dev/platformdirs/blob/22089f1e1ff477037cd7b3e03ad38ae2bf251031/src/platformdirs/windows.py)
and [appdirs compatibility tests](https://github.com/tox-dev/platformdirs/blob/22089f1e1ff477037cd7b3e03ad38ae2bf251031/tests/test_comp_with_appdirs.py).
Adapt the centralized base-plus-component composition and old/new path
equivalence principle, without copying code, adding a dependency, switching
Windows folder discovery, or introducing automatic directory creation.

Stage 1 tests cover exact legacy paths, side-effect-free explicit layout, direct
script imports, installed Machine Time recognition, and private environment
fallback. Existing desktop CI exercises ZIP packaging and Windows Manager smoke.
No merge, installation, runtime changes, physical transfer, or deletion of data.

## Subsequent cutover (not authorized)

First prove a complete verified backup and dependency inventory, including old
launchers, task/registry entries, native PowerShell helpers, update ownership,
and exact active PAPER checkout. A separate owner-authorized migration must
preserve existing installations, reconcile paths and update entrypoints
together, and verify restoration without deleting the source. Keep lifecycle
locks and Palantir control/storage fixed absent a separate proven transition.
