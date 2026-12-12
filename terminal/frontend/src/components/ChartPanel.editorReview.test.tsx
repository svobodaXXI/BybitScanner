import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ChartPanel } from "./ChartPanel";
import { DrawingOverlay } from "../chart/DrawingOverlay";
import type { DrawingObject } from "../chart/drawingModel";
import { buildOwnerChartDraftV3 } from "../geometryFeedback/ownerSignalDraft";

const viewport = vi.hoisted(() => ({ setTime: vi.fn(), setPrice: vi.fn(), applyPriceOptions: vi.fn(),
  width: 360, scroll: vi.fn(), subscribeSize: vi.fn(), unsubscribeSize: vi.fn(),
}));
vi.mock("../chart/DrawingOverlay", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../chart/DrawingOverlay")>();
  return { ...actual, DrawingOverlay: vi.fn(actual.DrawingOverlay) };
});

vi.mock("lightweight-charts", () => ({
  CandlestickSeries: {},
  ColorType: { Solid: "Solid" },
  CrosshairMode: { Normal: 0 },
  createChart: () => ({
    addSeries: () => ({
      coordinateToPrice: () => 98,
      priceToCoordinate: () => 100,
      setData: vi.fn(),
      applyOptions: viewport.applyPriceOptions,
    }),
    timeScale: () => ({
      subscribeVisibleLogicalRangeChange: vi.fn(),
      unsubscribeVisibleLogicalRangeChange: vi.fn(),
      getVisibleLogicalRange: () => ({ from: 0, to: 1 }),
      setVisibleLogicalRange: viewport.setTime,
      getScrollPosition: () => 0,
      scrollToPosition: viewport.scroll,
      width: () => viewport.width,
      options: () => ({ barSpacing: 6 }),
      subscribeSizeChange: viewport.subscribeSize,
      unsubscribeSizeChange: viewport.unsubscribeSize,
      coordinateToLogical: () => 0,
      logicalToCoordinate: (value: number) => value * 10,
    }),
    priceScale: () => ({
      width: () => 64,
      getVisibleRange: () => ({ from: 90, to: 110 }),
      setAutoScale: vi.fn(),
      setVisibleRange: viewport.setPrice,
    }),
    remove: vi.fn(),
    clearCrosshairPosition: vi.fn(),
  }),
}));

it("keeps live Terminal candles in view on narrow resize, without recentering manual history", async () => {
  const candles = Array.from({ length: 60 }, (_, i) => ({
    time: new Date(1800000000000 + i * 300000).toISOString(),
    open: 100, high: 110, low: 90, close: 100,
  }));
  viewport.width = 90;
  viewport.scroll.mockClear();
  viewport.subscribeSize.mockClear();
  const view = render(<ChartPanel candles={candles} tickSize={0.1} symbol="KERNELUSDT" />);
  try {
    expect(viewport.scroll).toHaveBeenLastCalledWith(5, false);
    const resize = viewport.subscribeSize.mock.lastCall?.[0] as () => void;
    expect(resize).toBeTypeOf("function");
    viewport.width = 360;
    act(() => resize());
    await waitFor(() => expect(viewport.scroll).toHaveBeenLastCalledWith(18, false));
    viewport.width = 90;
    act(() => resize());
    await waitFor(() => expect(viewport.scroll).toHaveBeenLastCalledWith(5, false));

    const host = view.container.querySelector(".chart-engine") as HTMLElement;
    Object.defineProperties(host, { clientWidth: { value: 154 }, clientHeight: { value: 300 } });
    vi.spyOn(host, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 154, 300));
    const stage = screen.getByRole("application", { name: "Interactive market chart" });
    fireEvent.wheel(stage, { clientX: 40, clientY: 100, deltaY: 100 });
    viewport.scroll.mockClear();
    viewport.width = 120;
    act(() => resize());
    view.rerender(<ChartPanel candles={[...candles]} tickSize={0.1} symbol="KERNELUSDT" />);
    expect(viewport.scroll).not.toHaveBeenCalled();
    fireEvent.doubleClick(stage, { clientX: 40, clientY: 285 });
    expect(viewport.scroll).toHaveBeenLastCalledWith(6, false);
  } finally {
    view.unmount();
    viewport.width = 360;
  }
});

