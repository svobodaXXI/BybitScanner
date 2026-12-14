import type { Candle } from "../contracts/marketData";
import type { DrawingObject } from "../chart/drawingModel";
import { compareRayCorrection, type RayDelta } from "./rayCorrectionComparison";

/**
 * Draft-only conversion. Use the *frozen* signal candle window, never live market
 * candles. No trading API calls, side effects, persistence or silent index clamping.
 */
export type TimestampAnchor = { bar_open_time_ms: number; price: number };
export type TimestampDrawing = {
  id: string;
  type: DrawingObject["type"];
  anchors: TimestampAnchor[];
};

/** Owner review annotations only; not Scanner recognition or Robot admission. */
export const EDITOR_REVIEW_PATTERNS = [
  { value: "Rising Wedge", label: "Восходящий клин" },
  { value: "Falling Wedge", label: "Нисходящий клин" },
  { value: "Wedge", label: "Клин" },
  { value: "Ikigai Box", label: "Коробка" },
  { value: "Triangle", label: "Треугольник" },
  { value: "Broadening", label: "Рупор" },
  { value: "Head and Shoulders", label: "Голова и плечи" },
  { value: "G-Shaped", label: "Г-образный паттерн" },
] as const;

export function isEditorReviewPattern(value: unknown): value is typeof EDITOR_REVIEW_PATTERNS[number]["value"] {
  return typeof value === "string" && EDITOR_REVIEW_PATTERNS.some((item) => item.value === value);
}

export type GeometryReviewDraft = {
  schema_version: 1;
  signal_id: string;
  snapshot_revision: string;
  bars_sha256: string;
  label: "CONFIRMED" | "GEOMETRY_CORRECTED" | "PATTERN_CORRECTED" | "FALSE_POSITIVE" | "UNCERTAIN";
  /** Optional human correction; Scanner's original type remains immutable. */
  corrected_pattern?: typeof EDITOR_REVIEW_PATTERNS[number]["value"];
  corrected_boundaries: TimestampDrawing[];
  context_as_of_ms?: number;
  context_bars_sha256?: string;
};

/** Confirm the exact append-only review returned by the server, not only its
 * signal identity and label. The store canonicalizes UI id/type into
 * boundary_id/kind and may reorder boundaries; do not trust an altered price.
 */
export function matchesStoredGeometryReview(
  submitted: GeometryReviewDraft & { note: string; idempotency_key: string },
  stored: unknown,
): boolean {
  const isRecord = (value: unknown): value is Record<string, unknown> =>
    value !== null && typeof value === "object" && !Array.isArray(value);
  if (!isRecord(stored)) return false;
  const savedBoundaries = stored.corrected_boundaries;
  if (stored.schema_version !== submitted.schema_version ||
      stored.signal_id !== submitted.signal_id ||
      stored.snapshot_revision !== submitted.snapshot_revision ||
      stored.bars_sha256 !== submitted.bars_sha256 ||
      stored.context_as_of_ms !== submitted.context_as_of_ms ||
      stored.context_bars_sha256 !== submitted.context_bars_sha256 ||
      stored.label !== submitted.label ||
      stored.corrected_pattern !== submitted.corrected_pattern ||
      stored.note !== submitted.note ||
      stored.idempotency_key !== submitted.idempotency_key ||
      !Array.isArray(savedBoundaries) ||
      savedBoundaries.length !== submitted.corrected_boundaries.length) return false;
  return submitted.corrected_boundaries.every((original) => {
    const matching = savedBoundaries.filter((item: unknown) =>
      isRecord(item) && item.boundary_id === original.id);
    if (matching.length !== 1) return false;
    const entry = matching[0] as Record<string, unknown>;
    const savedAnchors = entry.anchors;
    if (entry.kind !== original.type || !Array.isArray(savedAnchors) ||
        savedAnchors.length !== original.anchors.length) return false;
    return original.anchors.every((anchor, i) => {
      const saved = savedAnchors[i];
      return isRecord(saved) && saved.bar_open_time_ms === anchor.bar_open_time_ms &&
        saved.price === anchor.price;
    });
  });
}

function candleTimes(candles: readonly Candle[]): number[] {
  if (!candles.length) throw new Error("Frozen candle window is empty");
  const times = candles.map((candle) => Date.parse(candle.time));
  if (times.some((time) => !Number.isSafeInteger(time) || time < 0))
    throw new Error("Invalid candle timestamp");
  if (times.some((time, index) => index > 0 && time <= times[index - 1]))
    throw new Error("Candle timestamps must be strictly increasing");
  return times;
}

