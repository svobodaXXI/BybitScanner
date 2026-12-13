import { describe, expect, it } from "vitest";
import { parseReplayDocument, type ReplayDocument } from "./replayModel";
import { isReplayUsdtSymbol, parseRunCoordinates, makeWedgeRunRequest, onlyWedges, parseWedgeStatus } from "./runSetup";
import {
  matchPaperFactsToMarket, parsePaperEpisodeFacts, revealedPaperMarkers, visibleGeometryRevisions, visiblePaperExecutionCounts, visibleBoxPlan, visibleBoxPlanTimeline, visiblePaperFibonacci, visiblePaperBoundaryDrawings, editorEpisodeTradeMarkers, visiblePaperCampaignContext, paperEvidenceCursor, orderPaperTimeline,
} from "./paperEpisodeFacts";

const t = Date.UTC(2026, 9, 1);
const source = {
  ok: true, schema: "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1",
  namespace: "PAPER_READ_ONLY", source: "PAPER_EXECUTIONS_ATTRIBUTED",
  source_revision: 3, account_id: "paper", owner: "ROBOT", cohort: "ROBOT",
  trade_episode_id: "te_" + "a".repeat(24), symbol: "BTCUSDT", side: "LONG",
  opened_at_ms: t + 2 * 300000 + 2000,
  closed_at_ms: t + 7 * 300000 + 2000,
  realized_price_pnl_usdt: "-0.9", known_execution_fees_usdt: "0.1",
  pnl_usdt: "-1.0", pnl_basis: "REALIZED_PRICE_MINUS_EXECUTION_FEES",
  replay_evidence: "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES",
  execution_allocations: [
    { execution_id: "exec-1", order_id: "order-1", order_side: "Buy",
      execution_price: "100.12345678", allocated_quantity: "2", allocated_fee: "0.05",
      occurred_at_ms: t + 2 * 300000 + 2000, allocation_role: "OPEN", controller: "ROBOT" },
    { execution_id: "exec-2", order_id: "order-2", order_side: "Sell",
      execution_price: "99.5", allocated_quantity: "2", allocated_fee: "0.05",
      occurred_at_ms: t + 7 * 300000 + 2000, allocation_role: "CLOSE", controller: "ROBOT" },
  ],
};
const market = (symbol = "BTCUSDT", length = 10): ReplayDocument => ({
  source: "SIMULATION", simulation_run_id: "market_only_history",
  mode: "MARKET_ONLY", market_data_source: "BYBIT_PUBLIC_KLINE", symbol, timeframe: "5m",
  events: Array.from({ length }, (_, index) => ({
    source: "SIMULATION", simulation_run_id: "market_only_history",
    sequence: index + 1, kind: "CANDLE_CLOSED", time_ms: t + (index + 1) * 300000,
    candle: { start_ms: t + index * 300000, end_ms: t + (index + 1) * 300000,
      open: 100, high: 102, low: 98, close: 101, volume: 30 },
  })),
});


const linkedD2 = {
  status: "EXACT_D2_LINK", source: "TRADING_DIARY_D2",
  consistency: "INDEPENDENT_READ_SNAPSHOT_NOT_ATOMIC_WITH_PAPER",
  geometry_status: "NOT_EXPORTED",
  decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG",
  setup: {
    setup_instance_id: "setup-1", setup_id: "candidate-42", symbol: "BTCUSDT",
    direction: "LONG", timeframe: "5m", pattern: "Falling Wedge",
    strategy_version: "v1", entry_mode: "breakout_retest",
    origin: "ROBOT", created_at_ms: t + 300_000, has_feature_snapshot_ref: true,
  },
  order_plan_id: "plan-1", linked_at_ms: t + 330_000,
  decisions: [
    { decision_event_id: "strategy-1", kind: "STRATEGY", previous_state: null,
      next_state: "APPROVED", reason_code: "STRATEGY_OK", controller: "ROBOT",
      origin: "ROBOT", occurred_at_ms: t + 301_000 },
    { decision_event_id: "risk-1", kind: "RISK", previous_state: "APPROVED",
      next_state: "APPROVED", reason_code: "RISK_OK", controller: "ROBOT",
      origin: "ROBOT", occurred_at_ms: t + 302_000 },
  ],
};


const originalArchive = {
  schema: "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1",
  source: "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE",
  linkage_basis: "D2_SETUP_ID_EQUALS_ARCHIVED_CANDIDATE_ID",
  integrity: "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF",
  signal_id: "candidate-42", sent_at_ms: t + 350_000, sha256: "a".repeat(64),
  snapshot: {
    schema_version: 1, signal_id: "candidate-42", symbol: "BTCUSDT", timeframe: "5m",
    bars: [
      { open_time_ms: t, open: 100, high: 102, low: 98, close: 101 },
      { open_time_ms: t + 300_000, open: 101, high: 103, low: 100, close: 102 },
    ],
    boundaries: [
      { boundary_id: "lower", kind: "segment", anchors: [
        { bar_open_time_ms: t, price: 99 },
        { bar_open_time_ms: t + 300_000, price: 100 },
      ] },
    ],
  },
};

