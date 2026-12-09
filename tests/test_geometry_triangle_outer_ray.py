"""PENGSTOCKUSDT owner upper-ray evidence; no historical decision claim."""
import hashlib
import json
from pathlib import Path
import unittest

import pandas as pd
import geometry.engine as engine
from geometry.candidate import build_candidate_lines
from geometry.filter import filter_candidates
from geometry.triangle_boundaries import build_triangle_only_lines, local_alternation_pivots
from pivots import find_pivots
from wedge.analyzer import _freshness_predicate

FIXTURE = Path(__file__).parent / "fixtures/geometry_gold/PENGSTOCKUSDT_5m_upper_ray_20261125.json"


class TriangleOuterRayEvidence(unittest.TestCase):
    def test_owner_upper_contact_and_native_candidates(self):
        f = json.loads(FIXTURE.read_text(encoding="utf-8"))
        rows = f["ohlc_int"]
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         f["ohlc_int_sha256"])
        self.assertEqual(len(rows),199)
        frame = pd.DataFrame(rows,columns=["open","high","low","close"])/f["price_scale"]
        frame["time"] = [f["first_open_ms"]+i*f["step_ms"] for i in range(len(frame))]
        frame["volume"] = 0.
        frame = frame.iloc[:f["as_of_index"]+1].copy()
        def breaches(a,b,end):
            x,y = frame.iloc[a].high,frame.iloc[b].high
            return [i for i in range(a,end+1)
                    if frame.iloc[i].high > x+(y-x)*(i-a)/(b-a)+1e-10]
        self.assertEqual(breaches(157,190,196),[191,194])
        self.assertEqual(breaches(157,194,196),[])
        raw_highs,raw_lows = find_pivots(frame.copy(),min_change=0)
        highs,lows = find_pivots(frame.copy())
        qh,ql = local_alternation_pivots(frame,len(frame)-1)
        self.assertIn(157,[p["index"] for p in highs])
        self.assertIn(190,[p["index"] for p in raw_highs])
        self.assertNotIn(194,[p["index"] for p in raw_highs])
        self.assertNotIn(196,[p["index"] for p in raw_lows])
        upper,lower = filter_candidates(build_candidate_lines(highs)),filter_candidates(build_candidate_lines(lows))
        tu,tl = build_triangle_only_lines(highs,lows,upper,lower,len(frame)-1,candles=frame,
                                           max_span=round(len(frame)*engine.GEOMETRY_MAX_STRUCTURE_SPAN_RATIO))
        def starts(pool,anchor):
            return sorted({(p["anchor_index"],p["second_index"],p["points"][-1]["index"])
                           for p in pool if p["anchor_index"]==anchor})
        winner = engine.analyze_geometry(highs,lows,len(frame)-1,frame,_freshness_predicate)
        observed = None
        if winner is not None:
            observed = dict(anchors=[winner.upper_line["anchor_index"],winner.upper_line["second_index"],
                                     winner.lower_line["anchor_index"],winner.lower_line["second_index"]],
                            start=winner.start_index,end=winner.end_index,
                            sequence=winner.pair_metrics.get("anchor_sequence"),
                            validation=winner.validation,
                            mode=winner.pair_metrics.get("geometry_mode"))
        from geometry.triangle_boundaries import build_closed_wick_triangle_pairs
        from geometry.evaluation import evaluate_candidate_pair
        from wedge.detector import detect_structure
        self.assertIsNotNone(observed)
        self.assertEqual(observed["anchors"],f["corrected_anchors"])
        self.assertEqual(observed["start"],155)
        self.assertEqual(observed["end"],196)
        self.assertTrue(detect_structure(winner,candles=frame)["detected"])
        pairs=build_closed_wick_triangle_pairs(highs,lows,frame,len(frame)-1,max_span=round(len(frame)*engine.GEOMETRY_MAX_STRUCTURE_SPAN_RATIO))
        anchors=lambda u,l:[u["anchor_index"],u["second_index"],l["anchor_index"],l["second_index"]]
        correct=[(u,l) for u,l in pairs if anchors(u,l)==f["corrected_anchors"]]
        self.assertEqual(len(correct),1)
        u,l=correct[0]
        self.assertEqual(u["points"][-1]["contact_kind"],"CLOSED_WICK_NOT_CONFIRMED_PIVOT")
        self.assertEqual(l["points"][-1]["contact_kind"],"CLOSED_WICK_NOT_CONFIRMED_PIVOT")
        for candidate in (u,l):
            self.assertGreater(candidate["line"]["confirmation_error_percent"],0)
            self.assertGreater(candidate["line"]["error_max"],0)
        direct=evaluate_candidate_pair(u,l,highs=highs,lows=lows,current_index=len(frame)-1,candles=frame)
        self.assertIsNotNone(direct)
        print("PENGSTOCK_WICK_DIRECT",json.dumps(dict(validation=direct.validation,
              sequence=direct.pair_metrics["anchor_sequence"],end=direct.end_index,
              fresh=engine._is_candidate_fresh(direct,_freshness_predicate),
              detection=detect_structure(direct,candles=frame)),default=str))
        self.assertTrue(direct.validation["valid"],direct.validation)
        self.assertTrue(engine._is_anchor_sequence_valid(direct),direct.pair_metrics)
        self.assertTrue(engine._is_candidate_local(direct,len(frame)-1))
        self.assertTrue(engine._is_boundary_structurally_valid(direct))
        self.assertTrue(engine._is_candidate_fresh(direct,_freshness_predicate))
        self.assertTrue(detect_structure(direct,candles=frame)["detected"])
        self.assertEqual(direct.end_index,196)
        future=frame.copy()
        future.loc[len(frame)]={"open":1000,"high":1000,"low":1,"close":1,"time":int(frame.time.iloc[-1])+f["step_ms"],"volume":0}
        self.assertEqual([anchors(u,l) for u,l in pairs],
          [anchors(u,l) for u,l in build_closed_wick_triangle_pairs(highs,lows,future,len(frame)-1,max_span=round(len(frame)*engine.GEOMETRY_MAX_STRUCTURE_SPAN_RATIO))])
        self.assertFalse(any(anchors(u,l)==f["corrected_anchors"] for u,l in
          build_closed_wick_triangle_pairs(highs,lows,frame,193)))
        print("PENGSTOCK_NATIVE",json.dumps(dict(raw_highs=[p["index"] for p in raw_highs],
              raw_lows=[p["index"] for p in raw_lows], local_highs=[p["index"] for p in qh],
              local_lows=[p["index"] for p in ql], upper=starts(upper,157),lower=starts(lower,155),
              triangle_upper=starts(tu,157),triangle_lower=starts(tl,155),winner=observed),
              default=str,sort_keys=True))