export function serializeReviewDrawings(
  drawings: readonly DrawingObject[],
  frozenCandles: readonly Candle[],
): TimestampDrawing[] {
  const times = candleTimes(frozenCandles);
  const ids = new Set<string>();
  return drawings.map((drawing) => {
    if (!drawing.id || ids.has(drawing.id)) throw new Error("Duplicate/empty drawing ID");
    ids.add(drawing.id);
    if (drawing.anchors.length !== (["horizontal", "horizontal-ray", "vertical"].includes(drawing.type) ? 1 : 2))
      throw new Error("Incomplete drawing geometry");
    return {
      id: drawing.id,
      type: drawing.type,
      anchors: drawing.anchors.map(({ logical, price }) => {
        if (!Number.isInteger(logical) || logical < 0 || logical >= times.length)
          throw new Error("Drawing anchor does not map to a frozen candle");
        if (!Number.isFinite(price) || price <= 0)
          throw new Error("Drawing anchor price is invalid");
        return { bar_open_time_ms: times[logical], price };
      }),
    };
  });
}

export function buildGeometryReviewDraft(input: {
  signalId: string;
  snapshotRevision: string;
  barsSha256: string;
  label: GeometryReviewDraft["label"];
  correctedPattern?: GeometryReviewDraft["corrected_pattern"];
  drawings: readonly DrawingObject[];
  frozenCandles: readonly Candle[];
  contextAsOfMs?: number | null;
  contextBarsSha256?: string | null;
}): GeometryReviewDraft {
  if (!input.signalId.trim() || !input.snapshotRevision.trim() || !/^[0-9a-f]{64}$/i.test(input.barsSha256))
    throw new Error("Immutable signal provenance is missing");
  if (!["CONFIRMED", "GEOMETRY_CORRECTED", "PATTERN_CORRECTED", "FALSE_POSITIVE", "UNCERTAIN"].includes(input.label))
    throw new Error("Invalid review label");
  if (input.correctedPattern !== undefined && !isEditorReviewPattern(input.correctedPattern))
    throw new Error("Неподдерживаемый правильный паттерн");
  if ((input.label === "PATTERN_CORRECTED") !== (input.correctedPattern !== undefined) &&
      input.label !== "GEOMETRY_CORRECTED")
    throw new Error("Паттерн не соответствует виду исправления");
  const corrected_boundaries = input.label === "GEOMETRY_CORRECTED"
    ? serializeReviewDrawings(input.drawings, input.frozenCandles)
    : [];
  if (input.label === "GEOMETRY_CORRECTED" && !corrected_boundaries.length)
    throw new Error("Corrected geometry is empty");
  if ((input.contextAsOfMs == null) !== (input.contextBarsSha256 == null))
    throw new Error("Неполный контекст поздних свечей");
  if (input.contextAsOfMs != null &&
      (!Number.isSafeInteger(input.contextAsOfMs) ||
       !/^[0-9a-f]{64}$/i.test(input.contextBarsSha256 ?? "")))
    throw new Error("Неверный контекст поздних свечей");
  return {
    ...(input.contextAsOfMs != null ? {
      context_as_of_ms: input.contextAsOfMs,
      context_bars_sha256: input.contextBarsSha256!,
    } : {}),
    schema_version: 1,
    signal_id: input.signalId,
    snapshot_revision: input.snapshotRevision,
    bars_sha256: input.barsSha256,
    label: input.label,
    ...(input.correctedPattern !== undefined ? { corrected_pattern: input.correctedPattern } : {}),
    corrected_boundaries,
  };
}

/** A cached *unsaved* review is optional. Accept it only if every original
 * frozen source boundary has exactly one valid editable copy. Old drawings
 * and corrupt browser storage must never replace Scanner source geometry.
 */
export function isValidCachedEditorDraft(
  value: unknown,
  referenceDrawings: readonly DrawingObject[],
  frozenCandles: readonly Candle[],
): value is DrawingObject[] {
  if (!Array.isArray(value) || value.length !== referenceDrawings.length ||
      !referenceDrawings.length) return false;
  try {
    const normalized = referenceDrawings.map((original) => {
      const matches = value.filter((item: unknown) =>
        item !== null && typeof item === "object" &&
        (item as DrawingObject).id === `editable:${original.id}`);
      if (matches.length !== 1) throw new Error("Editable identity mismatch");
      const drawing = matches[0] as DrawingObject;
      if (drawing.type !== original.type || drawing.locked !== false ||
          drawing.hidden !== false || typeof drawing.style?.color !== "string" ||
          !Number.isFinite(drawing.style.lineWidth) || drawing.style.lineWidth <= 0)
        throw new Error("Invalid editable line");
      return { ...drawing, id: original.id };
    });
    const serialized = serializeReviewDrawings(normalized, frozenCandles);
    return serialized.every((line) =>
      line.anchors.every((anchor, i) =>
        i === 0 || line.anchors[i - 1].bar_open_time_ms < anchor.bar_open_time_ms));
  } catch {
    return false;
  }
}

