import { CHART_TIMEFRAMES, type ChartTimeframe } from "../marketData/timeframes";

export type SignalWorkspaceLink = {
  mode: "EDITOR" | "TERMINAL" | "AUTOPILOT";
  symbol: string;
  timeframe: ChartTimeframe;
  signalId: string | null;
  /** Read-only closed PAPER Robot episode locator, not an execution payload. */
  episode?: { episodeId: string; revision: number };
};

/** Read-only interpretation of the requested view; never authorizes any trade. */
export function parseSignalWorkspaceLink(search: string): SignalWorkspaceLink | null {
  const params = new URLSearchParams(search);
  const mode = params.get("mode");
  if (mode !== "EDITOR" && mode !== "TERMINAL" && mode !== "AUTOPILOT") return null;
  const symbol = params.get("symbol");
  const timeframe = params.get("timeframe");
  if (!symbol || !/^[A-Z0-9]{1,32}USDT$/.test(symbol)) return null;
  if (!timeframe || !CHART_TIMEFRAMES.includes(timeframe as ChartTimeframe)) return null;
  const signalId = params.get("signal_id");
  if (signalId !== null && (!/^[A-Za-z0-9_.:-]{1,128}$/.test(signalId))) return null;
  const episodeId = params.get("episode_id");
  const revision = params.get("episode_revision");
  if (episodeId !== null || revision !== null) {
    if (mode !== "EDITOR" || signalId === null ||
        episodeId === null || !/^te_[a-f0-9]{24}$/.test(episodeId) ||
        revision === null || !/^[1-9][0-9]*$/.test(revision) ||
        !Number.isSafeInteger(Number(revision)) ||
        params.getAll("episode_id").length !== 1 || params.getAll("episode_revision").length !== 1)
      return null;
    return { mode, symbol, timeframe: timeframe as ChartTimeframe, signalId,
      episode: { episodeId, revision: Number(revision) } };
  }
  return { mode, symbol, timeframe: timeframe as ChartTimeframe, signalId };
}
