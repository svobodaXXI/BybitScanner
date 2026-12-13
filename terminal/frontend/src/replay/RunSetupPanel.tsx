import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { type ReplayDocument, type ReplayEvent } from "./replayModel";
import { streamWedge } from "./streamWedge";
import {
  ALL_SELECTABLE, MIRROR_OPTIONS, OTHER_OPTIONS, WEDGE_IDS,
  clearAll, isAllSelected, onlyWedges, presetEndInclusive, adjustInclusiveWindow,
  parseRunCoordinates, formatRunDuration, formatRunCoordinates, isReplayUsdtSymbol,
  selectAll, toggleMirror, toggleStrategy, toggleWedges,
  verifiedPatternSelection, verifiedPatternLabel, validateInclusiveWindow,
  makeWedgeRunRequest, parseWedgeStatus, runnableWedgeSelection,
  type PeriodPreset, type PeriodIncrement, type RunSelection, type StrategyId,
  type LocalWedgeResult, type LocalWedgeStatus,
} from "./runSetup";
import "./runSetup.css";

type WedgeRunRequest = ReturnType<typeof makeWedgeRunRequest>;
const STEPS: Array<{ id: PeriodIncrement; name: string }> = [
  { id: "HOUR", name: "1 час" },
  { id: "DAY", name: "1 день" },
  { id: "WEEK", name: "1 неделя" },
];

