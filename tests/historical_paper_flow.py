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
