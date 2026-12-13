import { useCallback, useEffect, useRef } from "react";
import type { Candle } from "../contracts/marketData";
import {
  appendBoundaryPath,
  nearestOhlcAnchor,
  type Point,
  pointDistance,
  rayEndPoint,
  segmentDistance,
} from "./drawingGeometry";
import {
  type DrawingAnchor,
  type DrawingObject,
  type DrawingTool,
  DEFAULT_DRAWING_STYLE,
  FIBONACCI_BAND_COLORS,
  fibonacciBands,
  fibonacciLabel,
  fibonacciPrices,
  rulerMeasurement,
} from "./drawingModel";

export interface DrawingCoordinates {
  logicalToX(value: number): number | null;
  xToLogical(value: number): number | null;
  priceToY(value: number): number | null;
  yToPrice(value: number): number | null;
}
const HIT_RADIUS = 12;
const fmtDuration = (seconds: number) =>
  seconds >= 3600
    ? `${Math.floor(seconds / 3600)}h${Math.floor((seconds % 3600) / 60)}m`
    : `${Math.floor(seconds / 60)}m`;

// Owner-signal archives require A/F0 before B/F1. Apply that order to a
// new draft's preview and commit, not to existing drawings or stored evidence.
function ownerSignalFibonacciDraft(drawing: DrawingObject, chronological: boolean): DrawingObject {
  return chronological && drawing.type === "fibonacci" && drawing.anchors.length === 2 &&
    drawing.anchors[0].logical > drawing.anchors[1].logical
    ? { ...drawing, anchors: [drawing.anchors[1], drawing.anchors[0]] }
    : drawing;
}

