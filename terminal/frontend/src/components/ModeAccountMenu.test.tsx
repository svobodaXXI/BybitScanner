import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AccountMenu } from "./AccountMenu";
import { ModePanel } from "./ModePanelLegacy";
import { EMPTY_LIMIT_DRAFT_STATE } from "../orders/limitDraft";

const paper = { id: "paper", display_name: "Paper / Virtual", provider: "PAPER", environment: "PAPER", status: "READY" };
const main = { id: "bybit-test", display_name: "My MAIN", provider: "BYBIT", environment: "MAINNET", status: "READY" };
const projection = {
  ok: true as const, account_id: "paper", provider: "PAPER" as const,
  environment: "PAPER", status: "READY", session_generation: 1,
  projection_generation: 1, read_only: false, wallet_balance_usdt: "5000",
  total_equity_usdt: "5000", available_balance_usdt: "5000",
  positions: [], orders: [], paper_state: null,
};

afterEach(() => vi.unstubAllGlobals());

describe("mode-specific account selector", () => {
  function mockCatalog() {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/accounts") return { ok: true, json: async () => ({
        ok: true, active_account_id: "paper", session_generation: 1, accounts: [paper],
      }) };
      if (url === "/api/manual-main/accounts") return { ok: true, json: async () => ({
        ok: true, accounts: [main],
      }) };
      throw new Error(`unexpected endpoint ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it("selects MAIN in TERMINAL without ever calling global account activation", async () => {
    const fetchMock = mockCatalog();
    const onSelectAccount = vi.fn(async () => undefined);
    render(<AccountMenu open onToggle={vi.fn()} mode="TERMINAL"
      selectedAccountId="paper" onSelectAccount={onSelectAccount} workspaceProjection={projection} />);
    const select = await screen.findByRole("button", { name: "Select MAIN" });
    fireEvent.click(select);
    expect(screen.getByRole("dialog", { name: "Confirm account switch" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Switch account" }));
    await waitFor(() => expect(onSelectAccount).toHaveBeenCalledWith("TERMINAL", main));
    expect(fetchMock.mock.calls.every(([url]) => !String(url).includes("/activate"))).toBe(true);
  });

  it("offers refresh for a disconnected MAIN, reports progress, and leaves PAPER selected", async () => {
    let connected = false;
    let resolveRefresh!: () => void;
    const pendingRefresh = new Promise<void>((resolve) => { resolveRefresh = resolve; });
    const fetchMock = vi.fn(async (url: string, options?: RequestInit) => {
      if (url === "/api/accounts") return { ok: true, json: async () => ({
        ok: true, active_account_id: "paper", session_generation: 1, accounts: [paper],
      }) };
      if (url === "/api/manual-main/accounts") return { ok: true, json: async () => ({
        ok: true, accounts: [{ ...main, status: connected ? "READ_ONLY" : "DISCONNECTED" }],
      }) };
      if (url === "/api/manual-main/accounts/bybit-test/refresh" && options?.method === "POST") {
        await pendingRefresh;
        connected = true;
        return { ok: true, json: async () => ({ ok: true }) };
      }
      throw new Error("unexpected endpoint");
    });
    vi.stubGlobal("fetch", fetchMock);
    const onSelectAccount = vi.fn(async () => undefined);
    render(<AccountMenu open onToggle={vi.fn()} mode="TERMINAL"
      selectedAccountId="paper" onSelectAccount={onSelectAccount} workspaceProjection={projection} />);
    const refresh = await screen.findByRole("button", { name: "Refresh MAIN" });
    expect(refresh).toBeEnabled();
    expect(screen.getByRole("button", { name: "Select MAIN" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "All MAIN positions" })).toBeEnabled();
    expect(screen.getByLabelText("Manual MAIN account")).toHaveClass("status-disconnected");
    fireEvent.click(refresh);
    expect(screen.getByRole("button", { name: "Refreshing MAIN…" })).toBeDisabled();
    resolveRefresh();
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh MAIN" })).toBeEnabled());
    expect(screen.getByLabelText("Manual MAIN account")).toHaveClass("status-read_only");
    expect(screen.getByText("Текущий")).toBeInTheDocument();
    expect(onSelectAccount).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.filter(([, options]) => options?.method === "POST")).toEqual([
      ["/api/manual-main/accounts/bybit-test/refresh", { method: "POST" }],
    ]);
  });

  it("marks only the selected account current in each workspace", async () => {
    const fetchMock = mockCatalog();
    const onSelectAccount = vi.fn(async () => undefined);
    const onToggle = vi.fn();
    const mainProjection = { ...projection, account_id: main.id, provider: "BYBIT" as const,
      environment: "MAINNET" as const, read_only: true };
    const { rerender, container } = render(<AccountMenu open onToggle={onToggle} mode="TERMINAL"
      selectedAccountId="paper" onSelectAccount={onSelectAccount} workspaceProjection={projection} />);
    await screen.findByRole("button", { name: "Select MAIN" });
    const paperCard = screen.getByText("Paper / Virtual").closest("article");
    const mainCard = screen.getByLabelText("Manual MAIN account");
    expect(paperCard).toHaveClass("is-verified-current");
    expect(paperCard).toHaveTextContent("PAPER · READY");
    expect(paperCard).not.toHaveTextContent("PAPER · PAPER");
    expect(paperCard).not.toHaveTextContent("Подключён к Роботу");
    expect(mainCard).not.toHaveClass("is-current");
    expect(mainCard).toHaveTextContent("BYBIT · MAINNET · READY");
    expect(mainCard).not.toHaveTextContent("Separate MAIN service");
    expect(mainCard).toHaveTextContent("Не подключён");
    expect(mainCard.querySelector(".account-role-connected")).toBeNull();
    rerender(<AccountMenu open onToggle={onToggle} mode="TERMINAL"
      selectedAccountId={main.id} otherWorkspaceAccountId="paper" onSelectAccount={onSelectAccount} workspaceProjection={mainProjection} />);
    expect(mainCard).toHaveClass("is-verified-current");
    expect(mainCard.querySelector(".account-role-connected")).toHaveTextContent("Подключён к Терминалу");
    expect(paperCard).not.toHaveClass("is-current");
    expect(paperCard).toHaveTextContent("Подключён к Роботу");
    expect(paperCard).not.toHaveTextContent("Текущий");
    expect(paperCard?.querySelector(".account-ready-status")).toHaveTextContent("READY");
    expect(paperCard?.querySelector(".account-role-connected")).toHaveTextContent("Подключён к Роботу");
    expect(container.querySelector(".account-card")).toBe(mainCard);
    expect(container.querySelectorAll('[aria-current="true"]')).toHaveLength(1);
    expect(screen.getAllByText("Текущий")).toHaveLength(1);
    rerender(<AccountMenu open onToggle={onToggle} mode="TERMINAL"
      selectedAccountId={main.id} otherWorkspaceAccountId="paper" onSelectAccount={onSelectAccount} workspaceProjection={null} />);
    expect(mainCard).toHaveClass("is-current");
    expect(mainCard).not.toHaveClass("is-verified-current");
    expect(paperCard).not.toHaveClass("is-current");
    rerender(<AccountMenu open onToggle={onToggle} mode="AUTOPILOT"
      selectedAccountId="paper" otherWorkspaceAccountId={main.id} onSelectAccount={onSelectAccount} workspaceProjection={projection} />);
    expect(paperCard).toHaveClass("is-verified-current");
    expect(paperCard?.querySelector(".account-role-connected")).toHaveTextContent("Подключён к Роботу");
    expect(screen.getByLabelText("Manual MAIN account").querySelector(".account-role-connected")).toHaveTextContent("Подключён к Терминалу");
    expect(container.querySelector(".account-card")).toBe(paperCard);
    expect(screen.queryByRole("button", { name: /Select MAIN|Refresh MAIN|All MAIN positions/ })).not.toBeInTheDocument();
    expect(container.querySelectorAll('[aria-current="true"]')).toHaveLength(1);
    expect(onSelectAccount).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.every(([url]) => !String(url).includes("/activate"))).toBe(true);
  });

  it("AUTOPILOT shows MAIN for information only, without MAIN controls or provisioning", async () => {
    mockCatalog();
    render(<AccountMenu open onToggle={vi.fn()} mode="AUTOPILOT"
      selectedAccountId="paper" onSelectAccount={vi.fn()} workspaceProjection={projection} />);
    await screen.findByRole("dialog", { name: "Accounts" });
    expect(screen.getByText("Paper / Virtual")).toBeInTheDocument();
    expect(await screen.findByText("My MAIN")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Select MAIN|Refresh MAIN|All MAIN positions|Add New Account/ })).not.toBeInTheDocument();
  });
});

describe("Terminal positions during account projection recovery", () => {
  it("opens a neutral surface, recovers scoped MAIN rows and never substitutes PAPER", () => {
    const onWorkspaceSymbolSelect = vi.fn();
    const props = {
      mode: "TERMINAL" as const, onModeChange: vi.fn(), symbol: "BTCUSDT",
      paperState: null, activeLimitOrders: [], refreshPaperState: async () => {},
      sizingReferencePrice: "110", authoritativeTickSize: "0.5",
      limitDraftState: EMPTY_LIMIT_DRAFT_STATE, dispatchLimitDraft: vi.fn(),
      onLimitDraftConfirm: vi.fn(), onPositionSideChange: vi.fn(),
      modeAccountId: main.id, onWorkspaceSymbolSelect, mutationsAllowed: false,
    };
    const { rerender } = render(<ModePanel {...props} accountWorkspaceProjection={null} />);
    fireEvent.click(screen.getByRole("button", { name: "Открытые позиции" }));
    expect(screen.getByRole("dialog", { name: "Открытые позиции" })).toBeInTheDocument();
    expect(screen.getByText("Позиции временно недоступны")).toBeInTheDocument();
    expect(screen.queryByLabelText("Сводка активного счёта")).not.toBeInTheDocument();
    expect(onWorkspaceSymbolSelect).not.toHaveBeenCalled();

    const mainProjection = {
      ...projection, account_id: main.id, provider: "BYBIT" as const,
      environment: "MAINNET" as const, read_only: true,
      positions: [{ account_id: main.id, symbol: "ETHUSDT", side: "Long",
        size: "1", average_entry: "100", mark_price: "110", unrealized_pnl: "10" }],
    };
    rerender(<ModePanel {...props} accountWorkspaceProjection={mainProjection} />);
    expect(screen.getByRole("button", { name: /Открыть ETHUSDT/ })).toBeInTheDocument();
    rerender(<ModePanel {...props} accountWorkspaceProjection={null} />);
    expect(screen.getByText("Позиции временно недоступны")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Открыть ETHUSDT/ })).not.toBeInTheDocument();
    rerender(<ModePanel {...props} accountWorkspaceProjection={mainProjection} />);
    fireEvent.click(screen.getByRole("button", { name: /Открыть ETHUSDT/ }));
    expect(onWorkspaceSymbolSelect).toHaveBeenCalledWith("ETHUSDT");
    expect(screen.queryByRole("dialog", { name: "Открытые позиции" })).not.toBeInTheDocument();
  });
});

describe("Terminal Full Close confirmation scope", () => {
  it("discards MAIN confirmation on symbol and session changes and only submits a fresh confirmation", async () => {
    const fetchMock = vi.fn(async (_url: string, _options?: RequestInit) => ({
      ok: true, json: async () => ({
        status: "completed", reason_code: "completed", command_id: "cmd-close",
        reconciliation_required: false,
      }),
    }));
    vi.stubGlobal("fetch", fetchMock);
    const props = {
      mode: "TERMINAL" as const, onModeChange: vi.fn(), paperState: null,
      activeLimitOrders: [], refreshPaperState: async () => {}, refreshMain: async () => {},
      sizingReferencePrice: "110", authoritativeTickSize: "0.5",
      limitDraftState: EMPTY_LIMIT_DRAFT_STATE, dispatchLimitDraft: vi.fn(),
      onLimitDraftConfirm: vi.fn(), onPositionSideChange: vi.fn(),
      modeAccountId: main.id, mutationsAllowed: false, liveMarketAllowed: true,
    };
    const mainProjection = {
      ...projection, account_id: main.id, provider: "BYBIT" as const,
      environment: "MAINNET" as const, read_only: false,
      capabilities: { market: true, limit: true, stop: true, take: true, full_close: true },
      positions: ["BTCUSDT", "ETHUSDT"].map(symbol => ({
        account_id: main.id, symbol, side: "Long", size: "1",
        average_entry: "100", mark_price: "110", unrealized_pnl: "10",
      })),
    };
    const { rerender } = render(<ModePanel {...props} symbol="BTCUSDT" accountWorkspaceProjection={mainProjection} />);
    const openClose = () => fireEvent.click(screen.getByRole("button", { name: "Закрыть позицию" }));
    const dialog = () => screen.queryByRole("dialog", { name: "Закрыть позицию?" });
    const closeCalls = () => fetchMock.mock.calls.filter(([url]) => url === "/api/manual-main/trade/full-close");
    openClose();
    expect(dialog()).toHaveTextContent("BTCUSDT");
    rerender(<ModePanel {...props} symbol="ETHUSDT" accountWorkspaceProjection={mainProjection} />);
    expect(dialog()).not.toBeInTheDocument();
    rerender(<ModePanel {...props} symbol="BTCUSDT" accountWorkspaceProjection={mainProjection} />);
    expect(dialog()).not.toBeInTheDocument();
    openClose();
    const nextSession = { ...mainProjection, session_generation: 2 };
    rerender(<ModePanel {...props} symbol="BTCUSDT" accountWorkspaceProjection={nextSession} />);
    expect(dialog()).not.toBeInTheDocument();
    expect(closeCalls()).toHaveLength(0);
    rerender(<ModePanel {...props} symbol="ETHUSDT" accountWorkspaceProjection={nextSession} />);
    openClose();
    expect(dialog()).toHaveTextContent("ETHUSDT");
    fireEvent.click(screen.getByRole("button", { name: "ЗАКРЫТЬ ПОЗИЦИЮ" }));
    await waitFor(() => expect(closeCalls()).toHaveLength(1));
    expect(JSON.parse(String(closeCalls()[0]?.[1]?.body))).toMatchObject({
      symbol: "ETHUSDT", account_id: main.id, session_generation: 2, confirmed: true,
    });
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
  });
});


it("confirms a crossing MAIN gesture only in its original symbol and session", async () => {
  const fetchMock = vi.fn(async (_url: string, _options?: RequestInit) => ({
    ok: true, json: async () => ({
      status: "accepted_pending", reason_code: "exchange_ack", command_id: "cmd-market",
      reconciliation_required: false,
    }),
  }));
  vi.stubGlobal("fetch", fetchMock);
  const props = {
    mode: "TERMINAL" as const, onModeChange: vi.fn(), paperState: null,
    activeLimitOrders: [], refreshPaperState: async () => {}, refreshMain: async () => {},
    sizingReferencePrice: "100", authoritativeTickSize: "0.5",
    limitDraftState: EMPTY_LIMIT_DRAFT_STATE, dispatchLimitDraft: vi.fn(),
    onLimitDraftConfirm: vi.fn(), onPositionSideChange: vi.fn(),
    modeAccountId: main.id, mutationsAllowed: false, liveMarketAllowed: true,
  };
  const mainProjection = {
    ...projection, account_id: main.id, provider: "BYBIT" as const,
    environment: "MAINNET" as const, read_only: false,
    capabilities: { market: true, limit: true, stop: true, take: true, full_close: true },
  };
  const action = {
    client_action_id: "gesture-1", account_id: main.id, session_generation: 1,
    symbol: "BTCUSDT", side: "Buy" as const, volume: { unit: "usdt" as const, amount: "10" },
    sizing_reference_price: "100", slippage_type: "Percent" as const, slippage_value: "0.5",
  };
  const marketCalls = () => fetchMock.mock.calls.filter(([url]) => url === "/api/manual-main/trade/market");
  const dialog = () => screen.queryByRole("dialog", { name: "Confirm LIVE Market order" });
  const { rerender } = render(<ModePanel {...props} symbol="BTCUSDT"
    accountWorkspaceProjection={mainProjection} liveMarketGesture={action} />);
  expect(dialog()).toHaveTextContent("BUY MARKET BTCUSDT");
  expect(marketCalls()).toHaveLength(0);
  rerender(<ModePanel {...props} symbol="ETHUSDT" accountWorkspaceProjection={mainProjection} liveMarketGesture={action} />);
  expect(dialog()).toBeNull();
  rerender(<ModePanel {...props} symbol="BTCUSDT" accountWorkspaceProjection={mainProjection} liveMarketGesture={action} />);
  expect(dialog()).toBeNull();
  const nextSession = { ...mainProjection, session_generation: 2 };
  rerender(<ModePanel {...props} symbol="BTCUSDT" accountWorkspaceProjection={nextSession}
    liveMarketGesture={{ ...action, client_action_id: "gesture-stale" }} />);
  expect(dialog()).toBeNull();
  expect(marketCalls()).toHaveLength(0);
  rerender(<ModePanel {...props} symbol="BTCUSDT" accountWorkspaceProjection={nextSession}
    liveMarketGesture={{ ...action, client_action_id: "gesture-fresh", session_generation: 2 }} />);
  expect(dialog()).toHaveTextContent("BUY MARKET BTCUSDT");
  expect(marketCalls()).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "CONFIRM LIVE MARKET" }));
  await waitFor(() => expect(marketCalls()).toHaveLength(1));
  expect(JSON.parse(String(marketCalls()[0]?.[1]?.body))).toMatchObject({
    account_id: main.id, session_generation: 2, symbol: "BTCUSDT", side: "Buy", confirmed: true,
  });
  await waitFor(() => expect(dialog()).toBeNull());
});
