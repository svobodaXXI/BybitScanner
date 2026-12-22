# CR-NATIVE-WINDOW-TELEMETRY-001

Owner authorized 2026-12-22.

Objective: distinguish sparse exchange activity from local tape delivery
and subscription warm-up failures.

Delta: sample at most 16 native window refusals per existing minute
diagnostic interval, recording symbol, reason, decision time, generation,
lease start, ACK timestamps, print count and first/last trade timestamps.

Invariants: no additional REST, database access, trading authority,
window selection, Admission, risk, STOP/TAKE or rotation changes.

Acceptance: bounded samples, empty-tape handling, diagnostic isolation,
focused observer regression tests and harness verification.

No merge or runtime deployment authorized by this CR.
