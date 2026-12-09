import { describe, expect, it } from "vitest";
import { nativeBoundaryAnchorCount } from "../chart/nativeBoundaryKinds";
import { projectSignalGeometry } from "../geometryFeedback/signalChartBridge";
import { parseProvenRobotSignalGeometry, robotSignalTimeframeMatchesChart } from "./robotSignalGeometry";

const origin = {
  pattern: "Falling Wedge", candidate_id: "candidate-btc",
  signal_timeframe_minutes: 5, mirror_campaign: false,
  mirror_level_source: null, mirror_pattern: null, reentry_attempt_index: null,
};
const first = Date.UTC(2026, 10, 9, 10);
const second = first + 300_000;
const snapshot = {
  ok: true,
  snapshot: {
    schema_version: 1, signal_id: "candidate-btc", symbol: "BTCUSDT", timeframe: "5",
    bars: [
      { open_time_ms: first, open: 100, high: 103, low: 99, close: 101 },
      { open_time_ms: second, open: 101, high: 104, low: 100, close: 103 },
    ],
    boundaries: [{
      boundary_id: "exact-ray", kind: "ray",
      anchors: [
        { bar_open_time_ms: first, price: 100 },
        { bar_open_time_ms: second, price: 101 },
      ],
    }],
  },
};
const expected = { candidateId: "candidate-btc", symbol: "BTCUSDT", origin };

describe("exact-source Robot geometry", () => {
  it("uses the immutable native primitive contract including both Box directions", () => {
    expect(["ray", "segment", "horizontal", "horizontal-ray", "fibonacci"].map(nativeBoundaryAnchorCount))
      .toEqual([2, 2, 1, 1, 2]);
    for (const invalid of ["rectangle", "toString", "__proto__", null, 2])
      expect(nativeBoundaryAnchorCount(invalid)).toBeUndefined();

    const boxExpected = { ...expected, origin: { ...origin, pattern: "IKIGAI_BOX" } };
    const candles = snapshot.snapshot.bars.map(({ open_time_ms, ...bar }) => ({
      ...bar, time: new Date(open_time_ms).toISOString(),
    }));
    for (const prices of [[100, 103], [103, 100]]) {
      const boundary = { boundary_id: "box_fibonacci", kind: "fibonacci", anchors: [
        { bar_open_time_ms: first, price: prices[0] },
        { bar_open_time_ms: second, price: prices[1] },
      ] };
      const box = { ...snapshot, snapshot: { ...snapshot.snapshot, boundaries: [boundary] } };
      const parsed = parseProvenRobotSignalGeometry(box, boxExpected);
      expect(parsed).toEqual([{ id: boundary.boundary_id, type: "fibonacci", anchors: boundary.anchors }]);
      const drawings = projectSignalGeometry(parsed!, candles).referenceDrawings;
      expect(drawings).toHaveLength(1);
      expect(drawings[0]).toMatchObject({ type: "fibonacci", locked: true, anchors: [
        { logical: 0, price: prices[0] }, { logical: 1, price: prices[1] },
      ] });
      expect(parseProvenRobotSignalGeometry(box, { ...boxExpected, symbol: "ETHUSDT" })).toBeNull();
      for (const anchors of [boundary.anchors.slice(0, 1), [...boundary.anchors].reverse(),
        [{ ...boundary.anchors[0], bar_open_time_ms: first - 300_000 }, boundary.anchors[1]]]) {
        expect(parseProvenRobotSignalGeometry({
          ...box, snapshot: { ...box.snapshot, boundaries: [{ ...boundary, anchors }] },
        }, boxExpected)).toBeNull();
      }
    }
  });

  it("accepts only archived Scanner pivots for the selected immutable Robot candidate", () => {
    expect(parseProvenRobotSignalGeometry(snapshot, expected)).toEqual([{
      id: "exact-ray", type: "ray", anchors: [
        { bar_open_time_ms: first, price: 100 },
        { bar_open_time_ms: second, price: 101 },
      ],
    }]);
    expect(robotSignalTimeframeMatchesChart(origin, "5m")).toBe(true);
    expect(robotSignalTimeframeMatchesChart(origin, "1m")).toBe(false);
    expect(robotSignalTimeframeMatchesChart(origin, "15s")).toBe(false);
  });

  it("rejects wrong candidate, symbol, timeframe or missing original archive", () => {
    expect(parseProvenRobotSignalGeometry(snapshot, { ...expected, candidateId: "other" })).toBeNull();
    expect(parseProvenRobotSignalGeometry({ ...snapshot, snapshot: {
      ...snapshot.snapshot, signal_id: "other",
    } }, expected)).toBeNull();
    expect(parseProvenRobotSignalGeometry({ ...snapshot, snapshot: {
      ...snapshot.snapshot, symbol: "ETHUSDT",
    } }, expected)).toBeNull();
    expect(parseProvenRobotSignalGeometry({ ...snapshot, snapshot: {
      ...snapshot.snapshot, timeframe: "1",
    } }, expected)).toBeNull();
    expect(parseProvenRobotSignalGeometry({ ok: false }, expected)).toBeNull();
  });

  it("never fabricates, reorders or clamps invalid signal anchors", () => {
    expect(parseProvenRobotSignalGeometry({
      ...snapshot, snapshot: { ...snapshot.snapshot, boundaries: [{
        ...snapshot.snapshot.boundaries[0],
        anchors: [{ bar_open_time_ms: first - 300_000, price: 100 },
          { bar_open_time_ms: second, price: 101 }],
      }] },
    }, expected)).toBeNull();
    expect(parseProvenRobotSignalGeometry({
      ...snapshot, snapshot: { ...snapshot.snapshot, boundaries: [{
        ...snapshot.snapshot.boundaries[0],
        anchors: [{ bar_open_time_ms: second, price: 100 },
          { bar_open_time_ms: first, price: 101 }],
      }] },
    }, expected)).toBeNull();
    expect(parseProvenRobotSignalGeometry({
      ...snapshot, snapshot: { ...snapshot.snapshot, boundaries: [{
        ...snapshot.snapshot.boundaries[0],
        anchors: [{ bar_open_time_ms: first, price: Number.NaN },
          { bar_open_time_ms: second, price: 101 }],
      }] },
    }, expected)).toBeNull();
  });
});