export function DrawingOverlay({
  drawings,
  referenceDrawings = [],
  selectedId,
  tool,
  magnet,
  candles,
  candleAligned = false,
  chronologicalOwnerFibonacci = false,
  priceScaleWidth = 64,
  coordinates,
  onCommit,
  onSelect,
  onDrawingGesture,
  onDrawingComplete,
  priceFormatter = (price) => price.toFixed(4),
}: {
  drawings: DrawingObject[];
  /** Immutable Scanner geometry: displayed but never included in hit testing or commits. */
  referenceDrawings?: readonly DrawingObject[];
  selectedId: string | null;
  tool: DrawingTool;
  magnet: boolean;
  candles: readonly Candle[];
  /** Review-only: submitted pivot times must refer to exact frozen candles. */
  candleAligned?: boolean;
  /** Independent owner signal only: preview and commit new F0/F1 in A→B order. */
  chronologicalOwnerFibonacci?: boolean;
  /** Reserve the right price axis for scaling rather than drawing gestures. */
  priceScaleWidth?: number;
  coordinates: DrawingCoordinates;
  onCommit: (drawings: DrawingObject[]) => void;
  onSelect: (id: string | null) => void;
  onDrawingGesture: () => void;
  onDrawingComplete: () => void;
  priceFormatter?: (price: number) => string;
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const draftRef = useRef<DrawingObject | null>(null);
  const fibonacciAnchorActiveRef = useRef(false);
  const rulerAnchorActiveRef = useRef(false);
  const fixedRulerIdRef = useRef<string | null>(null);
  const guideAnchorRef = useRef<DrawingAnchor | null>(null);
  const dragRef = useRef<{
    id: string;
    anchor: number | null;
    start: DrawingAnchor;
    original: DrawingObject;
  } | null>(null);
  const pointOf = useCallback(
    (a: DrawingAnchor): Point | null => {
      const x = coordinates.logicalToX(a.logical),
        y = coordinates.priceToY(a.price);
      return x === null || y === null ? null : { x, y };
    },
    [coordinates],
  );
  const anchorOf = useCallback(
    (event: React.PointerEvent, recoverExistingAnchor = false): DrawingAnchor | null => {
      const rect = event.currentTarget.getBoundingClientRect();
      if (event.clientX - rect.left >= rect.width - priceScaleWidth ||
          event.clientY - rect.top >= rect.height - 30) return null;
      const logical = coordinates.xToLogical(event.clientX - rect.left),
        price = coordinates.yToPrice(event.clientY - rect.top);
      if (logical === null || price === null) return null;
      // The chart library reports fractional logical coordinates. For an
      // owner review, snap only the time to a real frozen candle; keep price
      // freely editable unless the existing OHLC magnet catches a nearby bar.
      // Never clamp a drag beyond the frozen window to its first/last bar.
      if (candleAligned && (logical < 0 || logical > candles.length - 1)) {
        // A previously displaced ray anchor is still an interactive drawing.
        // Recover it without relaxing the placement rule for new anchors.
        return recoverExistingAnchor ? { logical: Math.round(logical), price } : null;
      }
      // Search from the *actual pointer pixel*. Rounding before the magnet
      // discards horizontal distance and can select the wrong bar on zoomed
      // mobile charts. Only persisted Editor anchors must use integer candles.
      const raw = { logical, price };
      const aligned = { logical: candleAligned ? Math.round(logical) : logical, price };
      if (!magnet) return aligned;
      const snapped = nearestOhlcAnchor(
        raw, candles, coordinates.logicalToX, coordinates.priceToY,
        event.pointerType === "touch" ? 26 : 14,
      );
      return candleAligned
        ? { logical: Math.round(snapped.logical), price: snapped.price }
        : snapped;
    },
    [candles, coordinates, magnet, candleAligned, priceScaleWidth],
  );
  const redraw = useCallback(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect(),
      ratio = devicePixelRatio || 1;
    if (
      canvas.width !== rect.width * ratio ||
      canvas.height !== rect.height * ratio
    ) {
      canvas.width = rect.width * ratio;
      canvas.height = rect.height * ratio;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, rect.width, rect.height);
    ctx.save();
    ctx.beginPath();
    ctx.rect(0, 0, Math.max(0, rect.width - priceScaleWidth), Math.max(0, rect.height - 30));
    ctx.clip();
    for (const drawing of [
      ...referenceDrawings,
      ...drawings,
      ...(draftRef.current && !drawings.some((item) => item.id === draftRef.current?.id)
        ? [ownerSignalFibonacciDraft(draftRef.current, chronologicalOwnerFibonacci)]
        : []),
    ]) {
      if (drawing.hidden) continue;
      const points = drawing.anchors
        .map(pointOf)
        .filter((p): p is Point => p !== null);
      if (!points.length) continue;
      const isReference = referenceDrawings.includes(drawing);
      const dashedReference = isReference && drawing.referenceStroke !== "solid";
      if (dashedReference) ctx.setLineDash([6, 4]);
      ctx.strokeStyle = drawing.style.color;
      ctx.fillStyle = drawing.style.color;
      ctx.lineWidth = drawing.style.lineWidth;
      ctx.beginPath();
      const [a, b = a] = points;
      if (drawing.type === "horizontal") {
        appendBoundaryPath(ctx, { x: 0, y: a.y }, { x: rect.width, y: a.y });
      } else if (drawing.type === "horizontal-ray") {
        appendBoundaryPath(ctx, a, { x: rect.width, y: a.y });
      } else if (drawing.type === "vertical") {
        appendBoundaryPath(ctx, { x: a.x, y: 0 }, { x: a.x, y: rect.height });
      } else if (drawing.type === "ray") {
        appendBoundaryPath(ctx, a, b, rect);
      } else if (drawing.type === "rectangle") {
        ctx.rect(a.x, a.y, b.x - a.x, b.y - a.y);
      } else if (drawing.type === "fibonacci" && drawing.anchors.length === 1) {
        ctx.moveTo(a.x - 6, a.y);
        ctx.lineTo(a.x + 6, a.y);
      } else if (drawing.type === "fibonacci") {
        const firstPrice = drawing.anchors[0].price;
        const secondPrice = drawing.anchors[1]?.price ?? firstPrice;
        const extendReference = isReference && drawing.referenceExtendRight === true;
        const left = extendReference ? Math.max(0, Math.min(a.x, b.x)) : Math.min(a.x, b.x);
        const right = extendReference ? rect.width : Math.max(a.x, b.x);
        const width = Math.max(0, right - left);
        for (const [index, band] of fibonacciBands(firstPrice, secondPrice).entries()) {
          const fromY = coordinates.priceToY(band.from.price);
          const toY = coordinates.priceToY(band.to.price);
          if (fromY === null || toY === null) continue;
          ctx.fillStyle = FIBONACCI_BAND_COLORS[index % FIBONACCI_BAND_COLORS.length];
          ctx.fillRect(left, Math.min(fromY, toY), width, Math.abs(toY - fromY));
        }
        ctx.fillStyle = drawing.style.color;
        ctx.font = "600 10px Inter, ui-sans-serif, sans-serif";
        for (const item of fibonacciPrices(
          firstPrice,
          secondPrice,
        )) {
          const y = coordinates.priceToY(item.price);
          if (y === null) continue;
          ctx.moveTo(left, y);
          ctx.lineTo(left + width, y);
          ctx.fillText(
            fibonacciLabel(item.level, item.price, priceFormatter),
            left + 4,
            y - 3,
          );
        }
      } else {
        appendBoundaryPath(ctx, a, b);
      }
      ctx.stroke();
      if (drawing.type === "ruler" && drawing.anchors[1]) {
        const [origin, destination] = drawing.anchors;
        const m = rulerMeasurement(origin, destination);
        const sign = m.priceDelta >= 0 ? "+" : "";
        ctx.fillText(
          `${sign}${m.percentDelta.toFixed(2)}% · ${sign}${m.priceDelta.toFixed(4)} · ${m.bars} bars · ${fmtDuration(m.elapsedSeconds)}`,
          b.x + 6,
          b.y - 8,
        );
      }
      if (dashedReference) ctx.setLineDash([]);
      if (!isReference && drawing.id === selectedId) {
        for (const p of points) {
          ctx.beginPath();
          ctx.arc(p.x, p.y, 5, 0, Math.PI * 2);
          ctx.fill();
          ctx.strokeStyle = "#10151b";
          ctx.stroke();
        }
      }
    }
    const guidePoint = guideAnchorRef.current
      ? pointOf(guideAnchorRef.current)
      : null;
    if (guidePoint) {
      ctx.save();
      ctx.strokeStyle = "rgb(216 224 231 / 75%)";
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(0, guidePoint.y);
      ctx.lineTo(rect.width, guidePoint.y);
      ctx.stroke();
      ctx.restore();
    }
    ctx.restore();
  }, [drawings, referenceDrawings, pointOf, selectedId, coordinates, priceFormatter, priceScaleWidth, chronologicalOwnerFibonacci]);
  useEffect(() => {
    redraw();
    const id = requestAnimationFrame(redraw);
    return () => cancelAnimationFrame(id);
  }, [redraw]);
  useEffect(() => {
    if (draftRef.current && selectedId !== draftRef.current.id) {
      draftRef.current = null;
      fibonacciAnchorActiveRef.current = false;
      rulerAnchorActiveRef.current = false;
      guideAnchorRef.current = null;
      redraw();
    }
  }, [redraw, selectedId]);
  useEffect(() => {
    if (
      (draftRef.current?.type === "fibonacci" || draftRef.current?.type === "ruler") &&
      draftRef.current.anchors.length === 1 &&
      tool !== draftRef.current.type
    ) {
      draftRef.current = null;
      fibonacciAnchorActiveRef.current = false;
      rulerAnchorActiveRef.current = false;
      guideAnchorRef.current = null;
      onSelect(null);
      redraw();
    }
  }, [onSelect, redraw, tool]);
  const hit = (point: Point, bounds: { width: number; height: number }) => {
    if (point.x >= bounds.width - priceScaleWidth || point.y >= bounds.height - 30) return null;
    bounds = { width: Math.max(0, bounds.width - priceScaleWidth), height: bounds.height - 30 };
    for (let i = drawings.length - 1; i >= 0; i--) {
      const d = drawings[i];
      if (d.hidden) continue;
      const anchorPoints = d.anchors.map(pointOf);
      for (let a = 0; a < anchorPoints.length; a++) {
        const candidate = anchorPoints[a];
        if (candidate && pointDistance(point, candidate) <= HIT_RADIUS)
          return { id: d.id, anchor: a };
      }
      const pts = anchorPoints.filter((p): p is Point => p !== null);
      if (d.type === "fibonacci" && pts.length === 2) {
        const levels = fibonacciPrices(
          d.anchors[0].price,
          d.anchors[1].price,
        ).map((item) => ({ ...item, y: coordinates.priceToY(item.price) }));
        const levelYs = levels
          .map((item) => item.y)
          .filter((y): y is number => y !== null);
        const visualLeft = Math.min(pts[0].x, pts[1].x);
        const visualRight = Math.max(pts[0].x, pts[1].x);
        if (
          levelYs.length > 0 &&
          point.x >= visualLeft - HIT_RADIUS &&
          point.x <= visualRight + HIT_RADIUS &&
          point.y >= Math.min(...levelYs) - HIT_RADIUS &&
          point.y <= Math.max(...levelYs) + HIT_RADIUS
        )
          return { id: d.id, anchor: null };
        for (const level of levels) {
          if (level.y === null) continue;
          const labelWidth = fibonacciLabel(
            level.level,
            level.price,
            priceFormatter,
          ).length * 6;
          if (
            point.x >= visualLeft - HIT_RADIUS &&
            point.x <= visualLeft + 4 + labelWidth + HIT_RADIUS &&
            Math.abs(point.y - level.y) <= HIT_RADIUS
          )
            return { id: d.id, anchor: null };
        }
      }
      if (pts.length === 1) {
        if (
          (d.type === "horizontal" &&
            Math.abs(point.y - pts[0].y) < HIT_RADIUS) ||
          (d.type === "horizontal-ray" &&
            point.x >= pts[0].x - HIT_RADIUS &&
            point.x <= bounds.width + HIT_RADIUS &&
            Math.abs(point.y - pts[0].y) < HIT_RADIUS) ||
          (d.type === "vertical" && Math.abs(point.x - pts[0].x) < HIT_RADIUS)
        )
          return { id: d.id, anchor: null };
      } else if (
        segmentDistance(
          point,
          pts[0],
          d.type === "ray" ? rayEndPoint(pts[0], pts[1], bounds) : pts[1],
        ) < HIT_RADIUS
      )
        return { id: d.id, anchor: null };
    }
    return null;
  };
  const withDrawing = (drawing: DrawingObject) =>
    drawings.some((item) => item.id === drawing.id)
      ? drawings.map((item) => item.id === drawing.id ? drawing : item)
      : [...drawings, drawing];
  const onPointerDown = (event: React.PointerEvent<HTMLCanvasElement>) => {
    if (event.pointerType === "touch" && event.isPrimary === false) return;
    const rect = event.currentTarget.getBoundingClientRect();
    let anchor = anchorOf(event);
    if (!anchor && candleAligned && tool === "select" && !draftRef.current) {
      const found = hit({ x: event.clientX - rect.left, y: event.clientY - rect.top }, rect);
      const existing = found && drawings.find((drawing) => drawing.id === found.id);
      if (found && found.anchor !== null && existing && existing.type === "ray" && !existing.locked &&
          existing.anchors[found.anchor].logical > candles.length - 1) {
        anchor = anchorOf(event, true);
      }
    }
    if (!anchor) return;
    if (
      draftRef.current?.type === "fibonacci" &&
      draftRef.current.anchors.length === 1
    ) {
      draftRef.current = {
        ...draftRef.current,
        anchors: [anchor, draftRef.current.anchors[0]],
      };
      fibonacciAnchorActiveRef.current = true;
      guideAnchorRef.current = anchor;
      onDrawingGesture();
      event.currentTarget.setPointerCapture(event.pointerId);
      redraw();
      return;
    }
    if (draftRef.current?.type === "ruler" && draftRef.current.anchors.length === 1) {
      draftRef.current = {
        ...draftRef.current,
        anchors: [draftRef.current.anchors[0], anchor],
      };
      rulerAnchorActiveRef.current = true;
      guideAnchorRef.current = anchor;
      onDrawingGesture();
      event.currentTarget.setPointerCapture(event.pointerId);
      redraw();
      return;
    }
    if (draftRef.current) {
      draftRef.current = {
        ...draftRef.current,
        anchors: [draftRef.current.anchors[0], anchor],
      };
      onCommit(withDrawing(draftRef.current));
      onSelect(draftRef.current.id);
      draftRef.current = null;
      onDrawingComplete();
      redraw();
      return;
    }
    if (tool === "select") {
      const found = hit(
        { x: event.clientX - rect.left, y: event.clientY - rect.top },
        rect,
      );
      const selected = selectedId
        ? drawings.find((drawing) => drawing.id === selectedId)
        : null;
      if (!found && selected?.type === "ruler" && !selected.locked) {
        onCommit(drawings.map((drawing) =>
          drawing.id === selected.id ? { ...drawing, locked: true } : drawing,
        ));
        fixedRulerIdRef.current = selected.id;
        onSelect(null);
        return;
      }
      if (!found && fixedRulerIdRef.current) {
        const fixedId = fixedRulerIdRef.current;
        onCommit(drawings.filter((drawing) => drawing.id !== fixedId));
        fixedRulerIdRef.current = null;
        onSelect(null);
        return;
      }
      onSelect(found?.id ?? null);
      if (found) {
        const original = drawings.find((d) => d.id === found.id);
        if (original?.type === "fibonacci" && selectedId !== found.id) return;
        if (original?.type === "ruler" && original.locked) {
          fixedRulerIdRef.current = original.id;
          onDrawingGesture();
          dragRef.current = {
            id: original.id,
            anchor: null,
            start: anchor,
            original,
          };
          event.currentTarget.setPointerCapture(event.pointerId);
          onSelect(null);
          return;
        }
        onDrawingGesture();
        if (original && !original.locked) {
          dragRef.current = {
            id: found.id,
            anchor: found.anchor,
            start: anchor,
            original,
          };
          event.currentTarget.setPointerCapture(event.pointerId);
          if (
            (original.type === "fibonacci" || original.type === "ruler") &&
            found.anchor !== null
          ) {
            guideAnchorRef.current = original.anchors[found.anchor];
          }
        }
      }
      return;
    }
    if (tool === "crosshair") return;
    const type = tool;
    const single = ["horizontal", "horizontal-ray", "vertical"].includes(type);
    const draft = {
      id: `drawing-${Date.now()}`,
      type,
      anchors: [anchor],
      style: { ...DEFAULT_DRAWING_STYLE },
      locked: false,
      hidden: false,
    } as DrawingObject;
    if (type === "fibonacci") {
      draftRef.current = draft;
      fibonacciAnchorActiveRef.current = true;
      guideAnchorRef.current = anchor;
      onSelect(draft.id);
      onDrawingGesture();
      event.currentTarget.setPointerCapture(event.pointerId);
      redraw();
      return;
    }
    if (type === "ruler") {
      draftRef.current = draft;
      rulerAnchorActiveRef.current = true;
      guideAnchorRef.current = anchor;
      onSelect(draft.id);
      onDrawingGesture();
      event.currentTarget.setPointerCapture(event.pointerId);
      redraw();
      return;
    }
    if (single) {
      onCommit([...drawings, draft]);
      onSelect(draft.id);
      onDrawingComplete();
    } else {
      draft.anchors.push(anchor);
      draftRef.current = draft;
      onCommit(withDrawing(draft));
      onSelect(draft.id);
      onDrawingGesture();
      event.currentTarget.setPointerCapture(event.pointerId);
      redraw();
    }
  };
  const onPointerMove = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const activeDrag = dragRef.current;
    const recoverExistingAnchor = !!activeDrag && activeDrag.original.type === "ray" &&
      activeDrag.anchor !== null &&
      activeDrag.original.anchors[activeDrag.anchor].logical > candles.length - 1;
    const anchor = anchorOf(event, recoverExistingAnchor);
    if (!anchor) return;
    if (
      draftRef.current?.type === "fibonacci" &&
      fibonacciAnchorActiveRef.current
    ) {
      draftRef.current = {
        ...draftRef.current,
        anchors: draftRef.current.anchors.length === 1
          ? [anchor]
          : [anchor, draftRef.current.anchors[1]],
      };
      guideAnchorRef.current = anchor;
      redraw();
      return;
    }
    if (draftRef.current?.type === "ruler" && rulerAnchorActiveRef.current) {
      draftRef.current = {
        ...draftRef.current,
        anchors: draftRef.current.anchors.length === 1
          ? [anchor]
          : [draftRef.current.anchors[0], anchor],
      };
      guideAnchorRef.current = anchor;
      redraw();
      return;
    }
    if (draftRef.current) {
      draftRef.current = {
        ...draftRef.current,
        anchors: [draftRef.current.anchors[0], anchor],
      };
      onCommit(withDrawing(draftRef.current));
      redraw();
      return;
    }
    const drag = dragRef.current;
    if (!drag) return;
    const next = drawings.map((d) => {
      if (d.id !== drag.id) return d;
      if (drag.anchor !== null)
        return {
          ...drag.original,
          anchors: drag.original.anchors.map((a, i) =>
            i === drag.anchor ? anchor : a,
          ),
        };
      return {
        ...drag.original,
        anchors: drag.original.anchors.map((a) => ({
          logical: a.logical + anchor.logical - drag.start.logical,
          price: a.price + anchor.price - drag.start.price,
        })),
      };
    });
    onCommit(next);
    if (
      (drag.original.type === "fibonacci" || drag.original.type === "ruler") &&
      drag.anchor !== null
    ) {
      guideAnchorRef.current = anchor;
      redraw();
    }
  };
  const finish = () => {
    if (
      (draftRef.current?.type === "fibonacci" || draftRef.current?.type === "ruler") &&
      draftRef.current.anchors.length === 2
    ) {
      const completed = ownerSignalFibonacciDraft(draftRef.current, chronologicalOwnerFibonacci);
      onCommit([...drawings, completed]);
      onSelect(completed.id);
      draftRef.current = null;
      fixedRulerIdRef.current = null;
      onDrawingComplete();
    }
    fibonacciAnchorActiveRef.current = false;
    rulerAnchorActiveRef.current = false;
    dragRef.current = null;
    guideAnchorRef.current = null;
    redraw();
  };
  const cancel = () => {
    if (
      (draftRef.current?.type === "fibonacci" || draftRef.current?.type === "ruler") &&
      draftRef.current.anchors.length === 2
    ) {
      draftRef.current = {
        ...draftRef.current,
        anchors: [draftRef.current.type === "fibonacci"
          ? draftRef.current.anchors[1]
          : draftRef.current.anchors[0]],
      };
    }
    fibonacciAnchorActiveRef.current = false;
    rulerAnchorActiveRef.current = false;
    dragRef.current = null;
    guideAnchorRef.current = null;
    redraw();
  };
  return (
    <canvas
      ref={canvasRef}
      className={`drawing-overlay tool-${tool}`}
      aria-label="Drawing layer"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={finish}
      onPointerCancel={cancel}
    />
  );
}
