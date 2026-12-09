import { describe, expect, it } from "vitest";
import { parseSignalWorkspaceLink } from "./signalDeepLink";

describe("GFL editor and terminal deep link", () => {
  it("parses a symbol, timeframe, editor mode, and opaque signal ID", () => {
    expect(parseSignalWorkspaceLink("?mode=EDITOR&symbol=BTCUSDT&timeframe=5m&signal_id=sg-25")).toEqual({
      mode: "EDITOR", symbol: "BTCUSDT", timeframe: "5m", signalId: "sg-25",
    });
    expect(parseSignalWorkspaceLink("?mode=TERMINAL&symbol=SOLUSDT&timeframe=1m")).toEqual({
      mode: "TERMINAL", symbol: "SOLUSDT", timeframe: "1m", signalId: null,
    });
  });
  it("retains the exact frozen source for a single-character base asset", () => {
    const sourceId = "source-original:6f901d718136681f03aa8414";
    expect(parseSignalWorkspaceLink("?mode=EDITOR&symbol=MUSDT&timeframe=5m&signal_id=" + sourceId)).toEqual({
      mode: "EDITOR", symbol: "MUSDT", timeframe: "5m", signalId: sourceId,
    });
    expect(parseSignalWorkspaceLink("?mode=EDITOR&symbol=USDT&timeframe=5m")).toBeNull();
  });
  it("opens the owner Autopilot tab directly without inventing signal identity", () => {
    expect(parseSignalWorkspaceLink("?mode=AUTOPILOT&symbol=BTCUSDT&timeframe=5m")).toEqual({
      mode: "AUTOPILOT", symbol: "BTCUSDT", timeframe: "5m", signalId: null,
    });
  });
  it("accepts only a complete exact closed episode locator in Editor mode", () => {
    const prefix = "?mode=EDITOR&symbol=BTCUSDT&timeframe=5m&signal_id=sg-25";
    const id = "te_" + "a".repeat(24);
    expect(parseSignalWorkspaceLink(prefix + "&episode_id=" + id + "&episode_revision=3"))
      .toEqual({ mode: "EDITOR", symbol: "BTCUSDT", timeframe: "5m", signalId: "sg-25",
        episode: { episodeId: id, revision: 3 } });
    for (const suffix of ["&episode_id=" + id, "&episode_revision=3",
      "&episode_id=wrong&episode_revision=3", "&episode_id=" + id + "&episode_revision=0",
      "&episode_id=" + id + "&episode_revision=9007199254740992",
      "&episode_id=" + id + "&episode_revision=3&episode_revision=4"])
      expect(parseSignalWorkspaceLink(prefix + suffix)).toBeNull();
    expect(parseSignalWorkspaceLink(prefix.replace("EDITOR", "TERMINAL")
      + "&episode_id=" + id + "&episode_revision=3")).toBeNull();
  });
  it("rejects unknown modes, malformed symbols and unsupported timeframes", () => {
    for (const query of ["?mode=SCANNER&symbol=BTCUSDT&timeframe=5m",
      "?mode=EDITOR&symbol=BTCUSDT&timeframe=bad",
      "?mode=EDITOR&symbol=../BTCUSDT&timeframe=5m",
      "?mode=EDITOR&symbol=BTCUSDT&timeframe=5m&signal_id=a%2Fb",
      "?symbol=BTCUSDT&timeframe=5m"]) expect(parseSignalWorkspaceLink(query)).toBeNull();
  });
});
