# CR-NATIVE-ENTRY-MONITORING-001

Owner authorized 2026-12-26.

Extend CR-NATIVE-WINDOW-TELEMETRY-001 with bounded aggregate history of existing native stage/refusal events and a read-only diagnostic API. Reuse Prometheus Python client counter semantics and compatible upstream implementation/tests where appropriate; verify dependency compatibility and retain applicable license notices before copying code.

Preserve existing diagnostic event semantics. Bound history and label cardinality; no per-candidate metric labels. No extra exchange subscriptions, REST requests to exchange, trading database writes, or changes to Admission, risk, STOP/TAKE, trading decisions or authority. Diagnostics must not affect entry decisions.

Acceptance: focused tests for counter accuracy, history bounds, concurrent snapshots, diagnostic isolation and observer regression; harness verification. No merge or runtime deployment/restart authorized.

Owner extension authorized 2026-12-26: read-only detection of persistent native ENTRY refusal/stage reasons from the existing bounded interval snapshots. A reason is persistent only after three consecutive, contiguous completed intervals with at least three events in each; gaps and empty intervals reset the streak. Return bounded aggregates and no candidate identifiers. Detection is derived on request, never used for trading authority or decisions. Acceptance adds focused persistence, gap/reset, sparse-event and API regression tests. No merge or runtime mutation.

Owner extension authorized 2026-12-26: send bounded Telegram notices for newly observed persistent ENTRY refusal reasons through the existing single Telegram monitoring listener and canonical send path. Poll only the local read-only monitoring API; no second getUpdates consumer, no direct Telegram fallback or extra exchange traffic. Suppress startup backlog and repeated notices for the same uninterrupted reason; re-arm only after disappearance. Do not retry ambiguous sends. Keep notification failures isolated from Scanner/Robot. Tests cover new reason, deduplication, re-arm, malformed/unavailable API, and delivery isolation. No merge or runtime mutation.
