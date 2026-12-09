import type { MarketDataSnapshot } from "../contracts/marketData";

export interface WorkspaceSemanticFailure {
  code: string;
  stage: string;
  requested_symbol: string | null;
  active_symbol: string | null;
  retryable: boolean;
  request_id: string | null;
  message: string;
}

export type WorkspaceActivationResult =
  | { ok: true; symbol: string; generation: number }
  | { ok: false; error: WorkspaceSemanticFailure };

const record = (value: unknown): Record<string, unknown> | null => (
  typeof value === "object" && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
);

const semanticFailure = (
  value: unknown,
  requestedSymbol: string,
): WorkspaceSemanticFailure | null => {
  const error = record(value);
  if (
    !error || typeof error.code !== "string" || typeof error.stage !== "string"
    || typeof error.retryable !== "boolean" || typeof error.message !== "string"
  ) return null;
  return {
    code: error.code,
    stage: error.stage,
    requested_symbol: typeof error.requested_symbol === "string"
      ? error.requested_symbol : requestedSymbol,
    active_symbol: typeof error.active_symbol === "string" ? error.active_symbol : null,
    retryable: error.retryable,
    request_id: typeof error.request_id === "string" ? error.request_id : null,
    message: error.message,
  };
};

const boundaryFailure = (
  requestedSymbol: string,
  message: string,
): WorkspaceSemanticFailure => ({
  code: "upstream_market_data_failure",
  stage: "workspace_activation_ack",
  requested_symbol: requestedSymbol,
  active_symbol: null,
  retryable: true,
  request_id: null,
  message,
});

export async function requestWorkspaceActivation(
  requestedSymbol: string,
  route: string,
  fetcher: typeof fetch = fetch,
): Promise<WorkspaceActivationResult> {
  const normalized = requestedSymbol.trim().toUpperCase();
  try {
    const response = await fetcher(route, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: normalized }),
    });
    const payload = record(await response.json());
    if (!response.ok || payload?.ok !== true) {
      return {
        ok: false,
        error: semanticFailure(payload?.workspace_error, normalized)
          ?? boundaryFailure(normalized, "Workspace activation failed without a semantic error envelope"),
      };
    }
    const generation = Number(payload.generation);
    if (
      payload.symbol !== normalized || !Number.isInteger(generation) || generation <= 0
    ) {
      return {
        ok: false,
        error: boundaryFailure(normalized, "Workspace activation acknowledgement is invalid"),
      };
    }
    return { ok: true, symbol: normalized, generation };
  } catch {
    return {
      ok: false,
      error: boundaryFailure(normalized, "Workspace activation request failed"),
    };
  }
}

/** Local, read-only navigation timing; never used as market/trading authority. */
export interface WorkspaceNavigationTiming {
  symbol: string;
  interval: string;
  startedAt: number;
  ack?: { generation: number; at: number };
  snapshotAt?: number;
}

export function matchesNavigationSnapshot(
  timing: WorkspaceNavigationTiming, snapshot: MarketDataSnapshot,
): boolean {
  const authority = snapshot.workspace;
  return timing.ack !== undefined && authority !== undefined
    && authority.generation === timing.ack.generation
    && authority.symbol === timing.symbol && authority.interval === timing.interval
    && snapshot.book.symbol === timing.symbol
    && snapshot.source === "LIVE_NORMALIZED" && snapshot.candles.length > 0;
}

export function navigationTimingText(timing: WorkspaceNavigationTiming, frameAt?: number): string {
  const ms = (value: number) => Math.max(0, Math.round(value));
  const prefix = `${timing.symbol} · ${timing.interval}`;
  if (!timing.ack) return `${prefix} · ожидание ACK`;
  const ack = `${prefix} · ACK ${ms(timing.ack.at - timing.startedAt)} мс`;
  if (timing.snapshotAt === undefined) return `${ack} · ожидание снимка`;
  const data = `${ack} · снимок +${ms(timing.snapshotAt - timing.ack.at)} мс`;
  if (frameAt === undefined) return `${data} · ожидание кадра`;
  return `${data} · кадр +${ms(frameAt - timing.snapshotAt)} мс · всего ${ms(frameAt - timing.startedAt)} мс`;
}