class ConfirmedBoundaryEvidence(unittest.TestCase):
    def test_bmt_confirmed_short_outer_contact(self):
        from geometry.wedge_boundaries import build_strict_wedge_support_lines
        from geometry.evaluation import evaluate_candidate_pair
        f = json.loads((FIXTURE.parent / "BMTUSDT_1m_confirmed_boundary_20261125.json").read_text())
        rows = f["ohlc_int"]
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         f["ohlc_int_sha256"])
        frame = pd.DataFrame(rows,columns=["open","high","low","close"])/f["price_scale"]
        frame["time"] = [f["first_open_ms"]+i*f["step_ms"] for i in range(len(frame))]
        frame["volume"] = 0.
        frame = frame.iloc[:f["as_of_index"]+1].copy()
        rh,rl = find_pivots(frame.copy(),min_change=0)
        highs,lows = find_pivots(frame.copy())
        qh,ql = local_alternation_pivots(frame,len(frame)-1)
        for ix in (148,162,184):
            self.assertIn(ix,[x["index"] for x in rh])
        for ix in (146,179):
            self.assertIn(ix,[x["index"] for x in rl])
        def breaches(a,b,side,end):
            x,y = frame.iloc[a][side],frame.iloc[b][side]
            sign=1 if side=="high" else -1
            return [i for i in range(a,end+1)
                    if sign*(frame.iloc[i][side]-x-(y-x)*(i-a)/(b-a))>1e-12]
        self.assertEqual(breaches(148,184,"high",184),[161,162,163,165])
        self.assertEqual(breaches(148,162,"high",179),[])
        self.assertEqual(breaches(146,179,"low",179),[])
        upper,lower = filter_candidates(build_candidate_lines(highs)),filter_candidates(build_candidate_lines(lows))
        tu,tl = build_triangle_only_lines(highs,lows,upper,lower,len(frame)-1,candles=frame,
                                           max_span=round(len(frame)*engine.GEOMETRY_MAX_STRUCTURE_SPAN_RATIO))
        wu,wl = build_strict_wedge_support_lines(highs,lows,upper,lower,frame,len(frame)-1)
        def contacts(pool,a):
            return sorted({(p["anchor_index"],p["second_index"],p["points"][-1]["index"]) for p in pool if p["anchor_index"]==a})
        local_u=build_candidate_lines(qh,min_line_span=1)
        local_l=build_candidate_lines(ql,min_line_span=1)
        pick=lambda pool,a,b:next((x for x in pool if (x["anchor_index"],x["second_index"])==(a,b)),None)
        u,v=pick(local_u,148,162),pick(local_l,146,179)
        direct=None
        if u is not None and v is not None:
            g=evaluate_candidate_pair(u,v,highs=highs,lows=lows,current_index=len(frame)-1,candles=frame)
            if g is not None:
                direct=dict(validation=g.validation,sequence=g.pair_metrics.get("anchor_sequence"),
                    compression=g.compression,mode=g.pair_metrics.get("geometry_mode"),end=g.end_index,
                    fresh=engine._is_candidate_fresh(g,_freshness_predicate),
                    boundary=engine._is_boundary_structurally_valid(g))
        # The candidate is supported by confirmed local pivots but does not
        # satisfy the existing apex-extension limit. Do not tune a threshold
        # or extend END just to reproduce the historical manual drawing.
        self.assertIsNotNone(direct)
        self.assertIn("apex_quality",direct["validation"]["failed_checks"])
        apex_quality=direct["validation"]["checks"]["apex_quality"]
        self.assertEqual(apex_quality["reason"],"Apex extension too large")
        self.assertGreater(apex_quality["details"]["ratio"],3.0)
        self.assertEqual(direct["end"],186)
        self.assertTrue(direct["sequence"]["valid"])
        winner=engine.analyze_geometry(highs,lows,len(frame)-1,frame,_freshness_predicate)
        print("BMT_NATIVE",json.dumps(dict(local_highs=[x["index"] for x in qh],
            local_lows=[x["index"] for x in ql],upper=contacts(upper,148),lower=contacts(lower,146),
            triangle_upper=contacts(tu,148),triangle_lower=contacts(tl,146),
            strict_upper=contacts(wu,148),strict_lower=contacts(wl,146),
            local_upper=contacts(local_u,148),local_lower=contacts(local_l,146),
            direct=direct,winner=None if winner is None else [winner.upper_line["anchor_index"],
                winner.upper_line["second_index"],winner.lower_line["anchor_index"],
                winner.lower_line["second_index"],winner.start_index,winner.end_index]),default=str,sort_keys=True))



