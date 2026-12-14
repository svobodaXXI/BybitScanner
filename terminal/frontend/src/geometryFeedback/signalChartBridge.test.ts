import { describe, expect, it } from "vitest";
import { initialSourceGeometryRange, projectSignalGeometry, projectReviewSignalGeometry, projectVerifiedSignalOverlay, selectSignalOverlayForAccount, linkedSignalOverlayEligible, restoreSavedSignalCorrection } from "./signalChartBridge";
import { serializeReviewDrawings, buildEditorGeometryReview, recoverCachedEditorDraft, geometryReviewErrorMessage } from "./geometryReviewDraft";

const candles = [
  { time: "2026-10-19T00:00:00.000Z", open: 9, high: 12, low: 8, close: 11 },
  { time: "2026-10-19T00:05:00.000Z", open: 11, high: 13, low: 10, close: 12 },
  { time: "2026-10-19T00:10:00.000Z", open: 12, high: 14, low: 9, close: 10 },
] as const;
const at = (index: number, price: number) => ({
  bar_open_time_ms: Date.parse(candles[index].time), price,
});
const source = [
  { id: "upper", type: "ray" as const, anchors: [at(0, 12), at(2, 14)] },
  { id: "lower", type: "ray" as const, anchors: [at(0, 8), at(2, 9)] },
];

describe("linked source overlay mode", () => {
  it("allows explicit Robot source only in Autopilot and preserves existing paths", () => {
    expect(linkedSignalOverlayEligible("AUTOPILOT", "AUTOPILOT")).toBe(true);
    expect(linkedSignalOverlayEligible("AUTOPILOT", "TERMINAL")).toBe(false);
    expect(linkedSignalOverlayEligible("AUTOPILOT", "EDITOR")).toBe(false);
    expect(linkedSignalOverlayEligible("TERMINAL", "AUTOPILOT")).toBe(true);
    expect(linkedSignalOverlayEligible("EDITOR", "TERMINAL")).toBe(true);
    expect(linkedSignalOverlayEligible("EDITOR", "AUTOPILOT")).toBe(false);
    expect(linkedSignalOverlayEligible(undefined, "AUTOPILOT")).toBe(false);
  });
});

describe("historical editor viewport", () => {
  it("centers the immutable source pivots even if later frozen candles exist", () => {
    const { referenceDrawings } = projectSignalGeometry(source, candles);
    const range = initialSourceGeometryRange(referenceDrawings);
    expect(range).toEqual({ from: -12, to: 14 });
    expect(range!.from).toBeLessThan(referenceDrawings[0].anchors[0].logical);
    expect(range!.to).toBeGreaterThan(referenceDrawings[0].anchors[1].logical);
  });

  it("includes the full retained history before and after the original MIRROR anchor", () => {
    const history = Array.from({ length: 120 }, (_, i) => ({
      ...candles[0], time: new Date(Date.parse(candles[0].time) + i * 300_000).toISOString(),
    }));
    const anchorAt = Date.parse(history[101].time);
    const { referenceDrawings } = projectSignalGeometry([{
      id: "mirror", type: "horizontal-ray", anchors: [{ bar_open_time_ms: anchorAt, price: 12 }],
    }], history);
    expect(initialSourceGeometryRange(referenceDrawings)).toEqual({ from: 89, to: 113 });
    const full = initialSourceGeometryRange(referenceDrawings, history.length);
    expect(full!.from).toBeLessThanOrEqual(0);
    expect(full!.to).toBeGreaterThanOrEqual(history.length - 1);
    expect(referenceDrawings[0].anchors[0].logical).toBe(101);
    expect(initialSourceGeometryRange(referenceDrawings, 101)).toBeNull();
  });

  it("does not override the chart viewport without anchored source evidence", () => {
    expect(initialSourceGeometryRange([])).toBeNull();
  });
});