describe("PAPER episode facts are display-only, never SIMULATION fills", () => {
  it("seeks only to the closed bar of an already revealed factual execution", () => {
    const history = market();
    const facts = parsePaperEpisodeFacts(source);
    const overlay = matchPaperFactsToMarket(facts, history);
    expect(paperEvidenceCursor(history, overlay, 10, source.opened_at_ms, "exec-1")).toBe(3);
    expect(paperEvidenceCursor(history, overlay, 10, source.closed_at_ms, "exec-2")).toBe(8);
    expect(paperEvidenceCursor(history, overlay, 7, source.closed_at_ms, "exec-2")).toBeNull();
    expect(paperEvidenceCursor(history, overlay, 10, source.opened_at_ms, "unknown")).toBeNull();
    expect(paperEvidenceCursor(history, overlay, 10, source.opened_at_ms + 1, "exec-1")).toBeNull();
    expect(paperEvidenceCursor(history, overlay, 10, t - 1)).toBeNull();
    expect(paperEvidenceCursor(history, overlay, 10, t + 300000)).toBe(1);
    expect(paperEvidenceCursor(history, overlay, 1, t + 301000)).toBeNull();
    expect(paperEvidenceCursor(history, {status: "WAIT_MARKET", reason: "missing", markers: []}, 10,
      source.opened_at_ms, "exec-1")).toBeNull();
    const boundary = t + 600000;
    const exact = parsePaperEpisodeFacts({
      ...source, opened_at_ms: boundary, execution_allocations: [
        {...source.execution_allocations[0], occurred_at_ms: boundary},
        source.execution_allocations[1],
      ],
    });
    const exactOverlay = matchPaperFactsToMarket(exact, history);
    expect(paperEvidenceCursor(history, exactOverlay, 10, boundary, "exec-1")).toBe(3);
    expect(paperEvidenceCursor(history, exactOverlay, 2, boundary, "exec-1")).toBeNull();
  });
  it("accepts the exact short ticker through facts, history, coordinates and marker matching", () => {
    for (const symbol of ["SUSDT", "WUSDT", "ARUSDT", "BTCUSDT", "1000000MOGUSDT", "A".repeat(26) + "USDT"]) {
      const facts = parsePaperEpisodeFacts({ ...source, symbol });
      const history = parseReplayDocument(market(symbol));
      expect(facts.symbol).toBe(symbol);
      expect(history.symbol).toBe(symbol);
      expect(parseReplayDocument({ ...market(symbol), mode: "STRATEGY",
        market_data_source: "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M" }).symbol).toBe(symbol);
      expect(matchPaperFactsToMarket(facts, history).markers).toHaveLength(2);
      const start = "2026-10-01T00:00", end = "2026-10-01T23:59";
      expect(parseRunCoordinates(symbol + " | " + start + " | " + end).symbol).toBe(symbol);
      expect(makeWedgeRunRequest(onlyWedges(), symbol, start, end, "1000").symbol).toBe(symbol);
      expect(parseWedgeStatus({
        namespace: "SIMULATION", can_attempt: false, wedge_engine_available: true,
        python_dependencies_available: true, archive_files_present: true,
        wedge_risk_profile_present: false,
        archive_hint: { symbol, start_utc: start, end_utc_inclusive: end },
      }).archive_hint?.symbol).toBe(symbol);
    }
    for (const symbol of ["USDT", "SUSDC", "S/USDT", "sUSDT", "SUSDT\n", "A".repeat(27) + "USDT"]) {
      expect(isReplayUsdtSymbol(symbol)).toBe(false);
      expect(() => parsePaperEpisodeFacts({ ...source, symbol })).toThrow();
      // Generic MARKET_ONLY archives retain their existing broader contract.
      expect(() => parseReplayDocument({ ...market(symbol), mode: "STRATEGY",
        market_data_source: "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M" })).toThrow();
    }
    const facts = parsePaperEpisodeFacts({ ...source, symbol: "SUSDT" });
    expect(matchPaperFactsToMarket(facts, parseReplayDocument(market("WUSDT"))).status).toBe("WAIT_MARKET");
  });

  it("projects only the exact episode and archive digest to Editor, keeping actual execution sides and prices", () => {
    const d2 = { ...linkedD2, geometry_status: "ORIGINAL_ARCHIVE_HASH_VERIFIED", original_geometry: originalArchive };
    const input = { ...source, setup_context: d2 };
    const expected = { episodeId: source.trade_episode_id, revision: source.source_revision,
      symbol: source.symbol, signalId: originalArchive.signal_id, snapshotRevision: originalArchive.sha256 };
    expect(editorEpisodeTradeMarkers(input, expected)).toEqual(source.execution_allocations.map(a => ({
      time_ms: a.occurred_at_ms, price: a.execution_price, side: a.order_side, filled: true,
    })));
    for (const mismatch of [{ episodeId: "te_" + "b".repeat(24) }, { revision: 4 },
      { symbol: "ETHUSDT" }, { signalId: "other" }, { snapshotRevision: "b".repeat(64) }])
      expect(() => editorEpisodeTradeMarkers(input, { ...expected, ...mismatch })).toThrow();
    expect(() => editorEpisodeTradeMarkers(source, expected)).toThrow();
    expect(() => editorEpisodeTradeMarkers({ ...input, namespace: "SIMULATION" }, expected)).toThrow();
  });

  it("preserves exact execution prices and maps them only onto real closed M5", () => {
    const facts = parsePaperEpisodeFacts(source);
    const history = market();
    const original = JSON.stringify(history.events);
    expect(facts.pnl_usdt).toBe("-1.0");
    expect(facts.realized_price_pnl_usdt).toBe("-0.9");
    expect(facts.known_execution_fees_usdt).toBe("0.1");
    expect(facts.execution_allocations.map(item => item.allocated_fee)).toEqual(["0.05", "0.05"]);
    expect(facts.execution_allocations[0].execution_price).toBe("100.12345678");
    const overlay = matchPaperFactsToMarket(facts, history);
    expect(overlay.status).toBe("MATCHED");
    expect(overlay.markers).toHaveLength(2);
    expect(overlay.markers.map(item => item.candle_start_ms)).toEqual([
      t + 2 * 300000, t + 7 * 300000,
    ]);
    expect(overlay.markers.map(item => item.order_side)).toEqual(["Buy", "Sell"]);
    expect(revealedPaperMarkers(overlay, [
      history.events[0].candle!, history.events[1].candle!,
      history.events[2].candle!,
    ])).toHaveLength(1);
    expect(revealedPaperMarkers(overlay, [])).toEqual([]);
    expect(JSON.stringify(history.events)).toBe(original); // never modify the simulation
  });

  it("counts only causally revealed PAPER entry and exit allocations, including partials", () => {
    const facts = parsePaperEpisodeFacts(source);
    const doc = market();
    const overlay = matchPaperFactsToMarket(facts, doc);
    const candles = doc.events.map(event => event.candle!);
    expect(visiblePaperExecutionCounts(facts, overlay, [])).toEqual({ entries: 0, exits: 0 });
    expect(visiblePaperExecutionCounts(facts, overlay, candles.slice(0, 3))).toEqual({ entries: 1, exits: 0 });
    expect(visiblePaperExecutionCounts(facts, overlay, candles)).toEqual({ entries: 1, exits: 1 });
    const partials = { ...facts, execution_allocations: [
      ...facts.execution_allocations,
      { ...facts.execution_allocations[0], allocation_role: "INCREASE" as const },
      { ...facts.execution_allocations[1], allocation_role: "REDUCE" as const },
    ] };
    expect(visiblePaperExecutionCounts(partials, overlay, candles)).toEqual({ entries: 2, exits: 2 });
    expect(visiblePaperExecutionCounts(facts, matchPaperFactsToMarket(facts, market("ETHUSDT")), candles))
      .toEqual({ entries: 0, exits: 0 });
  });

  it("maps exact M5-boundary executions to the next fully closed bar, not the past", () => {
    const changed = {
      ...source, opened_at_ms: t + 2 * 300000,
      execution_allocations: [
        { ...source.execution_allocations[0], occurred_at_ms: t + 2 * 300000 },
        source.execution_allocations[1],
      ],
    };
    const parsed = parsePaperEpisodeFacts(changed);
    const doc = market();
    const overlay = matchPaperFactsToMarket(parsed, doc);
    expect(overlay.status).toBe("MATCHED");
    expect(overlay.markers[0].candle_start_ms).toBe(t + 2 * 300000);
    expect(revealedPaperMarkers(overlay, doc.events.slice(0, 2).map(x => x.candle!))).toEqual([]);
    expect(revealedPaperMarkers(overlay, doc.events.slice(0, 3).map(x => x.candle!))).toHaveLength(1);
  });

  it("fails closed when ticker, source, candle coverage or history provenance mismatch", () => {
    const facts = parsePaperEpisodeFacts(source);
    expect(matchPaperFactsToMarket(facts, market("ETHUSDT")).status).toBe("WAIT_MARKET");
    expect(matchPaperFactsToMarket(facts, market("BTCUSDT", 4)).markers).toEqual([]);
    expect(matchPaperFactsToMarket(facts, { ...market(), demo: true }).markers).toEqual([]);
    expect(matchPaperFactsToMarket(facts, {
      ...market(), market_data_source: undefined,
    }).markers).toEqual([]);
    expect(matchPaperFactsToMarket(facts, {
      ...market(), mode: "STRATEGY",
    }).markers).toEqual([]);
    const withGap = market();
    withGap.events.splice(2, 1);
    expect(matchPaperFactsToMarket(facts, withGap).markers).toEqual([]);
  });

  it("rejects imported simulated, MAIN, forged controller and unproven execution facts", () => {
    for (const patch of [
      { namespace: "SIMULATION" }, { account_id: "bybit-main" },
      { replay_evidence: "FULL_REPLAY" }, { trade_episode_id: "random" },
      { cohort: "MANUAL" }, { pnl_usdt: "4" },
    ]) expect(() => parsePaperEpisodeFacts({ ...source, ...patch })).toThrow();
    for (const patch of [
      { order_side: "Sell" }, { execution_price: "NaN" },
      { allocated_quantity: "0" }, { controller: "MANUAL" },
      { occurred_at_ms: source.opened_at_ms - 1000 },
    ]) expect(() => parsePaperEpisodeFacts({
      ...source, execution_allocations: [{ ...source.execution_allocations[0], ...patch },
        source.execution_allocations[1]],
    })).toThrow();
    expect(() => parsePaperEpisodeFacts({
      ...source, execution_allocations: [source.execution_allocations[0]],
    })).toThrow();
  });

  it("reads exact D2 setup and decision observations as optional non-executable context", () => {
    const imported = parsePaperEpisodeFacts({ ...source, setup_context: linkedD2 });
    expect(imported.setup_context?.status).toBe("EXACT_D2_LINK");
    if (imported.setup_context?.status !== "EXACT_D2_LINK") throw new Error("missing D2");
    expect(imported.setup_context.setup.setup_id).toBe("candidate-42");
    expect(imported.setup_context.setup.timeframe).toBe("5m");
    expect(imported.setup_context.decisions.map(e => e.reason_code))
      .toEqual(["STRATEGY_OK", "RISK_OK"]);
    expect(imported.setup_context.geometry_status).toBe("NOT_EXPORTED");
    expect(imported.execution_allocations).toHaveLength(2); // never mixed with D2.
    expect(parsePaperEpisodeFacts(source).setup_context).toBeUndefined();
    const missing = parsePaperEpisodeFacts({ ...source, setup_context: {
      status: "NO_EXACT_EPISODE_LINK", source: "TRADING_DIARY_D2",
      geometry_status: "NOT_EXPORTED", decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG",
    } });
    expect(missing.setup_context?.status).toBe("NO_EXACT_EPISODE_LINK");
  });

  it("parses only exact archived frozen geometry separately from virtual candle geometry", () => {
    const sourceD2 = {
      ...linkedD2, geometry_status: "ORIGINAL_ARCHIVE_HASH_VERIFIED",
      original_geometry: originalArchive,
    };
    const imported = parsePaperEpisodeFacts({ ...source, setup_context: sourceD2 });
    expect(imported.setup_context?.geometry_status).toBe("ORIGINAL_ARCHIVE_HASH_VERIFIED");
    if (imported.setup_context?.status !== "EXACT_D2_LINK") throw new Error("missing D2");
    expect(imported.setup_context.original_geometry?.boundaries[0].anchors).toEqual([
      { bar_open_time_ms: t, price: 99 },
      { bar_open_time_ms: t + 300_000, price: 100 },
    ]);
    const history = market();
    const events = JSON.stringify(history.events);
    expect(matchPaperFactsToMarket(imported, history).status).toBe("MATCHED");
    expect(JSON.stringify(history.events)).toBe(events); // no simulated strategy mutation
  });

  it("rejects unlinked, mismatched, future and corrupted original source geometry", () => {
    const d2 = {
      ...linkedD2, geometry_status: "ORIGINAL_ARCHIVE_HASH_VERIFIED",
      original_geometry: originalArchive,
    };
    for (const invalid of [
      { ...d2, original_geometry: { ...originalArchive, signal_id: "different" } },
      { ...d2, original_geometry: { ...originalArchive, sent_at_ms: source.closed_at_ms + 1 } },
      { ...d2, original_geometry: { ...originalArchive, sha256: "garbage" } },
      { ...d2, original_geometry: { ...originalArchive, snapshot: {
        ...originalArchive.snapshot, symbol: "ETHUSDT",
      } } },
      { ...d2, original_geometry: { ...originalArchive, snapshot: {
        ...originalArchive.snapshot, boundaries: [{
          boundary_id: "bad", kind: "ray", anchors: [
            { bar_open_time_ms: t + 90_000, price: 99 },
            { bar_open_time_ms: t + 300_000, price: 100 },
          ],
        }],
      } } },
      { ...d2, original_geometry: undefined },
      { ...linkedD2, original_geometry: originalArchive },
      { status: "NO_EXACT_EPISODE_LINK", source: "TRADING_DIARY_D2",
        geometry_status: "ORIGINAL_ARCHIVE_HASH_VERIFIED",
        decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG",
        original_geometry: originalArchive },
    ]) expect(() => parsePaperEpisodeFacts({ ...source, setup_context: invalid })).toThrow();
  });

  it("rejects contradictory, unauthenticated or future-leaking D2 claims", () => {
    for (const invalid of [
      { ...linkedD2, status: "NO_EXACT_EPISODE_LINK" },
      { ...linkedD2, geometry_status: "FULL_SNAPSHOT" },
      { ...linkedD2, consistency: "ATOMIC_WITH_PAPER" },
      { ...linkedD2, setup: { ...linkedD2.setup, symbol: "ETHUSDT" } },
      { ...linkedD2, setup: { ...linkedD2.setup, origin: "TERMINAL_MANUAL" } },
      { ...linkedD2, decisions: linkedD2.decisions.slice(0, 1) },
      { ...linkedD2, decisions: [linkedD2.decisions[1], linkedD2.decisions[0]] },
      { ...linkedD2, decisions: [
        linkedD2.decisions[0], { ...linkedD2.decisions[1], reason_code: "" },
      ] },
    ]) expect(() => parsePaperEpisodeFacts({ ...source, setup_context: invalid })).toThrow();
  });

  it("accepts scientific Decimal text without changing the original amount", () => {
    const exported = { ...source,
      realized_price_pnl_usdt: "0E-8", known_execution_fees_usdt: "0E-8",
      pnl_usdt: "0E-8",
      execution_allocations: source.execution_allocations.map(a => ({ ...a, allocated_fee: "0E-8" })),
    };
    const facts = parsePaperEpisodeFacts(exported);
    expect(facts.pnl_usdt).toBe("0E-8");
    expect(facts.execution_allocations[0].allocated_fee).toBe("0E-8");
  });
});


