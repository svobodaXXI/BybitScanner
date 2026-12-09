"""MIRROR Scanner cards are observational, not a PAPER admission verdict."""

from mirror_scanner import mirror_caption


def test_caption_does_not_claim_paper_authorization_or_denial():
    row = {
        "symbol": "0GUSDT",
        "timeframe": "5",
        "breakout": {},
        "breakout_evidence": {},
        "level_label": "L-shape lower",
        "level": {
            "anchors": [(0, 1.0)],
            "boundary": {"slope_per_ms": 0, "anchor_price": 1.0},
        },
        "first_retest_text": "—",
        "imbalance_text": "—",
        "sources_text": "L-shape",
    }
    for kind in ("breakout", "first_retest"):
        caption = mirror_caption(row, kind)
        assert "PAPER-допуск" not in caption
        assert "🪞 0GUSDT · 5m\nИсточник не подтверждён" == caption


def test_caption_origin_is_independent_of_retest_and_slope():
    row = {"symbol": "OGUSDT", "timeframe": "5",
           "level": {"source": "swing_zone"}}
    assert mirror_caption(row, "breakout") == (
        "🪞 OGUSDT · 5m\nГоризонтальный зеркальный уровень\nСмена роли не подтверждена"
    )
    row["level"] = {"source": "pattern_boundary", "pattern": "Rising Wedge",
                    "boundary": {"slope_per_ms": 0}}
    assert mirror_caption(row, "breakout") == (
        "🪞 OGUSDT · 5m\nГраница паттерна · Rising Wedge"
    )