describe("GFL frozen signal-to-chart bridge", () => {
  it("projects both immutable rays and makes independent editable copies", () => {
    const { referenceDrawings, editableDrawings } = projectSignalGeometry(source, candles);
    expect(referenceDrawings.map((d) => d.anchors.map((a) => a.logical))).toEqual([[0, 2], [0, 2]]);
    expect(referenceDrawings.every((d) => d.locked)).toBe(true);
    expect(editableDrawings.every((d) => !d.locked)).toBe(true);
    editableDrawings[0].anchors[0].price = 11.5;
    expect(referenceDrawings[0].anchors[0].price).toBe(12);
    expect(serializeReviewDrawings(referenceDrawings, candles)[0].anchors).toEqual(source[0].anchors);
  });

  it("fails closed if an anchor candle is missing; never snaps to a neighbor", () => {
    expect(() => projectSignalGeometry(source, candles.slice(1))).toThrow(/absent/);
    expect(() => projectSignalGeometry([{ ...source[0], anchors: [{ ...source[0].anchors[0], bar_open_time_ms: at(0, 12).bar_open_time_ms + 1 }, source[0].anchors[1]] }], candles)).toThrow(/absent/);
  });

  it("rejects zero-length and backward Scanner ray anchors instead of projecting misleading lines", () => {
    expect(() => projectSignalGeometry([
      { ...source[0], anchors: [at(1, 12), at(1, 13)] },
    ], candles)).toThrow(/advance/);
    expect(() => projectSignalGeometry([
      { ...source[0], anchors: [at(2, 14), at(0, 12)] },
    ], candles)).toThrow(/advance/);
    expect(projectSignalGeometry(source, candles).editableDrawings).toHaveLength(2);
  });

  it("rejects malformed candles, duplicate IDs, incomplete rays, and invalid prices", () => {
    expect(() => projectSignalGeometry(source, [candles[1], candles[0]])).toThrow();
    expect(() => projectSignalGeometry(source, [candles[0], candles[0]])).toThrow();
    expect(() => projectSignalGeometry([source[0], source[0]], candles)).toThrow();
    expect(() => projectSignalGeometry([{ ...source[0], anchors: [source[0].anchors[0]] }], candles)).toThrow();
    expect(() => projectSignalGeometry([{ ...source[0], anchors: [at(0, -1), at(2, 14)] }], candles)).toThrow();
  });
});


describe("Box source opens as the native Fibonacci drawing tool", () => {
  const box = [{
    id: "box_fibonacci",
    type: "fibonacci" as const,
    anchors: [at(0, 8), at(2, 12)],
  }];
  it("projects the exact immutable A/B anchors as one editable Fibonacci grid", () => {
    const projected = projectSignalGeometry(box, candles);
    expect(projected.referenceDrawings).toHaveLength(1);
    expect(projected.referenceDrawings[0]).toMatchObject({
      id: "box_fibonacci", type: "fibonacci", locked: true,
      anchors: [{ logical: 0, price: 8 }, { logical: 2, price: 12 }],
    });
    expect(projected.editableDrawings[0]).toMatchObject({
      id: "editable:box_fibonacci", type: "fibonacci", locked: false,
    });
    expect(serializeReviewDrawings(projected.editableDrawings, candles)[0].type)
      .toBe("fibonacci");
    projected.editableDrawings[0].anchors[1].price = 13;
    expect(projected.referenceDrawings[0].anchors[1].price).toBe(12);
  });
  it("restores a corrected native Fibonacci without replacing the source", () => {
    const projected = projectSignalGeometry(box, candles);
    const changed = [{
      ...box[0], anchors: [box[0].anchors[0], at(2, 13)],
    }];
    const restored = restoreSavedSignalCorrection(projected.referenceDrawings, changed, candles);
    expect(restored).toHaveLength(1);
    expect(restored[0].type).toBe("fibonacci");
    expect(restored[0].anchors[1].price).toBe(13);
    expect(projected.referenceDrawings[0].anchors[1].price).toBe(12);
  });
});

describe("read-only Terminal signal projection on live candles", () => {
  it("preserves immutable timestamp anchors after later live candles append", () => {
    const later = [
      { time: "2026-10-19T00:15:00.000Z", open: 10, high: 12, low: 9, close: 11 },
    ];
    const currentCandles = [candles[0], candles[1], candles[2], ...later];
    const drawn = projectSignalGeometry(source, currentCandles).referenceDrawings;
    expect(drawn.map((line) => line.anchors.map((point) => point.logical)))
      .toEqual([[0, 2], [0, 2]]);
    expect(drawn.every((line) => line.locked && !line.hidden)).toBe(true);
    expect(projectSignalGeometry(source, currentCandles).editableDrawings)
      .not.toBe(drawn);
    expect(() => projectSignalGeometry(source, currentCandles.slice(1))).toThrow(/absent/);
  });
});


