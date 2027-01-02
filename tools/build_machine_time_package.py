"""Build a bounded, public-source local Machine Time ZIP for desktop releases.

No user files, trading credentials, VPS state, runtime databases, cache,
.git directories, virtualenv or developer workstation artifacts can enter it.
Run after npm build:replay produced the expected dist/replay.html.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
VIEWER = ROOT / "research/local_replay_viewer"
SHA = re.compile(r"[0-9a-f]{40}\Z")

# Explicit audited source manifest shared by desktop release and historical CI.
# No runtime, credential store or exchange adapters; events.py contains DTOs only.
# Scanner rules are loaded by file path, not through signal/__init__.py.
SOURCE_FILES = (
    "analyzer/__init__.py",
    "analyzer/scoring.py",
    "confirmation.py",
    "geometry/__init__.py",
    "geometry/apex.py",
    "geometry/ascending_triangle.py",
    "geometry/broadening.py",
    "geometry/broadening_chart.py",
    "geometry/candidate.py",
    "geometry/channel_preview.py",
    "geometry/characterization.py",
    "geometry/chart_projection.py",
    "geometry/compression.py",
    "geometry/debug/__init__.py",
    "geometry/debug/inspector.py",
    "geometry/debug/logger.py",
    "geometry/diamond.py",
    "geometry/double_extremum.py",
    "geometry/engine.py",
    "geometry/envelope_metrics.py",
    "geometry/evaluation.py",
    "geometry/filter.py",
    "geometry/head_shoulders.py",
    "geometry/ikigai_box.py",
    "geometry/ikigai_box_chart.py",
    "geometry/ikigai_box_completion.py",
    "geometry/ikigai_box_overlay.py",
    "geometry/l_shape.py",
    "geometry/l_shape_preview.py",
    "geometry/model.py",
    "geometry/naked_breakout_return.py",
    "geometry/naked_retest.py",
    "geometry/pair_metrics.py",
    "geometry/pre_pattern.py",
    "geometry/ranking.py",
    "geometry/reversal_patterns.py",
    "geometry/swing_segments.py",
    "geometry/touches.py",
    "geometry/trendline.py",
    "geometry/triangle_boundaries.py",
    "geometry/validation/__init__.py",
    "geometry/validation/apex.py",
    "geometry/validation/apex_quality.py",
    "geometry/validation/compression.py",
    "geometry/validation/geometry.py",
    "geometry/validation/slopes.py",
    "geometry/validation/touches.py",
    "geometry/wedge_boundaries.py",
    "geometry/wedge_control_anchor.py",
    "geometry/wedge_revision_journal.py",
    "geometry/wedge_runtime_observer.py",
    "mirror_levels/breakout.py",
    "mirror_levels/imbalance.py",
    "mirror_levels/levels.py",
    "mirror_levels/tracker.py",
    "mirror_retest_observer.py",
    "mirror_retest_robot.py",
    "mirror_retest_robot_bridge.py",
    "pattern_freshness.py",
    "pattern_robot_integration.py",
    "pivots.py",
    "research/causal_trend_geometry.py",
    "research/export_historical_replay.py",
    "research/h017_blue_open_preview.py",
    "research/h017_local_risk.py",
    "research/historical_candle_feed.py",
    "research/historical_market_replay.py",
    "research/local_replay_viewer/README.txt",
    "research/local_replay_viewer/START_LOCAL.cmd",
    "research/local_replay_viewer/box_lifecycle_smoke.py",
    "research/local_replay_viewer/component_paths.py",
    "research/local_replay_viewer/desktop_update.py",
    "research/local_replay_viewer/launch_bridge_agent.py",
    "research/local_replay_viewer/launch_environment.py",
    "research/local_replay_viewer/paper_episode_local_store.py",
    "research/local_replay_viewer/protocol_launcher.py",
    "research/local_replay_viewer/public_m5_cache.py",
    "research/local_replay_viewer/server.py",
    "research/local_replay_viewer/simulator_self_update.py",
    "research/local_replay_viewer/smoke_package.py",
    "research/local_replay_viewer/trusted-statistics-origin.txt",
    "research/simulator_v2/axis_falling_wedge_replay.py",
    "research/simulator_v2/axis_passive_scenario.py",
    "research/simulator_v2/axis_rising_wedge_followthrough.py",
    "research/simulator_v2/axis_rising_wedge_replay.py",
    "research/simulator_v2/box_backtest.py",
    "research/simulator_v2/box_historical_market.py",
    "research/simulator_v2/box_visual_replay.py",
    "research/simulator_v2/cache.py",
    "research/simulator_v2/catapult_exit_study.py",
    "research/simulator_v2/catapult_m1_stop_screen.py",
    "research/simulator_v2/causal_ingress.py",
    "research/simulator_v2/causal_timeline.py",
    "research/simulator_v2/historical_execution_flow.py",
    "research/simulator_v2/historical_orderbook.py",
    "research/simulator_v2/history.py",
    "research/simulator_v2/ikigai_observer.py",
    "research/simulator_v2/ikigai_plan_preview.py",
    "research/simulator_v2/passive_flow_replay.py",
    "research/simulator_v2/pattern_flow_replay.py",
    "research/simulator_v2/protection_ingress.py",
    "research/simulator_v2/public_m1_smoke.py",
    "research/simulator_v2/public_m5_scan.py",
    "research/simulator_v2/public_trade_archive_smoke.py",
    "research/simulator_v2/public_trade_month_smoke.py",
    "research/simulator_v2/rareusdt_box_catchup_l2_scenario.py",
    "research/simulator_v2/rareusdt_box_catchup_scenario.py",
    "research/simulator_v2/replay_performance.py",
    "research/simulator_v2/report.py",
    "research/simulator_v2/reused_geometry.py",
    "research/simulator_v2/robot_sandbox.py",
    "research/simulator_v2/session.py",
    "research/simulator_v2/simulation_flow_driver.py",
    "research/simulator_v2/simulation_flow_hub.py",
    "research/simulator_v2/taker_flow_archive.py",
    "research/simulator_v2/theusdt_box_historical_regression.py",
    "research/simulator_v2/timeline.py",
    "research/simulator_v2/trade_archive.py",
    "research/simulator_v2/trade_range.py",
    "research/simulator_v2/virtual_account.py",
    "research/simulator_v2/virtual_exchange.py",
    "research/simulator_v2/wedge_backtest.py",
    "research/simulator_v2/wedge_cli.py",
    "research/simulator_v2/wedge_observer.py",
    "research/simulator_v2/wedge_risk_preflight.py",
    "research/simulator_v2/wedge_robot_observer.py",
    "research/simulator_v2/wedge_visual_replay.py",
    "research/wilder_dmi.py",
    "retest_account_risk.py",
    "retest_calibration.py",
    "retest_campaign.py",
    "robot_candidate_store.py",
    "robot_entry_flow_evidence.py",
    "robot_entry_limit.py",
    "robot_failure_diagnostics.py",
    "robot_l_shape.py",
    "robot_market_confirmation.py",
    "robot_partial_fill.py",
    "robot_protection.py",
    "robot_restart_recovery.py",
    "robot_state_machine.py",
    "scanner_geometry_cursor.py",
    "signal/filter.py",
    "signal/quality.py",
    "signal_geometry_snapshot.py",
    "terminal/api/models.py",
    "terminal/application/account_risk_facts.py",
    "terminal/application/box_protection_finalizer.py",
    "terminal/application/command_context.py",
    "terminal/application/command_identity.py",
    "terminal/application/fill_math.py",
    "terminal/application/ikigai_box_catchup.py",
    "terminal/application/ikigai_box_first_grid.py",
    "terminal/application/ikigai_box_plan_persistence.py",
    "terminal/application/models.py",
    "terminal/application/normalization.py",
    "terminal/application/paper_account_risk.py",
    "terminal/application/paper_context.py",
    "terminal/application/paper_daily_equity.py",
    "terminal/application/paper_order_entry.py",
    "terminal/application/pretrade_guard.py",
    "terminal/application/robot_admission.py",
    "terminal/application/robot_admission_catchup.py",
    "terminal/application/robot_autopilot.py",
    "terminal/application/robot_autopilot_shadow.py",
    "terminal/application/robot_breakout_monitor.py",
    "terminal/application/robot_late_admission.py",
    "terminal/application/robot_late_admission_market.py",
    "terminal/application/robot_manual_close_proof.py",
    "terminal/application/robot_portfolio.py",
    "terminal/application/robot_protection_coverage.py",
    "terminal/application/robot_protection_health.py",
    "terminal/application/robot_protection_owner.py",
    "terminal/application/robot_recovery.py",
    "terminal/application/robot_reentry_adapter.py",
    "terminal/application/robot_reentry_thesis.py",
    "terminal/application/robot_trade_ledger.py",
    "terminal/application/triangle_impulse_entry.py",
    "terminal/domain/models.py",
    "terminal/domain/policies.py",
    "terminal/domain/states.py",
    "terminal/exchange/events.py",
    "terminal/market_data/ikigai_box_reversal_research.py",
    "terminal/market_data/impulse_observation.py",
    "terminal/market_data/impulse_producer.py",
    "terminal/market_data/liquidation_observation.py",
    "terminal/market_data/models.py",
    "terminal/market_data/passive_box_replay.py",
    "terminal/market_data/pattern_flow_observer.py",
    "terminal/market_data/pattern_flow_shadow_evidence.py",
    "terminal/market_data/private_box_host_evidence.py",
    "terminal/market_data/research_l2_rest_anchor.py",
    "terminal/market_data/sustained_absorption.py",
    "terminal/paper/box_ownership.py",
    "terminal/paper/ikigai_box_plan.py",
    "terminal/paper/matching.py",
    "terminal/persistence/schema.py",
    "terminal/persistence/source_terminal_events.py",
    "terminal/persistence/sqlite_store.py",
    "terminal/protection_timing.py",
    "wedge/__init__.py",
    "wedge/analyzer.py",
    "wedge/classifier.py",
    "wedge/detector.py",
    "wedge/integrity.py",
    "wedge/potential.py",
    "wedge/quality.py",
    "wedge/result.py",
    "wedge/scoring.py",
)
ROOT_ALIASES = (
    "server.py",
    "public_m5_cache.py",
    "protocol_launcher.py",
    "launch_bridge_agent.py",
    "desktop_update.py",
    "simulator_self_update.py",
    "paper_episode_local_store.py",
    "component_paths.py",
    "smoke_package.py",
    "box_lifecycle_smoke.py",
    "START_LOCAL.cmd",
    "README.txt",
    "trusted-statistics-origin.txt",
)


def package(output: Path, sha: str) -> int:
    if not SHA.fullmatch(sha):
        raise ValueError("invalid_release_sha")
    if not (VIEWER / "dist/replay.html").is_file():
        raise ValueError("standalone_replay_assets_not_built")
    listing = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z"])
    tracked = {p.decode("utf-8") for p in listing.split(b"\0") if p}
    entries: dict[str, bytes] = {}
    for relative in SOURCE_FILES:
        rel = Path(relative)
        source = ROOT / rel
        if (rel.is_absolute() or ".." in rel.parts or relative not in tracked
                or not source.is_file()
                or any((ROOT / Path(*rel.parts[:i])).is_symlink()
                       for i in range(1, len(rel.parts) + 1))):
            raise ValueError("missing_or_unsafe_package_source_" + relative)
        if relative.startswith("terminal/runtime/") or (
            relative.startswith("terminal/exchange/")
            and relative != "terminal/exchange/events.py"
        ) or relative == "terminal/persistence/credential_store.py":
            raise ValueError("private_runtime_source_in_package")
        entries[relative] = source.read_bytes()
    for name in ROOT_ALIASES:
        entries[name] = entries["research/local_replay_viewer/" + name]
    dist = VIEWER / "dist"
    for file in dist.rglob("*"):
        if file.is_symlink():
            raise ValueError("untrusted_dist_symlink")
        if file.is_file():
            rel = file.relative_to(VIEWER).as_posix()
            entries[rel] = file.read_bytes()
    # Non-secret trusted endpoint is shipped from this exact reviewed source,
    # never inferred from an incoming protocol URI or copied from a web page.
    # The distinct owner-device tokens are NOT bundled.
    pinned = entries.get("trusted-statistics-origin.txt")
    if pinned is None or len(pinned) > 128 or not pinned.startswith(b"https://"):
        raise ValueError("reviewed_statistics_origin_not_bundled")
    entries["desktop-build-sha.txt"] = (sha + "\n").encode("ascii")
    if any(p.startswith(("simulator-v2-data/", "paper-episode-facts/",
                         "public-m5-cache/", ".wedge-python/"))
           for p in entries):
        raise ValueError("protected_user_state_in_package")
    if len(entries) > 5000 or sum(len(x) for x in entries.values()) > 220_000_000:
        raise ValueError("package_size_unbounded")
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, "x", compression=ZIP_DEFLATED, compresslevel=8) as zipf:
        for rel, data in sorted(entries.items()):
            zipf.writestr("MachineTime/" + rel, data)
    return len(entries)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print("MACHINE_TIME_PACKAGE_FILES=" + str(package(args.output, args.sha)))


if __name__ == "__main__":
    main()
