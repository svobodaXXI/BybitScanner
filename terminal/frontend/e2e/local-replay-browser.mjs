/** Browser acceptance of the standalone LOCAL-only simulator, not the terminal. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { chromium } from "@playwright/test";

const screenshotDir = await mkdtemp(join(tmpdir(), "machine-time-ui-"));
const server = spawn("python", ["../../research/local_replay_viewer/server.py"], {
  stdio: ["ignore", "pipe", "pipe"],
});
let browser;
let stderr = "";
server.stderr.on("data", (chunk) => { stderr += chunk.toString(); });

// Inspect the actual shared DrawingOverlay pixels, not only its input count.
// A purple source line is distinct from the gold Fibonacci/manual strokes.
// Allow antialiasing at the 1.25px reference width.
function archiveLinePaintMatches(expectedCount) {
  const projected = document.querySelector(".replay-execution-overlay")
    ?.getAttribute("data-projected-original-geometry");
  if (projected !== String(expectedCount)) return false;
  const canvas = document.querySelector(".replay-drawing-layer canvas");
  const ctx = canvas?.getContext("2d");
  if (!ctx || !canvas.width || !canvas.height) return expectedCount === 0;
  const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
  let hasPurple = false;
  for (let i = 0; i < data.length; i += 4) {
    if (data[i + 3] > 48 && Math.abs(data[i] - 208) <= 8 &&
        Math.abs(data[i + 1] - 140) <= 8 && Math.abs(data[i + 2] - 240) <= 8) {
      hasPurple = true;
      break;
    }
  }
  return hasPurple === (expectedCount > 0);
}

async function waitForLocalUrl() {
  let stdout = "";
  return await new Promise((resolve, reject) => {
    const watchdog = setTimeout(() => reject(new Error("Local server startup timeout: " + stderr)), 15000);
    const onExit = (code) => {
      clearTimeout(watchdog);
      reject(new Error("Local server exited " + code + ": " + stderr));
    };
    server.once("exit", onExit);
    server.stdout.on("data", (chunk) => {
      stdout += chunk.toString();
      const match = stdout.match(/http:\/\/127\.0\.0\.1:\d+\/replay\.html/);
      if (!match) return;
      clearTimeout(watchdog);
      server.off("exit", onExit);
      resolve(match[0]);
    });
  });
}

try {
  const localUrl = await waitForLocalUrl();
  browser = await chromium.launch({
    headless: true,
    ...(process.env.LOCAL_REPLAY_CHROME ? { executablePath: process.env.LOCAL_REPLAY_CHROME } : {}),
  });
  const page = await browser.newPage({ viewport: { width: 1440, height: 920 }, deviceScaleFactor: 1 });
  const errors = [];
  const requests = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("request", (req) => requests.push(req.url()));
  page.on("console", (m) => {
    if (m.type() === "error") errors.push(m.text());
  });

  let simEnabled = false;
  let autoPrepareM1 = false;
  await page.route("**/local-replay/simulation/status", async route => {
    await route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify({
        namespace: "SIMULATION", can_attempt: simEnabled && !autoPrepareM1,
        auto_m1_preparation: autoPrepareM1,
        wedge_engine_available: simEnabled,
        python_dependencies_available: simEnabled,
        archive_files_present: simEnabled && !autoPrepareM1,
        wedge_risk_profile_present: simEnabled,
        ...(simEnabled && !autoPrepareM1 ? { archive_hint: {
          symbol: "BTCUSDT", start_utc: "2026-10-01T12:34",
          end_utc_inclusive: "2026-10-02T12:33",
        } } : {}),
      }),
    });
  });
  // Earlier Apply checks do not exercise real public networking.
  // A later fixture overrides this route to test failure then success.
  await page.route("**/local-replay/history?*", async route => {
    await route.fulfill({ status: 502, contentType: "text/plain", body: "Mock public M5 unavailable" });
  });
  await page.route("**/local-replay/history-stream?*", async route => {
    await route.fulfill({ status: 502, contentType: "text/plain", body: "Mock Scanner unavailable" });
  });
  // A browser window always identifies the actual loopback server release.
  const installedSha = "7dab02c7348c11da74407a8800d6dd9770e56937";
  await page.route("**/local-replay/desktop-version", async route => {
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify({ sha: installedSha }) });
  });
  await page.goto(localUrl, { waitUntil: "networkidle" });
  await page.getByRole("heading", { name: "Машина времени" }).waitFor();
  await page.getByText("v7dab02c7", { exact: true }).waitFor();
  assert.equal(await page.title(), "Машина времени · v7dab02c7");
  assert.equal(await page.locator(".replay-badge").count(), 0,
    "no SIMULATION ONLY header badge");
  assert.equal(await page.locator(".replay-run-heading span").count(), 0,
    "no redundant local simulation/ticker banner");
  assert.equal(await page.locator(".replay-run-disclaimer").count(), 0,
    "no permanent strategy explanation beneath setup controls");
  assert.equal(await page.locator('.replay-note[aria-label="Ожидание нового графика"]').count(), 0,
    "no permanent pre-run hint above status cards");
  assert.equal(await page.locator(".replay-chart canvas").count(), 0,
    "the viewer starts blank; no synthetic candles appear by default");
  assert.equal(await page.locator(".replay-meta").count(), 1);
  assert.match(await page.locator(".replay-meta").innerText(), /Тикер и период не выбраны/);
  assert.equal(await page.getByRole("button", { name: /Запустить клинья/ }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "Пуск" }).isDisabled(), true,
    "▶ becomes available after Apply");

  // One uniform Russian list; composite Mirror must affect actual selected IDs.
  const setup = page.getByRole("region", { name: "Настройка стратегий и периода" });
  assert.equal(await setup.getByRole("button", { name: "Только клинья" }).count(), 0);
  assert.equal(await setup.getByText("Универсальный симулятор", { exact: false }).count(), 0);
  assert.equal(await setup.getByText("Независимые стратегии", { exact: true }).count(), 0);
  const names = await setup.locator(".replay-run-strategy-list .replay-run-check").allInnerTexts();
  assert.deepEqual(names, [
    "Все стратегии", "Миррор-комплекс", "Зеркальные уровни",
    "Граница паттерна", "Клинья", "Коробка Икигай", "Г-образная",
    "Треугольник", "Трендовые H1/M5",
  ]);
  const all = setup.getByRole("checkbox", { name: "Все стратегии" });
  await all.check();
  assert.equal(await setup.getByRole("checkbox", { name: "Миррор-комплекс" }).isChecked(), true);
  assert.equal(await setup.getByRole("checkbox", { name: "Клинья" }).isChecked(), true);
  assert.equal(await setup.getByRole("checkbox", { name: "Коробка Икигай" }).isChecked(), true);
  await setup.getByRole("checkbox", { name: "Коробка Икигай" }).uncheck();
  assert.equal(await setup.getByRole("checkbox", { name: "Миррор-комплекс" }).isChecked(), false);
  await setup.getByRole("button", { name: "Снять все" }).click();
  await setup.getByRole("checkbox", { name: "Клинья" }).check();
  assert.equal(await setup.getByRole("checkbox", { name: "Миррор-комплекс" }).isChecked(), false);
  assert.equal(await setup.getByRole("checkbox", { name: "Зеркальные уровни" }).isChecked(), false);
  const startUtc = setup.getByLabel("Начало прогона UTC");
  const endUtc = setup.getByLabel("Конец прогона UTC");
  await startUtc.fill("2026-10-01T12:34");
  const incrementBar = setup.getByRole("group", { name: "Изменить период прогона" });
  assert.equal(await setup.locator(".replay-run-step").count(), 3);
  for (const unit of ["1 час", "1 день", "1 неделя"]) {
    const pair = incrementBar.getByRole("group", { name: "Период " + unit });
    assert.equal(await pair.getByRole("button", { name: "Добавить " + unit }).count(), 1);
    assert.equal(await pair.getByRole("button", { name: "Убавить " + unit }).count(), 1);
  }
  assert.equal(await page.locator(".replay-history-controls").count(), 0,
    "obsolete second ticker/date/Bybit panel must never reappear");
  assert.equal(await setup.getByRole("button", { name: "Загрузить Bybit (без сделок)" }).count(), 0);
  assert.equal(await setup.getByRole("textbox", { name: "Координаты прогона" }).getAttribute("placeholder"), "",
    "the input has no misleading fake XRP date");
  assert.equal(await endUtc.inputValue(), "2026-10-02T12:33");
  const duration = setup.getByRole("status", { name: "Продолжительность прогона" });
  assert.match(await duration.innerText(), /1 день/);
  await incrementBar.getByRole("button", { name: "Добавить 1 час" }).click();
  assert.match(await duration.innerText(), /1 день 1 час/);
  assert.equal(await endUtc.inputValue(), "2026-10-02T13:33");
  await incrementBar.getByRole("button", { name: "Добавить 1 день" }).click();
  assert.equal(await endUtc.inputValue(), "2026-10-03T13:33");
  await incrementBar.getByRole("button", { name: "Добавить 1 неделя" }).click();
  assert.equal(await endUtc.inputValue(), "2026-10-10T13:33");
  await incrementBar.getByRole("button", { name: "+1 месяц", exact: true }).click();
  assert.equal(await endUtc.inputValue(), "2026-11-09T13:33");
  assert.match(await duration.innerText(), /1 месяц 9 дней 1 час/);
  await incrementBar.getByRole("button", { name: "Убавить 1 час" }).click();
  assert.equal(await endUtc.inputValue(), "2026-11-09T12:33");
  await incrementBar.getByRole("button", { name: "Убавить 1 день" }).click();
  assert.equal(await endUtc.inputValue(), "2026-11-08T12:33");
  await incrementBar.getByRole("button", { name: "Убавить 1 неделя" }).click();
  assert.equal(await endUtc.inputValue(), "2026-11-01T12:33");
  await endUtc.fill("2026-10-11T18:45");
  assert.match(await duration.innerText(), /10 дней 6 часов 12 минут/);
  assert.equal(await incrementBar.getByRole("button", { name: "3 месяца · 90 дней" }).getAttribute("aria-pressed"), "false");
  const coordinates = setup.getByRole("textbox", { name: "Координаты прогона" });
  await coordinates.fill("XRPUSDT | 2026-09-11T00:00 | 2026-09-11T23:59");
  await setup.getByRole("button", { name: "Применить" }).click();
  assert.match(await page.locator(".replay-meta strong").first().innerText(), /XRPUSDT/);
  assert.equal(await startUtc.inputValue(), "2026-09-11T00:00");
  assert.equal(await endUtc.inputValue(), "2026-09-11T23:59");
  assert.match(await duration.innerText(), /1 день/);
  assert.match(await page.locator(".replay-meta").innerText(), /XRPUSDT.*2026-09-11T00:00/);
  const copyableSource = (await page.locator(".replay-meta strong").first().innerText()).trim();
  await coordinates.fill(copyableSource);
  await setup.getByRole("button", { name: "Применить" }).click();
  assert.equal(await setup.getByRole("alert").filter({ hasText: "координат" }).count(), 0,
    "copied Source must be accepted");
  assert.equal(await startUtc.inputValue(), "2026-09-11T00:00");
  assert.equal(await endUtc.inputValue(), "2026-09-11T23:59");
  assert.equal(await page.locator(".replay-chart canvas").count(), 0,
    "Apply must clear old candles immediately");
  await coordinates.fill("PAPER | 2026-09-11T00:00 | 2026-09-11T23:59");
  await setup.getByRole("button", { name: "Применить" }).click();
  assert.match(await page.locator(".replay-meta strong").first().innerText(), /XRPUSDT/,
    "invalid pasted coordinates must not overwrite accepted symbol");
  await coordinates.fill("BTCUSDT | 2026-10-01T12:34 | 2026-10-11T18:45");
  await setup.getByRole("button", { name: "Применить" }).click();
  assert.match(await page.locator(".replay-meta strong").first().innerText(), /BTCUSDT/);
  assert.equal(await page.getByRole("button", { name: /Запустить клинья/ }).count(), 0,
    "a second SIMULATION launch button must never reappear");
  assert.match(await page.locator(".replay-meta").innerText(), /BTCUSDT.*2026-10-01T12:34/);
  // A loopback-only fixture verifies the UI transport; the actual engine's
  // checksum and original Robot integration are independently Python-tested.
  simEnabled = true;
  const posted = [];
  await page.route("**/local-replay/simulation/wedge-stream", async route => {
    const data = route.request();
    posted.push({
      url: data.url(), method: data.method(),
      header: data.headers()["x-local-simulation"],
      body: data.postDataJSON(),
    });
    // Allow browser to assert the old DEMO is removed while computing.
    await new Promise(resolve => setTimeout(resolve, 300));
    const fixture = {
        namespace: "SIMULATION", symbol: "BTCUSDT",
        simulation_run_id: "browser_wedge_test",
        replay: {
          source: "SIMULATION", simulation_run_id: "browser_wedge_test",
          mode: "STRATEGY", demo: false, symbol: "BTCUSDT", timeframe: "5m",
          market_data_source: "BYBIT_OFFICIAL_PUBLIC_TRADES_DERIVED_5M",
          events: [
            { source: "SIMULATION", simulation_run_id: "browser_wedge_test",
              sequence: 1, kind: "CANDLE_CLOSED", time_ms: Date.UTC(2026, 9, 1, 12, 40),
              candle: { start_ms: Date.UTC(2026, 9, 1, 12, 35),
                end_ms: Date.UTC(2026, 9, 1, 12, 40),
                open: 40000, high: 40200, low: 39900, close: 40100, volume: 50 } },
            { source: "SIMULATION", simulation_run_id: "browser_wedge_test",
              sequence: 2, kind: "ENTRY_SIGNAL", time_ms: Date.UTC(2026, 9, 1, 12, 40),
              side: "LONG", price: 40100, stop: 39900, take: 40500 },
            { source: "SIMULATION", simulation_run_id: "browser_wedge_test",
              sequence: 3, kind: "ENTRY_FILLED", time_ms: Date.UTC(2026, 9, 1, 12, 41),
              side: "LONG", price: 40100,
              trade_id: "SIMULATION:browser_wedge_test:entry1" },
            { source: "SIMULATION", simulation_run_id: "browser_wedge_test",
              sequence: 4, kind: "EXIT_FILLED", time_ms: Date.UTC(2026, 9, 1, 12, 42),
              side: "LONG", price: 40500, reason: "TAKE",
              trade_id: "SIMULATION:browser_wedge_test:entry1" },
            { source: "SIMULATION", simulation_run_id: "browser_wedge_test",
              sequence: 5, kind: "CANDLE_CLOSED", time_ms: Date.UTC(2026, 9, 1, 12, 45),
              candle: { start_ms: Date.UTC(2026, 9, 1, 12, 40),
                end_ms: Date.UTC(2026, 9, 1, 12, 45),
                open: 40100, high: 40600, low: 40000, close: 40500, volume: 40 } },
          ],
        },
        scenario_type: "ORIGINAL_WEDGE_SCANNER_ROBOT_LOCAL_OHLC_SIMULATION",
        risk_terms_status: "EXPLICIT_RESEARCH_ASSUMPTIONS_NOT_EXCHANGE_VERIFIED",
        source_id: "BYBIT_PUBLIC_TRADES_RANGE_BROWSER_TEST_ONLY",
        requested_minutes: 1440, scanner_wedge_observations: 1,
        robot_retests_in_period: 1, submitted_protected_limits: 1,
        virtual_fills: 2, stop_exits: 0, take_exits: 1,
        realized_net_pnl: "3.71", unrealized_pnl: "0", total_net_pnl: "3.71",
        total_fees: "0.29", return_percent: "0.371", max_drawdown_percent: "0.1",
    };
    const { replay, ...report } = fixture;
    const frames = [
      { type: "start", simulation_run_id: fixture.simulation_run_id,
        symbol: fixture.symbol, start_utc: "2026-10-01T12:34",
        end_utc_inclusive: "2026-10-02T12:33" },
      { type: "events", events: replay.events.slice(0, 1) },
      { type: "events", events: replay.events.slice(1) },
      { type: "complete", report, source_id: fixture.source_id,
        event_count: replay.events.length },
    ];
    await route.fulfill({
      status: 200, contentType: "application/x-ndjson; charset=utf-8",
      body: frames.map(frame => JSON.stringify(frame)).join("\n") + "\n",
    });
  });
  await page.reload({ waitUntil: "networkidle" });
  const readySetup = page.getByRole("region", { name: "Настройка стратегий и периода" });
  await readySetup.getByRole("button", { name: "Снять все" }).click();
  await readySetup.getByRole("checkbox", { name: "Клинья" }).check();
  await readySetup.getByLabel("Начало прогона UTC").fill("2026-10-01T12:34");
  await readySetup.getByLabel("Конец прогона UTC").fill("2026-10-02T12:33");
  await readySetup.getByLabel("Виртуальный депозит").fill("1000");
  const appliedPlay = page.getByRole("button", { name: "Пуск", exact: true });
  assert.equal(await appliedPlay.isDisabled(), true, "no ticker/date applied after reload");
  await readySetup.getByRole("button", { name: "Применить" }).click();
  // Apply starts exactly ONE original virtual producer in the background.
  // Play controls only the verified cursor, not a second run.
  await page.waitForFunction(() => {
    const button = document.querySelector('button[aria-label="Пуск"]');
    return button && !button.disabled;
  });
  assert.equal(posted.length, 1, "Apply must start one native session before Play");
  assert.match(await page.locator(".replay-meta").innerText(), /BTCUSDT.*2026-10-01T12:34/);
  assert.equal(await page.locator(".replay-meta").innerText().then(x => x.includes("Прогон / рынок")), false);
  await page.locator(".replay-chart canvas").first().waitFor();
  await appliedPlay.click(); // Only advances the already verified stream.
  assert.equal(await page.getByRole("status", { name: "Ожидание нового графика" }).count(), 0,
    "removed pre-run explanation must remain absent during playback");
  assert.equal(await readySetup.getByRole("status", { name: "Результаты виртуального прогона" }).count(), 0,
    "future PnL must not be shown before the playhead reaches the last candle");
  await page.waitForFunction(() => {
    const meta = document.querySelector(".replay-meta");
    return meta && meta.textContent.includes("BTCUSDT") &&
      !meta.textContent.includes("SYNTHETIC_DEMO") &&
      document.querySelector(".replay-chart canvas");
  });
  await page.waitForFunction(() =>
    document.querySelector('[role="progressbar"]')?.getAttribute("aria-valuenow") === "100");
  await readySetup.getByRole("status", { name: "Результаты виртуального прогона" }).waitFor();
  assert.match(await readySetup.innerText(), /3\.71 USDT/);
  assert.equal(await page.locator(".replay-chart-panel").count(), 1);
  assert.ok((await page.locator(".replay-meta").innerText()).includes("BTCUSDT"));
  await page.getByRole("button", { name: "Пример", exact: true }).click();
  assert.match(await page.locator(".replay-meta").innerText(), /Синтетический пример/);
  assert.equal(await page.locator(".replay-meta").innerText().then(x => x.includes("SYNTHETIC_DEMO")), false);
  assert.equal(posted.length, 1);
  assert.equal(posted[0].method, "POST");
  assert.equal(posted[0].header, "wedge");
  assert.match(posted[0].url, /\/local-replay\/simulation\/wedge-stream$/);
  assert.deepEqual(posted[0].body, {
    symbol: "BTCUSDT", start_utc: "2026-10-01T12:34",
    end_utc_inclusive: "2026-10-02T12:33",
    selected_strategies: ["WEDGE_RISING", "WEDGE_FALLING"],
    initial_balance: "1000",
  });
  await readySetup.getByRole("checkbox", { name: "Все стратегии" }).check();
  await readySetup.getByRole("button", { name: "Применить" }).click();
  assert.match(await readySetup.innerText(), /торговый запуск пока поддерживает только два клина/);
  assert.equal(await appliedPlay.isDisabled(), true, "unsupported virtual selection cannot start trades");
  assert.equal(posted.length, 1, "unsupported strategies never cause a backend POST");
  assert.equal(requests.filter(url => url.includes("/api/") || url.includes("/v5/")).length, 0);
  // Unsupported virtual strategy Apply correctly clears previous replay.
  // Restore the explicit synthetic fixture for the independent player tests.
  await readySetup.getByRole("button", { name: "Снять все" }).click();
  await readySetup.getByRole("checkbox", { name: "Клинья" }).check();
  await page.getByRole("button", { name: "Пример", exact: true }).click();

  // The entire replay control surface belongs beside the M5/H1 switch,
  // never in the file-import row above the chart.
  const controlBar = page.getByRole("group", { name: "Таймфрейм графика" });
  const playbackBar = controlBar.getByRole("group", { name: "Управление воспроизведением" });
  const actualOrder = await playbackBar.locator("button.replay-player-button").evaluateAll(
    buttons => buttons.map(button => button.getAttribute("aria-label")),
  );
  assert.deepEqual(actualOrder, ["В начало", "Пуск", "Шаг назад", "Шаг вперёд"],
    "approved player order must be stable");
  for (const [caption, symbol] of [["В начало", "beginning"], ["Пуск", "play"],
      ["Шаг назад", "backward"], ["Шаг вперёд", "forward"]]) {
    const button = playbackBar.getByRole("button", { name: caption, exact: true });
    assert.equal(await button.count(), 1);
    assert.equal((await button.innerText()).trim(), "");
    assert.equal(await button.locator('svg[data-player-icon="' + symbol + '"]').count(), 1);
  }
  assert.equal(await playbackBar.locator(".replay-rate input[type=range]").count(), 1);
  assert.equal(await playbackBar.locator(".replay-seek").count(), 1,
    "seek must live in icon player row");
  assert.equal(await page.locator(".replay-shell > .replay-seek").count(), 0,
    "separate seek above chart must stay removed");
  assert.equal(await playbackBar.locator(".replay-seek-progress").evaluate(el =>
    el.previousElementSibling?.matches(".replay-player-button") &&
    el.nextElementSibling?.matches(".replay-rate") &&
    el.querySelector(".replay-seek") !== null), true,
    "player order: icons → seek with progress label → speed");
  assert.equal(await page.locator(".replay-events").count(), 1,
    "owner requested a read-only causal events journal on the right");
  assert.equal(await page.getByRole("heading", { name: "Журнал событий" }).count(), 1);
  assert.equal(await page.getByRole("group", { name: "Таймфрейм графика" })
    .getByText("M1").isDisabled(), true);
  assert.equal(await page.getByRole("group", { name: "Таймфрейм графика" })
    .getByText("15с").isDisabled(), true);
  assert.equal(await page.locator(".replay-controls .replay-rate").count(), 0);
  const drawingBar = page.getByRole("group", { name: "Инструменты рисования" });
  const trendTool = drawingBar.getByRole("button", { name: "Трендовая" });
  assert.equal(await trendTool.getAttribute("title"), "Трендовая");
  assert.equal((await trendTool.innerText()).trim(), "", "drawing tool must have no visible text caption");
  assert.equal(await trendTool.locator('svg[data-tool-icon="trend"] path').count(), 1,
    "trendline has a graphical SVG pictogram");
  const fibTool = drawingBar.getByRole("button", { name: "Fibonacci" });
  assert.equal((await fibTool.innerText()).trim(), "", "Fibonacci uses a pictogram, not a text word");
  assert.equal(await fibTool.locator('svg[data-tool-icon="fibonacci"] path').count(), 1);
  assert.equal(await drawingBar.locator('button[aria-label] svg.replay-tool-icon').count(), 12,
    "ten drawing tools plus undo and delete all have true graphical icons");
  assert.equal(await page.locator('[role="progressbar"]').getAttribute("aria-valuenow"), "0");
  const progress = page.locator('[role="progressbar"]');
  const forward = page.getByRole("button", { name: "Шаг вперёд", exact: true });
  const backward = page.getByRole("button", { name: "Шаг назад", exact: true });
  assert.equal(await backward.isDisabled(), true);
  await forward.click();
  const firstStep = Number(await progress.getAttribute("aria-valuenow"));
  assert.ok(firstStep > 0);
  await forward.click();
  const secondStep = Number(await progress.getAttribute("aria-valuenow"));
  assert.ok(secondStep > firstStep, "second closed candle advances the recording");
  await backward.click();
  assert.equal(Number(await progress.getAttribute("aria-valuenow")), firstStep);
  await forward.click();
  assert.equal(Number(await progress.getAttribute("aria-valuenow")), secondStep);
  const scrub = playbackBar.getByRole("slider", { name: "Перемотка воспроизведения" });
  await scrub.fill("12");
  assert.equal(await scrub.inputValue(), "12");
  assert.equal(await page.locator(".replay-chart-shell").getAttribute("data-displayed-candles"), "12");
  await backward.click();
  assert.equal(await scrub.inputValue(), "11");
  await page.getByRole("button", { name: "В начало" }).click();
  assert.equal(await page.locator('[role="progressbar"]').getAttribute("aria-valuenow"), "0");

  // Owner-accepted regression: seeking during active Play pauses immediately,
  // and the next Play continues from the sought M5 (never from the beginning).
  await page.locator(".replay-rate input").fill("2");
  await page.getByRole("button", { name: "Пуск", exact: true }).click();
  await page.waitForFunction(() =>
    Number(document.querySelector(".replay-chart-shell")?.dataset.displayedCandles) >= 1);
  await scrub.fill("12");
  assert.equal(await scrub.inputValue(), "12");
  assert.equal(await page.getByRole("button", { name: "Пуск", exact: true }).count(), 1,
    "seek during active Play must pause the player");
  await page.waitForTimeout(650); // More than one 2-candles/s tick.
  assert.equal(await page.locator(".replay-chart-shell").getAttribute("data-displayed-candles"), "12",
    "seek must keep the player paused, without hidden advancement");
  await page.getByRole("button", { name: "Пуск", exact: true }).click();
  await page.waitForFunction(() =>
    Number(document.querySelector(".replay-chart-shell")?.dataset.displayedCandles) >= 13);
  assert.ok(Number(await page.locator(".replay-chart-shell").getAttribute("data-displayed-candles")) >= 13,
    "resume must advance from the sought M5 instead of restarting at zero");
  await page.getByRole("button", { name: "Пауза", exact: true }).click();
  await page.getByRole("button", { name: "В начало" }).click();
  assert.equal(await page.locator(".replay-chart-shell").getAttribute("data-displayed-candles"), "0");

  // The synthetic demo now contains enough true closed candles to show ADX
  // after its 14/14 warmup. Check TRUE-price markers, not shifted chart arrows.
  const demoIndicator = page.getByRole("group", { name: "Индикатор ADX DMI" });
  await page.locator(".replay-rate input").fill("60");
  await page.getByRole("button", { name: "Пуск", exact: false }).click();
  await page.waitForFunction(() => document.querySelector('[role="progressbar"]')?.getAttribute("aria-valuenow") === "100");
  assert.match(await demoIndicator.innerText(), /\+DI [0-9]/);
  assert.match(await demoIndicator.innerText(), /−DI [0-9]/);
  assert.match(await demoIndicator.innerText(), /ADX [0-9]/);
  assert.match(await page.locator("body").innerText(), /64 \/ 1 \/ 1/);
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-fills"), "2");
  assert.equal(await page.locator(".replay-chart .series-markers").count(), 0);
  const completedPlay = page.getByRole("button", { name: "Прогон завершён" });
  assert.equal(await completedPlay.count(), 1);
  assert.equal(await completedPlay.isDisabled(), true,
    "completed playback cannot restart without returning to the beginning");
  await page.getByRole("button", { name: "В начало" }).click();
  assert.equal(await page.getByRole("button", { name: "Пуск", exact: true }).isDisabled(), false);
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-fills"), "0");

  // Public history response is mocked at the HTTP boundary. A separate Python
  // fixture covers the real server handler and unsigned public GET adapter.
  const t = Date.UTC(2026, 9, 1);
  const history = {
    source: "SIMULATION",
    simulation_run_id: "browser_fixture",
    mode: "MARKET_ONLY",
    market_data_source: "BYBIT_PUBLIC_KLINE",
    symbol: "BTCUSDT",
    timeframe: "5m",
    events: Array.from({ length: 40 }, (_, i) => ({
      source: "SIMULATION", simulation_run_id: "browser_fixture",
      sequence: i + 1, kind: "CANDLE_CLOSED",
      time_ms: t + (i + 1) * 300000,
      candle: {
        start_ms: t + i * 300000, end_ms: t + (i + 1) * 300000,
        open: "100", high: "102", low: "98", close: i === 33 ? "101.5" : "101", volume: "100",
      },
    })),
    dmi_5m: {
      source: "SIMULATION", timeframe: "5m", di_length: 14, adx_smoothing: 14,
      points: Array.from({ length: 40 }, (_, i) => ({
        time_ms: t + (i + 1) * 300000,
        plus_di: i < 14 ? null : String(20 + i / 10),
        minus_di: i < 14 ? null : i === 30 ? "20.5" : String(10 + i / 20),
        adx: i < 27 ? null : String(15 + i / 5),
        crossings: i === 30 ? [
          { time_ms: t + (i + 1) * 300000, side: "MINUS",
            direction: "UP", comparator: "LEVEL_20" },
        ] : undefined,
      })),
    },
    geometry_warmup_hours: 72,
    geometry: [{
      kind: "MAIN_1H", side: "BULL",
      available_at_ms: t + 900000, from_ms: t - 12*300000,
      to_ms: t - 6*300000,
      from_price: "99", to_price: "99.1",
      trend_version: t + 900000, classification: "UNVALIDATED_GEOMETRY_ONLY",
    }, {
      kind: "TARGET_1H", side: "BULL",
      available_at_ms: t + 900000, from_ms: t - 12*300000,
      to_ms: t - 6*300000, from_price: "105", to_price: "105",
      trend_version: t + 900000, classification: "UNVALIDATED_GEOMETRY_ONLY",
    }, {
      kind: "REFERENCE_5M", side: "BULL",
      available_at_ms: t + 1200000, from_ms: t - 12*300000,
      to_ms: t - 6*300000, from_price: "99", to_price: "99",
      trend_version: t + 900000, classification: "UNVALIDATED_GEOMETRY_ONLY",
    }],
    h017_blue_risk_previews: [{
      source: "SIMULATION", kind: "BLUE_5M_OPEN",
      classification: "UNVALIDATED_GEOMETRY_ONLY",
      time_ms: t + 11*300000, open_ms: t + 10*300000,
      blue_available_at_ms: t + 1200000, trend_version: t + 900000,
      side: "LONG", entry_price: "100", blue_price: "99",
      target_price: "105", risk_status: "RISK_PASS",
      stop_price: "99.3", quantity: "0.1",
    }],
    observations: [
      { kind: "MAIN_1H_TOUCH", side: "BULL",
        time_ms: t + 33 * 300000, price: "101", line_price: "99.75",
        trend_version: t + 900000, classification: "UNVALIDATED_GEOMETRY_ONLY" },
      { kind: "MAIN_1H_REACTION", side: "BULL",
        time_ms: t + 34 * 300000, touch_time_ms: t + 33 * 300000,
        price: "101.5", line_price: "99.7666666667",
        trend_version: t + 900000, classification: "UNVALIDATED_GEOMETRY_ONLY" },
    ],
  };
  let publicMarketAttempts = 0;
  await page.route("**/local-replay/history-stream?*", async (route) => {
    publicMarketAttempts++;
    const coordinates = new URL(route.request().url()).searchParams;
    const requested = coordinates.get("strategies")?.split(",") ?? [];
    assert.ok(requested.includes("WEDGE_FALLING") && requested.includes("WEDGE_RISING"),
      "the checked native Wedge detectors must reach loopback");
    const observed = requested.includes("IKIGAI_BOX") ? [{
      strategy: "IKIGAI_BOX", timeframe: "5m", pattern: "Ikigai Box",
      signal_id: "5m:LONG:" + (t + 3*300000) + ":" + (t + 7*300000),
      available_at_ms: t + 33*300000, source_candle_start_ms: t + 32*300000,
      close_price: 101, status: "CONFIRMED_STRUCTURE_ONLY",
      reason: "No Robot Box order admission or risk authorization",
      side: "LONG", box_start_ms: t + 8*300000,
      box_end_ms: t + 11*300000, box_low: 98, box_high: 102,
    }] : [];
    const selectedResearch = {
      scope: "PUBLIC_M5_OBSERVATIONS_NO_ROBOT_EXECUTION",
      detectors: requested,
      configuration: "RESEARCH_HUNTER_SCORE50_NATIVE_WEDGE_AND_BOX",
    };
    const prefix = (count) => {
      const frontier = history.events[count - 1].time_ms;
      return {
        ...history,
        events: history.events.slice(0, count),
        dmi_5m: { ...history.dmi_5m, points: history.dmi_5m.points.slice(0, count) },
        geometry: history.geometry.filter(row => row.available_at_ms <= frontier),
        h017_blue_risk_previews: history.h017_blue_risk_previews.filter(row => row.time_ms <= frontier),
        observations: history.observations.filter(row => row.time_ms <= frontier),
        scanner_research: selectedResearch,
        scanner_observations: observed.filter(row => row.available_at_ms <= frontier),
      };
    };
    const frames = [
      { type: "start", symbol: "BTCUSDT", start: coordinates.get("start"), end: coordinates.get("end") },
      ...[1, 3, 40].map(count => ({ type: "snapshot", ready_count: count, document: prefix(count) })),
      { type: "complete", simulation_run_id: history.simulation_run_id, ready_count: 40 },
    ];
    await route.fulfill(publicMarketAttempts === 1 ? {
      status: 502, contentType: "text/plain",
      body: "Public Bybit history unavailable; nothing was simulated",
    } : {
      status: 200, contentType: "application/x-ndjson; charset=utf-8",
      body: frames.map(frame => JSON.stringify(frame)).join("\n") + "\n",
    });
  });
  const bounds = page.getByRole("region", { name: "Настройка стратегий и периода" });
  // Prior rejection test selected all unsupported strategies: restore a runnable
  // selection before applying a new market-only public-history interval.
  await bounds.getByRole("button", { name: "Снять все" }).click();
  await bounds.getByRole("checkbox", { name: "Клинья" }).check();
  await bounds.getByRole("textbox", { name: "Координаты прогона" })
    .fill("BTCUSDT | 2026-10-01T00:00 | 2026-10-01T23:59");
  await bounds.getByRole("button", { name: "Применить" }).click();
  // The actual local Python server uses text/plain for HTTP 502 failures.
  // Show the true failed boundary instead of a misleading JSON.parse error,
  // without silently replacing the selected ticker/history by demo candles.
  const marketError = page.getByRole("alert").filter({ hasText: "История M5 недоступна: HTTP 502" });
  await marketError.waitFor();
  assert.equal(await page.locator(".replay-chart-shell").count(), 0,
    "failed public market download cannot resurrect old market candles");
  await bounds.getByRole("checkbox", { name: "Коробка Икигай" }).check();
  await bounds.getByRole("button", { name: "Применить" }).click();
  await page.getByText("РЕАЛЬНЫЕ СВЕЧИ BYBIT", { exact: false }).waitFor();
  assert.equal(publicMarketAttempts, 2);
  const marketSource = await page.locator(".replay-meta").innerText();
  assert.match(marketSource, /Bybit · подтверждённые M5 · без сделок/,
    "public market-only source must be visible in the retained Source card");
  assert.doesNotMatch(marketSource, /SYNTHETIC_DEMO|Прогон \/ рынок/,
    "deleted synthetic run card must not be resurrected");
  const indicator = page.getByRole("group", { name: "Индикатор ADX DMI" });
  assert.match(await indicator.innerText(), /ADX\/DMI \(14, 14\)/);
  assert.match(await indicator.innerText(), /Уровень 20/);
  assert.match(await indicator.innerText(), /ADX —/);
  await page.getByRole("button", { name: "Пуск", exact: false }).click();
  await page.waitForFunction(() => document.querySelector('[role="progressbar"]')?.getAttribute("aria-valuenow") === "100");
  assert.match(await page.locator("body").innerText(), /40 \/ 0 \/ 0/);
  assert.match(await indicator.innerText(), /\+DI 23\.9/);
  assert.match(await indicator.innerText(), /ADX 22\.8/);
  assert.ok((await page.locator(".replay-chart canvas").count()) >= 4);
  assert.equal(await page.locator(".replay-chart-shell").getAttribute("data-displayed-candles"), "40");
  // 40 loaded M5 within an explicitly requested 288-bar UTC day is NOT 100%.
  // The seek rail spans the full requested period, never just buffered candles.
  const loadingStatus = page.getByRole("status", { name: "Загрузка прогона" });
  assert.equal((await loadingStatus.innerText()).trim(), "Прогон загружен на 13%");
  assert.equal(await loadingStatus.getAttribute("data-tone"), "red");
  assert.equal(await page.getByRole("slider", { name: "Перемотка воспроизведения" }).getAttribute("max"), "288");
  assert.equal(await page.getByRole("status", { name: "Завершение прогона" }).count(), 0,
    "a partial but server-completed archive must never claim the requested period is finished");
  const overlay = page.locator(".replay-execution-overlay");
  // Owner regression: "Only wedges" must NOT draw the unrelated H1/M5
  // geometry just because this is a public market-only chart. The Wedge
  // Scanner was NOT invoked by this public Bybit M5 GET.
  const strategyNote = page.getByRole("status", { name: "Статус выбранных стратегий" });
  assert.match(await strategyNote.innerText(), /Трендовые H1\/M5 выключены/);
  assert.match(await strategyNote.innerText(), /Оригинальные локальные детекторы M5 проверены/);
  assert.match(await strategyNote.innerText(), /1 Ikigai Box/);
  assert.match(await page.getByRole("status", { name: "Результат Scanner M5" }).innerText(),
    /1 из 1/);
  // Public scanner detections are observations, not executions. Keep them
  // in the journal without painting the old diamond/square chart markers.
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-scanner-observations"), "0");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-fills"), "0");
  assert.match(await page.getByRole("heading", { name: "Журнал событий" })
    .locator("..").innerText(), /Ikigai Box/);
  await page.getByRole("button", { name: "В начало" }).click();
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visibleScannerObservations === "0");
  await page.getByRole("button", { name: "Пуск", exact: true }).click();
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-scanner-observations"), "0",
    "replaying a public Scanner observation never draws a trade marker");
  // A detection at the 33rd close precedes the end of the 40-bar replay.
  // Continue to the final CLOSED M5 before verifying 100% playback.
  await page.waitForFunction(() =>
    document.querySelector('[role="progressbar"]')?.getAttribute("aria-valuenow") === "100");
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visibleGeometry === "0");
  assert.equal(await overlay.getAttribute("data-painted-geometry"), "0");
  assert.equal(await overlay.getAttribute("data-visible-priors"), "0");
  assert.equal(await overlay.getAttribute("data-visible-early-geometry"), "0");

  // Explicitly enabling H1/M5 reveals ONLY its research overlays, without
  // modifying candles, Wedge choices, the virtual account, or creating fills.
  await bounds.getByRole("checkbox", { name: "Трендовые H1/M5" }).check();
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visibleGeometry === "3");
  assert.match(await strategyNote.innerText(), /Трендовые H1\/M5 выбраны/);
  assert.equal(await overlay.getAttribute("data-visible-fills"), "0");
  assert.equal(await overlay.getAttribute("data-painted-geometry"), "3");
  await page.getByRole("button", { name: "H1", exact: true }).click();
  await page.waitForFunction(() => document.querySelector(".replay-chart-shell")?.dataset.displayedCandles === "3");
  assert.equal(await page.locator(".replay-chart-shell").getAttribute("data-chart-timeframe"), "1h");
  assert.equal(await page.getByRole("progressbar").getAttribute("aria-valuenow"), "100");
  await page.getByRole("button", { name: "M5", exact: true }).click();
  await page.waitForFunction(() => document.querySelector(".replay-chart-shell")?.dataset.displayedCandles === "40");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-fills"), "0");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-geometry"), "3");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-painted-geometry"), "3");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-priors"), "1");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-painted-priors"), "1");
  // Manual annotations use the same UTC anchor across real M5/H1 candles;
  // they survive replay rewind and can be deleted without altering geometry.
  await page.getByRole("button", { name: "Горизонталь", exact: true }).click();
  await page.locator(".replay-drawing-layer canvas").click({ position: { x: 280, y: 160 } });
  assert.equal(await page.locator(".replay-drawing-layer").getAttribute("data-drawing-count"), "1");
  const undo = page.getByRole("button", { name: "Отменить последнюю фигуру" });
  assert.equal(await undo.isDisabled(), false);
  assert.equal(await undo.locator('svg[data-tool-icon="undo"] path').count(), 1);
  await page.locator(".replay-drawing-layer canvas").click({ position: { x: 280, y: 230 } });
  assert.equal(await page.locator(".replay-drawing-layer").getAttribute("data-drawing-count"), "2");
  await undo.click();
  assert.equal(await page.locator(".replay-drawing-layer").getAttribute("data-drawing-count"), "1");
  await page.getByRole("button", { name: "H1", exact: true }).click();
  await page.waitForFunction(() => document.querySelector(".replay-chart-shell")?.dataset.displayedCandles === "3");
  assert.equal(await page.locator(".replay-drawing-layer").getAttribute("data-drawing-count"), "1");
  await page.getByRole("button", { name: "M5", exact: true }).click();
  await backward.click();
  assert.match(await page.locator(".replay-drawing-count").innerText(), /1/);
  await forward.click();
  assert.equal(await page.locator(".replay-drawing-layer").getAttribute("data-drawing-count"), "1");
  await undo.click();
  assert.equal(await page.locator(".replay-drawing-layer").getAttribute("data-drawing-count"), "0");
  assert.equal(await undo.isDisabled(), true);
  // Undo manipulates only manual annotations, not scanner geometry.
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-geometry"), "3");
  // Diagnostics and geometry observation decorations stay hidden until requested.
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-observations"), "0");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-blue-risk"), "0");
  await page.getByText("Диагностика", { exact: true }).click();
  await page.getByLabel("Показать опорные маркеры").check();
  await page.waitForFunction(() => document.querySelector(".replay-execution-overlay")?.dataset.visibleObservations === "2");
  assert.match(await page.getByRole("status", { name: "Приор H1" }).innerText(), /99\.1/);
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-blue-risk"), "1");
  assert.match(await page.getByRole("status", { name: "H-017 риск синей M5" }).innerText(),
    /открытий за линией 1, из них риск ≥1:1 — 1/);
  assert.match(await page.getByRole("status", { name: "H-017 сравнение DMI и исходов" }).innerText(),
    /цель раньше стопа 0, стоп раньше цели 1, оба в одной M5 0, ещё не определено 0/);
  assert.match(await page.getByRole("status", { name: "Пересечения ADX/DMI" }).innerText(),
    /пересечений на закрытых M5: 1/);
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-observations"), "2");
  assert.match(await page.getByRole("status", { name: "Статус трендовой геометрии" }).innerText(),
    /Касаний 1–3: 1; движений от линии: 1/);
  assert.match(await page.getByRole("status", { name: "Статус трендовой геометрии" }).innerText(), /Предыстория.*72 ч/);
  await page.getByLabel("Показать опорные маркеры").uncheck();
  await page.getByText("Диагностика", { exact: true }).click();
  // Disable the strategy again: every automated H1/M5 line, prior and
  // diagnostic disappears immediately. Manual drawing/PAPER facts are not
  // secretly removed and no Scanner or new market fetch is triggered.
  await bounds.getByRole("checkbox", { name: "Трендовые H1/M5" }).uncheck();
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visibleGeometry === "0");
  assert.equal(await overlay.getAttribute("data-painted-geometry"), "0");
  assert.equal(await overlay.getAttribute("data-visible-priors"), "0");
  assert.equal(await overlay.getAttribute("data-painted-priors"), "0");
  assert.equal(await overlay.getAttribute("data-visible-early-geometry"), "0");
  assert.equal(await overlay.getAttribute("data-visible-fills"), "0");
  assert.equal(await bounds.getByRole("checkbox", { name: "Клинья" }).isChecked(), true);

  // Exported PAPER facts are marked as HOLLOW rings at their original prices,
  // separate from virtual triangles. No extra /api or private exchange call.
  const episodeFacts = {
    ok: true, schema: "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1",
    namespace: "PAPER_READ_ONLY", source: "PAPER_EXECUTIONS_ATTRIBUTED",
    source_revision: 3, account_id: "paper", owner: "ROBOT", cohort: "ROBOT",
    trade_episode_id: "te_" + "a".repeat(24), symbol: "BTCUSDT", side: "LONG",
    opened_at_ms: t + 2 * 300000 + 2123,
    closed_at_ms: t + 7 * 300000 + 2134,
    realized_price_pnl_usdt: "-0.9", known_execution_fees_usdt: "0.1",
    pnl_usdt: "-1.0", pnl_basis: "REALIZED_PRICE_MINUS_EXECUTION_FEES",
    replay_evidence: "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES",
    setup_context: {
      status: "EXACT_D2_LINK", source: "TRADING_DIARY_D2",
      consistency: "INDEPENDENT_READ_SNAPSHOT_NOT_ATOMIC_WITH_PAPER",
      geometry_status: "NOT_EXPORTED",
      decision_scope: "D2_OBSERVATIONS_NOT_ROBOT_RUNTIME_LOG",
      setup: {
        setup_instance_id: "setup-1", setup_id: "candidate-42", symbol: "BTCUSDT",
        direction: "LONG", timeframe: "5m", pattern: "Falling Wedge",
        strategy_version: "v1", entry_mode: "breakout_retest",
        origin: "ROBOT", created_at_ms: t + 300000, has_feature_snapshot_ref: true,
      },
      order_plan_id: "plan-1", linked_at_ms: t + 330000,
      decisions: [
        { decision_event_id: "strategy-1", kind: "STRATEGY", previous_state: null,
          next_state: "APPROVED", reason_code: "STRATEGY_OK", controller: "ROBOT",
          origin: "ROBOT", occurred_at_ms: t + 301234 },
        { decision_event_id: "risk-1", kind: "RISK", previous_state: "APPROVED",
          next_state: "APPROVED", reason_code: "RISK_OK", controller: "ROBOT",
          origin: "ROBOT", occurred_at_ms: t + 302345 },
      ],
    },
    execution_allocations: [
      { execution_id: "exec-" + "b".repeat(120), order_id: "order-" + "a".repeat(120), order_side: "Buy",
        execution_price: "100.12345678", allocated_quantity: "2", allocated_fee: "0.05",
        occurred_at_ms: t + 2 * 300000 + 2123, allocation_role: "OPEN", controller: "ROBOT" },
      { execution_id: "exec-2", order_id: "order-2", order_side: "Sell",
        execution_price: "99.5", allocated_quantity: "2", allocated_fee: "0.05",
        occurred_at_ms: t + 7 * 300000 + 2134, allocation_role: "CLOSE", controller: "ROBOT" },
    ],
  };
  episodeFacts.setup_context.geometry_status = "ORIGINAL_ARCHIVE_HASH_VERIFIED";
  episodeFacts.setup_context.original_geometry = {
    schema: "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1",
    source: "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE",
    linkage_basis: "D2_SETUP_ID_EQUALS_ARCHIVED_CANDIDATE_ID",
    integrity: "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF",
    signal_id: "candidate-42", sent_at_ms: t + 350000, sha256: "a".repeat(64),
    snapshot: {
      schema_version: 1, signal_id: "candidate-42", symbol: "BTCUSDT", timeframe: "5m",
      bars: [
        { open_time_ms: t, open: 100, high: 102, low: 98, close: 101 },
        { open_time_ms: t + 300000, open: 101, high: 103, low: 100, close: 102 },
      ],
      boundaries: [{ boundary_id: "lower", kind: "segment", anchors: [
        { bar_open_time_ms: t, price: 99 },
        { bar_open_time_ms: t + 300000, price: 100 },
      ] }, { boundary_id: "box_fibonacci", kind: "fibonacci", anchors: [
        { bar_open_time_ms: t, price: 99 },
        { bar_open_time_ms: t + 300000, price: 100 },
      ] }],
    },
  };
  await page.getByLabel("Импорт JSON сделки PAPER").setInputFiles({
    name: "episode-facts.json", mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(episodeFacts)),
  });
  const factNote = page.getByRole("status", { name: "PAPER факты сделки" });
  await factNote.waitFor();
  // Imported exact D2 Falling Wedge narrows selection to one direction,
  // while every visible Historical Period coordinate inherits the episode.
  await page.waitForFunction(() =>
    document.querySelector("[data-selected-strategies]")?.getAttribute("data-selected-strategies") === "WEDGE_FALLING");
  assert.equal(await bounds.locator("[data-selected-strategies]").getAttribute("data-selected-strategies"), "WEDGE_FALLING");
  assert.equal(await bounds.getByRole("checkbox", { name: "Клинья" }).isChecked(), true);
  assert.equal(await bounds.getByRole("checkbox", { name: "Миррор-комплекс" }).isChecked(), false);
  assert.match(await bounds.locator(".replay-run-source-pattern").innerText(), /Нисходящий клин/);
  const expectedStart = Math.max(300000, Math.floor((episodeFacts.opened_at_ms - 3600000) / 300000) * 300000);
  const expectedEnd = Math.ceil((episodeFacts.closed_at_ms + 3600000) / 300000) * 300000 - 60000;
  const fromValue = new Date(expectedStart).toISOString().slice(0, 16);
  const toValue = new Date(expectedEnd).toISOString().slice(0, 16);
  assert.equal(await bounds.getByLabel("Начало прогона UTC").inputValue(), fromValue);
  assert.equal(await bounds.getByLabel("Конец прогона UTC").inputValue(), toValue);
  assert.equal(await bounds.getByLabel("Координаты прогона").inputValue(),
    `BTCUSDT | ${fromValue} | ${toValue} UTC`);
  assert.match(await factNote.innerText(), /BTCUSDT · LONG · 2 исполнения · PnL: -1,00 USDT/);
  assert.match(await factNote.innerText(), /Свечи M5 сопоставлены/);
  assert.match(await page.locator('[aria-label="Фактические исполнения PAPER"]').innerText(), /1 \/ 1/);
  assert.match(await page.locator(".replay-meta").innerText(), /Свечи \/ виртуальные входы \/ выходы/);
  assert.doesNotMatch(await factNote.innerText(), /Gross PnL/);
  await factNote.locator("summary").click();
  assert.match(await factNote.innerText(), /Треугольники на закрытых свечах/);
  assert.match(await factNote.innerText(), /JSON без криптографической подписи/);
  assert.match(await factNote.innerText(), /Falling Wedge · 5m · версия v1/);
  assert.match(await factNote.innerText(), /архивная исходная геометрия/);
  const factualJournal = page.getByRole("region", { name: "Хронология PAPER и D2" });
  assert.match(await factualJournal.innerText(), /STRATEGY_OK/);
  assert.match(await factualJournal.innerText(), /RISK_OK/);
  assert.match(await factualJournal.innerText(), /не полный журнал команд Robot/);
  const rows = factualJournal.locator(".replay-evidence-event");
  assert.equal(await rows.count(), 4, "both source-proven fills and two D2 observations are visible");
  assert.deepEqual(await rows.locator("strong").allInnerTexts(), [
    "D2 · наблюдение (не runtime-журнал Robot)",
    "D2 · наблюдение (не runtime-журнал Robot)",
    "PAPER · фактическое исполнение",
    "PAPER · фактическое исполнение",
  ], "facts and D2 observations must be sorted together by original milliseconds");
  assert.match(await rows.nth(0).innerText(), /\(234\) UTC/);
  assert.match(await rows.nth(1).innerText(), /\(345\) UTC/);
  assert.match(await rows.nth(2).innerText(), /\(123\) UTC/);
  assert.match(await rows.nth(3).innerText(), /\(134\) UTC/);
  assert.match(await rows.nth(2).innerText(), /Открытие позиции · Buy/);
  assert.match(await rows.nth(2).innerText(), /100\.12345678/);
  assert.match(await rows.nth(2).innerText(), /количество 2 · комиссия 0\.05 USDT/);
  assert.match(await rows.nth(2).innerText(), /order_id order-a{120} · execution_id exec-b{120}/);
  // The owner's fixed-width journal must wrap arbitrarily long original IDs,
  // retain all characters and never require horizontal scrolling.
  const journalFits = await page.locator(".replay-events-list").evaluate((list) => {
    const width = list.clientWidth;
    const items = Array.from(list.querySelectorAll(".replay-evidence-event > span"));
    return width > 0 && list.scrollWidth <= width + 1 &&
      items.every((span) => span.clientWidth > 0 && span.scrollWidth <= span.clientWidth + 1);
  });
  assert.equal(journalFits, true, "exact PAPER IDs must wrap inside the journal without horizontal overflow");
  assert.match(await rows.nth(3).innerText(), /Закрытие позиции · Sell · причина STOP\/TAKE не подтверждена/);
  assert.match(await rows.nth(3).innerText(), /99\.5/);
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-fills"), "0",
    "factual journal cannot create virtual SIMULATION fills");
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visiblePaperFills === "2");
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-scanner-observations"), "0");
  await page.waitForFunction(archiveLinePaintMatches, 1);
  assert.equal(await page.locator(".replay-execution-overlay").getAttribute("data-visible-fills"), "0",
    "a PAPER imported observation never becomes a SIMULATION fill");
  await page.getByRole("button", { name: "В начало" }).click();
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visiblePaperFills === "0");
  await page.waitForFunction(archiveLinePaintMatches, 0);
  assert.equal(await page.locator('[data-paper-fibonacci-count="1"]').count(), 0);
  await page.waitForFunction(() => !document.querySelector('[aria-label="Хронология PAPER и D2"]'));
  assert.equal(await factualJournal.count(), 0, "no future PAPER fill or D2 observation leaks on rewind");
  assert.doesNotMatch(await factNote.innerText(), /Falling Wedge/);
  await page.getByRole("button", { name: "Пуск", exact: true }).click();
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visiblePaperFills === "2");
  await page.waitForFunction(archiveLinePaintMatches, 1);
  await page.waitForFunction(() =>
    document.querySelector(".replay-drawing-layer")?.dataset.paperFibonacciCount === "1");
  assert.match(await factualJournal.innerText(), /RISK_OK/);
  assert.equal(await rows.count(), 4, "factual events reappear only after the original candle closes");
  await page.getByRole("button", { name: "Пауза", exact: true }).click();
  await page.getByRole("button", { name: "Убрать факты PAPER" }).click();
  await page.waitForFunction(() =>
    document.querySelector(".replay-execution-overlay")?.dataset.visiblePaperFills === "0");
  assert.equal(await factualJournal.count(), 0, "unloading PAPER must clear original events");
  await page.waitForFunction(archiveLinePaintMatches, 0);

  // Threshold colors are driven by completed M5 / the owner's exact UTC
  // period, independently of how many candles the player has displayed.
  // These read-only mocked responses intentionally contain only 40 bars.
  await bounds.getByRole("button", { name: "Снять все" }).click();
  await bounds.getByRole("checkbox", { name: "Клинья" }).check();
  for (const [end, percentage, count, tone] of [
    ["04:59", 66, 60, "orange"],
    ["04:09", 80, 50, "yellow"],
    ["03:19", 100, 40, "green"],
  ]) {
    await bounds.getByRole("textbox", { name: "Координаты прогона" })
      .fill("BTCUSDT | 2026-10-01T00:00 | 2026-10-01T" + end);
    await bounds.getByRole("button", { name: "Применить" }).click();
    await page.waitForFunction(([pct, loaded]) => {
      const status = document.querySelector('[aria-label="Загрузка прогона"]');
      return status?.textContent?.trim() === "Прогон загружен на " + pct + "%";
    }, [percentage, count]);
    assert.equal((await loadingStatus.innerText()).trim(), "Прогон загружен на " + percentage + "%");
    assert.equal(await loadingStatus.getAttribute("data-tone"), tone);
    assert.equal(await page.getByRole("slider", { name: "Перемотка воспроизведения" }).getAttribute("max"), String(count));
    assert.equal(await page.getByRole("status", { name: "Завершение прогона" }).count(), 0,
      "a downloaded run is not a played-to-end run");
    if (percentage !== 100) {
      await page.getByRole("button", { name: "Шаг вперёд" }).click();
      assert.equal(await page.getByRole("status", { name: "Завершение прогона" }).count(), 0,
        "never emit green completion for an incomplete UTC interval");
    }
  }
  await page.locator(".replay-rate input").fill("60");
  await page.getByRole("button", { name: "Пуск", exact: true }).click();
  const finished = page.getByRole("status", { name: "Завершение прогона" });
  await finished.waitFor();
  assert.match(await finished.innerText(), /Прогон завершён · 40 свечей · 3 часа 20 минут/);
  assert.equal(await loadingStatus.getAttribute("data-tone"), "green");
  await page.getByRole("button", { name: "В начало" }).click();
  assert.equal(await finished.count(), 0, "completion message rewinds with the playhead");

  await page.mouse.move(620, 660); // Crosshair must not create DMI dots.
  await page.screenshot({ path: join(screenshotDir, "machine-time-browser.png"), fullPage: true });

  // Reuse the *actual loopback JSON archive* saved by the owner import above.
  // A Windows protocol launch may reuse the same browser tab and change only
  // #locator. The second losing episode must replace the first without reload.
  const secondEpisodeId = "te_" + "b".repeat(24);
  const localOrigin = new URL(localUrl).origin;
  const storedSecond = await page.request.post(
    localOrigin + "/local-replay/paper-episode/import", {
      headers: {
        "Origin": localOrigin, "Sec-Fetch-Site": "same-origin",
        "Content-Type": "application/json", "X-Local-Paper-Import": "explicit-file",
      },
      data: JSON.stringify({
        ...episodeFacts,
        trade_episode_id: secondEpisodeId,
        realized_price_pnl_usdt: "-1.9",
        pnl_usdt: "-2.0",
        execution_allocations: episodeFacts.execution_allocations.map((item, index) => ({
          ...item, execution_id: "second-" + index, order_id: "second-order-" + index,
        })),
      }),
    },
  );
  assert.equal(storedSecond.status(), 200, "second exact PAPER episode persists locally");
  assert.equal((await storedSecond.json()).trade_episode_id, secondEpisodeId);

  // Original M5 fixture is a separately marked public MARKET_ONLY source.
  // Reopening local facts must never invent PAPER candles or Robot decisions.
  await page.route("**/local-replay/history?*", async route => {
    await route.fulfill({ status: 200, contentType: "application/json",
      body: JSON.stringify(history) });
  });
  await page.goto(localUrl + "#locator=" + episodeFacts.trade_episode_id,
    { waitUntil: "networkidle" });
  const reopened = page.getByRole("status", { name: "PAPER факты сделки" });
  await reopened.waitFor();
  assert.match(await reopened.innerText(), /PnL: -1,00 USDT/);
  await page.waitForFunction(() =>
    document.querySelector('[aria-label="PAPER факты сделки"]')?.textContent?.includes("Свечи M5 сопоставлены"));
  await page.evaluate(id => { window.location.hash = "#locator=" + id; }, secondEpisodeId);
  await page.waitForFunction(() =>
    document.querySelector('[aria-label="PAPER факты сделки"]')?.textContent?.includes("PnL: -2,00 USDT"));
  assert.doesNotMatch(await reopened.innerText(), /PnL: -1,00 USDT/,
    "a second losing episode must not retain the first episode's PnL");
  await page.waitForFunction(() =>
    document.querySelector('[aria-label="PAPER факты сделки"]')?.textContent?.includes("Свечи M5 сопоставлены"));
  assert.equal(await page.getByRole("status", { name: "PAPER факты сделки" }).count(), 1);

  // No imported M1 manifest: the same Apply must still request the original
  // local native stream. Imported PAPER facts never enter that producer.
  simEnabled = true;
  autoPrepareM1 = true;
  const postsBeforeAuto = posted.length;
  await page.goto(localUrl + "#locator=" + secondEpisodeId, { waitUntil: "networkidle" });
  await page.reload({ waitUntil: "networkidle" });
  await page.getByRole("status", { name: "PAPER факты сделки" }).waitFor();
  const autoSetup = page.getByRole("region", { name: "Настройка стратегий и периода" });
  await autoSetup.getByRole("button", { name: "Снять все" }).click();
  await autoSetup.getByRole("checkbox", { name: "Клинья" }).check();
  await autoSetup.getByRole("button", { name: "Применить" }).click();
  assert.equal(posted.length, postsBeforeAuto, "PAPER facts cannot request virtual M1 trades");
  await page.goto(localUrl, { waitUntil: "networkidle" });
  await page.reload({ waitUntil: "networkidle" });
  await autoSetup.getByRole("button", { name: "Снять все" }).click();
  await autoSetup.getByRole("checkbox", { name: "Клинья" }).check();
  await autoSetup.getByRole("textbox", { name: "Координаты прогона" })
    .fill("BTCUSDT | 2026-10-01T12:34 | 2026-10-02T12:33");
  await autoSetup.getByRole("button", { name: "Применить" }).click();
  await page.waitForFunction(() => {
    const play = document.querySelector('button[aria-label="Пуск"]');
    return play && !play.disabled;
  });
  assert.equal(posted.length, postsBeforeAuto + 1,
    "Apply must prepare M1 even when no local archive hint exists");

  // Each Apply can request public history. Only the deliberately mocked
  // HTTP 502 errors are allowed; unrelated runtime failures are forbidden.
  const public502 = "Failed to load resource: the server responded with a status of 502 (Bad Gateway)";
  assert.ok(errors.filter(message => message === public502).length >= 1,
    "intentional public-market failure must remain visible");
  assert.deepEqual(errors.filter(message => message !== public502), [],
    "Unexpected browser runtime errors: " + errors.join("; "));
  assert.ok(requests.every((u) => {
    const parsed = new URL(u);
    return parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost";
  }), "Viewer must not contact VPS/PAPER/external accounts");
  assert.ok(requests.every((u) => !new URL(u).pathname.startsWith("/api")), "No PAPER API requests");
  console.log("LOCAL_REPLAY_BROWSER_OK (real Chromium, local server, chart, controls, isolated market-only data)");
  console.log("UI screenshot: " + join(screenshotDir, "machine-time-browser.png"));
} finally {
  if (browser) await browser.close();
  server.kill();
  // The screenshot is copied by CI before its temporary directory is removed.
  // CI can pass an output directory to keep the visual evidence.
  if (process.env.LOCAL_REPLAY_E2E_SCREENSHOTS) {
    const { mkdir, copyFile } = await import("node:fs/promises");
    await mkdir(process.env.LOCAL_REPLAY_E2E_SCREENSHOTS, { recursive: true });
    await copyFile(
      join(screenshotDir, "machine-time-browser.png"),
      join(process.env.LOCAL_REPLAY_E2E_SCREENSHOTS, "machine-time-browser.png"),
    ).catch(() => {});
  }
  await rm(screenshotDir, { recursive: true, force: true });
}
