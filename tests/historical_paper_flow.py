from contextlib import contextmanager
from unittest.mock import patch

from terminal.runtime import paper_http_server
from terminal.market_data.pattern_flow_observer import PatternFlowObserver


def create_historical_paper_observer(hub, database_path, rest, clock_ms, *, box_capture=False):
    database = database_path.resolve(strict=True)
    if (
        database.name != "paper.sqlite3"
        or not database.parent.name.startswith("historical-paper-")
    ):
        raise ValueError("Isolated historical database required")

    def create_observer(*args, **kwargs):
        if "clock_ms" in kwargs:
            raise ValueError("Unexpected clock override")
        return PatternFlowObserver(*args, clock_ms=clock_ms, **kwargs)

    with (
        patch.object(
            paper_http_server, "create_bybit_rest_session",
            return_value=rest,
        ),
        patch(
            "terminal.market_data.pattern_flow_observer.PatternFlowObserver",
            create_observer,
        ),
    ):
        return paper_http_server._paper_flow_observer(
            hub, database, enabled=True,
            wedge_capture=False, box_capture=box_capture,
        )


def bind_historical_paper_flow(owner, observer):
    def bind(runtime):
        if not runtime.store.is_owned_by_current_thread():
            raise RuntimeError("Outside serialized PAPER owner")
        runtime.bind_robot_pattern_flow_observer(
            observer.get,
            box_impulse_source_current=observer.box_impulse_source_current,
            box_impulse_observer=observer,
        )
        runtime.bind_robot_command_dispatcher(owner.call)
    owner.call(bind)

@contextmanager
def historical_box_modeled_join(observer, *, database_path, rest,
                                candidate_id, snapshot_sha256, source_ref):
    """Compare modeled overlap on a disposable PAPER owner, never live evidence.

    The production join must refuse modeled REST for PAPER. Retain the marker
    and reuse its pure overlap/absorption calculation only inside this explicit
    offline comparison. No runtime setting or production provenance gate changes.
    """
    from research.simulator_v2.simulation_flow_driver import ModeledRecentREST
    from terminal.market_data import pattern_flow_observer as flow
    from terminal.market_data.passive_box_replay import (
        _box_scope, _join_pattern_recent_prints, BoxRecentPrintJoin, BoxBoundAbsorption,
    )

    db = database_path.resolve(strict=True)
    if (db.name != "paper.sqlite3"
            or not db.parent.name.startswith("historical-paper-")
            or observer._db_path.resolve() != db
            or observer._flow_account.value != "paper"
            or observer._rest is not rest or type(rest) is not ModeledRecentREST
            or observer._started or observer._thread.is_alive()):
        raise ValueError("Isolated, synchronous historical PAPER observer required")
    original_join = flow.join_box_recent_prints
    counts = {"attempts": 0, "production_provenance_refusals": 0,
              "modeled_overlap_receipts": 0}

    def modeled_join(record, snapshot, cursor, recent_response, *,
                     window, decision_ms, simulation_account=None):
        if (observer._db_path.resolve() != db
                or observer._rest is not rest or observer._started
                or observer._thread.is_alive()
                or simulation_account is not None
                or record.trading_account_id.value != "paper"
                or record.symbol.value != rest.symbol
                or record.candidate_id != candidate_id
                or record.snapshot_sha256 != snapshot_sha256
                or record.signal_snapshot.get("source_box_candidate_id") != source_ref
                or not isinstance(recent_response, dict)
                or recent_response.get("simulation_provenance")
                    != "MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT"):
            # Never grant a receipt for an unfamiliar source or account.
            return None
        counts["attempts"] += 1
        if original_join(record, snapshot, cursor, recent_response,
                         window=window, decision_ms=decision_ms) is not None:
            raise RuntimeError("Production accepted modeled BOX REST")
        counts["production_provenance_refusals"] += 1
        scope = _box_scope(record, decision_ms)
        if scope is None:
            return None
        joined = _join_pattern_recent_prints(
            record, snapshot, cursor, recent_response, symbol=scope.symbol,
            direction=scope.direction, window=window, decision_ms=decision_ms,
        )
        if joined is None:
            return None
        counts["modeled_overlap_receipts"] += 1
        return BoxRecentPrintJoin(
            BoxBoundAbsorption(joined.candidate_id, joined.state_revision,
                               joined.snapshot_sha256, joined.symbol, joined.generation,
                               joined.available_at_ms, joined.absorption),
            joined.print_transition, joined.print_facts_sha256,
            joined.start_ms, joined.end_ms, joined.matched_prints,
        )

    with patch.object(flow, "join_box_recent_prints", modeled_join):
        yield counts
