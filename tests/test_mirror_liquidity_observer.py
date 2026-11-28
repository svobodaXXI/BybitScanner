from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from terminal.application.mirror_liquidity_observer import first_fill_receipt
from terminal.market_data.models import BookHealth
from terminal.persistence.sqlite_store import ExecutionApplyResult
from terminal.runtime import paper_runtime


def fixture(direction="LONG"):
    d = Decimal
    account = NS(value="paper")
    symbol = NS(value="TESTUSDT")
    oid = NS(value="order")
    eid = NS(value="exec")
    side = NS(value="Buy" if direction == "LONG" else "Sell")
    stop = "99" if direction == "LONG" else "101"
    plan = dict(mode="STANDALONE", decision="ATTACHED", campaign_direction=direction,
                entry_price="100", stop_price=stop, decided_at_ms=1000)
    candidate = NS(status="APPROVED", candidate_id="candidate", state_revision=3,
                   snapshot_sha256="a" * 64, trading_account_id=account, symbol=symbol,
                   signal_snapshot={"pattern": "MIRROR"},
                   robot_state={"phase": "RETEST_DETECTED",
                                "execution": {"mirror": plan, "limit_order_id": oid.value}})
    order = NS(order_id=oid, trading_account_id=account, symbol=symbol, side=side,
               price=d("100"), quantity=d("2"), filled_quantity=d("0"))
    event = NS(exec_id=eid, order_id=oid, trading_account_id=account,
               symbol=symbol.value, side=side, executed_at_ms=1200)
    result = NS(apply_result=ExecutionApplyResult.APPLIED, order_id=oid, exec_id=eid,
                execution_event=event,
                match=NS(filled_quantity=NS(value=d("1")), vwap=NS(value=d("100"))))
    def level(price):
        return NS(price=NS(value=d(price)))
    book = NS(symbol=symbol, health=BookHealth.READY, bids=(level("99"),),
              asks=(level("101"),), received_at_ms=1100, available_depth=1,
              source_generation=1, source_sequence=2, source_update_id=3,
              source_event_at_ms=1090, source_matching_engine_cts_ms=1080)
    return candidate, order, book, result


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_stop_equality_crosses_both_directions(direction):
    receipt = first_fill_receipt(*fixture(direction), "event")
    assert receipt["classification"] == "CROSS"
    assert receipt["exec_id"] == "exec"
    assert receipt["matched_qty"] == "1"
    assert receipt["receipt_age_ms"] == 100


def test_room_and_unknown_are_distinct():
    c, o, b, r = fixture()
    b.bids[0].price.value = Decimal("99.1")
    assert first_fill_receipt(c, o, b, r, "event")["classification"] == "ROOM"
    b.source_generation = None
    assert first_fill_receipt(c, o, b, r, "event")["classification"] == "UNKNOWN"
    b.source_generation = 1
    b.received_at_ms = 100
    assert first_fill_receipt(c, o, b, r, "event")["classification"] == "UNKNOWN"


def test_unlinked_and_nonfirst_fills_excluded():
    c, o, b, r = fixture()
    o.filled_quantity = Decimal("1")
    assert first_fill_receipt(c, o, b, r, "event") is None
    o.filled_quantity = Decimal("0")
    c.robot_state["execution"]["limit_order_id"] = "other"
    assert first_fill_receipt(c, o, b, r, "event") is None
    c.robot_state["execution"]["limit_order_id"] = o.order_id.value
    c.signal_snapshot["pattern"] = "IKIGAI_BOX"
    assert first_fill_receipt(c, o, b, r, "event") is None


@pytest.mark.parametrize("enabled, failure", [(False, False), (True, False), (True, True)])
def test_owner_match_result_unchanged(enabled, failure, monkeypatch, tmp_path):
    c, o, b, r = fixture()
    matched = []
    writes = []
    def execute(**kw):
        matched.append(kw)
        return r
    def fence(symbol, orders, **kw):
        if "observed_entries" in kw:
            kw["observed_entries"][o.order_id.value] = c
        return frozenset()
    def submit(write):
        if failure:
            raise RuntimeError("diagnostics unavailable")
        writes.append(write)
        return True
    rt = NS(_account_id=o.trading_account_id, _paper_account_id=o.trading_account_id,
            _mirror_liquidity_observation=enabled, _robot_incident_dir=tmp_path,
            store=NS(load_active_paper_limits=lambda *args: (o,),
                     robot_symbol_quarantine_candidate_ids=lambda *args: ()),
            _limit_executor=NS(execute=execute),
            _robot_entry_limit_ids_fenced_by_admission=fence,
            _diagnostic_submit=submit)
    rt._observe_mirror_first_fill = lambda *args: paper_runtime.PaperRuntime._observe_mirror_first_fill(rt, *args)
    assert paper_runtime.PaperRuntime._match_limits_only(rt, o.symbol, b, "event") == 1
    assert matched == [dict(order=o, book=b, match_event_id="event")]
    assert len(writes) == int(enabled and not failure)
    assert not list(tmp_path.iterdir())
    if writes:
        writes[0]()
        assert len(list((tmp_path / "liquidity_shield").glob("*.json"))) == 1