describe("verified same-signal geometry on current and Terminal charts", () => {
  it("keeps both source and corrected rays with their original styles and UTC anchors", () => {
    const correction = projectSignalGeometry(source, candles).editableDrawings;
    correction[0].anchors[1].price = 15;
    const earlier = { time: "2026-10-18T23:55:00.000Z", open: 10, high: 11, low: 9, close: 10 };
    const later = { time: "2026-10-19T00:15:00.000Z", open: 11, high: 12, low: 10, close: 11 };
    const projected = projectVerifiedSignalOverlay(source, candles, correction, [earlier, ...candles, later]);
    expect(projected.map(d => d.id)).toEqual(["upper", "lower", "editable:upper", "editable:lower"]);
    expect(projected.map(d => d.anchors.map(a => a.logical))).toEqual([
      [1, 3], [1, 3], [1, 3], [1, 3],
    ]);
    expect(projected[0].style.color).toBe("#8195aa");
    expect(projected[2].style.color).toBe("#e0b45b");
    expect(projected[2].referenceStroke).toBe("solid");
    expect(projected[0].referenceStroke).toBeUndefined();
    expect(projected[2].anchors[1].price).toBe(15);
    expect(projected.every(d => d.locked && !d.hidden)).toBe(true);
    expect(correction[0].locked).toBe(false);
    projected[2].anchors[1].price = 7;
    expect(correction[0].anchors[1].price).toBe(15);
  });

  it("extends only verified old source rays by exact UTC slope on a later timeframe", () => {
    const correction = projectSignalGeometry(source, candles).editableDrawings;
    correction[0].anchors[1].price = 15;
    // These hourly bars contain neither original 5m pivot. No pivot snapping.
    const later = [
      { time: "2026-10-19T01:00:00.000Z", open: 25, high: 30, low: 20, close: 27 },
      { time: "2026-10-19T02:00:00.000Z", open: 27, high: 35, low: 23, close: 32 },
    ];
    const result = projectVerifiedSignalOverlay(source, candles, correction, later);
    expect(result.map(line => line.id)).toEqual([
      "upper", "lower", "editable:upper", "editable:lower",
    ]);
    expect(result[0].anchors).toEqual([
      { logical: 0, price: 24 }, { logical: 1, price: 36 },
    ]);
    expect(result[2].anchors).toEqual([
      { logical: 0, price: 30 }, { logical: 1, price: 48 },
    ]);
    expect(result[0].referenceStroke).toBeUndefined();
    expect(result[2].referenceStroke).toBe("solid");
    expect(result.every(line => line.locked && !line.hidden)).toBe(true);
    expect(source[0].anchors[0].bar_open_time_ms).toBe(Date.parse(candles[0].time));
    expect(correction[0].anchors[1].price).toBe(15);
  });

  it("fails closed without verified source lines or enough later chart timestamps", () => {
    const correction = projectSignalGeometry(source, candles).editableDrawings;
    expect(() => projectVerifiedSignalOverlay(source, candles, correction, candles.slice(1)))
      .toThrow(/two current candle times/);
    expect(() => projectVerifiedSignalOverlay(source, candles,
      [{ ...correction[0], id: "editable:other" }, correction[1]], candles))
      .toThrow(/Unverified/);
    const invalid = [
      { time: "2026-10-19T01:00:00.000Z", open: 25, high: 30, low: 20, close: 27 },
      { time: "2026-10-19T01:00:00.000Z", open: 27, high: 35, low: 23, close: 32 },
    ];
    expect(() => projectVerifiedSignalOverlay(source, candles, correction, invalid))
      .toThrow(/Invalid current chart timestamps/);
    const finite = [{ ...source[0], type: "trend" as const }];
    const finiteCorrection = projectSignalGeometry(finite, candles).editableDrawings;
    expect(() => projectVerifiedSignalOverlay(finite, candles, finiteCorrection, [
      { time: "2026-10-19T01:00:00.000Z", open: 25, high: 30, low: 20, close: 27 },
      { time: "2026-10-19T02:00:00.000Z", open: 27, high: 35, low: 23, close: 32 },
    ])).toThrow(/Non-ray/);
  });
});