describe("PAPER mixed-controller cohorts match canonical Diary scope", () => {
  const [open, close] = source.execution_allocations;
  const mixed = (allocations: typeof source.execution_allocations,
                 cohort = "JOINT_MANAGEMENT", owner = "ROBOT") =>
    ({ ...source, cohort, owner, execution_allocations: allocations });
  const reduce = { ...close, execution_id: "exec-reduce", order_id: "order-reduce",
    allocation_role: "REDUCE", controller: "MANUAL", allocated_quantity: "1",
    occurred_at_ms: open.occurred_at_ms + 1000 };
  const increase = { ...open, execution_id: "exec-increase", order_id: "order-increase",
    allocation_role: "INCREASE", controller: "MANUAL", allocated_quantity: "1",
    occurred_at_ms: open.occurred_at_ms + 1000 };

  it("accepts manual opening and Robot close under both joint report scopes", () => {
    const rows = [{ ...open, controller: "MANUAL" }, close];
    for (const owner of ["ROBOT", "MANUAL"]) {
      const facts = parsePaperEpisodeFacts(mixed(rows, "JOINT_MANAGEMENT", owner));
      expect(facts.execution_allocations.map(a => a.controller)).toEqual(["MANUAL", "ROBOT"]);
      expect(facts.cohort).toBe("JOINT_MANAGEMENT");
    }
  });

  it("replays manual open and increase, then Robot increase and close", () => {
    const rows = [
      { ...open, controller: "MANUAL" },
      increase,
      { ...increase, execution_id: "exec-robot-add", order_id: "order-robot-add",
        controller: "ROBOT", occurred_at_ms: increase.occurred_at_ms + 1000 },
      { ...close, allocated_quantity: "4" },
    ];
    const facts = parsePaperEpisodeFacts(mixed(rows));
    expect(facts.execution_allocations).toEqual(rows);
    expect(matchPaperFactsToMarket(facts, market()).markers).toHaveLength(4);
  });

  it("accepts manual partial reduction or increase without changing the source executions", () => {
    for (const mid of [reduce, increase]) {
      const rows = [open, mid, { ...close,
        allocated_quantity: mid.allocation_role === "REDUCE" ? "1" : "3" }];
      const facts = parsePaperEpisodeFacts(mixed(rows));
      expect(facts.execution_allocations).toEqual(rows);
      expect(matchPaperFactsToMarket(facts, market()).markers).toHaveLength(3);
    }
  });

  it("accepts manual increase and manual final close as joint, not assisted", () => {
    const rows = [open, increase, { ...close, controller: "MANUAL", allocated_quantity: "3" }];
    expect(parsePaperEpisodeFacts(mixed(rows)).cohort).toBe("JOINT_MANAGEMENT");
    expect(() => parsePaperEpisodeFacts(mixed(rows, "ROBOT_MANUAL_CLOSE"))).toThrow();
  });

  it("rejects mislabeled autonomous, assisted, unknown and invalid intermediate lifecycle", () => {
    const assisted = [open, { ...close, controller: "MANUAL" }];
    expect(parsePaperEpisodeFacts(mixed(assisted, "ROBOT_MANUAL_CLOSE")).cohort)
      .toBe("ROBOT_MANUAL_CLOSE");
    for (const rows of [
      [open, close],
      assisted,
      [open, { ...reduce, controller: "EXTERNAL" }, close],
      [open, { ...increase, allocation_role: "OPEN" }, close],
    ]) expect(() => parsePaperEpisodeFacts(mixed(rows))).toThrow();
  });
});


