import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import {
  OriginalEpisodeSignalChart, parseOriginalTradeSignal, parseOriginalTradeContinuation,
  parseOriginalTradeTimeframe, visibleOriginalBoundaryDrawings, parseEpisodeMarketContext, parseExactTradeOriginal,
} from "./OriginalEpisodeSignalChart";


vi.mock("lightweight-charts", () => ({
  CandlestickSeries: "Candlestick", LineSeries: "Line",
  ColorType: { Solid: "solid" }, CrosshairMode: { Normal: 0 },
  createChart: vi.fn(() => {
    const scale = {
      getVisibleLogicalRange: vi.fn(() => null),
      setVisibleLogicalRange: vi.fn(), setVisibleRange: vi.fn(), fitContent: vi.fn(),
      timeToCoordinate: vi.fn(() => 100),
      subscribeVisibleLogicalRangeChange: vi.fn(),
      unsubscribeVisibleLogicalRangeChange: vi.fn(),
    };
    return {
      addSeries: vi.fn(() => ({ setData: vi.fn(), priceToCoordinate: vi.fn(() => 50) })),
      removeSeries: vi.fn(), remove: vi.fn(), timeScale: () => scale,
      priceScale: () => ({ width: () => 64 }),
      subscribeCrosshairMove: vi.fn(), unsubscribeCrosshairMove: vi.fn(),
    };
  }),
}));