/** Recover legacy local drafts without interpreting unrelated drawings as source lines.
 * Only references explicitly derived from the verified one-anchor level may be
 * upgraded. If no later real candle exists, retain the old cache untouched.
 */
export function recoverCachedEditorDraft(
  value: unknown,
  references: readonly DrawingObject[],
  candles: readonly Candle[],
): DrawingObject[] | null {
  if (isValidCachedEditorDraft(value, references, candles)) return value;
  if (!Array.isArray(value)) return null;
  const legacy = references.map((reference) => reference.reviewOnlySecondAnchor &&
      value.some((line) => line?.id === `editable:${reference.id}` && line.type === "horizontal-ray")
    ? { ...reference, type: "horizontal-ray" as const, anchors: [reference.anchors[0]] }
    : reference);
  if (!isValidCachedEditorDraft(value, legacy, candles)) return null;
  const migrated = value.map((line) => {
    const reference = references.find((item) => line.id === `editable:${item.id}`);
    if (!reference?.reviewOnlySecondAnchor || line.type !== "horizontal-ray") return line;
    const first = line.anchors[0];
    const end = reference.anchors[1].logical > first.logical
      ? reference.anchors[1].logical : candles.length - 1;
    return { ...line, type: "ray" as const, anchors: [first, { logical: end, price: first.price }] };
  });
  return isValidCachedEditorDraft(migrated, references, candles) ? migrated : null;
}

/** Present save errors in Russian without altering the underlying guard codes. */
export function geometryReviewErrorMessage(error: unknown): string {
  const messages: Record<string, string> = {
    "Frozen candle window is empty": "Нет исходных свечей",
    "Invalid candle timestamp": "Неверное время свечи",
    "Candle timestamps must be strictly increasing": "Нарушен порядок свечей",
    "Duplicate/empty drawing ID": "Повторяющийся или отсутствующий идентификатор линии",
    "Incomplete drawing geometry": "Неполная геометрия линии",
    "Drawing anchor does not map to a frozen candle": "Опорная точка не соответствует исходной свече",
    "Drawing anchor price is invalid": "Некорректная цена опорной точки",
    "Immutable signal provenance is missing": "Не подтверждён исходный сигнал",
    "Invalid review label": "Некорректный вид исправления",
    "Corrected geometry is empty": "Исправленная геометрия отсутствует",
    "Frozen source geometry is unavailable": "Исходная геометрия недоступна",
    "Duplicated Scanner lines": "Повторяющиеся линии Сканера",
    "Original editable line is missing or changed type": "Исходная редактируемая линия удалена или изменён её тип",
    "Unexpected extra drawings in the correction": "В исправлении есть лишние линии",
    "No geometry changes to submit": "Геометрия не изменилась",
    "boundary_topology_changed": "Тип линии или количество опорных точек не соответствует исходной геометрии",
    "unchanged_corrected_geometry": "Геометрия не изменилась",
    "unexpected_boundary_identity": "Линия не соответствует исходному сигналу",
    "anchor_not_in_frozen_window": "Опорная точка вне допустимого диапазона свечей или нарушен порядок точек",
    "invalid_anchor_price": "Некорректная цена опорной точки",
    "source_snapshot_revision_conflict": "Исходный сигнал изменился. Откройте его заново",
    "geometry_feedback_unavailable": "Сохранение исправлений недоступно",
    "Failed to fetch": "Нет связи с сервером",
    "NetworkError when attempting to fetch resource.": "Нет связи с сервером",
  };
  if (!(error instanceof Error)) return "Неизвестная ошибка";
  const suffix = "; запись не подтверждена, повторите сохранение";
  const uncertain = error.message.endsWith(suffix);
  const reason = uncertain ? error.message.slice(0, -suffix.length) : error.message;
  const translated = messages[reason] ??
    (/^[А-Яа-яЁё]/.test(reason) && !/[a-zA-Z]/.test(reason) ? reason : "Сохранение не выполнено");
  return translated + (uncertain ? suffix : "");
}

/** Only the owner's editable copies of the frozen Scanner lines may be submitted.
 * Other saved/manual drawings must never silently become detector training data.
 */