describe("persisted Editor correction restores by frozen boundary identity", () => {
  const references = projectSignalGeometry(source, candles).referenceDrawings;
  const changedUpper = { ...source[0], anchors: [at(0, 11.25), at(2, 13.5)] };
  const changedLower = { ...source[1], anchors: [at(0, 8.25), at(2, 9.5)] };

  it("accepts reversed canonical store order without swapping owner lines", () => {
    const owner = restoreSavedSignalCorrection(references, [changedLower, changedUpper], candles);
    expect(owner.map((line) => line.id)).toEqual(["editable:upper", "editable:lower"]);
    expect(owner.map((line) => line.anchors[0].price)).toEqual([11.25, 8.25]);
    expect(owner.every((line) => line.locked === false)).toBe(true);
    expect(references.map((line) => line.anchors[0].price)).toEqual([12, 8]);
    const savedAgain = serializeReviewDrawings(
      owner.map((line) => ({ ...line, id: line.id.slice("editable:".length) })), candles,
    );
    expect(savedAgain.map((line) => line.id)).toEqual(["upper", "lower"]);
    expect(savedAgain[0].anchors).toEqual(changedUpper.anchors);
    expect(savedAgain[1].anchors).toEqual(changedLower.anchors);
  });

  it("rejects missing, duplicate, foreign, wrong-kind and corrupted saved rays", () => {
    const invalid = [
      [changedUpper],
      [changedUpper, changedUpper],
      [changedUpper, { ...changedLower, id: "other" }],
      [changedUpper, { ...changedLower, type: "trend" as const }],
      [changedUpper, { ...changedLower, anchors: [at(0, 8), at(2, -1)] }],
      [changedUpper, { ...changedLower, anchors: [at(2, 9), at(0, 8)] }],
      [changedUpper, { ...changedLower, anchors: [at(0, 8), {
        bar_open_time_ms: at(1, 9).bar_open_time_ms + 1, price: 9,
      }] }],
    ];
    for (const review of invalid)
      expect(() => restoreSavedSignalCorrection(references, review, candles)).toThrow();
    expect(() => restoreSavedSignalCorrection(references, [changedUpper, changedLower],
      candles.slice(1))).toThrow(/absent/);
  });
});


describe("retrospective Editor candles", () => {
  it("appends contiguous later closed OHLC without changing original source geometry", async () => {
    const { appendRetrospectiveCandles } = await import("./signalChartBridge");
    const original = [...candles];
    const asof = Date.parse(candles[2].time) + 600000;
    const later = [
      { open_time_ms: asof - 300000, open: 10, high: 13, low: 9, close: 12 },
      { open_time_ms: asof, open: 12, high: 15, low: 11, close: 14 },
    ];
    const extended = appendRetrospectiveCandles(candles, later, "5m", asof);
    expect(extended).toHaveLength(5);
    expect(original).toEqual(candles);
    expect(projectSignalGeometry(source, extended).referenceDrawings.map((line) => line.anchors.map((a) => a.logical)))
      .toEqual([[0, 2], [0, 2]]);
    expect(() => appendRetrospectiveCandles(candles, [later[1]], "5m", asof)).toThrow();
    expect(() => appendRetrospectiveCandles(candles, later, "1h", asof)).toThrow();
  });
});


describe("immutable Box Fibonacci on the current Terminal chart", () => {
  const current = [
    { time: "2026-10-19T01:00:00.000Z", open: 25, high: 30, low: 20, close: 27 },
    { time: "2026-10-19T01:05:00.000Z", open: 27, high: 35, low: 23, close: 32 },
  ];
  for (const [a, b] of [[8, 14], [14, 8]]) {
    it(`preserves frozen prices ${a} → ${b} after both UTC pivots leave the chart`, () => {
      const box = [{ id: "box_fibonacci", type: "fibonacci" as const, anchors: [at(0, a), at(2, b)] }];
      const frozen = projectSignalGeometry(box, candles);
      const overlay = projectVerifiedSignalOverlay(box, candles, frozen.editableDrawings, current);
      expect(overlay[0]).toMatchObject({ id: "box_fibonacci", locked: true, referenceExtendRight: true,
        anchors: [{ logical: 0, price: a }, { logical: 1, price: b }] });
      expect(box[0].anchors).toEqual([at(0, a), at(2, b)]);
      expect(frozen.referenceDrawings[0].referenceExtendRight).toBeUndefined();
      expect(selectSignalOverlayForAccount(overlay, true, false)).toEqual(overlay);
      expect(selectSignalOverlayForAccount(overlay, false, true)).toEqual([overlay[0]]);
      expect(selectSignalOverlayForAccount(overlay, false, false)).toBeNull();
      expect(selectSignalOverlayForAccount(overlay.slice(1), false, true)).toBeNull();
      expect(() => projectVerifiedSignalOverlay(box, candles, frozen.editableDrawings,
        candles.slice(0, 2))).toThrow(/not complete/);
    });
  }
  it("does not share rays or saved corrections across accounts", () => {
    const frozen = projectSignalGeometry(source, candles);
    const overlay = projectVerifiedSignalOverlay(source, candles, frozen.editableDrawings, current);
    expect(selectSignalOverlayForAccount(overlay, false, true)).toBeNull();
  });
});