it("retains observed MAIN limit price and discards stale order editing and batch confirmation on authority loss", async () => {
  const candles = [{ time: new Date(1800000000000).toISOString(),
    open: 100, high: 110, low: 90, close: 100 }];
  const order = { order_id: "main-limit", order_link_id: "", symbol: "BTCUSDT",
    side: "Buy" as const, price: "99", quantity: "1", time_in_force: "GTC" as const };
  const onActiveLimitAmend = vi.fn(async () => {}), onActiveLimitCancel = vi.fn(async () => {});
  const props = { candles, tickSize: 0.1, activeLimitOrders: [order],
    onActiveLimitAmend, onActiveLimitCancel };
  const view = render(<ChartPanel {...props} limitEditAuthorityKey="main:1" />);
  await waitFor(() => expect(screen.getByLabelText("Active Buy Limit at 99")).toBeInTheDocument());
  vi.useFakeTimers();
  try {
    const line = screen.getByLabelText("Active Buy Limit at 99");
    fireEvent.pointerDown(line, { pointerId: 1, button: 0 });
    act(() => vi.advanceTimersByTime(300));
    fireEvent.pointerMove(line, { pointerId: 1, clientY: 100 });
    fireEvent.pointerUp(line, { pointerId: 1 });
    expect(screen.getByRole("button", { name: "Confirm amend main-limit" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Confirm all pending Limit drafts" }));
    expect(screen.getByText("Confirm all pending limits?")).toBeInTheDocument();
    view.rerender(<ChartPanel {...props} limitReadOnly limitEditAuthorityKey={null} />);
    const observed = screen.getByLabelText("Active Buy Limit at 99");
    fireEvent.pointerDown(observed, { pointerId: 2, button: 0 });
    fireEvent.pointerUp(observed, { pointerId: 2 });
    expect(screen.queryByRole("button", { name: "Confirm amend main-limit" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel Limit main-limit" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm all pending Limit drafts" })).not.toBeInTheDocument();
    expect(screen.queryByText("Confirm all pending limits?")).not.toBeInTheDocument();
    view.rerender(<ChartPanel {...props} limitEditAuthorityKey="main:2" />);
    expect(screen.queryByText("Confirm all pending limits?")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel Limit main-limit" })).not.toBeInTheDocument();
    const restored = screen.getByLabelText("Active Buy Limit at 99");
    fireEvent.pointerDown(restored, { pointerId: 3, button: 0 });
    fireEvent.pointerUp(restored, { pointerId: 3 });
    expect(screen.getByRole("button", { name: "Cancel Limit main-limit" })).toBeInTheDocument();
    expect(onActiveLimitAmend).not.toHaveBeenCalled();
    expect(onActiveLimitCancel).not.toHaveBeenCalled();
  } finally {
    view.unmount();
    vi.useRealTimers();
  }
});

it("shows confirmed MAIN protection without edit controls or switching to Robot chart mode", async () => {
  const candles = [{ time: new Date(1800000000000).toISOString(),
    open: 100, high: 110, low: 90, close: 100 }];
  const onStopEdit = vi.fn(), onStopDelete = vi.fn(), onTakeEdit = vi.fn(), onTakeDelete = vi.fn();
  const props = { candles, tickSize: 0.1, authoritativeStopPrice: "98", authoritativeTakePrice: "103",
    onStopEdit, onStopDelete, onTakeEdit, onTakeDelete, mainHistoryStatus: "ready" as const };
  const view = render(<ChartPanel {...props} protectionReadOnly />);
  await waitFor(() => expect(screen.getByLabelText("Active STOP at 98")).toBeInTheDocument());
  fireEvent.pointerDown(screen.getByLabelText("Active STOP at 98"), { pointerId: 1 });
  fireEvent.pointerDown(screen.getByLabelText("Active TAKE at 103"), { pointerId: 2 });
  for (const leg of ["STOP", "TAKE"]) {
    expect(screen.queryByRole("button", { name: `Edit ${leg}` })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: `Delete ${leg}` })).not.toBeInTheDocument();
  }
  expect(onStopEdit).not.toHaveBeenCalled();
  expect(onStopDelete).not.toHaveBeenCalled();
  expect(onTakeEdit).not.toHaveBeenCalled();
  expect(onTakeDelete).not.toHaveBeenCalled();
  view.rerender(<ChartPanel {...props} />);
  fireEvent.pointerDown(screen.getByLabelText("Active STOP at 98"), { pointerId: 3 });
  expect(screen.getByRole("button", { name: "Edit STOP" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Delete STOP" })).toBeInTheDocument();
});

it("uses the same observed candle precision for the frozen Editor price axis and drawings", () => {
  const candles = [{
    time: new Date(1800000000000).toISOString(),
    open: 0.00912, high: 0.00924, low: 0.00871, close: 0.00893,
  }];
  const props = { tickSize: null, editorMode: true, symbol: "AZTECUSDT",
    signalIdentity: "frozen-price-precision-test", timeframe: "5m" };
  viewport.applyPriceOptions.mockClear();
  const view = render(<ChartPanel {...props} candles={candles} />);
  const axisFormat = () => viewport.applyPriceOptions.mock.lastCall?.[0]?.priceFormat;
  const drawingFormatter = () => vi.mocked(DrawingOverlay).mock.lastCall?.[0].priceFormatter;
  expect(axisFormat()).toMatchObject({ precision: 5, minMove: 0.00001 });
  expect(axisFormat().formatter(0.00871)).toBe("(2)871");
  expect(drawingFormatter()).toBe(axisFormat().formatter);
  const extended = [...candles, { ...candles[0],
    time: new Date(1800000300000).toISOString(), low: 0.0087123 }];
  view.rerender(<ChartPanel {...props} candles={extended} />);
  expect(axisFormat()).toMatchObject({ precision: 7 });
  expect(axisFormat().formatter(0.0087123)).toBe("(2)87123");
  expect(drawingFormatter()).toBe(axisFormat().formatter);
  view.rerender(<ChartPanel {...props} candles={extended} tickSize={0.0001} />);
  expect(axisFormat()).toMatchObject({ precision: 4, minMove: 0.0001 });
  expect(drawingFormatter()).toBe(axisFormat().formatter);
});

it("shows legacy DT/DB review as historical text, never a selectable pattern", () => {
  render(<ChartPanel candles={[]} tickSize={null} editorMode
    signalIdentity="signal-legacy" originalPattern="Rising Wedge"
    savedCorrectedPattern="Double Top/Bottom"
    snapshotRevision={"a".repeat(64)} barsSha256={"b".repeat(64)} />);
  const select = screen.getByRole("combobox", { name: "Правильный паттерн" });
  expect(select).toHaveValue("Rising Wedge");
  expect(within(select).queryByRole("option", { name: /Двойная вершина/ })).toBeNull();
  expect(screen.getByLabelText("Ранее сохранённое исправление")).toHaveTextContent("Double Top/Bottom");
});

it("keeps correction form left and all four quick actions bottom-right", async () => {
  const onShowCurrentEditorChart = vi.fn();
  const onExtendEditorHistory = vi.fn().mockResolvedValue(undefined);
  const view = render(<ChartPanel
    candles={[]} tickSize={null} editorMode
    signalIdentity="signal-test" originalPattern="Rising Wedge"
    snapshotRevision={"a".repeat(64)} barsSha256={"b".repeat(64)}
    onShowCurrentEditorChart={onShowCurrentEditorChart}
    onExtendEditorHistory={onExtendEditorHistory}
  />);
  const selected = screen.getByRole("combobox", { name: "Правильный паттерн" });
  expect(selected).toHaveValue("Rising Wedge");
  expect(within(selected).getByRole("option", { name: "Рупор" })).toHaveValue("Broadening");
  expect(within(selected).queryByRole("option", { name: "Двойная вершина / дно" })).toBeNull();
  expect(screen.getByLabelText("Название исходного сигнала")).toHaveTextContent("Rising Wedge");
  expect(screen.queryByRole("combobox", { name: "Оценка сигнала" })).not.toBeInTheDocument();
  fireEvent.change(selected, { target: { value: "Triangle" } });
  expect(selected).toHaveValue("Triangle");

  const left = view.container.querySelector(".editor-review-fields");
  const bottom = view.container.querySelector(".editor-bottom-actions");
  expect(left).not.toBeNull();
  expect(bottom).not.toBeNull();
  expect(view.container.querySelector(".editor-review-layout")).not.toBeNull();
  expect(within(left as HTMLElement).getAllByRole("combobox").map((element) => element.getAttribute("aria-label"))).toEqual([
    "Правильный паттерн",
  ]);
  expect(within(left as HTMLElement).getByRole("textbox", { name: "Комментарий к исправлению" })).toBeInTheDocument();
  expect(within(left as HTMLElement).getByRole("button", { name: "Передать исправление" })).toBeInTheDocument();
  const reject = screen.getByRole("button", { name: "❌ Ошибочный сигнал" });
  expect(view.container.querySelector(".editor-review-layout > .editor-reject-signal")).toBe(reject);
  expect(within(left as HTMLElement).queryByRole("button", { name: "❌ Ошибочный сигнал" })).toBeNull();
  expect(within(bottom as HTMLElement).getAllByRole("button").map((button) => button.textContent)).toEqual([
    "Вся сохранённая история", "Показать следующие свечи", "Актуальный график", "Создать новый сигнал",
  ]);
  expect(within(left as HTMLElement).queryByRole("button", { name: "Показать следующие свечи" })).not.toBeInTheDocument();
  expect(within(bottom as HTMLElement).getByRole("button", { name: "Вся сохранённая история" })).toBeDisabled();
  fireEvent.click(within(bottom as HTMLElement).getByRole("button", { name: "Показать следующие свечи" }));
  expect(onExtendEditorHistory).toHaveBeenCalledOnce();
  await waitFor(() => expect(within(bottom as HTMLElement).getByRole("button", { name: "Показать следующие свечи" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Актуальный график" }));
  expect(onShowCurrentEditorChart).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  expect(screen.getByRole("button", { name: "Вернуться к исправлению" })).toBeInTheDocument();
  const newPattern = screen.getByRole("combobox", { name: "Тип нового сигнала" });
  expect(newPattern).toHaveValue("Wedge");
  expect(within(newPattern).getByRole("option", { name: "Рупор" })).toHaveValue("Broadening");
  expect(within(newPattern).queryByRole("option", { name: "Двойная вершина / дно" })).toBeNull();
  expect(screen.getByRole("combobox", { name: "Направление движения графика" })).toBeInTheDocument();
  expect(within(bottom as HTMLElement).queryByRole("button", { name: "Создать новый сигнал" })).toBeNull();
  expect(screen.queryByRole("button", { name: "❌ Ошибочный сигнал" })).toBeNull();
});

it("frames the retained MIRROR history on open, reset and independent new signal", () => {
  const candles = Array.from({ length: 120 }, (_, i) => ({
    time: new Date(Date.UTC(2026, 11, 1) + i * 300_000).toISOString(),
    open: 100, high: 115, low: 98, close: 105,
  }));
  const source: DrawingObject = {
    id: "mirror", type: "horizontal-ray",
    anchors: [{ logical: 101, price: 110 }],
    style: { color: "#8195aa", lineWidth: 1.5 }, locked: true, hidden: false,
  };
  const corrected = { ...source, id: "editable:mirror", locked: false };
  viewport.setTime.mockClear();
  render(<ChartPanel candles={candles} tickSize={null} editorMode
    signalIdentity="full-history-mirror" originalPattern="MIRROR"
    referenceDrawings={[source]} editableSeedDrawings={[corrected]} />);
  const expectFullRange = () => {
    const range = viewport.setTime.mock.lastCall?.[0];
    expect(range?.from).toBeLessThanOrEqual(0);
    expect(range?.to).toBeGreaterThanOrEqual(119);
  };
  const overlay = () => vi.mocked(DrawingOverlay).mock.lastCall?.[0];
  expectFullRange();
  viewport.setTime.mockClear();
  fireEvent.click(screen.getByRole("button", { name: "Вся сохранённая история" }));
  expectFullRange();
  viewport.setTime.mockClear();
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  expectFullRange();
  expect(overlay()?.candles).toEqual(candles);
  expect(overlay()?.referenceDrawings).toEqual([]);
  expect(overlay()?.drawings).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Вернуться к исправлению" }));
  expect(overlay()?.referenceDrawings).toEqual([source]);
  expect(overlay()?.drawings).toEqual([corrected]);
});

it("loads preceding history in new-signal view, rebases undo and submits true UTC anchors", async () => {
  const period = 300_000;
  const start = Date.UTC(2026, 11, 1, 2);
  const bar = (i: number) => ({
    time: new Date(start + i * period).toISOString(),
    open: 100, high: 115, low: 98, close: 105,
  });
  const candles = Array.from({ length: 30 }, (_, i) => bar(i));
  const prefix = Array.from({ length: 20 }, (_, i) => bar(i - 20));
  const source: DrawingObject = {
    id: "mirror", type: "horizontal-ray", anchors: [{ logical: 20, price: 110 }],
    style: { color: "#8195aa", lineWidth: 1.5 }, locked: true, hidden: false,
  };
  const corrected = { ...source, id: "editable:mirror", locked: false };
  const onLoadPrecedingHistory = vi.fn().mockResolvedValue({
    fromMs: start - 20 * period, barsSha256: "c".repeat(64), candles: prefix,
  });
  const onSubmitOwnerChart = vi.fn().mockResolvedValue({
    proposalId: "a".repeat(64), decision: "AWAITING_OFFLINE_REPLAY", reason: "test",
  });
  render(<ChartPanel candles={candles} tickSize={null} editorMode
    symbol="TESTUSDT" timeframe="5m" signalIdentity="preceding-history-editor-test"
    originalPattern="MIRROR" referenceDrawings={[source]} editableSeedDrawings={[corrected]}
    onLoadPrecedingHistory={onLoadPrecedingHistory} onSubmitOwnerChart={onSubmitOwnerChart} />);
  const overlay = () => vi.mocked(DrawingOverlay).mock.lastCall?.[0]!;
  expect(screen.queryByRole("button", { name: "Показать предыдущие свечи" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  const ray = (id: string, a: number, b: number, price: number): DrawingObject => ({
    ...source, id, type: "ray", locked: false,
    anchors: [{ logical: a, price }, { logical: b, price: price - 1 }],
  });
  const originalRay = ray("new-upper", 2, 8, 114);
  act(() => overlay().onCommit([originalRay]));
  act(() => overlay().onCommit([ray("new-upper", 3, 9, 114)]));
  fireEvent.click(screen.getByRole("button", { name: "Показать предыдущие свечи" }));
  await screen.findByText("Предшествующие свечи добавлены: 20");
  expect(onLoadPrecedingHistory).toHaveBeenCalledOnce();
  expect(overlay().candles).toEqual([...prefix, ...candles]);
  expect(overlay().drawings[0].anchors.map(a => a.logical)).toEqual([23, 29]);
  fireEvent.click(screen.getByRole("button", { name: "Undo drawing" }));
  expect(overlay().drawings[0].anchors.map(a => a.logical)).toEqual([22, 28]);
  expect(overlay().candles[22].time).toBe(candles[2].time);
  fireEvent.click(screen.getByRole("button", { name: "Вернуться к исправлению" }));
  expect(overlay().candles).toEqual(candles);
  expect(overlay().referenceDrawings).toEqual([source]);
  expect(overlay().drawings).toEqual([corrected]);
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  expect(overlay().candles).toEqual([...prefix, ...candles]);
  expect(overlay().drawings[0].anchors.map(a => a.logical)).toEqual([22, 28]);
  act(() => overlay().onCommit([ray("new-upper", 2, 8, 114), ray("new-lower", 3, 9, 102)]));
  fireEvent.change(screen.getByRole("combobox", { name: "Направление движения графика" }), { target: { value: "DOWN" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Подтип клина" }), { target: { value: "CORRECTION" } });
  fireEvent.click(screen.getByRole("button", { name: "Сохранить сигнал" }));
  await waitFor(() => expect(onSubmitOwnerChart).toHaveBeenCalledOnce());
  expect(onSubmitOwnerChart.mock.calls[0][0]).toMatchObject({
    schema_version: 3, pattern: "Wedge", formation_movement: "DOWN", wedge_subtype: "CORRECTION",
    proposed_boundaries: [
      { anchors: [{ bar_open_time_ms: Date.parse(prefix[2].time), price: 114 },
                  { bar_open_time_ms: Date.parse(prefix[8].time), price: 113 }] },
      { anchors: [{ bar_open_time_ms: Date.parse(prefix[3].time), price: 102 },
                  { bar_open_time_ms: Date.parse(prefix[9].time), price: 101 }] },
    ],
  });
});

it("reopens expanded draft only against identical server-confirmed preceding history", async () => {
  const period = 300_000;
  const start = Date.UTC(2026, 11, 1, 2);
  const bar = (i: number) => ({
    time: new Date(start + i * period).toISOString(),
    open: 100, high: 115, low: 98, close: 105,
  });
  const candles = Array.from({ length: 30 }, (_, i) => bar(i));
  const prefix = Array.from({ length: 20 }, (_, i) => bar(i - 20));
  const verified = { fromMs: start - 20 * period, barsSha256: "c".repeat(64), candles: prefix };
  const load = vi.fn().mockResolvedValue(verified);
  const props = {
    candles, tickSize: null, editorMode: true, symbol: "TESTUSDT", timeframe: "5m",
    signalIdentity: "expanded-reopen-1455", snapshotRevision: "a".repeat(64), barsSha256: "b".repeat(64),
    originalPattern: "MIRROR", onLoadPrecedingHistory: load,
  };
  const overlay = () => vi.mocked(DrawingOverlay).mock.lastCall?.[0]!;
  const key = JSON.stringify(["bybitscanner:expanded-owner-draft:v1", props.symbol,
    props.timeframe, props.signalIdentity, props.snapshotRevision, props.barsSha256, null, null]);
  globalThis.localStorage.removeItem(key);
  const view = render(<ChartPanel {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  fireEvent.click(screen.getByRole("button", { name: "Показать предыдущие свечи" }));
  await screen.findByText("Предшествующие свечи добавлены: 20");
  const ray: DrawingObject = {
    id: "early-ray", type: "ray", locked: false, hidden: false,
    style: { color: "#8195aa", lineWidth: 1.5 },
    anchors: [{ logical: 2, price: 114 }, { logical: 8, price: 113 }],
  };
  act(() => overlay().onCommit([ray]));
  fireEvent.change(screen.getByRole("combobox", { name: "Направление движения графика" }), { target: { value: "DOWN" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Подтип клина" }), { target: { value: "CORRECTION" } });
  const saved = globalThis.localStorage.getItem(key);
  expect(saved).not.toBeNull();
  view.unmount();

  load.mockResolvedValueOnce({ ...verified, barsSha256: "d".repeat(64) });
  render(<ChartPanel {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  await screen.findByText(/Не удалось восстановить черновик/);
  expect(load).toHaveBeenLastCalledWith(undefined, verified.fromMs);
  expect(globalThis.localStorage.getItem(key)).toBe(saved);
  expect(overlay().candles).toEqual(candles);
  expect(screen.queryByRole("button", { name: "Вернуться к исправлению" })).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  await screen.findByText("Расширенный черновик восстановлен");
  expect(overlay().candles).toEqual([...prefix, ...candles]);
  expect(overlay().drawings).toEqual([ray]);
  expect(screen.getByRole("combobox", { name: "Направление движения графика" })).toHaveValue("DOWN");
  expect(screen.getByRole("combobox", { name: "Подтип клина" })).toHaveValue("CORRECTION");
  expect(overlay().candles[2].time).toBe(prefix[2].time);
  globalThis.localStorage.removeItem(key);
});

it("restores Telegram source lines locally with Undo but never invokes review save", () => {
  const onSaveGeometryReview = vi.fn();
  const source = {
    id: "source-ray", type: "ray" as const,
    anchors: [{ logical: 1, price: 100 }, { logical: 2, price: 110 }],
    style: { color: "#8195aa", lineWidth: 1.5 }, locked: true, hidden: false,
  };
  const corrected = {
    ...source, id: "editable:source-ray",
    anchors: [{ logical: 1, price: 100 }, { logical: 2, price: 120 }],
    style: { color: "#e0b45b", lineWidth: 1.5 }, locked: false,
  };
  const view = render(<ChartPanel candles={[]} tickSize={null} editorMode
    signalIdentity="restore-source-test" originalPattern="Rising Wedge"
    snapshotRevision={"a".repeat(64)} barsSha256={"b".repeat(64)}
    referenceDrawings={[source]} editableSeedDrawings={[corrected]}
    onSaveGeometryReview={onSaveGeometryReview} />);
  const restore = screen.getByRole("button", { name: "Вернуть исходную геометрию" });
  expect(view.container.querySelector(".editor-review-layout > .editor-restore-original")).toBe(restore);
  expect(restore.nextElementSibling).toBe(screen.getByRole("button", { name: "❌ Ошибочный сигнал" }));
  expect(screen.getByRole("button", { name: "Undo drawing" })).toBeDisabled();
  fireEvent.click(restore);
  expect(onSaveGeometryReview).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Undo drawing" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Undo drawing" }));
  expect(screen.getByRole("button", { name: "Undo drawing" })).toBeDisabled();
  expect(onSaveGeometryReview).not.toHaveBeenCalled();
});


it("blocks correction submission until the next-candle request finishes, then saves the latest context once", async () => {
  let finishExtension!: () => void;
  const extension = new Promise<void>((resolve) => { finishExtension = resolve; });
  const onExtendEditorHistory = vi.fn(() => extension);
  const onSaveGeometryReview = vi.fn().mockResolvedValue({ reviewId: "saved-review", label: "GEOMETRY_CORRECTED" });
  const source = {
    id: "source-ray", type: "ray" as const,
    anchors: [{ logical: 0, price: 100 }, { logical: 1, price: 110 }],
    style: { color: "#8195aa", lineWidth: 1.5 }, locked: true, hidden: false,
  };
  const corrected = {
    ...source, id: "editable:source-ray", locked: false,
    anchors: [{ logical: 0, price: 100 }, { logical: 1, price: 112 }],
  };
  const candles = ["2026-11-22T07:00:00Z", "2026-11-22T07:05:00Z"].map(time =>
    ({ time, open: 100, high: 115, low: 98, close: 105 }));
  const props = {
    candles, tickSize: null, editorMode: true, signalIdentity: "extension-review-test",
    originalPattern: "Rising Wedge", snapshotRevision: "a".repeat(64),
    barsSha256: "b".repeat(64), referenceDrawings: [source], editableSeedDrawings: [corrected],
    onExtendEditorHistory, onSaveGeometryReview,
  };
  const view = render(<ChartPanel {...props} />);
  fireEvent.change(screen.getByRole("combobox", { name: "Правильный паттерн" }), { target: { value: "Falling Wedge" } });
  fireEvent.change(screen.getByRole("textbox", { name: "Комментарий к исправлению" }), { target: { value: "Уточнение границы" } });
  const save = screen.getByRole("button", { name: "Передать исправление" });
  expect(save).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Показать следующие свечи" }));
  expect(onExtendEditorHistory).toHaveBeenCalledOnce();
  expect(save).toBeDisabled();
  fireEvent.click(save);
  expect(onSaveGeometryReview).not.toHaveBeenCalled();
  const context = { asOfMs: Date.parse("2026-11-22T07:10:00Z"), barsSha256: "c".repeat(64) };
  view.rerender(<ChartPanel {...props} retrospectiveContext={context} />);
  finishExtension();
  await waitFor(() => expect(save).toBeEnabled());
  fireEvent.click(save);
  await waitFor(() => expect(onSaveGeometryReview).toHaveBeenCalledOnce());
  expect(onSaveGeometryReview).toHaveBeenCalledWith(expect.objectContaining({
    signal_id: props.signalIdentity, label: "GEOMETRY_CORRECTED", corrected_pattern: "Falling Wedge",
    note: "Уточнение границы", context_as_of_ms: context.asOfMs, context_bars_sha256: context.barsSha256,
    corrected_boundaries: [{ id: "source-ray", type: "ray", anchors: [
      { bar_open_time_ms: Date.parse(candles[0].time), price: 100 },
      { bar_open_time_ms: Date.parse(candles[1].time), price: 112 },
    ] }],
  }));
  expect(await screen.findByText("Исправление сохранено")).toBeInTheDocument();
});


it("records rejection separately without publishing edited geometry or an alternative pattern", async () => {
  const onSaveGeometryReview = vi.fn()
    .mockRejectedValueOnce(new Error("Нет подтверждения"))
    .mockResolvedValueOnce({ reviewId: "saved-rejection", label: "FALSE_POSITIVE" });
  const source = {
    id: "source-ray", type: "ray" as const,
    anchors: [{ logical: 0, price: 100 }, { logical: 1, price: 110 }],
    style: { color: "#8195aa", lineWidth: 1.5 }, locked: true, hidden: false,
  };
  const corrected = { ...source, id: "editable:source-ray", locked: false,
    anchors: [{ logical: 0, price: 100 }, { logical: 1, price: 112 }] };
  const candles = ["2026-11-22T07:00:00Z", "2026-11-22T07:05:00Z"].map(time =>
    ({ time, open: 100, high: 115, low: 98, close: 105 }));
  const props = {
    candles, tickSize: null, editorMode: true, signalIdentity: "rejected-signal",
    originalPattern: "Rising Wedge", snapshotRevision: "a".repeat(64),
    barsSha256: "b".repeat(64), referenceDrawings: [source], editableSeedDrawings: [corrected],
    onSaveGeometryReview,
  };
  const view = render(<ChartPanel {...props} />);
  fireEvent.change(screen.getByRole("combobox", { name: "Правильный паттерн" }), { target: { value: "Triangle" } });
  const reject = screen.getByRole("button", { name: "❌ Ошибочный сигнал" });
  fireEvent.click(reject);
  expect(await screen.findByRole("alert")).toHaveTextContent("Нет подтверждения");
  expect(screen.queryByText("Сигнал забракован")).toBeNull();
  expect(reject).toBeEnabled();
  fireEvent.click(reject);
  expect(await screen.findByText("Сигнал забракован")).toBeInTheDocument();
  expect(onSaveGeometryReview).toHaveBeenCalledTimes(2);
  const payload = onSaveGeometryReview.mock.calls[0][0];
  expect(payload).toMatchObject({ signal_id: props.signalIdentity, snapshot_revision: props.snapshotRevision,
    bars_sha256: props.barsSha256, label: "FALSE_POSITIVE", corrected_boundaries: [], note: "" });
  expect(payload).not.toHaveProperty("corrected_pattern");
  expect(onSaveGeometryReview.mock.calls[1][0]).toEqual(payload);
  view.unmount();
  render(<ChartPanel {...props} savedReviewLabel="FALSE_POSITIVE" />);
  expect(screen.getByText("Сигнал забракован")).toBeInTheDocument();
  expect(onSaveGeometryReview).toHaveBeenCalledTimes(2);
});



it("shows proven MIRROR origin without changing the original review pattern", () => {
  render(<ChartPanel candles={[]} tickSize={null} editorMode
    signalIdentity="mirror-origin:abc" originalPattern="MIRROR"
    originalMirrorOriginLabel="Горизонтальный зеркальный уровень"
    originalMirrorRoleLabel="Смена роли не подтверждена"
    snapshotRevision={"a".repeat(64)} barsSha256={"b".repeat(64)} />);
  const select = screen.getByRole("combobox", { name: "Правильный паттерн" });
  expect(select).toHaveValue("MIRROR");
  expect(screen.getByLabelText("Название исходного сигнала")).toHaveTextContent("Горизонтальный зеркальный уровень · Смена роли не подтверждена");
});


function mousePointer(target: Element, type: string, x: number, y: number) {
  const event = new MouseEvent(type, { bubbles: true, cancelable: true, clientX: x, clientY: y });
  Object.defineProperties(event, {
    pointerId: { value: 1 }, pointerType: { value: "mouse" }, isPrimary: { value: true },
  });
  fireEvent(target, event);
}

it("isolates original ray and Fibonacci drawings from new-signal mode and restores correction history", () => {
  const source: DrawingObject[] = [
    { id: "source-ray", type: "ray", anchors: [{ logical: 0, price: 100 }, { logical: 1, price: 110 }],
      style: { color: "#8195aa", lineWidth: 1.5 }, locked: true, hidden: false },
    { id: "source-fibo", type: "fibonacci", anchors: [{ logical: 0, price: 90 }, { logical: 1, price: 115 }],
      style: { color: "#8195aa", lineWidth: 1.5 }, locked: true, hidden: false },
  ];
  const corrected = source.map(drawing => ({ ...drawing, id: "editable:" + drawing.id, locked: false }));
  render(<ChartPanel candles={[]} tickSize={null} editorMode signalIdentity="clean-canvas-test"
    originalPattern="Ikigai Box" referenceDrawings={source} editableSeedDrawings={corrected} />);
  const overlay = () => vi.mocked(DrawingOverlay).mock.lastCall?.[0];
  expect(overlay()?.chronologicalOwnerFibonacci).toBe(false);
  expect(overlay()?.referenceDrawings).toEqual(source);
  expect(overlay()?.drawings).toEqual(corrected);
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  expect(overlay()?.chronologicalOwnerFibonacci).toBe(true);
  expect(overlay()?.referenceDrawings).toEqual([]);
  expect(overlay()?.drawings).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Вернуться к исправлению" }));
  expect(overlay()?.referenceDrawings).toEqual(source);
  expect(overlay()?.drawings).toEqual(corrected);
});

it("preserves owner Fibonacci anchors and undo history when selecting Box and movement", () => {
  render(<ChartPanel candles={[]} tickSize={null} editorMode
    signalIdentity="proposal-classification-preserves-draft-test"
    originalPattern="Triangle Compression" />);
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  const overlay = () => vi.mocked(DrawingOverlay).mock.lastCall?.[0]!;
  const fib: DrawingObject = {
    id: "owner-fibo", type: "fibonacci",
    anchors: [{ logical: 2, price: 0.0092 }, { logical: 7, price: 0.0087 }],
    style: { color: "#8195aa", lineWidth: 1.5 }, locked: false, hidden: false,
  };
  const adjusted: DrawingObject = {
    ...fib, anchors: [fib.anchors[0], { logical: 8, price: 0.0086 }],
  };
  act(() => overlay().onCommit([fib]));
  act(() => overlay().onCommit([adjusted]));
  expect(overlay().drawings).toEqual([adjusted]);
  fireEvent.change(screen.getByRole("combobox", { name: "Тип нового сигнала" }),
    { target: { value: "Ikigai Box" } });
  expect(overlay().drawings).toEqual([adjusted]);
  fireEvent.change(screen.getByRole("combobox", { name: "Направление движения графика" }),
    { target: { value: "DOWN" } });
  expect(overlay().drawings).toEqual([adjusted]);
  expect(overlay().referenceDrawings).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Undo drawing" }));
  expect(overlay().drawings).toEqual([fib]);
  fireEvent.click(screen.getByRole("button", { name: "Undo drawing" }));
  expect(overlay().drawings).toEqual([]);
  expect(screen.getByRole("button", { name: "Undo drawing" })).toBeDisabled();
});

it("pans new-signal crosshair mode and routes the mouse wheel to the correct axis", async () => {
  const view = render(<ChartPanel candles={[]} tickSize={null} editorMode
    signalIdentity="clean-canvas-navigation" originalPattern="Rising Wedge" />);
  fireEvent.click(screen.getByRole("button", { name: "Создать новый сигнал" }));
  const stage = screen.getByRole("application", { name: "Interactive market chart" });
  const host = view.container.querySelector(".chart-engine") as HTMLElement;
  Object.defineProperties(host, { clientWidth: { value: 400 }, clientHeight: { value: 300 } });
  vi.spyOn(host, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 400, 300));
  Object.defineProperty(stage, "setPointerCapture", { value: vi.fn() });

  viewport.setTime.mockClear();
  viewport.setPrice.mockClear();
  fireEvent.wheel(stage, { clientX: 100, clientY: 100, deltaY: 100 });
  expect(viewport.setTime).toHaveBeenCalled();
  expect(viewport.setPrice).not.toHaveBeenCalled();
  viewport.setTime.mockClear();
  fireEvent.wheel(stage, { clientX: 370, clientY: 100, deltaY: 100 });
  expect(viewport.setPrice).toHaveBeenCalled();
  expect(viewport.setTime).not.toHaveBeenCalled();
  viewport.setPrice.mockClear();
  mousePointer(stage, "pointerdown", 100, 100);
  mousePointer(stage, "pointermove", 130, 120);
  mousePointer(stage, "pointerup", 130, 120);
  await waitFor(() => {
    expect(viewport.setTime).toHaveBeenCalled();
    expect(viewport.setPrice).toHaveBeenCalled();
  });
});

it.each([false, true])("draws and serializes canonical owner Box Fibonacci regardless of gesture order (%s)", (reverse) => {
  const candles = Array.from({ length: 30 }, (_, i) => ({
    time: new Date(1800000000000 + i * 300000).toISOString(),
    open: 100, high: 110, low: 90, close: 100,
  }));
  const context = {
    setTransform: vi.fn(), clearRect: vi.fn(), beginPath: vi.fn(),
    moveTo: vi.fn(), lineTo: vi.fn(), stroke: vi.fn(), fill: vi.fn(),
    fillRect: vi.fn(), fillText: vi.fn(), arc: vi.fn(), save: vi.fn(),
    restore: vi.fn(), setLineDash: vi.fn(), rect: vi.fn(), clip: vi.fn(),
  };
  const ctx = vi.spyOn(HTMLCanvasElement.prototype, "getContext")
    .mockReturnValue(context as unknown as CanvasRenderingContext2D);
  const onCommit = vi.fn();
  const props = {
    drawings: [] as DrawingObject[], selectedId: null, tool: "fibonacci" as const, magnet: false, candles,
    candleAligned: true, chronologicalOwnerFibonacci: true,
    coordinates: { logicalToX: (n: number) => 20 + n * 10, xToLogical: (n: number) => (n - 20) / 10,
      priceToY: (n: number) => 200 - n, yToPrice: (n: number) => 200 - n },
    onCommit, onSelect: vi.fn(), onDrawingGesture: vi.fn(), onDrawingComplete: vi.fn(),
  };
  const view = render(<DrawingOverlay {...props} />);
  try {
    const canvas = screen.getByLabelText("Drawing layer");
    vi.spyOn(canvas, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 400, 300));
    Object.defineProperty(canvas, "setPointerCapture", { value: vi.fn() });
    const points = reverse ? [[170, 110], [120, 90]] : [[120, 90], [170, 110]];
    mousePointer(canvas, "pointerdown", points[0][0], points[0][1]);
    mousePointer(canvas, "pointerup", points[0][0], points[0][1]);
    expect(onCommit).not.toHaveBeenCalled();
    mousePointer(canvas, "pointerdown", points[1][0], points[1][1]);
    expect(context.fillText).toHaveBeenCalledWith("0  110.0000", expect.any(Number), expect.any(Number));
    expect(context.fillText).toHaveBeenCalledWith("1  90.0000", expect.any(Number), expect.any(Number));
    mousePointer(canvas, "pointerup", points[1][0], points[1][1]);
    expect(onCommit).toHaveBeenCalledOnce();
    const drawings = onCommit.mock.calls[0][0] as DrawingObject[];
    expect(drawings[0].anchors).toEqual([{ logical: 10, price: 110 }, { logical: 15, price: 90 }]);
    const archived = buildOwnerChartDraftV3({
      symbol: "AZTECUSDT", timeframe: "5m", pattern: "Ikigai Box", formationMovement: "DOWN",
      drawings, frozenCandles: candles, note: "", idempotencyKey: "owner-fib-gesture-test-001",
    });
    expect(archived.proposed_boundaries).toEqual([{
      id: "first_impulse_fibonacci", type: "fibonacci",
      anchors: [{ bar_open_time_ms: Date.parse(candles[10].time), price: 110 },
                { bar_open_time_ms: Date.parse(candles[15].time), price: 90 }],
    }]);
  } finally {
    view.unmount();
    ctx.mockRestore();
  }
});

it("recaptures a displaced future ray anchor without allowing new out-of-window anchors", () => {
  const ray: DrawingObject = {
    id: "ray", type: "ray", anchors: [{ logical: 0, price: 100 }, { logical: 4, price: 110 }],
    style: { color: "#e0b45b", lineWidth: 1.5 }, locked: false, hidden: false,
  };
  const candles = [0, 1, 2].map(i => ({
    time: new Date(1800000000000 + i * 300000).toISOString(), open: 100, high: 110, low: 90, close: 100,
  }));
  const onCommit = vi.fn();
  const props = {
    drawings: [ray], selectedId: ray.id, tool: "select" as const, magnet: false, candles,
    candleAligned: true,
    coordinates: { logicalToX: (n: number) => 20 + n * 40, xToLogical: (n: number) => (n - 20) / 40,
      priceToY: (n: number) => 200 - n, yToPrice: (n: number) => 200 - n },
    onCommit, onSelect: vi.fn(), onDrawingGesture: vi.fn(), onDrawingComplete: vi.fn(),
  };
  const view = render(<DrawingOverlay {...props} />);
  const canvas = screen.getByLabelText("Drawing layer");
  vi.spyOn(canvas, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 400, 300));
  Object.defineProperty(canvas, "setPointerCapture", { value: vi.fn() });
  mousePointer(canvas, "pointerdown", 180, 90);
  mousePointer(canvas, "pointermove", 220, 85);
  mousePointer(canvas, "pointerup", 220, 85);
  expect(onCommit).toHaveBeenLastCalledWith([{ ...ray, anchors: [ray.anchors[0], { logical: 5, price: 115 }] }]);
  const moved = onCommit.mock.lastCall?.[0] as DrawingObject[];
  view.rerender(<DrawingOverlay {...props} drawings={moved} />);
  mousePointer(canvas, "pointerdown", 220, 85);
  mousePointer(canvas, "pointermove", 100, 95);
  mousePointer(canvas, "pointerup", 100, 95);
  expect(onCommit).toHaveBeenLastCalledWith([{ ...ray, anchors: [ray.anchors[0], { logical: 2, price: 105 }] }]);
  onCommit.mockClear();
  view.rerender(<DrawingOverlay {...props} tool="ray" drawings={[]} selectedId={null} />);
  mousePointer(canvas, "pointerdown", 220, 85);
  expect(onCommit).not.toHaveBeenCalled();
});