describe("Exact Robot candidate archive independent of D2", () => {
  const d2 = { status: "D2_STORE_ABSENT", source: "TRADING_DIARY_D2",
    geometry_status: "NOT_EXPORTED", decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG" };
  const candidate = {
    verified_signal: {
      trade_episode_id: source.trade_episode_id, source_revision: source.source_revision,
      candidate_id: "candidate-42", pattern: "Falling Wedge", source_timeframe: "5m",
      status: "PROVEN", provenance: "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY",
      evidence_scope: "EXACT_WEDGE_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE",
    },
    signal_time_ms: t + 300_000,
    geometry: { ...originalArchive, linkage_basis: "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE" },
  };
  it("preserves original boundaries and truthful D2 absence", () => {
    const imported = parsePaperEpisodeFacts({ ...source, setup_context: d2, candidate_geometry: candidate });
    expect(imported.setup_context?.status).toBe("D2_STORE_ABSENT");
    expect(imported.candidate_geometry?.geometry.boundaries[0].anchors)
      .toEqual(originalArchive.snapshot.boundaries[0].anchors);
    expect(imported.candidate_geometry?.pattern).toBe("Falling Wedge");
  });
  it("rejects mismatched revision, episode, candidate, timeframe, future time and conflicting D2", () => {
    for (const patch of [
      { source_revision: 4 }, { trade_episode_id: "te_" + "b".repeat(24) },
      { candidate_id: "other" }, { source_timeframe: "1m" }, { status: "UNPROVEN" },
    ]) expect(() => parsePaperEpisodeFacts({ ...source, setup_context: d2,
      candidate_geometry: { ...candidate, verified_signal: { ...candidate.verified_signal, ...patch } },
    })).toThrow();
    expect(() => parsePaperEpisodeFacts({ ...source, setup_context: d2,
      candidate_geometry: { ...candidate, signal_time_ms: originalArchive.sent_at_ms + 1 },
    })).toThrow();
    expect(() => parsePaperEpisodeFacts({ ...source, setup_context: { ...d2, status: "CONFLICTING_D2_LINK" },
      candidate_geometry: candidate,
    })).toThrow();
  });
});


describe("Native archived boundaries on the shared drawing overlay", () => {
  it("preserves source prices, finite segment endpoints and UTC projection across display windows", () => {
    const boundaries = [
      { boundary_id: "segment", kind: "segment", anchors: originalArchive.snapshot.boundaries[0].anchors },
      { boundary_id: "ray", kind: "ray", anchors: originalArchive.snapshot.boundaries[0].anchors },
      { boundary_id: "horizontal", kind: "horizontal", anchors: [{ bar_open_time_ms: t, price: 99 }] },
      { boundary_id: "horizontal-ray", kind: "horizontal-ray", anchors: [{ bar_open_time_ms: t+300000, price: 100 }] },
    ];
    const d2 = { ...linkedD2, geometry_status: "ORIGINAL_ARCHIVE_HASH_VERIFIED",
      original_geometry: { ...originalArchive, snapshot: { ...originalArchive.snapshot, boundaries } } };
    const facts = parsePaperEpisodeFacts({ ...source, setup_context: d2 });
    const history = market();
    const overlay = matchPaperFactsToMarket(facts, history);
    const bars = history.events.map(e => e.candle!);
    const at = t + 4 * 300000;
    const native = visiblePaperBoundaryDrawings(facts, overlay, at, bars);
    expect(native.map(d => d.type)).toEqual(["trend", "ray", "horizontal", "horizontal-ray"]);
    expect(native.every(d => d.locked && d.referenceStroke === "dashed")).toBe(true);
    expect(native[0].anchors.map(a => a.price)).toEqual([99, 100]);
    expect(native[1].anchors.map(a => a.price)).toEqual([99, 102]);
    expect(native[3].anchors[0]).toEqual({ logical: (t+300000)/300000, price: 100 });
    const clipped = visiblePaperBoundaryDrawings(facts, overlay, at, bars.slice(2));
    expect(clipped.map(d => d.type)).toEqual(["ray", "horizontal", "horizontal-ray"]);
    expect(clipped[0].anchors.map(a => a.price)).toEqual([101, 102]);
    expect(facts.setup_context?.status === "EXACT_D2_LINK" &&
      facts.setup_context.original_geometry?.boundaries).toEqual(boundaries);
  });
});

describe("Recorded wedge revisions", () => {
  it("reveals only causal observations and rejects a conflicting chain without hiding fills", () => {
    const old = { boundary_id: "upper", kind: "ray", anchors: [
      {bar_open_time_ms:t,price:102},{bar_open_time_ms:t+300000,price:101},
    ]};
    const current = { ...old, anchors: [old.anchors[0],{bar_open_time_ms:t+600000,price:101}] };
    const at = t+900001;
    const d2 = { ...linkedD2, geometry_status:"ORIGINAL_ARCHIVE_HASH_VERIFIED",
      original_geometry:{ ...originalArchive,snapshot:{...originalArchive.snapshot,boundaries:[old]}} };
    const event = { revision:1, event:"Паттерн перестроен", event_time_ms:at,
      candidate_id:"candidate-42",source_geometry_sha256:"a".repeat(64),family:"falling",
      source_trade_id:"print-1",reason:"CONTROL_CONTACT",previous_extreme:"98",
      trigger_price:"97.99",previous_boundary:old,current_boundary:current };
    const payload = { schema:"BYBITSCANNER_WEDGE_GEOMETRY_REVISIONS_V1",
      source:"ROBOT_OBSERVED_PUBLIC_TRADES",coverage:"LOCAL_OBSERVATION_NOT_COMPLETE_EXCHANGE_TAPE",
      candidate_id:"candidate-42",source_geometry_sha256:"a".repeat(64),events:[event] };
    const facts = parsePaperEpisodeFacts({...source,setup_context:d2,geometry_revisions:payload});
    expect(visibleGeometryRevisions(facts,at-1)).toEqual([]);
    expect(visibleGeometryRevisions(facts,at)[0].current_boundary).toEqual(current);
    expect(visibleGeometryRevisions(facts,at)[0].previous_boundary).toEqual(old);
    expect(visibleGeometryRevisions(facts,at-1)).toEqual([]); // rewind
    const history = market();
    const overlay = matchPaperFactsToMarket(facts, history);
    const candles = history.events.map(e => e.candle!);
    const before = visiblePaperBoundaryDrawings(facts, overlay, at - 1, candles);
    expect(before).toEqual([expect.objectContaining({
      id: "paper-original:upper", type: "ray", locked: true, referenceStroke: "dashed",
      anchors: [{ logical: t / 300000, price: 102 }, { logical: (t + 600000) / 300000, price: 100 }],
    })]);
    const revised = visiblePaperBoundaryDrawings(facts, overlay, at, candles);
    expect(revised).toEqual([
      expect.objectContaining({ id: "paper-original:upper", referenceStroke: "solid",
        anchors: [{ logical: t / 300000, price: 102 }, { logical: (t + 600000) / 300000, price: 101 }] }),
      expect.objectContaining({ id: "paper-original:upper:previous", referenceStroke: "dashed", anchors: before[0].anchors }),
    ]);
    expect(visiblePaperBoundaryDrawings(facts, overlay, at - 1, candles)).toEqual(before);
    expect(visiblePaperBoundaryDrawings(facts, overlay, originalArchive.sent_at_ms - 1, candles)).toEqual([]);
    expect(visiblePaperBoundaryDrawings(facts, matchPaperFactsToMarket(facts, market("ETHUSDT")), at, candles)).toEqual([]);
    const broken = parsePaperEpisodeFacts({...source,setup_context:d2,
      geometry_revisions:{...payload,events:[{...event,previous_boundary:current}]}});
    expect(broken.geometry_revisions).toBeUndefined();
    expect(broken.execution_allocations).toHaveLength(2);
  });
});


it("shows only verified saved Box plan after its decision, without converting plans to executions", () => {
  const d2 = { status: "NO_EXACT_EPISODE_LINK", source: "TRADING_DIARY_D2",
    geometry_status: "NOT_EXPORTED", decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG" };
  const box = {
    schema: "BYBITSCANNER_FROZEN_BOX_PLAN_GEOMETRY_V1",
    source: "VERIFIED_DURABLE_BOX_PLAN_NOT_ORIGINAL_ARCHIVE",
    trade_episode_id: source.trade_episode_id, source_revision: source.source_revision,
    source_candidate_id: "box-plan-" + "a".repeat(64), robot_candidate_id: "box-robot-" + "a".repeat(64),
    source_snapshot_sha256: "b".repeat(64), symbol: source.symbol, side: source.side, timeframe: "5",
    a_time_ms: t, b_time_ms: t + 300000, decision_time_ms: t + 600000,
    anchors: { a_price: "112", b_price: "100" },
    fibonacci: { f1: "100", f1618: "92.584", f2618: "80.584" },
    limit_prices: ["94", "93.2", "92.4", "91.6"],
  };
  const facts = parsePaperEpisodeFacts({ ...source, setup_context: d2, box_plan_geometry: box });
  const overlay = matchPaperFactsToMarket(facts, market());
  expect(facts.box_plan_geometry?.fibonacci.f1618).toBe("92.584");
  expect(visiblePaperFibonacci(facts, overlay, box.decision_time_ms - 1)).toEqual([]);
  expect(visiblePaperFibonacci(facts, overlay, box.decision_time_ms)).toEqual([expect.objectContaining({
    id: "paper-saved-box-plan", type: "fibonacci", locked: true, referenceExtendRight: true,
    anchors: [{logical: t / 300000, price: 112}, {logical: (t + 300000) / 300000, price: 100}],
  })]);
  const sourceId = "source-original:" + "e".repeat(24);
  const archived = {
    ...originalArchive, signal_id: sourceId, sent_at_ms: t + 601000,
    linkage_basis: "EXACT_BOX_PLAN_HANDLE_ORIGINAL_ARCHIVE",
    snapshot: {
      ...originalArchive.snapshot, signal_id: sourceId, timeframe: "5",
      bars: [...originalArchive.snapshot.bars,
        {open_time_ms: t + 600000, open: 100, high: 112, low: 98, close: 101}],
      boundaries: [{boundary_id: "box_fibonacci", kind: "fibonacci", anchors: [
        {bar_open_time_ms: t, price: 112}, {bar_open_time_ms: t + 300000, price: 100},
      ]}],
    },
  };
  const enriched = parsePaperEpisodeFacts({ ...source, setup_context: d2,
    box_plan_geometry: {...box, original_geometry: archived} });
  expect(enriched.box_plan_geometry?.original_geometry?.signal_id).toBe(sourceId);
  expect(visiblePaperFibonacci(enriched, overlay, archived.sent_at_ms - 1)).toEqual([]);
  expect(visiblePaperFibonacci(enriched, overlay, archived.sent_at_ms)[0].id).toBe("paper-original:box_fibonacci");
  const wrong = parsePaperEpisodeFacts({ ...source, setup_context: d2,
    box_plan_geometry: {...box, original_geometry: {...archived, sent_at_ms: box.decision_time_ms - 1}} });
  expect(wrong.box_plan_geometry?.original_geometry).toBeUndefined();
  expect(wrong.execution_allocations).toEqual(facts.execution_allocations);
  const future = parsePaperEpisodeFacts({ ...source, setup_context: d2,
    box_plan_geometry: {...box, original_geometry: {...archived, sent_at_ms: source.opened_at_ms + 1}} });
  expect(future.box_plan_geometry?.original_geometry).toBeUndefined();
  expect(future.execution_allocations).toEqual(facts.execution_allocations);
  const contradictory = parsePaperEpisodeFacts({ ...source, setup_context: d2,
    box_plan_geometry: {...box, fibonacci: {...box.fibonacci, f1618: "92"}} });
  expect(visiblePaperFibonacci(contradictory, overlay, box.decision_time_ms)).toEqual([]);
  expect(contradictory.execution_allocations).toEqual(facts.execution_allocations);
  expect(visibleBoxPlanTimeline(facts, overlay, box.decision_time_ms - 1)).toEqual([]);
  expect(visibleBoxPlanTimeline(facts, overlay, null)).toEqual([]);
  expect(visibleBoxPlanTimeline(null, overlay, box.decision_time_ms)).toEqual([]);
  expect(visibleBoxPlanTimeline(facts, matchPaperFactsToMarket(facts, market("ETHUSDT")), source.opened_at_ms)).toEqual([]);
  expect(visibleBoxPlanTimeline(facts, overlay, source.opened_at_ms - 1)).toEqual([]);
  const [planEvent] = visibleBoxPlanTimeline(facts, overlay, source.opened_at_ms);
  expect(planEvent).toEqual(expect.objectContaining({
    id: "box-plan:" + box.source_candidate_id, timeMs: source.opened_at_ms,
    summary: "План Ikigai Box подтверждён к первому входу · не решение Admission",
  }));
  expect(planEvent.details).toContain(new Date(box.decision_time_ms).toISOString());
  expect(planEvent.details).toContain("время расчёта неизвестно");
  expect(planEvent.details).toContain("плановые P1–P4: 94 / 93.2 / 92.4 / 91.6");
  expect(planEvent.details).toContain("выставление заявок не подтверждается");
  expect(planEvent.provenance).toContain(box.robot_candidate_id);
  expect(planEvent.provenance).toContain(box.source_snapshot_sha256);
  expect(visibleBoxPlanTimeline(enriched, overlay, source.opened_at_ms)).toEqual([planEvent]);
  expect(planEvent).not.toHaveProperty("executionId");
  expect(facts.execution_allocations).toHaveLength(source.execution_allocations.length);
  expect(visibleBoxPlan(facts, overlay, box.decision_time_ms - 1)).toBeUndefined();
  expect(visibleBoxPlan(facts, overlay, box.decision_time_ms)).toEqual(facts.box_plan_geometry);
  expect(visibleBoxPlan(facts, matchPaperFactsToMarket(facts, market("ETHUSDT")), box.decision_time_ms)).toBeUndefined();
  for (const patch of [{ source_revision: 99 }, { robot_candidate_id: "foreign" },
    { decision_time_ms: source.opened_at_ms + 1 }, { limit_prices: ["94"] }]) {
    const bad = parsePaperEpisodeFacts({ ...source, setup_context: d2, box_plan_geometry: { ...box, ...patch } });
    expect(bad.box_plan_geometry).toBeUndefined();
    expect(visibleBoxPlanTimeline(bad, overlay, source.opened_at_ms)).toEqual([]);
    expect(bad.execution_allocations).toEqual(facts.execution_allocations);
  }
});


it("passes through exact archived native Fibonacci without converting it to rays", () => {
  const boundary = { ...originalArchive.snapshot.boundaries[0], boundary_id: "box_fibonacci", kind: "fibonacci" };
  const facts = parsePaperEpisodeFacts({ ...source, setup_context: {
    ...linkedD2, geometry_status: "ORIGINAL_ARCHIVE_HASH_VERIFIED",
    original_geometry: {...originalArchive, snapshot: {...originalArchive.snapshot, boundaries: [boundary]}},
  }});
  const overlay = matchPaperFactsToMarket(facts, market());
  expect(visiblePaperFibonacci(facts, overlay, originalArchive.sent_at_ms - 1)).toEqual([]);
  expect(visiblePaperFibonacci(facts, overlay, originalArchive.sent_at_ms)).toEqual([expect.objectContaining({
    id: "paper-original:box_fibonacci", type: "fibonacci", locked: true,
    anchors: [{logical: t / 300000, price: 99}, {logical: (t + 300000) / 300000, price: 100}],
  })]);
  expect(visiblePaperFibonacci(facts, matchPaperFactsToMarket(facts, market("ETHUSDT")), originalArchive.sent_at_ms)).toEqual([]);
});


describe("Exact campaign metadata is causal and optional", () => {
  const context = {
    schema: "BYBITSCANNER_PAPER_EPISODE_CAMPAIGN_CONTEXT_V1",
    source: "EXACT_ROBOT_CAMPAIGN_ENTRY_AND_RESOLVED_PROTECTION_EXIT",
    source_revision: source.source_revision, trade_episode_id: source.trade_episode_id,
    campaign_id: "campaign-1", candidate_id: "candidate-42",
    attempt_index: 1, recorded_attempts: 1,
    signal_time_ms: t + 300000 + 1000, signal_pattern: "IKIGAI_BOX", signal_timeframe: "5",
    exit_reason: "STOP", exit_execution_id: "exec-2",
    campaign_terminal_state: "UNPROVEN", decisions_coverage: "NOT_PROVIDED",
  };
  it("reveals the proven trigger only with the closing candle, not before", () => {
    const facts = parsePaperEpisodeFacts({ ...source, campaign_context: {
      ...context, exit_trigger_price: "99.25",
    } });
    const history = market();
    const overlay = matchPaperFactsToMarket(facts, history);
    const candles = history.events.map(e => e.candle!);
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 7), source.closed_at_ms).exitTriggerPrice)
      .toBeUndefined();
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 8), t + 8 * 300000).exitTriggerPrice)
      .toBe("99.25");
    for (const price of ["0", "NaN", "-2", 99]) {
      const bad = parsePaperEpisodeFacts({ ...source, campaign_context: {
        ...context, exit_trigger_price: price,
      } });
      expect(bad.campaign_context?.exit_trigger_price).toBeUndefined();
      expect(bad.campaign_context?.exit_reason).toBe("STOP");
      expect(bad.execution_allocations).toEqual(source.execution_allocations);
    }
  });
  it("reveals signal, attempt and exact STOP only at their proven times", () => {
    const facts = parsePaperEpisodeFacts({ ...source, campaign_context: context });
    const history = market();
    const overlay = matchPaperFactsToMarket(facts, history);
    const candles = history.events.map(e => e.candle!);
    expect(facts.campaign_context?.campaign_terminal_state).toBe("UNPROVEN");
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 1), t + 300000)).toEqual({});
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 2), t + 600000))
      .toEqual({ signal: { signal_time_ms: context.signal_time_ms,
        signal_pattern: "IKIGAI_BOX", signal_timeframe: "5", candidate_id: "candidate-42" } });
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 3), t + 900000))
      .toMatchObject({ attemptIndex: 1 });
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 7), t + 7 * 300000).exitReason)
      .toBeUndefined();
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 7), source.closed_at_ms).exitReason)
      .toBeUndefined(); // Closing M5 is still not revealed.
    expect(visiblePaperCampaignContext(facts, overlay, candles.slice(0, 8), t + 8 * 300000))
      .toMatchObject({ attemptIndex: 1, exitReason: "STOP" });
    expect(visiblePaperCampaignContext(facts, matchPaperFactsToMarket(facts, market("ETHUSDT")), candles, t + 3000000))
      .toEqual({});
    expect(facts.pnl_usdt).toBe(source.pnl_usdt);
    expect(facts.execution_allocations).toEqual(source.execution_allocations);
  });
  it("rejects contradictory metadata without dropping execution evidence", () => {
    for (const patch of [
      { source_revision: 4 }, { trade_episode_id: "te_" + "b".repeat(24) },
      { exit_execution_id: "exec-1" }, { exit_reason: "EMERGENCY_CLOSE" },
      { attempt_index: 2 }, { recorded_attempts: 4 }, { signal_time_ms: source.opened_at_ms + 1 },
      { campaign_terminal_state: "PROVEN" }, { decisions_coverage: "COMPLETE" },
      { exit_reason: "TAKE" }, { recorded_attempts: 3 },
    ]) {
      const facts = parsePaperEpisodeFacts({ ...source, campaign_context: { ...context, ...patch } });
      expect(facts.campaign_context).toBeUndefined();
      expect(facts.execution_allocations).toEqual(source.execution_allocations);
    }
    const take = parsePaperEpisodeFacts({ ...source, campaign_context: {
      ...context, exit_reason: "TAKE", campaign_terminal_state: "PROVEN",
    } });
    expect(take.campaign_context?.exit_reason).toBe("TAKE");
    const priorStop = parsePaperEpisodeFacts({ ...source, campaign_context: {
      ...context, recorded_attempts: 2, campaign_terminal_state: "PROVEN",
    } });
    expect(priorStop.campaign_context?.exit_reason).toBe("STOP");
    const manual = parsePaperEpisodeFacts({
      ...source, owner: "MANUAL", cohort: "MANUAL",
      execution_allocations: source.execution_allocations.map(a => ({ ...a, controller: "MANUAL" })),
      campaign_context: context,
    });
    expect(manual.campaign_context).toBeUndefined();
  });
});