/** Cold document launch only: browser navigation, not the Telegram button tap.
 * Measurements are local diagnostics and confer no trading readiness.
 */
export const LOGIN_TIMING_KEY = "bybitscanner.login-timing.v1";

/** Recent, successful login document only; not a tap-to-chart or failure measurement. */
export function recentLoginTimingText(raw: string | null, navigationAt: number): string | null {
  if (!raw || !Number.isFinite(navigationAt)) return null;
  try {
    const value = record(JSON.parse(raw));
    if (!value) return null;
    const valid = (n: unknown): n is number =>
      typeof n === "number" && Number.isFinite(n) && n >= 0 && n <= 300000;
    const { response, tls, boot, auth, redirectAt } = value;
    if (typeof redirectAt !== "number" || !Number.isFinite(redirectAt)
      || navigationAt < redirectAt - 1 || navigationAt - redirectAt > 120000
      || !valid(auth) || !(response === null || valid(response))
      || !(tls === null || valid(tls)) || !(boot === null || valid(boot))
      || (response === null) !== (boot === null)) return null;
    const ms = (n: number | null) => n === null ? "—" : String(Math.round(n));
    return `пред. /login: ответ ${ms(response)} мс, TLS ${ms(tls)} мс, boot +${ms(boot)} мс, auth ${ms(auth)} мс`;
  } catch { return null; }
}

export interface ColdLaunchTiming {
  symbol: string;
  interval: string;
  mode: "TERMINAL" | "AUTOPILOT";
  bootAt: number;
  responseAt: number | null;
  recentLogin?: string | null;
  activation: "pending" | "not-required" | "ack" | "failed";
  requestAt?: number;
  ackAt?: number;
  generation?: number;
  snapshotAt?: number;
}

export function matchesColdLaunchSnapshot(timing: ColdLaunchTiming, snapshot: MarketDataSnapshot): boolean {
  const authority = snapshot.workspace;
  return (timing.activation === "not-required" || timing.activation === "ack")
    && authority !== undefined && authority.state === "READY"
    && Number.isInteger(authority.generation) && authority.generation > 0
    && (timing.activation !== "ack" || authority.generation === timing.generation)
    && authority.symbol === timing.symbol && authority.interval === timing.interval
    && snapshot.book.symbol === timing.symbol && snapshot.source === "LIVE_NORMALIZED"
    && snapshot.candles.length > 0;
}

export function coldLaunchTimingText(timing: ColdLaunchTiming, frameAt?: number): string {
  const ms = (n: number) => Math.max(0, Math.round(n));
  const boot = timing.responseAt === null
    ? `SPA ${ms(timing.bootAt)} мс`
    : `ответ ${ms(timing.responseAt)} мс · SPA +${ms(timing.bootAt - timing.responseAt)} мс`;
  const ack = timing.activation === "pending" ? "ожидание ACK"
    : timing.activation === "failed" ? "ошибка ACK"
    : timing.activation === "not-required" ? "без смены тикера"
    : `ACK ${ms(timing.ackAt! - timing.requestAt!)} мс`;
  const prefix = `Запуск ${timing.symbol} · ${timing.interval} · ${boot} · ${ack}`
    + (timing.recentLogin ? ` · ${timing.recentLogin}` : "");
  if (timing.snapshotAt === undefined) return prefix;
  const data = `${prefix} · снимок ${ms(timing.snapshotAt)} мс`;
  return frameAt === undefined ? data : `${data} · кадр +${ms(frameAt - timing.snapshotAt)} мс · всего от навигации ${ms(frameAt)} мс`;
}