/** Native Wedge/BOX SIMULATION through the same local-only loopback adapter. */
export function RunSetupPanel({
  symbol, onPasteSymbol, onSimulationStart, onSimulationReady,
  onSimulationAppend, onSimulationComplete, onSimulationFailed, onSimulationBusy, showReport, cancelNativeId,
  onPublicHistoryRequest, publicHistoryLoading, onStrategySelectionChange, onHistoryPreparation,
  onEpisodeLookup, episode,
}: {
  symbol: string;
  onPasteSymbol: (symbol: string) => void;
  onSimulationStart: (request: WedgeRunRequest) => void;
  onSimulationBusy: (busy: boolean) => void;
  showReport: boolean;
  cancelNativeId: number;
  onSimulationReady: (replay: ReplayDocument) => void;
  onSimulationAppend: (runId: string, events: ReplayEvent[]) => void;
  onSimulationComplete: () => void;
  onSimulationFailed: () => void;
  onPublicHistoryRequest: (symbol: string, start: string, endInclusive: string, selected: readonly StrategyId[]) => void;
  onHistoryPreparation: (symbol: string, start: string, endInclusive: string) => void;
  publicHistoryLoading: boolean;
  onStrategySelectionChange: (selection: RunSelection) => void;
  onEpisodeLookup: (episodeId: string) => Promise<void>;
  episode?: { trade_episode_id: string; symbol: string; start: string; end: string; pattern: string | null } | null;
}) {
  const [selection, setSelection] = useState<RunSelection>(onlyWedges);
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [preset, setPreset] = useState<PeriodPreset | null>("DAY");
  const [balance, setBalance] = useState("1000");
  const [status, setStatus] = useState<LocalWedgeStatus | null>(null);
  const [statusError, setStatusError] = useState("");
  const [loading, setLoading] = useState(false);
  const [report, setReport] = useState<LocalWedgeResult | null>(null);
  const [runError, setRunError] = useState("");
  const [periodError, setPeriodError] = useState("");
  const [coordinateText, setCoordinateText] = useState("");
  const [coordinateError, setCoordinateError] = useState("");
  const datesEdited = useRef(false);
  const generation = useRef(0);
  const running = useRef(false);
  const requestController = useRef<AbortController | null>(null);
  const parsed = useMemo(() => {
    if (!start || !end) return { window: null, error: "" };
    try {
      return { window: validateInclusiveWindow(start, end), error: "" };
    } catch (error) {
      return { window: null, error: error instanceof Error ? error.message : "Некорректный период" };
    }
  }, [start, end]);
  const active = ALL_SELECTABLE.filter(id => selection.selected.includes(id));
  const runnableNative = runnableWedgeSelection(selection);

  // The chart is another VIEW of the same checked selection. Never
  // let public MARKET_ONLY geometry disregard the owner's strategy choices.
  // This is not strategy admission or a trading command.
  useEffect(() => { onStrategySelectionChange(selection); },
    [selection, onStrategySelectionChange]);

  // Exact owner-imported PAPER episode: set all visible coordinates and at most
  // one specifically proven D2 strategy. Never auto-enable a whole family.
  useEffect(() => {
    if (!episode) return;
    const selected = verifiedPatternSelection(episode.pattern);
    setSelection(selected ?? clearAll());
    onPasteSymbol(episode.symbol);
    setStart(episode.start);
    setEnd(episode.end);
    setPreset(null);
    setCoordinateText(formatRunCoordinates(episode.symbol, episode.start, episode.end));
    setPeriodError("");
    setCoordinateError("");
  }, [episode, onPasteSymbol]);

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const response = await fetch("/local-replay/simulation/status", {
          method: "GET", cache: "no-store", signal: controller.signal,
        });
        if (!response.ok) throw new Error("Локальный движок пока недоступен");
        const next = parseWedgeStatus(await response.json() as unknown);
        if (!controller.signal.aborted) {
          setStatus(next);
          // A manifest hint is NOT owner selection; keep the period blank
          // until actual input or a verified owner-selected archive is opened.
        }
      } catch (error) {
        if (!controller.signal.aborted) setStatusError(
          error instanceof Error ? error.message : "Нет подключения к локальному движку",
        );
      }
    })();
    return () => controller.abort();
  }, []);

  const runWedges = useCallback(async (request: WedgeRunRequest, seq: number) => {
    if (running.current) return; // No duplicate Scanner/Robot computation.
    running.current = true;
    const controller = new AbortController();
    requestController.current = controller;
    setRunError(""); setReport(null); setLoading(true);
    onSimulationBusy(true);
    try {
      const result = await streamWedge(
        request, controller.signal,
        replay => {
          if (seq === generation.current && !controller.signal.aborted)
            onSimulationReady(replay); // Show first verified M5 without waiting for the end.
        },
        (runId, events) => {
          if (seq === generation.current && !controller.signal.aborted)
            onSimulationAppend(runId, events);
        },
      );
      if (seq === generation.current && !controller.signal.aborted) {
        setReport(result);
        onSimulationComplete(); // Verified final receipt, not an early snapshot.
      }
    } catch (error) {
      if (seq === generation.current && !controller.signal.aborted) {
        onSimulationFailed();
        setRunError(error instanceof Error ? error.message : "Поток SIMULATION недоступен");
      }
    } finally {
      if (requestController.current === controller) {
        requestController.current = null; running.current = false;
        setLoading(false); onSimulationBusy(false);
      }
    }
  }, [onSimulationReady, onSimulationAppend, onSimulationComplete, onSimulationFailed, onSimulationBusy]);

  // Replacing the whole replay with Example / imported JSON cancels the
  // previous local producer. Pause/Seek intentionally do not cancel it.
  useEffect(() => {
    if (cancelNativeId === 0) return;
    generation.current++;
    requestController.current?.abort();
    requestController.current = null;
    running.current = false;
    setLoading(false);
    setReport(null);
    onSimulationBusy(false);
  }, [cancelNativeId, onSimulationBusy]);

  const updateStart = (value: string) => {
    datesEdited.current = true;
    setPeriodError("");
    setCoordinateText("");
    setStart(value);
    if (preset) {
      try { setEnd(presetEndInclusive(value, preset)); } catch { /* Display validation until input completed. */ }
    }
  };
  const choosePreset = (next: PeriodPreset) => {
    datesEdited.current = true;
    setPeriodError("");
    setPreset(next); setCoordinateText("");
    try { setEnd(presetEndInclusive(start, next)); } catch { /* Invalid start remains visible. */ }
  };
  const changePeriod = (increment: PeriodIncrement, direction: 1 | -1) => {
    try {
      const updatedEnd = adjustInclusiveWindow(start, end, increment, direction);
      datesEdited.current = true;
      setPreset(null); setCoordinateText("");
      setEnd(updatedEnd);
      setPeriodError("");
    } catch (error) {
      setPeriodError(error instanceof Error ? error.message : "Нельзя изменить период");
    }
  };
  const applyCoordinates = (value: string) => {
    const pasted = value.trim();
    if (/^te_[a-f0-9]{24}$/.test(pasted)) {
      setCoordinateError("");
      void onEpisodeLookup(pasted);
      return;
    }
    try {
      const coords = value.trim() ? parseRunCoordinates(value) :
        { symbol, start_utc: start, end_utc_inclusive: end };
      const ticker = coords.symbol.trim().toUpperCase();
      if (!isReplayUsdtSymbol(ticker))
        throw new Error("Укажите один USDT-тикер");
      const window = validateInclusiveWindow(coords.start_utc, coords.end_utc_inclusive);
      if (window.minutes > 90 * 1440) throw new Error("Максимальный прогон — 90 дней");
      const request = runnableWedgeSelection(selection)
        ? makeWedgeRunRequest(selection, ticker, coords.start_utc, coords.end_utc_inclusive, balance)
        : null;
      requestController.current?.abort();
      requestController.current = null;
      running.current = false;
      onSimulationBusy(false);
      generation.current++;
      const currentGeneration = generation.current;
      // The status hint only selects an eligible local M1 attempt. The
      // original backend still validates all M1 SHA, source and risk gates.
      const archive = status?.archive_hint;
      const nativeReady = request !== null && status?.can_attempt === true &&
        (!request.selected_strategies.includes("IKIGAI_BOX") || status.supported_strategies?.includes("IKIGAI_BOX")) &&
        archive?.symbol === ticker &&
        archive.start_utc === coords.start_utc &&
        archive.end_utc_inclusive === coords.end_utc_inclusive;
      datesEdited.current = true;
      onPasteSymbol(ticker);
      setStart(coords.start_utc); setEnd(coords.end_utc_inclusive);
      setPreset(null); setPeriodError(""); setCoordinateError(""); setRunError("");
      setReport(null);
      if (nativeReady && request) {
        onSimulationStart(request);
        // One original Scanner→Robot→VirtualExchange stream starts on Apply.
        // The player's ▶/Pause controls only its already verified frontier.
        void runWedges(request, currentGeneration);
      } else {
        onHistoryPreparation(ticker, coords.start_utc, coords.end_utc_inclusive);
        onPublicHistoryRequest(ticker, coords.start_utc, coords.end_utc_inclusive, selection.selected);
      }
    } catch (error) {
      setCoordinateError(error instanceof Error ? error.message : "Неверные координаты прогона");
    }
  };
  const pasteCoordinates = async () => {
    try {
      if (!navigator.clipboard?.readText)
        throw new Error("Буфер недоступен — вставьте строку в поле вручную");
      const value = await navigator.clipboard.readText();
      setCoordinateText(value);
      setCoordinateError("");
    } catch (error) {
      setCoordinateError(error instanceof Error ? error.message : "Вставка недоступна");
    }
  };
  const toggleComponent = (id: StrategyId, enabled: boolean) =>
    setSelection(current => toggleStrategy(current, id, enabled));

  return (
    <section className="replay-run-setup" aria-label="Настройка стратегий и периода">
      <div className="replay-run-layout">
        <fieldset className="replay-run-strategies">
          <legend>Стратегии</legend>
          <div className="replay-run-strategy-list">
            <label className="replay-run-check">
              <input type="checkbox" aria-label="Все стратегии"
                checked={isAllSelected(selection)}
                onChange={e => setSelection(e.target.checked ? selectAll() : clearAll())} />
              <span>Все стратегии</span>
            </label>
            <label className="replay-run-check">
              <input type="checkbox" aria-label="Миррор-комплекс"
                checked={selection.mirror}
                onChange={e => setSelection(current => toggleMirror(current, e.target.checked))} />
              <span>Миррор-комплекс</span>
            </label>
            {MIRROR_OPTIONS.map(option => option.id === "WEDGE_FALLING" ? null :
              option.id === "WEDGE_RISING" ? (
                <label className="replay-run-check" key="wedges">
                  <input type="checkbox" aria-label="Клинья"
                    checked={WEDGE_IDS.some(id => selection.selected.includes(id))}
                    onChange={e => setSelection(current => toggleWedges(current, e.target.checked))} />
                  <span>Клинья</span>
                </label>
              ) : (
                <label className="replay-run-check" key={option.id}>
                  <input type="checkbox" aria-label={option.label}
                    checked={selection.selected.includes(option.id)}
                    onChange={e => toggleComponent(option.id, e.target.checked)} />
                  <span>{option.label}</span>
                </label>
              ))}
            {OTHER_OPTIONS.map(option => (
              <label className="replay-run-check" key={option.id}>
                <input type="checkbox" aria-label={option.label}
                  checked={selection.selected.includes(option.id)}
                  onChange={e => toggleComponent(option.id, e.target.checked)} />
                <span>{option.label}</span>
              </label>
            ))}
          </div>
          {episode && <p className="replay-run-source-pattern" role="status">
            Исходный паттерн: {verifiedPatternLabel(episode.pattern) ?? "не установлен"}
          </p>}
          <div className="replay-run-actions">
            <button type="button" onClick={() => setSelection(clearAll())}>Снять все</button>
          </div>
        </fieldset>
        <fieldset className="replay-run-dates">
          <legend>Исторический период · UTC</legend>
          <div className="replay-run-coordinates">
            <label>Вставьте тикер, даты или ID сделки
              <input aria-label="Координаты прогона" type="text" value={coordinateText}
                placeholder=""
                onChange={e => { setCoordinateText(e.target.value); setCoordinateError(""); }} />
            </label>
            <div className="replay-run-coordinate-actions">
              <button type="button" onClick={() => void pasteCoordinates()}>Вставить из буфера</button>
              <button type="button" disabled={publicHistoryLoading}
                onClick={() => applyCoordinates(coordinateText)}>
                {publicHistoryLoading ? "Загружаю свечи…" : "Применить"}
              </button>
            </div>
            {coordinateError && <p role="alert" className="replay-run-error">{coordinateError}</p>}
          </div>
          <label>Начало · дата и время
            <input aria-label="Начало прогона UTC" type="datetime-local" step={60}
              value={start} onChange={e => updateStart(e.target.value)} />
          </label>
          <div className="replay-run-presets" role="group" aria-label="Изменить период прогона">
            {STEPS.map(option => <div className="replay-run-step" key={option.id}
              role="group" aria-label={"Период " + option.name}>
              <div className="replay-run-stepper">
                <button type="button" aria-label={"Добавить " + option.name}
                  onClick={() => changePeriod(option.id, 1)}>+</button>
                <button type="button" aria-label={"Убавить " + option.name}
                  onClick={() => changePeriod(option.id, -1)}>−</button>
              </div>
              <span className="replay-run-step-label">{option.name}</span>
            </div>)}
            <button type="button" onClick={() => changePeriod("MONTH", 1)}>+1 месяц</button>
            <button type="button" aria-pressed={preset === "THREE_MONTHS"}
              onClick={() => choosePreset("THREE_MONTHS")}>3 месяца · 90 дней</button>
          </div>
          {parsed.window && <p className="replay-run-duration" role="status"
            aria-label="Продолжительность прогона" aria-live="polite">
            Продолжительность: <strong>{formatRunDuration(parsed.window.minutes)}</strong>
          </p>}
          {periodError && <p role="alert" className="replay-run-error">{periodError}</p>}
          <label>Конец · дата и время, включительно
            <input aria-label="Конец прогона UTC" type="datetime-local" step={60}
              value={end} onChange={e => {
                datesEdited.current = true; setPeriodError(""); setPreset(null);
                setCoordinateText(""); setEnd(e.target.value);
              }} />
          </label>
          {parsed.error ? <p role="alert" className="replay-run-error">{parsed.error}</p> :
            <p role="status" className="replay-run-summary">
              {parsed.window?.minutes.toLocaleString("ru-RU")} минут M1 · конечная минута включена
            </p>}

        </fieldset>
      </div>
      <div className="replay-run-account">
        <label>Виртуальный депозит · USDT
          <input aria-label="Виртуальный депозит" type="text" inputMode="decimal"
            value={balance} onChange={e => setBalance(e.target.value)} />
        </label>

      </div>
      <div className="replay-run-footer">
        <span data-selected-strategies={active.join(",")} aria-hidden="true" />
        {loading && <span>Проверка M1 и расчёт виртуального прогона…</span>}
      </div>
      {!runnableNative && active.length > 0 &&
        <p className="replay-run-error" role="status">
          Отмеченные стратегии сохранены как выбор, но торговый запуск пока поддерживает только два клина или отдельно Коробку Икигай.
        </p>}
      {statusError && <p role="status" className="replay-run-error">{statusError}</p>}
      {status && !status.can_attempt &&
        <p role="status" className="replay-run-error">
          Локальный запуск пока недоступен: {[
            !status.wedge_engine_available && "движок",
            !status.python_dependencies_available && "Python pandas",
            !status.archive_files_present && "проверенный архив M1",
            !status.wedge_risk_profile_present && "профиль риска 1 WV",
          ].filter(Boolean).join(", ")}.
        </p>}
      {runError && <p role="alert" className="replay-run-error">{runError}</p>}
      {report && showReport && <section aria-label="Результаты виртуального прогона" className="replay-run-result" role="status">
        <strong>Результат локального SIMULATION · {report.symbol}</strong>
        <span>Реализованный Net PnL: {report.realized_net_pnl} USDT ·
          нереализованный: {report.unrealized_pnl} USDT</span>
        <span>Суммарный PnL: {report.total_net_pnl} USDT ·
          доходность: {report.return_percent}% · просадка: {report.max_drawdown_percent}%</span>
        {report.scenario_type === "ORIGINAL_IKIGAI_BOX_SCANNER_ROBOT_LOCAL_OHLC_SIMULATION" ? <>
          <span>Коробки Икигай: найдено {report.scanner_box_observations} ·
            допущено {report.admitted_box_candidates} · входов {report.box_entry_fills} ·
            исполнений {report.virtual_fills} · STOP: {report.stop_exits} · TAKE: {report.take_exits}</span>
          {report.campaign_reports.map((row, i) => <span key={row.source_candidate_id} title={row.source_candidate_id}>
            Кампания {i + 1}: Net PnL {row.total_net_pnl} USDT · комиссия {row.fees} USDT ·
            исполнений {row.virtual_fills} · {row.position_status === "NO_EXECUTIONS" ? "без исполнений" :
              row.position_status === "FLAT" ? "остаток 0" :
              `остаток ${row.final_position_quantity}, нереализованный PnL ${row.unrealized_pnl} USDT`}
          </span>)}
        </> : <span>Обнаружено клиньев: {report.scanner_wedge_observations} ·
          ретестов: {report.robot_retests_in_period} ·
          LIMIT: {report.submitted_protected_limits} ·
          исполнений: {report.virtual_fills} · STOP: {report.stop_exits} · TAKE: {report.take_exits}</span>}
        <small>Модель OHLC, не фактические биржевые исполнения. Параметры риска — локальные исследовательские допущения.</small>
      </section>}
    </section>
  );
}