class ConfirmedNonStrictHullEvidence(unittest.TestCase):
    def test_usual_owner_adjacent_clean_pair(self):
        from unittest.mock import patch
        from geometry.evaluation import evaluate_candidate_pair
        f = json.loads((FIXTURE.parent / "USUALUSDT_5m_adjacent_boundary_20261125.json").read_text())
        rows = f["ohlc_int"]
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         f["ohlc_int_sha256"])
        frame = pd.DataFrame(rows,columns=["open","high","low","close"])/f["price_scale"]
        frame["time"]=[f["first_open_ms"]+i*f["step_ms"] for i in range(len(frame))]
        frame["volume"]=0.
        frame=frame.iloc[:f["as_of_index"]+1].copy()
        highs,lows=find_pivots(frame.copy())
        for points,indices in ((highs,(120,189)),(lows,(123,167))):
            self.assertTrue(all(i in [p["index"] for p in points] for i in indices))
        for side,a,b,sign in (("high",120,189,1),("low",123,167,-1)):
            x,y=frame.iloc[a][side],frame.iloc[b][side]
            self.assertEqual([i for i in range(a,190)
                if sign*(frame.iloc[i][side]-x-(y-x)*(i-a)/(b-a))>1e-12],[])
        pick=lambda pool,a,b:next((p for p in pool if (p["anchor_index"],p["second_index"])==(a,b)),None)
        upper=pick(filter_candidates(build_candidate_lines(highs)),120,189)
        lower=pick(build_candidate_lines(lows,min_confirmations=1),123,167)
        self.assertIsNotNone(upper)
        self.assertIsNotNone(lower)
        self.assertEqual(lower["confirmations"],1)
        direct=evaluate_candidate_pair(upper,lower,highs=highs,lows=lows,current_index=len(frame)-1,candles=frame)
        observed=None if direct is None else dict(
            validation=direct.validation,sequence=direct.pair_metrics.get("anchor_sequence"),
            boundary=engine._is_boundary_structurally_valid(direct),
            local=engine._is_candidate_local(direct,len(frame)-1),
            fresh=engine._is_candidate_fresh(direct,_freshness_predicate),end=direct.end_index)
        native_calls=[]
        comparison=[]
        compared_models={}
        native=engine.evaluate_candidate_pair
        def trace(u,l,*args,**kwargs):
            anchors=[u["anchor_index"],u["second_index"],l["anchor_index"],l["second_index"]]
            g=native(u,l,*args,**kwargs)
            if anchors==f["corrected_anchors"]:
                native_calls.append(True)
            if g is not None and anchors in (f["corrected_anchors"],f["original_anchors"]):
                from geometry.envelope_metrics import evaluate_strict_wedge_wicks
                compared_models[tuple(anchors)]=g
                seq=g.pair_metrics.get("anchor_sequence")
                comparison.append(dict(anchors=anchors,sequence=seq,
                    mode=g.pair_metrics.get("geometry_mode"),
                    score=engine.rank_geometry(g),body_breaches=engine._body_zone_breach_count(g),
                    strict_wick_exception=g.pair_metrics.get("strict_wick_exception_index"),
                    wicks={side:evaluate_strict_wedge_wicks(getattr(g,side+"_line"),frame,side,
                        g.end_index,len(frame)-1) for side in ("upper","lower")},
                    fresh=engine._is_candidate_fresh(g,_freshness_predicate),
                    validation=g.validation.get("valid"),end=g.end_index))
            return g
        with patch.object(engine,"evaluate_candidate_pair",side_effect=trace):
            winner=engine.analyze_geometry(highs,lows,len(frame)-1,frame,_freshness_predicate)
        print("USUAL_NATIVE",json.dumps(dict(direct=observed,native_calls=len(native_calls),comparison=comparison,
            winner=None if winner is None else [winner.upper_line["anchor_index"],
                winner.upper_line["second_index"],winner.lower_line["anchor_index"],
                winner.lower_line["second_index"],winner.start_index,winner.end_index]),default=str,sort_keys=True))
        # Do not conflate geometric containment with otherwise valid admission.
        self.assertIsNotNone(observed, "Owner pair must survive direct native evaluation before generator change")
        self.assertTrue(observed["validation"]["valid"],observed)
        self.assertTrue(observed["sequence"]["valid"],observed)
        self.assertTrue(all(observed[k] for k in ("boundary","local","fresh")),observed)
        self.assertTrue(native_calls,"Otherwise valid owner pair lost before native evaluation")
        self.assertIsNotNone(winner)
        self.assertEqual([winner.upper_line["anchor_index"],winner.upper_line["second_index"],
                          winner.lower_line["anchor_index"],winner.lower_line["second_index"]],
                         f["corrected_anchors"])
        from geometry.wedge_boundaries import build_wedge_hull_support_lines, wedge_hull_pair_allowed, prefer_recovered_wedge_hulls
        from copy import deepcopy
        from wedge.detector import detect_structure
        def ranked(g):
            return dict(geometry=g,mode_priority=1,fresh=True,strict_wick_exception=False,
                        body_breaches=engine._body_zone_breach_count(g),score=engine.rank_geometry(g))
        previous=ranked(compared_models[tuple(f["original_anchors"])])
        corrected=ranked(compared_models[tuple(f["corrected_anchors"])])
        self.assertEqual(corrected["geometry"].pair_metrics["wedge_hull_support"],"lower")
        self.assertEqual(prefer_recovered_wedge_hulls([previous,corrected],frame),[corrected])
        self.assertEqual(prefer_recovered_wedge_hulls([corrected,previous],frame),[corrected])
        self.assertEqual(prefer_recovered_wedge_hulls([corrected],frame),[])
        self.assertEqual(prefer_recovered_wedge_hulls(
            [corrected],frame,comparison_only=[previous]),[corrected])
        self.assertEqual(prefer_recovered_wedge_hulls(
            [],frame,comparison_only=[previous]),[])
        self.assertEqual(prefer_recovered_wedge_hulls(
            [corrected],None,comparison_only=[previous]),[])
        self.assertFalse(previous["geometry"].pair_metrics["anchor_sequence"]["valid"])
        self.assertEqual(previous["geometry"].pair_metrics["anchor_sequence"]["countertrend_start_witness"],120)
        self.assertEqual(prefer_recovered_wedge_hulls([previous,corrected],None),[previous])
        for field,value in (("fresh",False),("mode_priority",0),("body_breaches",1)):
            self.assertEqual(prefer_recovered_wedge_hulls([previous,dict(corrected,**{field:value})],frame),[previous])
        different=deepcopy(corrected)
        different["geometry"].pair_metrics["anchor_sequence"]["impulse_origin_index"]=116
        self.assertEqual(prefer_recovered_wedge_hulls([previous,different],frame),[previous])
        detected=detect_structure(winner,candles=frame)
        self.assertTrue(detected["detected"],detected)
        self.assertEqual(detected["pattern"],"Falling Wedge")
        print("USUAL_DETECTION",json.dumps(detected,default=str,sort_keys=True))
        for mirrored in (False,True):
            with self.subTest(mirrored=mirrored):
                if mirrored:
                    # Reflect near the original quote scale: a 0.03 ceiling
                    # increases price enough to turn two additional pivots
                    # into percentage-tolerance confirmations. This fixture
                    # must retain the actual one-forward-contact hull premise.
                    ceiling=0.0212
                    bars=frame.copy()
                    for key,source in (("high","low"),("low","high"),("open","open"),("close","close")):
                        bars[key]=ceiling-frame[source]
                    hs=[dict(p,price=ceiling-p["price"],type="high") for p in lows]
                    ls=[dict(p,price=ceiling-p["price"],type="low") for p in highs]
                else:
                    bars,hs,ls=frame,highs,lows
                strict=pick(build_candidate_lines(ls if mirrored else hs),120,189)
                self.assertIsNotNone(strict)
                self.assertEqual(strict["confirmations"],2)
                reference_hull=pick(build_candidate_lines(hs if mirrored else ls,min_confirmations=1),123,167)
                self.assertIsNotNone(reference_hull)
                self.assertEqual(reference_hull["confirmations"],1)
                hu,hl=build_wedge_hull_support_lines(hs,ls,[] if mirrored else [strict],
                                                   [strict] if mirrored else [],bars,len(bars)-1)
                hull=pick(hu if mirrored else hl,123,167)
                self.assertIsNotNone(hull)
                u,v=(hull,strict) if mirrored else (strict,hull)
                allowed=lambda x,y,b,cut=len(bars)-1: wedge_hull_pair_allowed(x,y,hs,ls,b,cut)
                self.assertTrue(allowed(u,v,bars))
                self.assertFalse(allowed(u,v,None))
                self.assertFalse(allowed(u,v,bars,188))
                other=dict(strict,triangle_only=True)
                self.assertFalse(allowed(hull,other,bars) if mirrored else allowed(other,hull,bars))
                other=dict(strict,strict_wedge_support="lower" if mirrored else "upper")
                self.assertFalse(allowed(hull,other,bars) if mirrored else allowed(other,hull,bars))
                # A real outside wick before END must veto the extra edge;
                # an excursion after END must not change frozen evidence.
                key="high" if mirrored else "low"
                change=1.0 if mirrored else 0.000001
                outside=bars.copy()
                outside.loc[150,key]=change
                self.assertFalse(allowed(u,v,outside))
                outside=bars.copy()
                outside.loc[190,key]=change
                self.assertTrue(allowed(u,v,outside))