const interval = 300_000;
const t = Date.UTC(2026, 10, 13);
const identity = {
  candidateId: "candidate-42", symbol: "BTCUSDT", timeframe: "5",
  pattern: "Falling Wedge", openedAtMs: t + 2 * interval + 2500,
};
const snapshot = {
  signal_id: "candidate-42", symbol: "BTCUSDT", timeframe: "5",
  bars: [
    { open_time_ms: t, open: 100, high: 101, low: 99, close: 100.5 },
    { open_time_ms: t + interval, open: 100.5, high: 102, low: 99, close: 101 },
  ],
  boundaries: [{
    boundary_id: "lower-ray", kind: "ray" as const,
    anchors: [
      { bar_open_time_ms: t, price: 99 },
      { bar_open_time_ms: t + interval, price: 99.2 },
    ],
  }],
};
const archived = {
  ok: true, snapshot, snapshot_revision: "a".repeat(64),
  original_pattern: "Falling Wedge",
  latest_review: { corrected_boundaries: [{
    boundary_id: "lower-ray", kind: "horizontal",
    anchors: [{ bar_open_time_ms: t, price: 123456 }],
  }] },
};
const props = {
  ...identity, side: "LONG" as const, closedAtMs: t + 4 * interval + 2000,
  executions: [
    { at: t + 2 * interval + 2500, price: 100, orderSide: "Buy" as const },
    { at: t + 4 * interval + 2000, price: 100.5, orderSide: "Sell" as const },
  ],
};
const extension = {
  ok: true, signal_id: "candidate-42", source_revision: "a".repeat(64),
  as_of_ms: t + 21 * interval, bars_sha256: "b".repeat(64),
  bars: Array.from({ length: 20 }, (_, index) => ({
    open_time_ms: t + (index + 2) * interval,
    open: 100, high: 102, low: 98, close: 100.5,
  })),
};
const secondPage = {
  ...extension,
  as_of_ms: t + 41 * interval,
  bars: [...extension.bars, ...extension.bars.map(bar => ({
    ...bar, open_time_ms: bar.open_time_ms + 20 * interval,
  }))],
};
beforeEach(() => { vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null); });
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe("original signal on a closed deal", () => {
  it("uses the exact MIRROR breakout proof rather than the entry candidate and retains its level on M1", async () => {
    const scope = { episodeId: "te_" + "a".repeat(24), accountId: "paper",
      owner: "ROBOT" as const, revision: 3 };
    const mirrorProps = { ...props, candidateId: "entry-42", timeframe: "1m",
      pattern: "MIRROR", marketScope: scope };
    const levelId = "lvl-" + "a".repeat(24);
    const archiveId = "mirror-origin:" + "b".repeat(24);
    const mirrorSnapshot = { schema_version: 1, signal_id: archiveId, symbol: "BTCUSDT", timeframe: "5",
      bars: [{ ...snapshot.bars[0], open_time_ms: t - interval }, snapshot.bars[0]],
      mirror_origin: { level_id: levelId, source: "swing_zone", pattern: null, retest_confirmed: false },
      boundaries: [{ boundary_id: levelId, kind: "horizontal-ray",
        anchors: [{ bar_open_time_ms: t - interval, price: 99 }] }],
    };
    const facts = {
      ok: true, schema: "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1", namespace: "PAPER_READ_ONLY",
      source: "PAPER_EXECUTIONS_ATTRIBUTED", source_revision: scope.revision, account_id: "paper",
      owner: "ROBOT", cohort: "ROBOT", trade_episode_id: scope.episodeId, symbol: "BTCUSDT",
      side: "LONG", opened_at_ms: props.openedAtMs, closed_at_ms: props.closedAtMs,
      realized_price_pnl_usdt: "1", known_execution_fees_usdt: "0.1",
      pnl_usdt: "0.9", pnl_basis: "REALIZED_PRICE_MINUS_EXECUTION_FEES",
      replay_evidence: "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES",
      execution_allocations: props.executions.map((fill, i) => ({
        execution_id: "exec-" + i, order_id: "order-" + i, order_side: fill.orderSide,
        execution_price: String(fill.price), allocated_quantity: "1", allocated_fee: "0.05",
        occurred_at_ms: fill.at, allocation_role: i ? "CLOSE" : "OPEN", controller: "ROBOT",
      })),
      setup_context: { status: "D2_STORE_ABSENT", source: "TRADING_DIARY_D2",
        geometry_status: "NOT_EXPORTED", decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG" },
      mirror_original_geometry: {
        verified_signal: { trade_episode_id: scope.episodeId, source_revision: scope.revision,
          candidate_id: "entry-42", pattern: "MIRROR", source_timeframe: "1m",
          status: "PROVEN", provenance: "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY",
          evidence_scope: "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE" },
        signal_time_ms: t + interval,
        mirror_lineage: { level_id: levelId, level_timeframe: "5", entry_timeframe: "1",
          confirmation_open_ms: t + 360_000, confirmation_close_ms: t + 420_000,
          candidate_snapshot_sha256: "c".repeat(64) },
        geometry: { schema: "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1",
          source: "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE", linkage_basis: "EXACT_MIRROR_FROZEN_ENTRY_BREAKOUT_ARCHIVE",
          integrity: "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF", signal_id: archiveId,
          sent_at_ms: t + 350_000, sha256: "a".repeat(64), snapshot: mirrorSnapshot },
      },
    };
    // The generic exact candidate proof is independently validated by the same
    // episode parser. A valid archive is sufficient without a workspace lookup.
    const { mirror_original_geometry: mirrorProof, ...episodeFacts } = facts;
    const candidateProof = {
      verified_signal: { ...mirrorProof.verified_signal, candidate_id: identity.candidateId,
        pattern: identity.pattern, source_timeframe: identity.timeframe,
        evidence_scope: "EXACT_WEDGE_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE" },
      signal_time_ms: t + 2 * interval,
      geometry: { ...mirrorProof.geometry, signal_id: identity.candidateId,
        linkage_basis: "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE",
        sent_at_ms: t + 2 * interval, snapshot: { schema_version: 1, ...snapshot } },
    };
    const candidateFacts = { ...episodeFacts, candidate_geometry: candidateProof };
    const candidateProps = { ...props, marketScope: scope };
    expect(parseExactTradeOriginal(candidateFacts, candidateProps)?.snapshot).toEqual(snapshot);
    expect(parseExactTradeOriginal(candidateFacts, { ...candidateProps, candidateId: "foreign" })).toBeNull();
    expect(parseExactTradeOriginal(candidateFacts, { ...candidateProps, pattern: "Triangle Compression" })).toBeNull();
    expect(parseExactTradeOriginal(candidateFacts, { ...candidateProps,
      marketScope: { ...scope, revision: 4 } })).toBeNull();
    expect(parseExactTradeOriginal({ ...candidateFacts, candidate_geometry: {
      ...candidateProof, geometry: { ...candidateProof.geometry, sent_at_ms: props.openedAtMs + 1 },
    } }, candidateProps)).toBeNull();
    const original = parseExactTradeOriginal(facts, mirrorProps);
    expect(original?.snapshot.signal_id).toBe(archiveId);
    expect(parseExactTradeOriginal(facts, { ...mirrorProps, candidateId: "foreign" })).toBeNull();
    expect(parseExactTradeOriginal(facts, { ...mirrorProps,
      marketScope: { ...scope, revision: 4 } })).toBeNull();
    expect(parseExactTradeOriginal({ ...facts, mirror_original_geometry: {
      ...facts.mirror_original_geometry, mirror_lineage: { ...facts.mirror_original_geometry.mirror_lineage,
        level_id: "lvl-" + "d".repeat(24) },
    } }, mirrorProps)).toBeNull();
    const fetchMock = vi.fn(async (url: string) => {
      const after = Number(url.split("after_ms=")[1]);
      const alternate = url.includes("/candles?");
      const step = alternate ? 60_000 : interval;
      const bars = Array.from({ length: 20 }, (_, i) => ({
        ...snapshot.bars[0], open_time_ms: after + (i + 1) * step,
      }));
      return new Response(JSON.stringify({ ok: true, signal_id: archiveId,
        source_revision: "a".repeat(64), interval: "1",
        as_of_ms: bars[bars.length - 1].open_time_ms, bars }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...mirrorProps} episodeOriginal={original} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" })).not.toBeDisabled());
    expect(fetchMock.mock.calls[0][0]).toContain("signal_id=" + encodeURIComponent(archiveId));
    fireEvent.click(screen.getByRole("button", { name: "M1" }));
    const market = await screen.findByRole("region", { name: "Рыночный контекст M1" });
    await waitFor(() => expect(within(market).getByText(/Исполнения: 2\/2/)).toBeInTheDocument());
    expect(market.querySelector(".diary-archive-drawing-layer")).toBeInTheDocument();
    expect(fetchMock.mock.calls.every(([url]) => url.includes(encodeURIComponent(archiveId)))).toBe(true);
  });
  it("loads a real market candle chart without archived candidate geometry, rejecting mismatched episodes", async () => {
    const scope = { episodeId: "te_" + "a".repeat(24), accountId: "paper", owner: "ROBOT" as const, revision: 8 };
    const contextProps = { ...props, candidateId: null, timeframe: null, pattern: null, marketScope: scope };
    const first = t - 6 * interval;
    const bars = Array.from({ length: 19 }, (_, index) => ({
      open_time_ms: first + index * interval, open: 100, high: 102, low: 98, close: 101,
    }));
    const market = {
      ok: true, schema: "BYBITSCANNER_CLOSED_EPISODE_MARKET_V1",
      market_source: "BYBIT_PUBLIC_LINEAR_CLOSED_OHLC",
      account_id: "paper", owner: "ROBOT", trade_episode_id: scope.episodeId,
      source_revision: 8, symbol: "BTCUSDT", side: "LONG",
      opened_at_ms: props.openedAtMs, closed_at_ms: props.closedAtMs,
      interval: "5", last_open_ms: bars[bars.length - 1].open_time_ms,
      complete_through_close: true, bars,
    };
    expect(parseEpisodeMarketContext(market, contextProps)?.bars).toEqual(bars);
    expect(parseEpisodeMarketContext({ ...market, source_revision: 9 }, contextProps)).toBeNull();
    expect(parseEpisodeMarketContext({ ...market, bars: bars.filter((_, i) => i !== 3) }, contextProps)).toBeNull();
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => market });
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...contextProps} />);
    expect(await screen.findByRole("application", { name: "Рыночный свечной график сделки" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toContain("/api/diary/episode-candles?");
    expect(screen.queryByRole("region", { name: "График исходного сигнала" })).not.toBeInTheDocument();
    const controls = screen.getByRole("group", { name: "Таймфрейм сделки" });
    for (const label of ["D1", "H4", "H1", "M15", "M5", "M1"])
      expect(within(controls).getByRole("button", { name: label })).toBeInTheDocument();
    expect(within(controls).getByRole("button", { name: "M5" })).toHaveAttribute("aria-pressed", "true");
    expect(parseEpisodeMarketContext(market, contextProps, "1")).toBeNull();

    const forFrame = (id: string, period: number) => {
      const first = Math.floor(props.openedAtMs / period) * period - 8 * period;
      const last = Math.floor(props.closedAtMs / period) * period + 8 * period;
      return { ...market, interval: id, last_open_ms: last,
        bars: Array.from({ length: (last - first) / period + 1 }, (_, index) =>
          ({ ...bars[0], open_time_ms: first + index * period })) };
    };
    let resolveOld!: (value: { ok: boolean; json: () => Promise<unknown> }) => void;
    fetchMock.mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; }));
    fireEvent.click(within(controls).getByRole("button", { name: "M1" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls[1][0]).toContain("interval=1");
    fetchMock.mockResolvedValueOnce({ ok: true, json: async () => forFrame("60", 3_600_000) });
    fireEvent.click(within(controls).getByRole("button", { name: "H1" }));
    expect(await screen.findByText("Свечи Bybit · H1")).toBeInTheDocument();
    expect(fetchMock.mock.calls[2][0]).toContain("interval=60");
    expect(fetchMock.mock.calls[1][1].signal.aborted).toBe(true);
    resolveOld({ ok: true, json: async () => forFrame("1", 60_000) });
    await waitFor(() => expect(screen.getByText("Свечи Bybit · H1")).toBeInTheDocument());
    expect(screen.queryByText("Свечи Bybit · M1")).not.toBeInTheDocument();

    fetchMock.mockResolvedValueOnce({ ok: true, json: async () => market });
    fireEvent.click(within(controls).getByRole("button", { name: "M15" }));
    expect(await screen.findByText("Подтверждённые рыночные свечи сделки недоступны.")).toBeInTheDocument();
    expect(screen.queryByText("Свечи Bybit · M5")).not.toBeInTheDocument();
    fetchMock.mockResolvedValueOnce({ ok: false, status: 422,
      json: async () => ({ error: "episode_market_window_too_large" }) });
    fireEvent.click(within(controls).getByRole("button", { name: "M1" }));
    expect(await screen.findByText(/окно сделки превышает 500 свечей/)).toBeInTheDocument();
    expect(screen.queryByRole("application", { name: "Рыночный свечной график сделки" })).not.toBeInTheDocument();
  });

  it("accepts exact source identity, ignores Editor corrections and preserves original ray", () => {
    const source = parseOriginalTradeSignal(archived, identity);
    expect(source?.snapshot.boundaries).toEqual(snapshot.boundaries);
    expect(JSON.stringify(source)).not.toContain("corrected_boundaries");
    expect(JSON.stringify(source)).not.toContain("123456");
    expect(parseOriginalTradeSignal({ ...archived, snapshot: {
      ...snapshot, symbol: "ETHUSDT",
    } }, identity)).toBeNull();
    expect(parseOriginalTradeSignal({ ...archived, original_pattern: "Rising Wedge" }, identity)).toBeNull();
    expect(parseOriginalTradeSignal({ ...archived, snapshot: {
      ...snapshot, boundaries: [{ ...snapshot.boundaries[0], anchors: [
        { bar_open_time_ms: t + 12345, price: 99 },
        { bar_open_time_ms: t + interval, price: 99.2 },
      ] }],
    } }, identity)).toBeNull();
    expect(parseOriginalTradeSignal(archived, {
      ...identity, openedAtMs: t + interval + 1,
    })).toBeNull(); // Would reveal a candle not yet closed at Robot entry.
  });

  it("passes exact Box Fibonacci anchors into the shared native drawing, not separate level series", () => {
    const box = {
      ...archived, original_pattern: "Ikigai Box",
      snapshot: {
        ...snapshot, boundaries: [{
          boundary_id: "box_fibonacci", kind: "fibonacci",
          anchors: [
            { bar_open_time_ms: t, price: 100 },
            { bar_open_time_ms: t + interval, price: 110 },
          ],
        }],
      },
    };
    const source = parseOriginalTradeSignal(box, {
      ...identity, pattern: "Ikigai Box",
    });
    expect(source).not.toBeNull();
    const drawings = visibleOriginalBoundaryDrawings(source!.snapshot.boundaries, [
      ...snapshot.bars,
      { open_time_ms: t + 2 * interval, open: 110, high: 111, low: 109, close: 110 },
    ]);
    expect(drawings).toEqual([expect.objectContaining({
      id: "diary-original:box_fibonacci", type: "fibonacci", locked: true,
      referenceStroke: "solid", referenceExtendRight: true,
      anchors: [{ logical: t, price: 100 }, { logical: t + interval, price: 110 }],
    })]);
  });

  it("paints archived Box bands and labels with DrawingOverlay without changing candle autoscale", async () => {
    const ctx = {
      setTransform: vi.fn(), clearRect: vi.fn(), save: vi.fn(), restore: vi.fn(),
      beginPath: vi.fn(), rect: vi.fn(), clip: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(),
      stroke: vi.fn(), fillRect: vi.fn(), fillText: vi.fn(), setLineDash: vi.fn(),
    };
    vi.mocked(HTMLCanvasElement.prototype.getContext).mockReturnValue(ctx as never);
    const box = { ...archived, original_pattern: "Ikigai Box", snapshot: {
      ...snapshot, boundaries: [{ boundary_id: "box_fibonacci", kind: "fibonacci",
        anchors: [{ bar_open_time_ms: t, price: 100 }, { bar_open_time_ms: t + interval, price: 110 }] }],
    } };
    vi.stubGlobal("fetch", vi.fn(async (url: string) =>
      new Response(JSON.stringify(url.includes("/continuation?") ? extension : box), { status: 200 })));
    const view = render(<OriginalEpisodeSignalChart {...props} pattern="Ikigai Box" />);
    await waitFor(() => expect(view.container.querySelector(".diary-archive-drawing-layer canvas")).toBeInTheDocument());
    await waitFor(() => expect(ctx.fillRect).toHaveBeenCalled());
    expect(ctx.fillText.mock.calls.some(args => String(args[0]).startsWith("1.618  "))).toBe(true);
    expect(ctx.stroke).toHaveBeenCalled();
    expect(view.container.querySelector(".diary-archive-drawing-layer")).toHaveAttribute("aria-hidden", "true");
  });

  it("rejects public continuation gaps, wrong revisions, wrong source IDs and old windows", () => {
    const source = parseOriginalTradeSignal(archived, identity)!;
    const first = parseOriginalTradeContinuation(extension, source, t + interval)!;
    expect(first).toHaveLength(20);
    const accepted = [...source.snapshot.bars, ...first];
    expect(parseOriginalTradeContinuation({
      ...extension, source_revision: "b".repeat(64),
    }, source, t + interval)).toBeNull();
    expect(parseOriginalTradeContinuation({
      ...extension, signal_id: "another-candidate",
    }, source, t + interval)).toBeNull();
    expect(parseOriginalTradeContinuation({
      ...extension, bars: extension.bars.slice(1),
    }, source, t + interval)).toBeNull();
    expect(parseOriginalTradeContinuation(extension, source, t + 22 * interval)).toBeNull();
    expect(parseOriginalTradeContinuation(secondPage, source, t + 21 * interval, accepted)).toHaveLength(20);
    expect(parseOriginalTradeContinuation(secondPage, source, t + 21 * interval)).toBeNull();
    expect(parseOriginalTradeContinuation(secondPage, source, t + 20 * interval, accepted)).toBeNull();
    expect(parseOriginalTradeContinuation({
      ...secondPage, bars: secondPage.bars.slice(1),
    }, source, t + 21 * interval, accepted)).toBeNull();
    expect(parseOriginalTradeContinuation({
      ...secondPage, bars: [{ ...extension.bars[0], high: 999 }, ...secondPage.bars.slice(1)],
    }, source, t + 21 * interval, accepted)).toBeNull(); // Changed historical overlap.
    expect(parseOriginalTradeContinuation({
      ...secondPage, as_of_ms: t + 40 * interval,
    }, source, t + 21 * interval, accepted)).toBeNull();
  });

  it("preloads proven entry/exit candles and keeps manual 20-candle paging unchanged", async () => {
    const firstUrl = "/api/workspace/signal-geometry/continuation?signal_id=candidate-42&after_ms="
      + (t + interval);
    const secondUrl = "/api/workspace/signal-geometry/continuation?signal_id=candidate-42&after_ms="
      + (t + 21 * interval);
    const fetchMock = vi.fn(async (url: string) => new Response(JSON.stringify(
      url === firstUrl ? extension : url === secondUrl ? secondPage : archived,
    ), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props} />);
    expect(await screen.findByRole("application", {
      name: "Интерактивный свечной график сделки",
    })).toBeInTheDocument();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock).toHaveBeenCalledWith(firstUrl, expect.any(Object));
    await waitFor(() => expect(screen.getByText(/Исполнения: 2\/2/))
      .toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Показать следующие свечи" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock).toHaveBeenCalledWith(secondUrl, expect.any(Object));
    await waitFor(() => expect(screen.queryByText("Следующие закрытые свечи добавлены."))
      .not.toBeInTheDocument());
    expect(screen.queryByText(/123456/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Удерживайте палец для перекрестия/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Только неизменяемый архив сигнала/)).not.toBeInTheDocument();
  });

  it("opens one fullscreen source chart with exact Editor link and trade triangles", async () => {
    const fetchMock = vi.fn(async (url: string) =>
      new Response(JSON.stringify(url.includes("/continuation?") ? extension : archived),
        { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const scope = { episodeId: "te_" + "a".repeat(24), accountId: "paper", owner: "ROBOT" as const, revision: 3 };
    render(<OriginalEpisodeSignalChart {...props} marketScope={scope} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" }))
      .not.toBeDisabled());
    const editor = screen.getByRole("link", { name: "Открыть в Редакторе" });
    expect(editor).toHaveAttribute("href",
      "?mode=EDITOR&symbol=BTCUSDT&timeframe=5m&signal_id=candidate-42&episode_id=" + scope.episodeId + "&episode_revision=3");
    expect(editor).toHaveAttribute("target", "_blank");
    await waitFor(() => expect(document.querySelectorAll(
      ".diary-chart-triangle-overlay polygon")).toHaveLength(2));
    expect(Array.from(document.querySelectorAll(".diary-chart-triangle-overlay polygon"))
      .map(node => node.getAttribute("points"))).toEqual([
        "100,42 93,56 107,56", "100,58 93,44 107,44",
      ]);
    fireEvent.click(screen.getByRole("button", { name: "Весь график" }));
    const fullscreen = screen.getByRole("dialog", { name: "Полноэкранный график сделки" });
    expect(within(fullscreen).getByRole("application", {
      name: "Интерактивный свечной график сделки",
    })).toBeInTheDocument();
    expect(document.querySelectorAll(".diary-interactive-trade-chart")).toHaveLength(1);
    expect(within(fullscreen).getByRole("link", { name: "Открыть в Редакторе" }))
      .toHaveAttribute("href", editor.getAttribute("href"));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Полноэкранный график сделки" }))
      .not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Весь график" }));
    fireEvent.click(screen.getByRole("button", { name: "Закрыть полноэкранный график" }));
    expect(screen.queryByRole("dialog", { name: "Полноэкранный график сделки" }))
      .not.toBeInTheDocument();
  });

  it.each(["LONG", "SHORT"] as const)("preserves exact %s increase and reduction sides", async (side) => {
    const opening = side === "LONG" ? "Buy" : "Sell";
    const closing = opening === "Buy" ? "Sell" : "Buy";
    vi.stubGlobal("fetch", vi.fn(async (url: string) =>
      new Response(JSON.stringify(url.includes("/continuation?") ? extension : archived),
        { status: 200 })));
    render(<OriginalEpisodeSignalChart {...props} side={side} executions={[
      { at: props.openedAtMs, price: 100, orderSide: opening },
      { at: t + 3 * interval + 1000, price: 100.1, orderSide: opening },
      { at: t + 3 * interval + 2000, price: 100.2, orderSide: closing },
      { at: props.closedAtMs, price: 100.5, orderSide: closing },
    ]} />);
    await waitFor(() => expect(screen.getByText(/Исполнения: 4\/4/)).toBeInTheDocument());
    const marks = [...document.querySelectorAll(".diary-chart-triangle-overlay polygon")];
    expect(marks.map(node => node.getAttribute("fill"))).toEqual(
      (side === "LONG" ? ["#00a152", "#00a152", "#d50000", "#d50000"]
        : ["#d50000", "#d50000", "#00a152", "#00a152"]),
    );
    expect(marks.map(node => node.getAttribute("points"))).toEqual(
      (side === "LONG" ? ["100,42 93,56 107,56", "100,42 93,56 107,56", "100,58 93,44 107,44", "100,58 93,44 107,44"]
        : ["100,58 93,44 107,44", "100,58 93,44 107,44", "100,42 93,56 107,56", "100,42 93,56 107,56"]),
    );
  });

  it("switches to real M1 historical candles without resampling M5", async () => {
    const minute = 60_000;
    const afterMs = Math.floor(props.openedAtMs / minute) * minute - 8 * minute;
    const intervalUrl = "/api/workspace/signal-geometry/candles?signal_id=candidate-42&interval=1&after_ms="
      + afterMs;
    const response = {
      ok: true, signal_id: "candidate-42", source_revision: "a".repeat(64),
      interval: "1", as_of_ms: afterMs + 20 * minute,
      bars: Array.from({ length: 20 }, (_, i) => ({
        open_time_ms: afterMs + (i + 1) * minute,
        open: 100, high: 102, low: 98, close: 100.5,
      })),
    };
    const source = parseOriginalTradeSignal(archived, identity)!;
    expect(parseOriginalTradeTimeframe(response, source, "1", afterMs)).toHaveLength(20);
    expect(parseOriginalTradeTimeframe({ ...response, interval: "5" }, source, "1", afterMs)).toBeNull();
    expect(parseOriginalTradeTimeframe({ ...response, bars: response.bars.slice(1) }, source, "1", afterMs))
      .toBeNull();
    const fetchMock = vi.fn(async (url: string) => new Response(JSON.stringify(
      url === intervalUrl ? response : url.includes("/continuation?") ? extension : archived,
    ), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "M1" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(intervalUrl, expect.any(Object)));
    await waitFor(() => expect(screen.getByRole("button", { name: "M1" }))
      .toHaveAttribute("aria-pressed", "true"));
    expect(screen.getByRole("region", { name: "Рыночный контекст M1" }))
      .toHaveTextContent("Рыночный контекст · M1");
    expect(screen.queryByRole("region", { name: "Исходная фигура сделки" }))
      .not.toBeInTheDocument();
    expect(screen.getByRole("application", { name: "Рыночный контекст M1" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Рыночный контекст M1" })
      .querySelector(".diary-archive-drawing-layer")).toBeInTheDocument();
    expect(screen.queryByRole("application", { name: "Исходный график сигнала" }))
      .not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "M5" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" }))
      .toHaveAttribute("aria-pressed", "true"));
    expect(screen.queryByRole("region", { name: "Исходная фигура сделки" }))
      .not.toBeInTheDocument();
    expect(screen.getByRole("application", {
      name: "Интерактивный свечной график сделки",
    })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it.each([
    ["240", 14_400_000, "H4"],
    ["D", 86_400_000, "D1"],
  ])("keeps source M5 pattern independently of coarse %s market candles", async (selected, period, label) => {
    const afterMs = Math.floor(props.openedAtMs / period) * period - 8 * period;
    const url = "/api/workspace/signal-geometry/candles?signal_id=candidate-42&interval="
      + selected + "&after_ms=" + afterMs;
    const payload = {
      ok: true, signal_id: "candidate-42", source_revision: "a".repeat(64),
      interval: selected, as_of_ms: afterMs + 20 * period,
      bars: Array.from({ length: 20 }, (_, index) => ({
        open_time_ms: afterMs + (index + 1) * period,
        open: 100, high: 102, low: 98, close: 100.5,
      })),
    };
    const fetchMock = vi.fn(async (request: string) =>
      new Response(JSON.stringify(request === url ? payload
        : request.includes("/continuation?") ? extension : archived), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: label }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(url, expect.any(Object)));
    await waitFor(() => expect(screen.getByRole("application", {
      name: "Рыночный контекст " + label,
    })).toBeInTheDocument());
    expect(screen.queryByRole("application", { name: "Исходный график сигнала" }))
      .not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Исходная фигура сделки" }))
      .not.toBeInTheDocument();
    expect(screen.queryByText(/Исходные линии не попадают минимум/)).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Рыночный контекст " + label })
      .querySelector(".diary-archive-drawing-layer")).toBeInTheDocument();
  });

  it("loads successive verified M1 pages through exit without fabricated bars", async () => {
    const minute = 60_000;
    const lateClose = t + 80 * minute + 2000;
    const fetchMock = vi.fn(async (request: string) => {
      if (request.includes("/signal-geometry/candles?")) {
        const afterMs = Number(request.split("after_ms=")[1]);
        const rows = Array.from({ length: 20 }, (_, i) => ({
          open_time_ms: afterMs + (i + 1) * minute,
          open: 100, high: 102, low: 98, close: 100.5,
        }));
        return new Response(JSON.stringify({
          ok: true, signal_id: "candidate-42", source_revision: "a".repeat(64),
          interval: "1", as_of_ms: rows[19].open_time_ms, bars: rows,
        }), { status: 200 });
      }
      return new Response(JSON.stringify(request.includes("/continuation?")
        ? extension : archived), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props} closedAtMs={lateClose}
      executions={[props.executions[0], { at: lateClose, price: 100.5, orderSide: "Sell" }]} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "M1" }));
    const market = await screen.findByRole("region", { name: "Рыночный контекст M1" });
    await waitFor(() => expect(within(market).getByText(
      /Исполнения: 2\/2/,
    )).toBeInTheDocument());
    expect(fetchMock.mock.calls.filter(([url]) =>
      String(url).includes("/signal-geometry/candles?"))).toHaveLength(4);
    expect(fetchMock).toHaveBeenCalledTimes(6); // archive, source continuation, four M1 pages
  });

  it.each([true, false])("loads a 190-minute deal in one exact M1 window (matching revision: %s)", async (valid) => {
    const minute = 60_000;
    const lateClose = t + 200 * minute + 2000;
    const scope = { episodeId: "te_" + "a".repeat(24), accountId: "paper",
      owner: "ROBOT" as const, revision: 8 };
    const first = t + 2 * minute;
    const rows = Array.from({ length: 207 }, (_, i) => ({
      ...snapshot.bars[0], open_time_ms: first + i * minute,
    }));
    const market = {
      ok: true, schema: "BYBITSCANNER_CLOSED_EPISODE_MARKET_V1",
      market_source: "BYBIT_PUBLIC_LINEAR_CLOSED_OHLC",
      account_id: "paper", owner: "ROBOT", trade_episode_id: scope.episodeId,
      source_revision: valid ? 8 : 9, symbol: "BTCUSDT", side: "LONG",
      opened_at_ms: props.openedAtMs, closed_at_ms: lateClose,
      interval: "1", last_open_ms: rows[rows.length - 1].open_time_ms,
      complete_through_close: true, bars: rows,
    };
    const fetchMock = vi.fn(async (url: string) => {
      if (url.includes("/api/diary/episode-candles?"))
        return new Response(JSON.stringify(market), { status: 200 });
      if (url.includes("/signal-geometry/candles?")) {
        const after = Number(url.split("after_ms=")[1]);
        const bars = Array.from({ length: 20 }, (_, i) => ({
          ...snapshot.bars[0], open_time_ms: after + (i + 1) * minute,
        }));
        return new Response(JSON.stringify({ ok: true, signal_id: "candidate-42",
          source_revision: "a".repeat(64), interval: "1", as_of_ms: bars[19].open_time_ms, bars,
        }), { status: 200 });
      }
      const payload = url.includes("/continuation?")
        ? (url.endsWith(String(t + interval)) ? extension : secondPage) : archived;
      return new Response(JSON.stringify(payload), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props} marketScope={scope} closedAtMs={lateClose}
      executions={[props.executions[0], { at: lateClose, price: 100.5, orderSide: "Sell" }]} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "M1" }));
    const view = await screen.findByRole("region", { name: "Рыночный контекст M1" });
    await waitFor(() => expect(within(view).getByText(
      valid ? /Исполнения: 2\/2/ : /Исполнения: 1\/2/,
    )).toBeInTheDocument());
    const windows = fetchMock.mock.calls.filter(([url]) => url.includes("/api/diary/episode-candles?"));
    expect(windows).toHaveLength(1);
    expect(windows[0][0]).toContain("trade_episode_id=" + scope.episodeId);
    expect(windows[0][0]).toContain("source_revision=8");
    expect(windows[0][0]).toContain("interval=1");
    expect(fetchMock.mock.calls.filter(([url]) => url.includes("/signal-geometry/candles?")))
      .toHaveLength(valid ? 0 : 5);
    if (!valid) expect(screen.getByText(/только часть проверенных свечей/)).toBeInTheDocument();
  });

  it("keeps partial verified candles when a later page is inconsistent", async () => {
    const minute = 60_000;
    const fetchMock = vi.fn(async (request: string) => {
      if (request.includes("/signal-geometry/candles?")) {
        const afterMs = Number(request.split("after_ms=")[1]);
        const first = afterMs === t + 2 * minute;
        const bars = Array.from({ length: 20 }, (_, i) => ({
          open_time_ms: afterMs + (i + 1) * minute + (first ? 0 : minute),
          open: 100, high: 102, low: 98, close: 100.5,
        }));
        return new Response(JSON.stringify({
          ok: true, signal_id: "candidate-42", source_revision: "a".repeat(64),
          interval: "1", as_of_ms: bars[19].open_time_ms, bars,
        }), { status: 200 });
      }
      return new Response(JSON.stringify(request.includes("/continuation?")
        ? extension : archived), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props}
      closedAtMs={t + 80 * minute + 2000}
      executions={[props.executions[0], { at: t + 80 * minute + 2000, price: 100.5, orderSide: "Sell" }]} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "M5" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "M1" }));
    const market = await screen.findByRole("region", { name: "Рыночный контекст M1" });
    await waitFor(() => expect(within(market).getByText(
      /Исполнения: 1\/2/,
    )).toBeInTheDocument());
    expect(screen.getByText(/только часть проверенных свечей/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([url]) =>
      String(url).includes("/signal-geometry/candles?"))).toHaveLength(2);
  });

  it("projects rays only onto loaded candle times, without phantom whitespace", () => {
    const future = Array.from({ length: 20 }, (_, index) => ({
      ...snapshot.bars[0], open_time_ms: t + (index + 5) * interval,
    }));
    const lines = visibleOriginalBoundaryDrawings(snapshot.boundaries, future);
    expect(lines).toHaveLength(1);
    expect(lines[0].id).toBe("diary-original:lower-ray");
    expect(lines[0].anchors.map(point => point.logical)).toEqual([
      t + 5 * interval, t + 24 * interval,
    ]);
    expect(lines[0].anchors[0].price).toBeCloseTo(100);
    expect(lines[0].anchors[1].price).toBeCloseTo(103.8);
    // No original t/t+5m point may expand the 20-candle X axis.
    const oldSegment = [{
      ...snapshot.boundaries[0], kind: "segment" as const,
    }];
    expect(visibleOriginalBoundaryDrawings(oldSegment, future)).toEqual([]);
  });

  it("does not show lines in empty space when a higher timeframe has one supporting candle", () => {
    const highBars = [
      { ...snapshot.bars[0], open_time_ms: t - 4 * interval },
      { ...snapshot.bars[0], open_time_ms: t + 4 * interval },
    ];
    expect(visibleOriginalBoundaryDrawings(snapshot.boundaries, highBars)).toEqual([]);
    expect(visibleOriginalBoundaryDrawings(snapshot.boundaries, snapshot.bars)[0].anchors)
      .toHaveLength(2);
  });

  it("never requests unrelated source geometry without an exact candidate", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props} candidateId={null} />);
    expect(await screen.findByText(/нет доказанной связи сделки/)).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not substitute edited lines or fabricate candles on missing archive", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response("", { status: 404 }));
    vi.stubGlobal("fetch", fetchMock);
    render(<OriginalEpisodeSignalChart {...props} />);
    await waitFor(() => expect(screen.getByText(/Исходная геометрия недоступна или не совпадает с сигналом сделки/)).toBeInTheDocument());
    expect(screen.queryByRole("application")).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
