import { describe, expect, it } from "vitest";
import { verifiedEpisodeHistoryWindow, type EpisodeWindowFacts } from "./paperEpisodeWindow";
import {
  ALL_SELECTABLE, MIRROR_OPTIONS, OTHER_OPTIONS, clearAll, isAllSelected,
  onlyWedges, parseUtcMinute, presetEndInclusive, extendInclusiveWindow, adjustInclusiveWindow,
  parseRunCoordinates, formatRunCoordinates, formatRunDuration, selectAll,
  toggleMirror, toggleStrategy, toggleWedges, verifiedPatternSelection, verifiedPatternLabel, validateInclusiveWindow,
  makeWedgeRunRequest, parseWedgeResult, parseWedgeStatus, runnableWedgeSelection,
} from "./runSetup";

describe("local one-symbol strategy setup (no trading)", () => {
  it("presents the requested Russian Mirror members in the exact owner order", () => {
    expect(MIRROR_OPTIONS.map(option => option.label)).toEqual([
      "Зеркальные уровни", "Граница паттерна", "Восходящий клин",
      "Нисходящий клин", "Коробка Икигай", "Г-образная", "Треугольник",
    ]);
    expect(OTHER_OPTIONS.map(option => option.label)).toEqual(["Трендовые H1/M5"]);
    expect(MIRROR_OPTIONS.some(option => /Голая свеча/.test(option.label))).toBe(false);
    const all = selectAll();
    expect(isAllSelected(all)).toBe(true);
    expect(new Set(all.selected).size).toBe(ALL_SELECTABLE.length);
    expect(MIRROR_OPTIONS.every(option => all.selected.includes(option.id))).toBe(true);
    expect(isAllSelected(clearAll())).toBe(false);
  });
  it("uses one composite Mirror switch without turning on other selected patterns by implication", () => {
    const trend = toggleStrategy(clearAll(), "H1_TREND", true);
    const mirror = toggleMirror(trend, true);
    expect(mirror.mirror).toBe(true);
    expect(mirror.selected).toContain("H1_TREND");
    for (const option of MIRROR_OPTIONS) expect(mirror.selected).toContain(option.id);
    const withoutBox = toggleStrategy(mirror, "IKIGAI_BOX", false);
    expect(withoutBox.mirror).toBe(false);
    expect(withoutBox.selected).not.toContain("IKIGAI_BOX");
    expect(toggleMirror(withoutBox, false).selected).toEqual(["H1_TREND"]);
    expect(toggleStrategy(clearAll(), "MIRROR_LEVELS", true).mirror).toBe(false);
    expect(toggleStrategy(clearAll(), "IKIGAI_BOX", true).mirror).toBe(false);
    expect(toggleMirror(clearAll(), true).selected).toContain("IKIGAI_BOX");
  });
  it("groups wedges visually but preserves a single exact rising/falling source choice", () => {
    expect(onlyWedges()).toEqual({ mirror: false, selected: ["WEDGE_RISING", "WEDGE_FALLING"] });
    expect(toggleWedges(clearAll(), true).selected).toEqual(["WEDGE_RISING", "WEDGE_FALLING"]);
    expect(toggleWedges(onlyWedges(), false)).toEqual(clearAll());
    expect(verifiedPatternSelection("Rising Wedge")).toEqual({
      mirror: false, selected: ["WEDGE_RISING"],
    });
    expect(verifiedPatternSelection("Falling Wedge")).toEqual({
      mirror: false, selected: ["WEDGE_FALLING"],
    });
    expect(verifiedPatternLabel("Rising Wedge")).toBe("Восходящий клин");
    expect(verifiedPatternSelection("Ikigai Box")?.selected).toEqual(["IKIGAI_BOX"]);
    expect(verifiedPatternSelection("Triangle")?.selected).toEqual(["TRIANGLE"]);
    expect(verifiedPatternSelection("Граница паттерна")?.selected).toEqual(["PATTERN_BOUNDARY"]);
    expect(verifiedPatternSelection("Зеркальные уровни")?.selected).toEqual(["MIRROR_LEVELS"]);
    expect(verifiedPatternSelection("Wedge")).toBeNull();
    expect(verifiedPatternSelection(null)).toBeNull();
    expect(verifiedPatternSelection("Other Candle")).toBeNull();
  });
  it("applies inclusive last minute for day, week, 30 and 90 days", () => {
    const start = "2026-10-01T12:34";
    const cases = [
      ["DAY", "2026-10-02T12:33", 1440],
      ["WEEK", "2026-10-08T12:33", 10080],
      ["MONTH", "2026-10-31T12:33", 43200],
      ["THREE_MONTHS", "2026-12-30T12:33", 129600],
    ] as const;
    for (const [preset, expectedEnd, minutes] of cases) {
      const end = presetEndInclusive(start, preset);
      expect(end).toBe(expectedEnd);
      const window = validateInclusiveWindow(start, end);
      expect(window.minutes).toBe(minutes);
      expect(window.endExclusiveMs).toBe(parseUtcMinute(end) + 60_000);
    }
  });
  it("shows exact inclusive duration in 30-day months, days, hours and minutes", () => {
    expect(formatRunDuration(1)).toBe("1 минута");
    expect(formatRunDuration(60)).toBe("1 час");
    expect(formatRunDuration(1440)).toBe("1 день");
    expect(formatRunDuration(30 * 1440)).toBe("1 месяц");
    expect(formatRunDuration(45 * 1440 + 7 * 60 + 16))
      .toBe("1 месяц 15 дней 7 часов 16 минут");
    expect(formatRunDuration(2 * 30 * 1440 + 2 * 1440 + 3 * 60 + 4))
      .toBe("2 месяца 2 дня 3 часа 4 минуты");
    expect(formatRunDuration(90 * 1440)).toBe("3 месяца");
    expect(() => formatRunDuration(0)).toThrow();
    expect(() => formatRunDuration(1.5)).toThrow();
  });
  it("extends the current inclusive UTC range cumulatively, never resets its start", () => {
    const start = "2026-09-11T00:00";
    let end = "2026-09-11T23:59";
    end = extendInclusiveWindow(start, end, "HOUR");
    expect(end).toBe("2026-09-12T00:59");
    end = extendInclusiveWindow(start, end, "DAY");
    expect(end).toBe("2026-09-13T00:59");
    end = extendInclusiveWindow(start, end, "WEEK");
    expect(end).toBe("2026-09-20T00:59");
    end = extendInclusiveWindow(start, end, "MONTH");
    expect(end).toBe("2026-10-20T00:59");
    expect(validateInclusiveWindow(start, end).minutes).toBe(39 * 1440 + 60);
    expect(() => extendInclusiveWindow(start, presetEndInclusive(start, "THREE_MONTHS"), "HOUR"))
      .toThrow(/90 дней/);
  });
  it("subtracts hour, day and week without changing start or underflowing", () => {
    const start = "2026-09-11T00:00";
    let end = "2026-09-20T23:59";
    end = adjustInclusiveWindow(start, end, "HOUR", -1);
    expect(end).toBe("2026-09-20T22:59");
    end = adjustInclusiveWindow(start, end, "DAY", -1);
    expect(end).toBe("2026-09-19T22:59");
    end = adjustInclusiveWindow(start, end, "WEEK", -1);
    expect(end).toBe("2026-09-12T22:59");
    expect(() => adjustInclusiveWindow(start, start, "HOUR", -1))
      .toThrow(/хотя бы 1 минута/);
  });
  it("parses pasted ticker and inclusive UTC dates without timezone guessing", () => {
    const chosen = {
      symbol: "XRPUSDT", start_utc: "2026-09-11T00:00",
      end_utc_inclusive: "2026-09-11T23:59",
    };
    expect(parseRunCoordinates("XRPUSDT | 2026-09-11T00:00 | 2026-09-11T23:59")).toEqual(chosen);
    expect(parseRunCoordinates(formatRunCoordinates(
      chosen.symbol, chosen.start_utc, chosen.end_utc_inclusive,
    ))).toEqual(chosen);
    expect(parseRunCoordinates("XRPUSDT | 2026-09-11T00:00 — 2026-09-11T23:59 UTC"))
      .toEqual(chosen);
    for (const value of [
      "PAPER | 2026-09-11T00:00 | 2026-09-11T23:59",
      "XRPUSDT | 2026-02-30T00:00 | 2026-03-01T23:59",
      "XRPUSDT | 2026-09-12T00:00 | 2026-09-11T23:59",
      "XRPUSDT | 2026-09-11 | 2026-09-12",
      "XRPUSDT | 2026-09-11T00:00 — 2026-09-12T00:00 EVIL",
      "XRPUSDT | 2026-09-11T00:00 | 2026-09-12T00:00 | EXTRA",
      "XRPUSDT | 2026-01-01T00:00 | 2026-04-02T00:00",
    ]) expect(() => parseRunCoordinates(value)).toThrow();
  });
  it("handles year and leap-day boundaries without local timezone dependence", () => {
    expect(presetEndInclusive("2024-02-29T23:59", "DAY")).toBe("2024-03-01T23:58");
    expect(presetEndInclusive("2026-12-31T23:59", "WEEK")).toBe("2027-01-07T23:58");
    expect(validateInclusiveWindow("2026-10-01T00:00", "2026-10-01T00:00").minutes).toBe(1);
  });
  it("rejects invalid, reversed or non-minute boundaries", () => {
    expect(() => parseUtcMinute("2026-02-30T00:00")).toThrow();
    expect(() => parseUtcMinute("2026-02-28T24:00")).toThrow();
    expect(() => parseUtcMinute("2026-02-28T11:00:00")).toThrow();
    expect(() => validateInclusiveWindow("2026-10-02T00:00", "2026-10-01T23:59")).toThrow();
  });
  it("submits one or both actual wedges, not Mirror/all/other unsupported strategies", () => {
    expect(runnableWedgeSelection(onlyWedges())).toBe(true);
    expect(runnableWedgeSelection(clearAll())).toBe(false);
    expect(runnableWedgeSelection(selectAll())).toBe(false);
    expect(runnableWedgeSelection(toggleStrategy(clearAll(), "WEDGE_RISING", true))).toBe(true);
    const req = makeWedgeRunRequest(
      onlyWedges(), "btcusdt", "2026-10-01T12:34", "2026-10-08T12:33", "1000",
    );
    expect(req).toEqual({
      symbol: "BTCUSDT", start_utc: "2026-10-01T12:34",
      end_utc_inclusive: "2026-10-08T12:33",
      selected_strategies: ["WEDGE_RISING", "WEDGE_FALLING"],
      initial_balance: "1000",
    });
    expect(() => makeWedgeRunRequest(
      selectAll(), "BTCUSDT", "2026-10-01T12:34", "2026-10-08T12:33", "1000",
    )).toThrow(/только/);
    expect(() => makeWedgeRunRequest(
      onlyWedges(), "BTCUSDT", "2026-10-01T00:00", "2026-12-31T00:00", "1000",
    )).toThrow(/90/);
    expect(() => makeWedgeRunRequest(
      onlyWedges(), "BTCUSDT", "2026-10-01T00:00", "2026-10-01T00:00", "0",
    )).toThrow(/депозит/);
  });
  it("never trusts non-SIMULATION responses or fabricated PnL", () => {
    const status = {
      namespace: "SIMULATION", can_attempt: true,
      wedge_engine_available: true, python_dependencies_available: true,
      archive_files_present: true, wedge_risk_profile_present: true,
    };
    expect(parseWedgeStatus(status)).toEqual(status);
    const withArchive = { ...status, archive_hint: {
      symbol: "XRPUSDT", start_utc: "2026-09-11T00:00",
      end_utc_inclusive: "2026-09-11T23:59",
    } };
    expect(parseWedgeStatus(withArchive).archive_hint?.symbol).toBe("XRPUSDT");
    expect(() => parseWedgeStatus({ ...status, archive_hint: {
      ...withArchive.archive_hint, end_utc_inclusive: "2026-09-12T23:59",
    } })).toThrow();
    expect(() => parseWedgeStatus({ ...status, archive_hint: {
      ...withArchive.archive_hint, symbol: "../../PAPER",
    } })).toThrow();
    expect(() => parseWedgeStatus({ ...status, namespace: "PAPER" })).toThrow();
    expect(() => parseWedgeStatus({ ...status, can_attempt: "yes" })).toThrow();
    const report = {
      namespace: "SIMULATION",
      scenario_type: "ORIGINAL_WEDGE_SCANNER_ROBOT_LOCAL_OHLC_SIMULATION",
      risk_terms_status: "EXPLICIT_RESEARCH_ASSUMPTIONS_NOT_EXCHANGE_VERIFIED",
      symbol: "BTCUSDT", source_id: "BYBIT_PUBLIC_TRADES_RANGE_test",
      requested_minutes: 2, scanner_wedge_observations: 0,
      robot_retests_in_period: 0, submitted_protected_limits: 0,
      virtual_fills: 0, stop_exits: 0, take_exits: 0,
      realized_net_pnl: "0", unrealized_pnl: "0", total_net_pnl: "0",
      total_fees: "0", return_percent: "0", max_drawdown_percent: "0",
    };
    expect(parseWedgeResult(report).requested_minutes).toBe(2);
    expect(() => parseWedgeResult({ ...report, namespace: "PAPER" })).toThrow();
    expect(() => parseWedgeResult({ ...report, scenario_type: "EXPLICIT_TEST_ORDERS_NOT_STRATEGY" })).toThrow();
    expect(() => parseWedgeResult({ ...report, virtual_fills: -1 })).toThrow();
    expect(() => parseWedgeResult({ ...report, total_net_pnl: 900 })).toThrow();
  });

});