describe("Exact MIRROR breakout archive with a different entry timeframe", () => {
  const d2 = { status: "D2_STORE_ABSENT", source: "TRADING_DIARY_D2",
    geometry_status: "NOT_EXPORTED", decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG" };
  const levelId = "lvl-" + "a".repeat(24);
  const archiveId = "mirror-origin:" + "b".repeat(24);
  const payload = {
    verified_signal: {
      trade_episode_id: source.trade_episode_id, source_revision: source.source_revision,
      candidate_id: "entry-42", pattern: "MIRROR", source_timeframe: "1m",
      status: "PROVEN", provenance: "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY",
      evidence_scope: "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE",
    },
    signal_time_ms: t + 300_000,
    mirror_lineage: {
      level_id: levelId, level_timeframe: "5", entry_timeframe: "1",
      confirmation_open_ms: t + 360_000, confirmation_close_ms: t + 420_000,
      candidate_snapshot_sha256: "c".repeat(64),
    },
    geometry: {
      ...originalArchive, signal_id: archiveId,
      linkage_basis: "EXACT_MIRROR_FROZEN_ENTRY_BREAKOUT_ARCHIVE",
      snapshot: {
        ...originalArchive.snapshot, signal_id: archiveId, timeframe: "5",
        bars: [
          {open_time_ms: t - 300_000, open: 100, high: 102, low: 98, close: 101},
          {open_time_ms: t, open: 100, high: 102, low: 98, close: 101},
        ],
        mirror_origin: {level_id: levelId, source: "swing_zone", pattern: null, retest_confirmed: false},
        boundaries: [{boundary_id: levelId, kind: "horizontal-ray",
          anchors: [{bar_open_time_ms: t - 300_000, price: 99}]}],
      },
    },
  };
  it("preserves both timeframes and the immutable source anchors", () => {
    const facts = parsePaperEpisodeFacts({...source, setup_context: d2, mirror_original_geometry: payload});
    expect(facts.candidate_geometry?.geometry.signal_id).toBe(archiveId);
    expect(facts.candidate_geometry?.geometry.boundaries).toEqual(payload.geometry.snapshot.boundaries);
    expect(facts.candidate_geometry?.timeframe).toBe("1m");
    expect(facts.candidate_geometry?.original_timeframe).toBe("5");
  });
  it("does not hide fills when optional MIRROR lineage conflicts", () => {
    for (const bad of [
      {...payload, verified_signal: {...payload.verified_signal, source_revision: 99}},
      {...payload, mirror_lineage: {...payload.mirror_lineage, level_id: "lvl-" + "d".repeat(24)}},
      {...payload, mirror_lineage: {...payload.mirror_lineage, entry_timeframe: "5"}},
      {...payload, signal_time_ms: t + 300_001},
    ]) {
      const facts = parsePaperEpisodeFacts({...source, setup_context: d2, mirror_original_geometry: bad});
      expect(facts.candidate_geometry).toBeUndefined();
      expect(facts.execution_allocations).toHaveLength(2);
    }
  });
});


it("labels only the exact autonomous partial and final catapult fills", () => {
  const allocations = [
    source.execution_allocations[0],
    { ...source.execution_allocations[1], execution_id: "partial", order_id: "partial-order",
      allocation_role: "REDUCE", allocated_quantity: "1", allocated_fee: "0.02",
      occurred_at_ms: t + 5 * 300000 + 2000 },
    { ...source.execution_allocations[1], allocated_quantity: "1", allocated_fee: "0.03" },
  ];
  const labels = [
    { execution_id: "partial", order_id: "partial-order", action: "WEDGE_PARTIAL" },
    { execution_id: "exec-2", order_id: "order-2", action: "CATAPULT_REMAINDER" },
  ];
  const doc = { ...source, execution_allocations: allocations, robot_exit_actions: labels };
  expect(parsePaperEpisodeFacts(doc).execution_allocations.map(a => a.robot_exit_action))
    .toEqual([undefined, "WEDGE_PARTIAL", "CATAPULT_REMAINDER"]);
  expect(parsePaperEpisodeFacts(doc).execution_allocations[1].robot_partial_reason).toBeUndefined();
  for (const reason of ["PLUS_TWO_R", "IMPULSE_FADE", "UNKNOWN", "invalid"]) {
    const parsed = parsePaperEpisodeFacts({...doc, robot_exit_actions: [
      {...labels[0], partial_reason: reason}, {...labels[1], partial_reason: reason},
    ]});
    expect(parsed.execution_allocations[1].robot_partial_reason)
      .toBe(reason === "PLUS_TWO_R" || reason === "IMPULSE_FADE" ? reason : undefined);
    expect(parsed.execution_allocations[2].robot_partial_reason).toBeUndefined();
    expect(parsed.execution_allocations[1].robot_exit_action).toBe("WEDGE_PARTIAL");
  }
  const stop = {action_id: "robot-be-stop-" + "a".repeat(32),
    partial_execution_id: "partial", occurred_at_ms: t + 6 * 300000,
    previous_stop: "98", stop_price: "100"};
  expect(parsePaperEpisodeFacts({...doc, robot_breakeven_stop: stop}).robot_breakeven_stop).toEqual(stop);
  const unchanged = {kind: "NO_CHANGE", partial_execution_id: "partial",
    occurred_at_ms: stop.occurred_at_ms, stop_price: "100"};
  expect(parsePaperEpisodeFacts({...doc, robot_breakeven_stop_unchanged: unchanged})
    .robot_breakeven_stop_unchanged).toEqual(unchanged);
  for (const bad of [{...unchanged, partial_execution_id: "exec-2"},
    {...unchanged, occurred_at_ms: source.closed_at_ms + 1},
    {...unchanged, stop_price: "0"}, {...unchanged, action_id: stop.action_id}]) {
    const parsed = parsePaperEpisodeFacts({...doc, robot_breakeven_stop_unchanged: bad});
    expect(parsed.robot_breakeven_stop_unchanged).toBeUndefined();
    expect(parsed.execution_allocations).toHaveLength(3);
  }
  const conflicting = parsePaperEpisodeFacts({...doc, robot_breakeven_stop: stop,
    robot_breakeven_stop_unchanged: unchanged});
  expect(conflicting.robot_breakeven_stop).toBeUndefined();
  expect(conflicting.robot_breakeven_stop_unchanged).toBeUndefined();
  for (const bad of [
    {...stop, partial_execution_id: "exec-2"},
    {...stop, occurred_at_ms: source.closed_at_ms + 1},
    {...stop, occurred_at_ms: source.opened_at_ms},
    {...stop, stop_price: "97"},
  ]) {
    const parsed = parsePaperEpisodeFacts({...doc, robot_breakeven_stop: bad});
    expect(parsed.robot_breakeven_stop).toBeUndefined();
    expect(parsed.execution_allocations).toHaveLength(3);
  }
  for (const bad of [
    [...labels, labels[0]],
    [labels[0], { ...labels[1], order_id: "foreign" }],
    [{ ...labels[0], action: "CATAPULT_FULL" }],
    [{ ...labels[0], execution_id: "exec-1", order_id: "order-1" }],
  ]) {
    const parsed = parsePaperEpisodeFacts({ ...doc, robot_exit_actions: bad });
    expect(parsed.execution_allocations).toHaveLength(3);
    expect(parsed.execution_allocations.every(a => a.robot_exit_action === undefined)).toBe(true);
    expect(parsed.pnl_usdt).toBe(source.pnl_usdt);
  }
});

it("keeps confirmed partial, STOP amendment and terminal close causal at a tied timestamp", () => {
  const timeMs = source.closed_at_ms;
  const partial = { id: "paper:2:partial", timeMs, executionId: "partial" };
  const close = { id: "paper:10:close", timeMs, executionId: "close" };
  const stop = { id: "stop:action", timeMs };
  const unrelated = { id: "geometry:1:trade", timeMs };
  const earlier = { id: "paper:0:entry", timeMs: timeMs - 1, executionId: "entry" };
  const rows = [close, earlier, stop, unrelated, partial];
  const facts = {
    closed_at_ms: timeMs,
    robot_breakeven_stop: {
      action_id: "action", partial_execution_id: "partial", occurred_at_ms: timeMs,
      previous_stop: "98", stop_price: "100",
    },
    execution_allocations: [
      { ...source.execution_allocations[1], execution_id: "close", allocation_role: "CLOSE" as const, controller: "ROBOT" as const, order_side: "Sell" as const },
    ],
  };
  expect(orderPaperTimeline(rows, facts)).toEqual([earlier, unrelated, partial, stop, close]);
  expect(orderPaperTimeline(rows, { ...facts, robot_breakeven_stop: undefined }))
    .toEqual([earlier, unrelated, close, partial, stop]);
  const earlierPartial = { ...partial, timeMs: timeMs - 2 };
  expect(orderPaperTimeline([close, earlier, stop, unrelated, earlierPartial], facts))
    .toEqual([earlierPartial, earlier, unrelated, stop, close]);
  expect(orderPaperTimeline([close, earlier, stop, unrelated], facts))
    .toEqual([earlier, unrelated, close, stop]);
});