class MandatoryControlContactEvidence(unittest.TestCase):
    def test_native_dna_control_contact_precedes_opposite_extreme(self):
        # Owner editor DNAUSDT M5, source-original:1722e94cf08c4ce9c7f71944.
        # Frozen 199-bar OHLC projection; archive bars digest:
        # c6fdb3f8bdd7a5c53d614c5444e3fc0cd817f88cf86e79b4b924903b68ed4fe8.
        from unittest.mock import patch
        from geometry.wedge_boundaries import (
            build_wedge_hull_support_lines, control_anchor_pair_allowed,
            prefer_mandatory_control_contacts,
        )
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        rows = [list(map(int, x.split(","))) for x in """1559,1575,1559,1566 1566,1568,1563,1563 1563,1575,1563,1572 1572,1575,1570,1570 1570,1582,1569,1581 1581,1585,1576,1581 1581,1584,1576,1580 1580,1586,1568,1576 1576,1579,1573,1574 1574,1576,1571,1571
1571,1600,1568,1589 1589,1589,1580,1580 1580,1591,1579,1582 1582,1585,1577,1585 1585,1593,1582,1593 1593,1595,1586,1586 1586,1588,1562,1577 1577,1582,1574,1576 1576,1595,1576,1588 1588,1588,1571,1577
1577,1581,1575,1575 1575,1577,1574,1577 1577,1580,1560,1568 1568,1570,1562,1565 1565,1565,1553,1560 1560,1567,1559,1566 1566,1567,1562,1566 1566,1566,1562,1565 1565,1566,1562,1566 1566,1573,1563,1570
1570,1585,1566,1585 1585,1585,1572,1574 1574,1577,1569,1575 1575,1592,1575,1579 1579,1582,1576,1576 1576,1585,1576,1584 1584,1590,1583,1590 1590,1592,1584,1588 1588,1595,1588,1590 1590,1592,1585,1586
1586,1595,1585,1589 1589,1600,1589,1597 1597,1606,1578,1581 1581,1586,1575,1586 1586,1587,1582,1582 1582,1585,1576,1581 1581,1597,1580,1586 1586,1593,1584,1586 1586,1589,1576,1581 1581,1593,1580,1592
1592,1592,1581,1586 1586,1587,1581,1586 1586,1586,1579,1582 1582,1583,1576,1578 1578,1582,1570,1582 1582,1587,1569,1581 1581,1630,1581,1615 1615,1619,1603,1609 1609,1628,1607,1622 1622,1625,1612,1612
1612,1661,1610,1646 1646,1652,1615,1625 1625,1636,1623,1633 1633,1642,1628,1639 1639,1643,1630,1642 1642,1644,1626,1627 1627,1630,1615,1618 1618,1630,1618,1628 1628,1632,1615,1629 1629,1638,1629,1638
1638,1647,1613,1633 1633,1639,1631,1634 1634,1643,1633,1636 1636,1646,1617,1631 1631,1636,1625,1636 1636,1636,1628,1629 1629,1629,1620,1622 1622,1627,1619,1623 1623,1625,1606,1613 1613,1634,1610,1634
1634,1641,1624,1629 1629,1647,1629,1643 1643,1686,1638,1668 1668,1715,1663,1708 1708,1714,1680,1687 1687,1690,1672,1675 1675,1685,1669,1675 1675,1677,1658,1668 1668,1672,1623,1633 1633,1652,1631,1635
1635,1636,1588,1594 1594,1609,1590,1595 1595,1604,1590,1604 1604,1621,1600,1607 1607,1623,1600,1614 1614,1618,1611,1616 1616,1618,1601,1607 1607,1607,1574,1574 1574,1586,1564,1580 1580,1580,1547,1566
1566,1571,1562,1567 1567,1579,1548,1574 1574,1576,1557,1563 1563,1567,1555,1564 1564,1594,1563,1584 1584,1591,1571,1584 1584,1584,1576,1579 1579,1581,1573,1581 1581,1581,1568,1574 1574,1579,1570,1570
1570,1578,1560,1562 1562,1564,1555,1564 1564,1575,1561,1570 1570,1572,1564,1564 1564,1564,1532,1538 1538,1539,1525,1529 1529,1533,1518,1519 1519,1540,1517,1531 1531,1536,1527,1533 1533,1541,1529,1537
1537,1555,1530,1555 1555,1555,1536,1536 1536,1547,1536,1541 1541,1544,1536,1539 1539,1553,1539,1550 1550,1550,1538,1549 1549,1554,1546,1548 1548,1556,1547,1549 1549,1585,1549,1573 1573,1580,1563,1579
1579,1584,1573,1578 1578,1600,1565,1598 1598,1606,1590,1603 1603,1619,1596,1614 1614,1633,1605,1624 1624,1631,1614,1626 1626,1700,1625,1637 1637,1652,1631,1635 1635,1653,1633,1647 1647,1650,1638,1645
1645,1652,1643,1644 1644,1645,1622,1630 1630,1642,1630,1636 1636,1636,1621,1622 1622,1631,1620,1630 1630,1641,1628,1634 1634,1652,1634,1640 1640,1646,1637,1637 1637,1659,1637,1645 1645,1650,1637,1648
1648,1658,1648,1654 1654,1656,1651,1651 1651,1654,1633,1636 1636,1646,1628,1646 1646,1655,1642,1642 1642,1647,1632,1632 1632,1643,1632,1639 1639,1639,1624,1636 1636,1638,1631,1631 1631,1639,1620,1637
1637,1638,1632,1637 1637,1637,1632,1637 1637,1640,1625,1634 1634,1636,1631,1632 1632,1639,1632,1635 1635,1637,1632,1635 1635,1638,1614,1623 1623,1629,1617,1622 1622,1622,1613,1619 1619,1629,1618,1623
1623,1631,1623,1631 1631,1632,1628,1632 1632,1632,1629,1631 1631,1635,1630,1630 1630,1645,1630,1639 1639,1640,1635,1640 1640,1640,1625,1626 1626,1635,1626,1633 1633,1635,1613,1617 1617,1619,1613,1614
1614,1615,1604,1606 1606,1611,1603,1606 1606,1609,1595,1605 1605,1607,1600,1603 1603,1604,1593,1600 1600,1602,1594,1598 1598,1600,1598,1599 1599,1617,1599,1609 1609,1610,1606,1607 1607,1621,1605,1616
1616,1621,1615,1619 1619,1634,1617,1619 1619,1622,1618,1620 1620,1623,1606,1613 1613,1622,1612,1617 1617,1617,1609,1609 1609,1615,1597,1608 1608,1612,1608,1611 1611,1611,1602,1607""".split()]
        self.assertEqual(len(rows),199)
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         "4b7901a6d668180b83d15e96ea418793c52f383106ead6d12272cd1347d8dea3")
        frame = pd.DataFrame(rows,columns=["open","high","low","close"])/10000
        frame["time"] = [1795918500000+i*300000 for i in range(len(frame))]
        frame["volume"] = 0.
        hs,ls = find_pivots(frame.copy())
        qh,ql = local_alternation_pivots(frame,198)
        upper,lower = filter_candidates(build_candidate_lines(hs)),filter_candidates(build_candidate_lines(ls))
        pick = lambda pool,a,b:next((p for p in pool if (p["anchor_index"],p["second_index"])==(a,b)),None)
        old = pick(upper,136,191)
        self.assertIsNotNone(old)
        self.assertIsNone(pick(upper,136,174))
        self.assertEqual(pick(build_candidate_lines(hs,min_confirmations=1),136,174)["confirmations"],1)
        hu,hl = build_wedge_hull_support_lines(hs,ls,upper,lower,frame,198)
        corrected = pick(hu,136,174)
        other = pick(lower,144,184)
        self.assertIsNotNone(corrected)
        self.assertIsNotNone(other)
        self.assertEqual(corrected["strict_wedge_control_contact"],174)
        self.assertEqual(evaluate_strict_wedge_wicks(old["line"],frame,"upper",191,198),[])
        self.assertEqual(evaluate_strict_wedge_wicks(corrected["line"],frame,"upper",184,198),[])
        self.assertTrue(control_anchor_pair_allowed(corrected,other,qh,ql,frame,198))
        self.assertFalse(control_anchor_pair_allowed(corrected,other,qh,ql,None,198))
        outside = frame.copy()
        outside.loc[180,"high"] = .18
        self.assertFalse(control_anchor_pair_allowed(corrected,other,qh,ql,outside,198))
        wrong = frame.copy()
        wrong.loc[180,"low"] = .15
        self.assertFalse(control_anchor_pair_allowed(corrected,other,qh,ql,wrong,198))
        def identity(g):
            return None if g is None else [
                g.upper_line["anchor_index"],g.upper_line["second_index"],
                g.lower_line["anchor_index"],g.lower_line["second_index"],g.end_index]
        with patch.object(engine,"prefer_mandatory_control_contacts",
                          side_effect=lambda cs:[c for c in cs if c["geometry"].pair_metrics.get("strict_wedge_control_contact") is None]):
            baseline=engine.analyze_geometry(hs,ls,198,frame,_freshness_predicate)
        captured=[]
        def prove(cs):
            recovered=[c for c in cs if c["geometry"].pair_metrics.get("strict_wedge_control_contact") is not None]
            self.assertEqual(prefer_mandatory_control_contacts(recovered),[])
            captured.extend(recovered)
            return prefer_mandatory_control_contacts(cs)
        with patch.object(engine,"prefer_mandatory_control_contacts",side_effect=prove):
            winner=engine.analyze_geometry(hs,ls,198,frame,_freshness_predicate)
        print("DNA_CONTROL_NATIVE",dict(baseline=identity(baseline),winner=identity(winner),
            candidates=[identity(c["geometry"]) for c in captured]))
        self.assertEqual(identity(baseline),[136,191,144,184,191])
        self.assertEqual(identity(winner),[136,174,144,184,184])
        self.assertTrue(winner.pair_metrics["anchor_sequence"]["valid"])