export function buildEditorGeometryReview(input: {
  signalId: string;
  snapshotRevision: string;
  barsSha256: string;
  label: GeometryReviewDraft["label"] | "AUTO";
  lastSavedReviewLabel?: GeometryReviewDraft["label"];
  correctedPattern?: GeometryReviewDraft["corrected_pattern"];
  referenceDrawings: readonly DrawingObject[];
  editableDrawings: readonly DrawingObject[];
  frozenCandles: readonly Candle[];
  contextAsOfMs?: number | null;
  contextBarsSha256?: string | null;
}): GeometryReviewDraft {
  if (!input.referenceDrawings.length)
    throw new Error("Frozen source geometry is unavailable");
  const sourceIds = new Set(input.referenceDrawings.map((drawing) => drawing.id));
  if (sourceIds.size !== input.referenceDrawings.length)
    throw new Error("Duplicated Scanner lines");
  const normalized = input.referenceDrawings.map((reference) => {
    const id = `editable:${reference.id}`;
    const matching = input.editableDrawings.filter((drawing) => drawing.id === id);
    if (matching.length !== 1 || matching[0].type !== reference.type)
      throw new Error("Original editable line is missing or changed type");
    return { ...matching[0], id: reference.id };
  });
  if (input.editableDrawings.length !== normalized.length)
    throw new Error("Unexpected extra drawings in the correction");
  let label = input.label;
  if (label === "AUTO" || label === "GEOMETRY_CORRECTED" || label === "CONFIRMED" ||
      label === "PATTERN_CORRECTED") {
    // A confirmed original must match the owner's visible editable geometry.
    // Otherwise the review would silently discard the correction and poison
    // the source-positive examples used for offline detector evaluation.
    const original = serializeReviewDrawings(input.referenceDrawings, input.frozenCandles);
    const owner = serializeReviewDrawings(normalized, input.frozenCandles);
    const unchanged = original.every((line, i) => {
      const edited = owner[i];
      if (JSON.stringify(line) === JSON.stringify(edited)) return true;
      if (!input.referenceDrawings[i].reviewOnlySecondAnchor ||
          line.type !== "ray" || edited.type !== "ray") return false;
      const [first, second] = edited.anchors;
      return first.bar_open_time_ms === line.anchors[0].bar_open_time_ms &&
        first.price === line.anchors[0].price && second.price === first.price &&
        second.bar_open_time_ms > first.bar_open_time_ms;
    });
    // Resolve the save button's label from the same semantic comparison as
    // the explicit-label guard. Never turn a virtual handle slide into an edit.
    if (label === "AUTO") {
      label = !unchanged ? "GEOMETRY_CORRECTED"
        : input.correctedPattern !== undefined ? "PATTERN_CORRECTED"
          : input.lastSavedReviewLabel === "FALSE_POSITIVE" || input.lastSavedReviewLabel === "UNCERTAIN"
            ? input.lastSavedReviewLabel : "CONFIRMED";
    }
    if (label === "GEOMETRY_CORRECTED" && unchanged)
      throw new Error("No geometry changes to submit");
    if ((label === "CONFIRMED" || label === "PATTERN_CORRECTED") && !unchanged)
      throw new Error("Линии изменены: передайте исправление геометрии");
  }
  return buildGeometryReviewDraft({ ...input, label, drawings: normalized });
}


/** Read-only comparison of a frozen Scanner ray with its editable copy.
 * This intentionally reuses the strict UTC-anchor comparator and is never a
 * training or persistence action. Malformed/extra review drawings fail closed.
 */
export function compareEditorRayChanges(input: {
  referenceDrawings: readonly DrawingObject[];
  editableDrawings: readonly DrawingObject[];
  frozenCandles: readonly Candle[];
}): RayDelta[] {
  const originals = input.referenceDrawings;
  if (!originals.length || originals.length !== input.editableDrawings.length)
    throw new Error("Incomplete editable reference pair");
  const source = serializeReviewDrawings(originals, input.frozenCandles);
  const result = source.map((line) => {
    const matches = input.editableDrawings.filter((item) =>
      item.id === `editable:${line.id}` && item.type === line.type);
    if (matches.length !== 1) throw new Error("Editable ray identity mismatch");
    const [corrected] = serializeReviewDrawings(
      [{ ...matches[0], id: line.id }], input.frozenCandles);
    return compareRayCorrection(line, corrected);
  });
  if (new Set(originals.map((line) => line.id)).size !== originals.length)
    throw new Error("Duplicate source ray identity");
  return result;
}