describe("directional triangle review-only two-anchor level", () => {
  const horizontal = [{ ...source[0], type: "horizontal-ray" as const, anchors: [at(0, 12)] }, source[1]];
  it("uses the last source candle, preserves the immutable level, and saves a tilted correction", () => {
    const original = JSON.stringify(horizontal);
    const projected = projectReviewSignalGeometry(horizontal, candles);
    const upper = projected.editableDrawings[0];
    expect(upper.type).toBe("ray");
    expect(upper.anchors).toEqual([{ logical: 0, price: 12 }, { logical: 2, price: 12 }]);
    const input = {
      signalId: "source:DRV", snapshotRevision: "revision", barsSha256: "a".repeat(64),
      frozenCandles: candles, referenceDrawings: projected.referenceDrawings,
      editableDrawings: projected.editableDrawings,
    };
    expect(() => buildEditorGeometryReview({ ...input, label: "GEOMETRY_CORRECTED" })).toThrow(/No geometry changes/);
    expect(buildEditorGeometryReview({ ...input, label: "CONFIRMED" }).corrected_boundaries).toEqual([]);
    upper.anchors[1].logical = 1;
    expect(() => buildEditorGeometryReview({ ...input, label: "GEOMETRY_CORRECTED" })).toThrow(/No geometry changes/);
    expect(buildEditorGeometryReview({ ...input, label: "PATTERN_CORRECTED", correctedPattern: "Triangle" })
      .corrected_boundaries).toEqual([]);
    // Exercise the same automatic label selection as the actual save button.
    expect(buildEditorGeometryReview({ ...input, label: "AUTO", correctedPattern: "Triangle" }))
      .toMatchObject({ label: "PATTERN_CORRECTED", corrected_pattern: "Triangle", corrected_boundaries: [] });
    expect(buildEditorGeometryReview({ ...input, label: "AUTO" }).label).toBe("CONFIRMED");
    expect(buildEditorGeometryReview({ ...input, label: "AUTO", lastSavedReviewLabel: "UNCERTAIN" }).label)
      .toBe("UNCERTAIN");
    upper.anchors[1].logical = 2;
    upper.anchors[1].price = 11;
    const draft = buildEditorGeometryReview({ ...input, label: "AUTO", correctedPattern: "Triangle" });
    expect(draft.label).toBe("GEOMETRY_CORRECTED");
    expect(draft.corrected_boundaries[0]).toEqual({ id: "upper", type: "ray", anchors: [at(0, 12), at(2, 11)] });
    const reopened = restoreSavedSignalCorrection(projected.referenceDrawings, draft.corrected_boundaries, candles);
    expect(reopened).toEqual(projected.editableDrawings);
    const overlay = projectVerifiedSignalOverlay(horizontal, candles, reopened, candles, candles);
    expect(overlay[0].type).toBe("horizontal-ray");
    expect(overlay[2].type).toBe("ray");
    expect(JSON.stringify(horizontal)).toBe(original);
    expect(() => buildEditorGeometryReview({ ...input, label: "GEOMETRY_CORRECTED", editableDrawings: [
      { ...upper, id: "replacement" }, projected.editableDrawings[1],
    ] })).toThrow(/Original editable line/);
  });
  it("leaves other levels and old saved correction topology intact", () => {
    const legacy = projectReviewSignalGeometry(horizontal, candles, ["upper"]);
    expect(legacy.editableDrawings[0].type).toBe("horizontal-ray");
    const mirror = [{ ...horizontal[0], id: "mirror" }];
    expect(projectReviewSignalGeometry(mirror, candles).editableDrawings[0].type).toBe("horizontal-ray");
    const last = [{ ...horizontal[0], anchors: [at(2, 12)] }, horizontal[1]];
    expect(projectReviewSignalGeometry(last, candles).editableDrawings[0].type).toBe("horizontal-ray");
    const next = [...candles, { ...candles[2], time: "2026-10-19T00:15:00.000Z" }];
    const normalized = projectReviewSignalGeometry(horizontal, candles);
    const migrated = recoverCachedEditorDraft(legacy.editableDrawings, normalized.referenceDrawings, next);
    expect(migrated?.[0].anchors).toEqual([{ logical: 0, price: 12 }, { logical: 2, price: 12 }]);
    expect(projectVerifiedSignalOverlay(horizontal, next, normalized.editableDrawings, next, candles)).toHaveLength(4);
    expect(geometryReviewErrorMessage(new Error("Original editable line is missing or changed type")))
      .toBe("Исходная редактируемая линия удалена или изменён её тип");
  });
});