class MandatoryControlOuterEnvelopeEvidence(unittest.TestCase):
    def test_xag_control_contact_requires_closed_wick_envelope(self):
        # Exact owner editor XAGUSDT M5, source-original:5fb010175824629441a17e9b.
        # Original bars digest fc7035ab9b64cd65ac2c023ca229caecea8e44440c7b02c24ae30e8b7f735cfc.
        from unittest.mock import patch
        from geometry.envelope_metrics import evaluate_strict_wedge_wicks
        from geometry.trendline import fit_anchor_trendline
        from geometry.wedge_boundaries import (
            build_strict_wedge_support_lines, build_wedge_hull_support_lines,
            build_control_outer_lines, control_anchor_pair_allowed,
            prefer_mandatory_control_contacts,
        )
        from wedge.detector import detect_structure
        rows = [list(map(int, x.split(","))) for x in """4414,4414,4411,4411 4411,4412,4411,4412 4412,4413,4412,4412 4412,4420,4412,4418 4418,4427,4417,4426 4426,4426,4424,4425 4425,4425,4418,4423 4423,4423,4417,4417 4417,4422,4415,4422 4422,4424,4420,4423
4423,4423,4421,4422 4422,4422,4420,4420 4420,4421,4418,4419 4419,4420,4418,4420 4420,4420,4419,4419 4419,4422,4419,4421 4421,4422,4421,4422 4422,4422,4419,4420 4420,4422,4420,4421 4421,4422,4421,4422
4422,4424,4420,4423 4423,4425,4423,4425 4425,4428,4425,4428 4428,4429,4426,4427 4427,4428,4426,4426 4426,4429,4425,4429 4429,4429,4428,4428 4428,4428,4427,4428 4428,4428,4427,4427 4427,4427,4425,4426
4426,4427,4426,4426 4426,4431,4420,4421 4421,4424,4420,4424 4424,4424,4423,4424 4424,4425,4424,4424 4424,4424,4422,4423 4423,4423,4422,4423 4423,4423,4407,4412 4412,4427,4411,4425 4425,4426,4417,4419
4419,4421,4416,4421 4421,4423,4420,4420 4420,4422,4399,4404 4404,4404,4388,4396 4396,4398,4389,4391 4391,4395,4380,4392 4392,4392,4388,4390 4390,4397,4379,4394 4394,4394,4392,4392 4392,4395,4392,4395
4395,4395,4390,4390 4390,4391,4383,4391 4391,4397,4391,4394 4394,4396,4393,4394 4394,4394,4391,4391 4391,4394,4391,4393 4393,4394,4389,4389 4389,4390,4388,4389 4389,4391,4388,4388 4388,4395,4388,4395
4395,4401,4393,4398 4398,4399,4376,4389 4389,4421,4389,4421 4421,4457,4418,4439 4439,4448,4432,4442 4442,4453,4440,4453 4453,4463,4438,4445 4445,4448,4421,4435 4435,4435,4421,4422 4422,4425,4411,4413
4413,4416,4400,4401 4401,4420,4401,4420 4420,4446,4420,4444 4444,4444,4421,4430 4430,4453,4429,4438 4438,4451,4437,4442 4442,4448,4433,4446 4446,4449,4426,4435 4435,4436,4426,4428 4428,4433,4413,4419
4419,4420,4409,4416 4416,4416,4409,4411 4411,4417,4410,4411 4411,4435,4409,4434 4434,4470,4432,4466 4466,4504,4448,4501 4501,4510,4456,4459 4459,4463,4432,4450 4450,4469,4442,4461 4461,4469,4452,4456
4456,4458,4427,4438 4438,4443,4422,4431 4431,4437,4406,4411 4411,4423,4411,4412 4412,4428,4411,4428 4428,4430,4417,4424 4424,4428,4412,4423 4423,4427,4407,4422 4422,4422,4408,4414 4414,4418,4400,4418
4418,4419,4404,4413 4413,4417,4410,4412 4412,4420,4411,4416 4416,4417,4395,4399 4399,4409,4397,4409 4409,4418,4401,4405 4405,4411,4397,4411 4411,4432,4408,4432 4432,4432,4422,4422 4422,4429,4418,4424
4424,4434,4424,4429 4429,4443,4423,4437 4437,4454,4434,4442 4442,4450,4442,4448 4448,4448,4436,4439 4439,4442,4430,4434 4434,4440,4434,4435 4435,4439,4432,4435 4435,4441,4432,4436 4436,4438,4433,4433
4433,4433,4427,4430 4430,4443,4430,4442 4442,4448,4441,4447 4447,4449,4445,4446 4446,4447,4437,4437 4437,4438,4434,4434 4434,4439,4431,4434 4434,4447,4432,4447 4447,4452,4443,4450 4450,4452,4445,4452
4452,4452,4447,4447 4447,4448,4439,4442 4442,4447,4442,4446 4446,4456,4446,4452 4452,4453,4441,4442 4442,4443,4434,4436 4436,4436,4424,4424 4424,4431,4417,4430 4430,4430,4420,4421 4421,4428,4397,4413
4413,4425,4405,4412 4412,4412,4398,4406 4406,4420,4404,4418 4418,4431,4418,4427 4427,4436,4419,4435 4435,4448,4434,4445 4445,4481,4444,4474 4474,4482,4456,4459 4459,4460,4443,4454 4454,4460,4440,4442
4442,4447,4436,4436 4436,4442,4432,4432 4432,4433,4425,4427 4427,4437,4426,4435 4435,4442,4432,4439 4439,4440,4433,4436 4436,4438,4434,4437 4437,4440,4425,4426 4426,4434,4422,4428 4428,4433,4425,4433
4433,4441,4433,4436 4436,4441,4436,4438 4438,4439,4432,4436 4436,4436,4428,4432 4432,4434,4419,4423 4423,4425,4419,4424 4424,4427,4417,4427 4427,4428,4420,4422 4422,4424,4419,4421 4421,4437,4420,4436
4436,4438,4427,4427 4427,4428,4419,4422 4422,4422,4417,4420 4420,4420,4414,4414 4414,4419,4409,4411 4411,4417,4405,4415 4415,4416,4408,4408 4408,4408,4398,4406 4406,4415,4404,4415 4415,4415,4401,4402
4402,4406,4399,4405 4405,4411,4401,4411 4411,4411,4403,4407 4407,4413,4405,4409 4409,4411,4400,4407 4407,4411,4403,4407 4407,4407,4403,4406 4406,4406,4396,4400 4400,4400,4396,4399 4399,4401,4387,4390
4390,4396,4387,4391 4391,4395,4386,4387 4387,4388,4380,4386 4386,4396,4384,4394 4394,4397,4391,4394 4394,4406,4390,4400 4400,4405,4396,4399 4399,4403,4398,4401 4401,4404,4401,4404""".split()]
        self.assertEqual(len(rows),199)
        self.assertEqual(hashlib.sha256(json.dumps(rows,separators=(",",":")).encode()).hexdigest(),
                         "5a4461607c7e97ece9d3a6460b9ba13ff033d4535db45dddddb8539cc9adadd6")
        frame = pd.DataFrame(rows,columns=["open","high","low","close"])/100
        frame["time"] = [1795974900000+i*300000 for i in range(len(frame))]
        frame["volume"] = 0.
        hs,ls = find_pivots(frame.copy())
        rh,rl = find_pivots(frame.copy(),min_change=0)
        qh,ql = local_alternation_pivots(frame,198)
        self.assertIn(183,[p["index"] for p in hs])
        self.assertIn(195,[p["index"] for p in rh])
        self.assertNotIn(185,[p["index"] for p in rh])
        self.assertEqual(max(p["index"] for p in qh if 147 <= p["index"] < 192),183)
        self.assertEqual(frame.low.iloc[147:193].idxmin(),192)
        def ray(b):
            return fit_anchor_trendline([{"index":i,"price":frame.high.iloc[i]} for i in (147,b)])
        self.assertEqual(evaluate_strict_wedge_wicks(ray(183),frame,"upper",192,198),[170,185,187])
        self.assertEqual(evaluate_strict_wedge_wicks(ray(185),frame,"upper",192,198),[])
        self.assertEqual(max(range(148,193), key=lambda i:(frame.high.iloc[i]-frame.high.iloc[147])/(i-147)),185)
        self.assertEqual(evaluate_strict_wedge_wicks(ray(195),frame,"upper",195,198),[])
        self.assertGreater(frame.high.iloc[170], ray(183)["slope"]*170+ray(183)["intercept"])
        upper,lower = filter_candidates(build_candidate_lines(hs)),filter_candidates(build_candidate_lines(ls))
        wu,wl = build_strict_wedge_support_lines(hs,ls,upper,lower,frame,198)
        hu,hl = build_wedge_hull_support_lines(hs,ls,upper,lower,frame,198)
        cu,cl = build_control_outer_lines(hs,ls,upper,lower,wu,wl,frame,198)
        pick = lambda pool,a,b:next((c for c in pool if (c["anchor_index"],c["second_index"])==(a,b)),None)
        recovered, other = pick(cu,147,185), pick(lower,152,192)
        self.assertIsNotNone(recovered)
        self.assertIsNotNone(other)
        self.assertEqual(recovered["strict_wedge_control_contact"],183)
        self.assertEqual(recovered["strict_wedge_control_outer"]["earlier_obstruction"],(170,))
        self.assertEqual(recovered["confirmations"],2)
        self.assertEqual(recovered["line"]["contact_kind"],"CLOSED_WICK_NOT_CONFIRMED_PIVOT")
        self.assertTrue(control_anchor_pair_allowed(recovered,other,qh,ql,frame,198))
        self.assertFalse(control_anchor_pair_allowed(recovered,other,qh,ql,None,198))
        broken=frame.copy()
        broken.loc[186,"high"]=45.
        self.assertFalse(control_anchor_pair_allowed(recovered,other,qh,ql,broken,198))
        without_point2=frame.copy()
        without_point2.loc[190,"low"]=43.7
        self.assertFalse(control_anchor_pair_allowed(recovered,other,qh,ql,without_point2,198))
        with patch.object(engine,"build_control_outer_lines",return_value=([],[])):
            baseline=engine.analyze_geometry(hs,ls,198,frame,_freshness_predicate)
        traces=[]
        native=engine.evaluate_candidate_pair
        def observe(u,v,*args,**kwargs):
            g=native(u,v,*args,**kwargs)
            keys=[u["line"]["anchor_index"],u["line"]["second_index"],
                  v["line"]["anchor_index"],v["line"]["second_index"]]
            if keys[0]==147 and keys[2:]==[152,192]:
                traces.append(dict(anchors=keys,mode=None if g is None else g.pair_metrics.get("geometry_mode"),
                    sequence=None if g is None else g.pair_metrics.get("anchor_sequence"),
                    validation=None if g is None else g.validation,
                    end=None if g is None else g.end_index,
                    local=None if g is None else engine._is_candidate_local(g,198),
                    boundary=None if g is None else engine._is_boundary_structurally_valid(g),
                    fresh=None if g is None else engine._is_candidate_fresh(g,_freshness_predicate)))
            return g
        def prove(cs):
            recovered_only=[c for c in cs if c["geometry"].pair_metrics.get("strict_wedge_control_outer")]
            self.assertTrue(recovered_only)
            self.assertEqual(prefer_mandatory_control_contacts(recovered_only),[])
            return prefer_mandatory_control_contacts(cs)
        with patch.object(engine,"evaluate_candidate_pair",side_effect=observe), \
                patch.object(engine,"prefer_mandatory_control_contacts",side_effect=prove):
            winner=engine.analyze_geometry(hs,ls,198,frame,_freshness_predicate)
        def identity(g):
            return None if g is None else [g.upper_line["anchor_index"],g.upper_line["second_index"],
                g.lower_line["anchor_index"],g.lower_line["second_index"],g.end_index]
        def contacts(pool):
            return [[p["anchor_index"],p["second_index"],p["points"][-1]["index"]] for p in pool
                    if p["anchor_index"] in (147,152)]
        print("XAG_CONTROL_ENVELOPE",json.dumps(dict(winner=identity(winner),
            regular_upper=contacts(upper),regular_lower=contacts(lower),
            strict_upper=contacts(wu),strict_lower=contacts(wl),
            hull_upper=contacts(hu),hull_lower=contacts(hl),traces=traces),default=str,sort_keys=True))
        self.assertEqual(identity(baseline),[147,195,152,192,195])
        self.assertEqual(identity(winner),[147,185,152,192,192])
        self.assertTrue(winner.pair_metrics["anchor_sequence"]["valid"])
        self.assertTrue(detect_structure(winner,candles=frame)["detected"])


if __name__=="__main__":
    unittest.main()