describe("independently verified candidate archive geometry", () => {
  const five = 300_000, hour = 3_600_000;
  const opened = Date.UTC(2026, 10, 23, 3, 0), closed = opened + 30 * 60_000;
  const now = closed + 2 * hour;
  function candidate(anchor: number): EpisodeWindowFacts {
    return {
      opened_at_ms: opened, closed_at_ms: closed,
      setup_context: {
        status: "NO_EXACT_EPISODE_LINK", geometry_status: "NOT_EXPORTED",
      },
      candidate_geometry: {
        geometry: { boundaries: [{ anchors: [
          { bar_open_time_ms: anchor }, { bar_open_time_ms: anchor + five },
        ] }] },
      },
    };
  }
  it("includes the original candidate anchors without requiring a D2 link", () => {
    const anchor = opened - 3 * hour;
    const result = verifiedEpisodeHistoryWindow(candidate(anchor), now);
    expect(result.startMs).toBe(anchor - five);
    expect(result.endExclusive).toBe(closed + hour);
    expect(result.originalAnchorsOutsideWindow).toBe(false);
  });
  it("preserves the history limit and explicitly reports out-of-window anchors", () => {
    const result = verifiedEpisodeHistoryWindow(candidate(opened - 9 * 86_400_000), now);
    expect(result.startMs).toBe(opened - hour);
    expect(result.originalAnchorsOutsideWindow).toBe(true);
  });
});
