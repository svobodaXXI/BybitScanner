/** Native immutable Scanner boundary kinds (signal_geometry_snapshot.py V1).
 * Display-only shape validation. Identity, timestamps, prices and source
 * integrity remain the responsibility of each existing evidence consumer.
 */
const ANCHOR_COUNTS = {
  ray: 2, segment: 2, horizontal: 1, "horizontal-ray": 1, fibonacci: 2,
} as const;

export function nativeBoundaryAnchorCount(kind: unknown): number | undefined {
  return typeof kind === "string" && Object.hasOwn(ANCHOR_COUNTS, kind)
    ? ANCHOR_COUNTS[kind as keyof typeof ANCHOR_COUNTS] : undefined;
}
