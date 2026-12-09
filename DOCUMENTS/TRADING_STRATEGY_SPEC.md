# BybitScanner — Trading Strategy Living Specification

Version:

1.9

Date:

2026-09-07

Document Type:

TRADING_STRATEGY_SPECIFICATION

Status:

ACTIVE / RESEARCH-ONLY

# DOCUMENT_METADATA

document_id:

BS-DOC-TRADING-STRATEGY-001

purpose:

Repository-authoritative living specification for the trading system intended for BybitScanner research and a
future AUTOPILOT robot.

machine_readable:

true

parser_version:

1.0

status:

ACTIVE_RESEARCH_ONLY

implementation_authorization:

NONE

owners:

* Trading Strategy / Research;
* future AUTOPILOT policy layer.

authoritative_references:

* `DOCUMENTS/PROJECT_CONTRACTS.md`;
* `DOCUMENTS/ARCHITECTURE.md`;
* `DOCUMENTS/CHANGE_REQUESTS/CR-TRADING-INTELLIGENCE-001.md`;
* `DOCUMENTS/CHANGE_REQUESTS/CR-TRADING-WORKSPACE-001.md`;
* `DOCUMENTS/TRADING_WORKSPACE_MASTER_ROADMAP.md`;
* current Scanner, Geometry, Wedge, Confirmation, Signal and Terminal code for verified implemented baselines.

---

# 1. PURPOSE AND AUTHORITY

The terminal objective is a trading system that demonstrates profitability with acceptable risk after realistic
costs. That objective is not yet an achieved property. This document specifies what must be defined, observed and
validated before any setup can be treated as a production strategy.

This is a living specification. It owns trading-research vocabulary, setup hypotheses, entry and management model
separation, validation rules, promotion criteria and the research data required by a future AUTOPILOT. It does not
authorize implementation, live trading, autonomous execution, numeric optimization or a change to Scanner,
Geometry, Signal, PAPER or LIVE behavior.

Terminal mechanics are not evidence of edge. A working chart, DOM, STOP, TAKE, order lifecycle, account switch or
execution adapter may be necessary infrastructure, but none proves that an entry or exit rule has positive
expectancy.

## 1.1 Status vocabulary

Every normative or research statement uses one of these meanings:

| Status | Meaning |
| --- | --- |
| `ACCEPTED DESIGN` | Repository-approved architecture, boundary or safety invariant. It may still lack implementation. |
| `BASELINE` | Current repository behavior, default or initial comparison point. It is not presumed optimal or profitable. |
| `HYPOTHESIS` | Testable trading claim without sufficient promotion evidence. It must not drive production trading. |
| `NEEDS VALIDATION` | Definition, threshold, parameter or effect that lacks adequate evidence. |

Authority order inside this document is `ACCEPTED DESIGN` over `BASELINE` over research proposals. Evidence may
promote or kill a `HYPOTHESIS`; visual appeal, one chart, an anecdote or a successful trade may not. When this
document conflicts with current execution or risk contracts, the stricter risk boundary wins until an approved
amendment resolves the conflict.

## 1.2 Layer boundary

`ACCEPTED DESIGN`: Geometry and pattern detectors describe structure. Confirmation describes evidence. Strategy
chooses a setup and creates intent. Risk admits or rejects exposure. Execution determines actual order and fill
behavior. No detector owns sizing, STOP, TAKE or execution, and no strategy relabels geometric identity.


## 1.3 Universal pattern-bound entry confluence — «Охота за импульсом» (owner 2026-11-19)

**`ACCEPTED DESIGN` — ONLY PATTERNS EMIT SIGNALS.** The existing approved canonical
pattern is the *only* trading signal and identity. A background Robot entry-quality
observer evaluates optional auxiliary evidence for that **same** pattern and may
eventually help choose a better entry moment; no auxiliary factor can produce a
separate signal, strategy, candidate, Telegram signal card, order, position,
independent entry path, or new Scanner → Robot handoff. This applies to all
supported host patterns, including Wedge, Ikigai Box, L-shape, Mirror and
Triangle, and future patterns after their own strategy contracts exist.
Legacy Double Top/Bottom standalone execution remains prohibited (PR #1153).

**`ACCEPTED DESIGN` — a common reusable evidence catalogue (independent
arguments, not jointly mandatory gates):**

* **Executed public-trade tape:** buy/sell aggressor pressure, acceleration,
  signed imbalance, change in impact, and fading of opposing pressure; label
  absorption/refill only from complete verified L2 events, not inference.
* **Impulse fading/exhaustion:** observable slowdown or inability of opposing
  movement to continue; this is directional context, not a guaranteed reversal.
* **Exchange liquidations:** causal symbol/side/event/receipt evidence when
  actually available, not a synthetic surrogate or proof of future direction.
* **Open interest (OI):** rising/falling/flat open-contract count and its change
  as known at decision time; OI cannot identify net LONG versus SHORT openings
  on its own. Missing or stale values remain UNKNOWN.
* **ADX/DMI and leading observations:** Wilder +DI, −DI and ADX on closed bars,
  crossings +DI↔−DI, each DI↔ADX and each DI↔numerical 20; their directions,
  same-bar/near-bar clusters, and *observed* convergence before a future cross
  as a testable precursor. Do not use a future crossing before it occurs; DI
  crossing numerical 20 differs from ADX itself exceeding 20.
* **Reversal structures and candles:** Double Top/Bottom (auxiliary structures),
  bullish/bearish engulfing, hammer, hanging man, Morning/Evening Star and
  other **versioned, context-matched** reversal evidence. Doji is an added
  **indecision-only** candle observation, never directional confirmation alone.
  These observations enhance existing host entries only and never become
  independent trading signal families or orders. The current Geometry exception
  implements only bullish engulfing, Morning Star and smooth arc for a Falling
  Wedge lower-edge case; the full initial catalog remains unresolved under
  CR-TRADING-INTELLIGENCE-001. Reuse existing recognition before extending the
  catalog; one underlying OHLC event has one PRICE_REVERSAL evidence group.

**`ACCEPTED DESIGN` — pattern first, entry second.** Keep frozen host
`candidate_id`, symbol, direction, geometry/realization-side breakout
boundary or level, state revision, time, original risk, STOP/TAKE and execution
ownership. For «Охота за импульсом», inspect these background factors **after
price exits the relevant approved pattern boundary in its realization
direction**, using each host family's authoritative breakout/entry lifecycle.
A generic Wedge boundary or retest rule must not be imposed on Box/Mirror/
L-shape/Triangle. Before any earlier entry becomes executable, separate
versioned entry-timing rules must preserve canonical Admission, risk, protected
entry, STOP/TAKE, fee-aware economics, no duplicate orders and current
trade/runtime authority. Factors do not bypass any of these gates.

**`ACCEPTED DESIGN` — each factor is an optional vote, not an automatic
trigger or hard veto.** Attach each observation to the exact host candidate
with direction (supports / contradicts / neutral / UNKNOWN), original source,
observation/receipt/availability times, version and freshness. A single
causally available argument can strengthen the entry case; more *independent*
supporting arguments might improve entry quality, **but a greater count is
not proof of higher win rate or lower STOP frequency**. Correlated events
(same market move represented as trades, a candle and DI crossing, or repeated
higher-TF aggregates) must not be counted as independent confirmations.
Contradictory evidence remains visible. Do not invent factor weights, cutoffs,
minimum votes, mandatory presence, cross lookahead or an entry score that is
presented as a calibrated probability.

**`HYPOTHESIS / NEEDS VALIDATION`:** Evaluate matched, already-approved host
candidates and frozen boundaries under the current entry baseline versus
candidate early post-breakout entry. Measure entry timing, misses, false
starts, STOP rate, MFE/MAE and **after-cost** PnL/drawdown by pattern/side/
timeframe, including ablation of each factor and its incremental value
beyond correlated companions. Use only facts known at the time, independent
holdouts and realistic execution. No factor may authorize trading merely
because its computation or synthetic CI passes. Research-only until separate
owner permission for any PAPER/robot deployment.

**Existing source authority:** ADX/DMI owner hypotheses H-017/H-018 below,
merged PRs #870/#871; time-causal publicTrade and OI research PRs #1025/#1116;
auxiliary Double Top/Bottom non-executable correction PR #1153.
These older research scopes do **not** independently authorize general
Robot runtime use; this section states the owner's latest common design.

---

# 2. CAPITAL AND POSITION MODEL

## 2.1 Working Volume

`ACCEPTED DESIGN` from `CR-TRADING-WORKSPACE-001`:

```text
raw_1_WV = active-account account-wide Wallet (`totalWalletBalance`) × 5%
1_WV     = floor(raw_1_WV) USDT
```

One Working Volume (`WV`) is therefore 5% of the active-account account-wide Wallet before leverage, rounded down
to whole USDT. Leverage never multiplies or otherwise redefines WV. `totalEquity`, `totalAvailableBalance`,
leverage-adjusted buying power and frontend-derived estimates are not the WV base.

Entry quantity is derived from intended WV notional and entry/reference price, then normalized by authoritative
instrument constraints such as `qtyStep`, minimum quantity and minimum notional. Normalization must not silently
increase risk beyond the admitted intent.

## 2.2 Exposure and idea risk

`ACCEPTED DESIGN`: maximum aggregate ROBOT-controlled exposure is `19 WV` per trading account. That cap is not a
trade-level loss budget. Before the first order, each trade idea must define one maximum total risk budget using
entry distribution, structural invalidation, expected costs and worst admissible fill assumptions.

For every position-building method:

* total intended position and maximum loss are fixed before entry;
* all legs belong to the same idea-level budget;
* a later leg must not increase the pre-admitted maximum risk;
* automatic averaging or pyramiding must never become martingale;
* leverage, unrealized loss or prior losing legs must not justify increasing the budget;
* invalidation cancels every remaining entry leg.

`NEEDS VALIDATION`: risk per idea, portfolio heat below the 19-WV exposure ceiling, correlation limits, daily loss
limits, drawdown stops and liquidation-distance constraints.

## 2.3 Pre-trade market eligibility and delisting gate

`ACCEPTED DESIGN`: before every future AUTOPILOT exposure-increasing entry, the robot must perform a fresh
market-eligibility check for the exact Bybit instrument and market/category.

The check must detect authoritative Bybit announcements or exchange state concerning:

* announced delisting or contract removal;
* announced trading suspension or termination;
* scheduled forced settlement;
* contract migration or replacement affecting the current instrument;
* current instrument status that makes normal new trading unavailable.

Announcements must be matched to the exact symbol and relevant market/category. A Spot delisting of the same asset
does not by itself mean that its USDT Linear Perpetual is being delisted.

If a relevant future delisting, termination, forced settlement or equivalent shutdown is known, AUTOPILOT must
reject all new exposure in that instrument. Pattern quality, confirmation score, expected reward and available
capital may not override this gate.

The decision record should preserve the matched symbol, market/category, announcement identity or source,
announcement timestamp, effective event timestamp when available, and the resulting eligibility decision.

`ACCEPTED DESIGN`: inability to establish sufficiently fresh authoritative delisting/eligibility evidence is
fail-closed for autonomous exposure-increasing entry. The fact that a symbol is still quoted or temporarily
tradeable does not override an already-published future delisting or forced-settlement announcement.

If a relevant delisting/shutdown announcement is discovered while a ROBOT-controlled position is already open,
AUTOPILOT must stop adding exposure and raise a separate risk-management event for orderly exit before the exchange
deadline. Exact exit timing and safety buffer are `NEEDS VALIDATION`.

`NEEDS VALIDATION`: authoritative Bybit announcement source/API or feed, polling cadence, cache lifetime,
acceptable evidence freshness, event taxonomy, symbol matching, amended/cancelled announcement handling and the
required exit buffer before effective delisting/settlement time.

---

# 3. CURRENT PATTERN UNIVERSE

## 3.1 Repository baseline

The active Wedge layer recognizes the following exact labels:

| Pattern | Status | Repository geometry | Direction bias | Current confirmation baseline |
| --- | --- | --- | --- | --- |
| `Falling Wedge` | `BASELINE` detector family | Descending converging upper and lower boundaries; GeometryModel supplies trendlines, apex, slopes, compression, touches, quality and validation. | Bullish interpretation. | Upside close beyond the upper boundary; current Confirmation baseline also measures ATR extension, volume, volatility and retest. |
| `Rising Wedge` | `BASELINE` detector family | Ascending converging upper and lower boundaries with the same GeometryModel contract. | Bearish interpretation. | Downside close beyond the lower boundary; current Confirmation baseline measures the same evidence families. |
| `Triangle Compression` | `BASELINE` detector family | Opposing boundary slopes and compression. | Neutral until directional break evidence. | Close beyond either boundary determines LONG or SHORT breakout direction. |
| `Unknown` | `BASELINE` classification outcome | Available geometry is not recognized as one of the supported operational labels. | Neutral. | No trade authorization follows from the label. |

The current Wedge structural score is not a probability or trading expectancy. The current potential estimate for
Falling/Rising Wedge is derived from structure start width and is a `BASELINE` feature, not a proven target.

## 3.2 Required strategy description by pattern

### Falling Wedge

* **Geometry — `BASELINE`:** two descending converging boundaries built and validated by Geometry, then interpreted
  by Wedge; final direction is owned after Geometry construction.
* **Context — `HYPOTHESIS`:** reversal near a broader base/support, continuation after a controlled pullback and
  post-impulse exhaustion may have materially different expectancy and must be separate cohorts.
* **Bias — `BASELINE`:** bullish, without banning a failure-break or separate bearish setup study.
* **Required confirmation — `NEEDS VALIDATION`:** breakout close, distance in ATR, volume context, retest/hold,
  candle evidence, regime and liquidity/cost sufficiency.
* **Invalidation — `HYPOTHESIS`:** confirmed structural break below the admitted lower structure or failed reclaim,
  with a time/volatility expiry defined before entry.
* **Entry modes:** breakout; breakout plus retest; pre-breakout corridor; structural pullback; exhaustion/reversal
  accumulation. Each is a separate setup dataset.
* **Scanner output:** pattern identity and instance/observation identity; geometry and version; upper/lower lines;
  apex; compression; touches; validation; quality; score breakdown; potential; detection/source-candle time;
  timeframe; current boundary prices; confirmation and invalidation evidence.

### Rising Wedge

* **Geometry — `BASELINE`:** two ascending converging boundaries; pattern-aware directional integrity belongs to
  Wedge after direction-neutral Geometry.
* **Context — `HYPOTHESIS`:** topping/reversal, bearish continuation and post-impulse recovery contexts must be
  stratified rather than pooled.
* **Bias — `BASELINE`:** bearish.
* **Required confirmation — `NEEDS VALIDATION`:** downside breakout close, ATR-normalized distance, volume,
  retest/rejection, candle evidence, regime and economic tradability.
* **Invalidation — `HYPOTHESIS`:** accepted recovery above the structural boundary or failed downside breakout,
  plus explicit time/volatility expiry.
* **Entry modes:** breakout; breakout plus retest; pre-breakout corridor; structural pullback; exhaustion/reversal
  accumulation. Results remain mode-specific.
* **Scanner output:** the common fields above plus bearish boundary, breakout and retest evidence.

### Triangle Compression

* **Geometry — `BASELINE`:** opposing trendline compression; neither side is directionally privileged by identity.
* **Context — `HYPOTHESIS`:** continuation, reversal and neutral compression contexts may differ.
* **Bias — `BASELINE`:** neutral until directional evidence.
* **Required confirmation — `NEEDS VALIDATION`:** direction-specific close outside a boundary, ATR distance,
  volume/volatility, acceptance or retest and adequate post-cost reward.
* **Invalidation — `HYPOTHESIS`:** re-entry and acceptance inside the structure, opposite boundary failure or
  expiry near/beyond a no-longer-useful apex.
* **Entry modes:** direction-specific breakout and retest; corridor trading only as a distinct mean-reversion setup.
* **Scanner output:** the common geometry fields and explicit breakout direction/evidence.

### Unknown

* **Geometry — `BASELINE`:** unrecognized/ambiguous structure, not a fourth trade pattern.
* **Context/bias:** neutral.
* **Required confirmation:** none can promote `Unknown` directly into an entry.
* **Invalidation:** not applicable; the observation expires or is reclassified by a later versioned observation.
* **Entry modes:** none under pattern identity alone.
* **Scanner output:** observation identity, geometry/evidence available, reason, ambiguity/rejection diagnostics and
  algorithm version so false negatives and future detector candidates can be researched.

## 3.3 Research candidate families

All items below are `HYPOTHESIS / NEEDS VALIDATION`; none is an active production detector unless current code and
contracts are separately amended.

| Candidate | Geometry and context | Direction bias | Confirmations and invalidation | Required future scanner fields |
| --- | --- | --- | --- | --- |
| Flag | Antecedent directional expansion followed by bounded approximately parallel consolidation; not a Wedge subtype. Countertrend or horizontal drift may occur. | Direction of the antecedent expansion. | Boundary break/acceptance or retest are later events. Excessive retracement, adverse break or channel collapse may invalidate. | Expansion origin/end/direction, displacement, duration, efficiency; channel boundaries/parallelism, retracement, containment, lifecycle, association identity and ambiguity. |
| Head & Shoulders / Inverse H&S | Five ordered pivots `LS, N1, HEAD, N2, RS`; neckline through N1/N2; natural asymmetry is quality rather than automatic failure. | H&S bearish; inverse H&S bullish. | Right-shoulder, neckline breakout and retest are separate entry events. Structural head/shoulder failure, neckline recovery/failure and expiry require calibrated definitions. | Pivot identities/times/prices, neckline geometry, symmetry/quality, prior-trend context, lifecycle and confirmation evidence. |
| Double Top / Double Bottom | Two comparable extrema with an intervening reaction and neckline; requires its own topology/reversal-family research rather than automatic Wedge reuse. | Top bearish; bottom bullish. | Second-extreme rejection, neckline break/acceptance or retest; invalidation beyond the extreme/zone or by expiry. | Extrema and neckline identities, separation, tolerance normalized by volatility, intervening depth, context, confirmation and lifecycle. |
| Candlestick formations | Local OHLC formation evidence including engulfing, hammer, hanging man, morning star and any later versioned catalog. These are evidence/context, not an independent primary trading engine. | Formation- and context-dependent. | Must be closed-candle, location-aware and combined without double-counting correlated evidence. Failure definitions depend on the host setup. | Formation name/version, candle interval and timestamps, component candles, location relative to structure/zone, direction, strength and provenance. |

No exact threshold, weight or probability is accepted for these candidate families. Detector-specific scores must not
be compared as universal probabilities.

---

# 4. ENTRY MODELS

The `setup_id` and `entry_mode` are mandatory cohort keys. Statistics from one mode must never be silently pooled
with another, even when pattern, symbol and direction match.

## 4.1 Breakout entry

Enter only after a defined boundary-break event. `BASELINE`: existing code recognizes a close beyond the relevant
line and evaluates distance in ATR, volume and volatility. `NEEDS VALIDATION`: candle-close requirements,
acceptance duration, maximum chase distance, order type, latency and slippage limits.

## 4.2 Breakout plus retest

Arm after a valid breakout, then require price to revisit the broken boundary/zone and hold/reject in the breakout
direction. Current retest logic is a `BASELINE` implementation reference, not proof of edge. Touch tolerance,
retest window, close/acceptance rule and failure rule require validation.

## 4.3 Pre-breakout / corridor trading

Trade inside a still-valid bounded structure before breakout. This is a distinct mean-reversion/setup type with
different failure and cost characteristics. It must not inherit breakout statistics. Entries require sufficient
distance to the opposing boundary after costs, explicit boundary zones and immediate invalidation rules.

### Falling Wedge lower-edge mechanics refinement

**Classification:** `MECHANICS_REFINEMENT / HYPOTHESIS / NEEDS VALIDATION`; this does not allocate a new H-ID or
create a new setup family.

For a sufficiently mature `Falling Wedge`, study a LONG entry near the lower boundary while the structure is still
valid and before an upside breakout. Maturity, lower-edge proximity, entry trigger, initial position size and
initial structural stop remain `NEEDS VALIDATION`. The early entry is not evidence that breakout will occur.

#### Lower-edge rounded-arc and candlestick confluence

A local downward-curving / rounded deceleration arc that develops inside the Falling Wedge near its lower side may
be recorded as contextual confluence, especially when the arc terminates close to the admitted lower-edge/support
zone. This is not a separate pattern identity and must not relabel the parent Falling Wedge. Where measurable, its
curvature/deceleration features should reuse compatible H-015 decision-time feature definitions while remaining a
Falling Wedge cohort.

Closed-candle bullish reversal evidence near that lower-edge/arc termination may strengthen the LONG hypothesis.
Candidate evidence includes:

* bullish engulfing after local downside movement;
* a hammer at/near the lower-edge zone followed by bullish confirmation;
* a classic `Morning Star`: a strong bearish candle, then a small-bodied indecision/star candle near the local low,
  then a strong bullish candle recovering materially into the first candle's body.

The user's phrase "engulfing through a hammer" is preserved as an observation description, but it is not assigned a
standard candlestick name unless the actual candle sequence matches one of the versioned definitions. `Morning Star`
is specifically treated as the three-candle structure above, not as a generic hammer-plus-engulfing label.

These candle formations are confluence, not standalone trade authorization. Their incremental value must be tested
against otherwise-matched Falling Wedge lower-edge entries without the candle evidence, controlling for location,
trend, volatility, volume, structure maturity and costs. Record formation identity/version, component OHLC,
location relative to the lower boundary/arc, confirmation close, volume context and subsequent MAE/MFE.

#### Initial position size, confirmation strength and entry trigger

The candidate initial pre-breakout LONG size is bounded to `0.5–1.0 WV` and selected from three research tiers:

* `BASE` confirmation -> `0.5 WV`;
* `STRONG` confirmation -> `0.75 WV`;
* `VERY_STRONG` confirmation -> `1.0 WV`.

The size may depend on confirmation strength, but exact weights and thresholds are `NEEDS VALIDATION`. Confirmation
must be organized into independent evidence groups rather than a raw count of visual signals. Candidate groups
include wedge/lower-edge structural quality and maturity; local rounded-arc/deceleration; closed-candle reversal
evidence; independent support/mirror-level confluence; reversal-volume behavior; higher-timeframe context outside
the source event; and broad-market/BTC context. A `SAME_EVENT_AGGREGATION` sequence such as lower-timeframe Morning
Star -> higher-timeframe engulfing representation -> still-higher-timeframe lower wick counts as one underlying
reversal event unless genuinely independent information exists outside that event window.

The working sizing policy is that `BASE` means the setup passes all mandatory admission gates with minimally
sufficient confirmation; `STRONG` requires at least two materially independent strong evidence groups; and
`VERY_STRONG` requires at least three materially independent groups, preferably spanning different evidence types
rather than several correlated candle views. These counts are candidate research rules, not proven optimal cutoffs.
Initial size may never exceed `1.0 WV` merely because more confirmations are present.

The entry trigger is the **close of the selected bullish confirmation candle**. No entry is authorized while that
confirmation candle is still open. Once it closes and all admission conditions remain valid, the candidate policy is
to enter the entire selected initial size immediately with a `MARKET` order. The initial `0.5/0.75/1.0 WV` is not
split into a pullback ladder and the policy does not wait for a later retracement or a passive Limit fill.

Immediately before the Market command, the decision-time market reference, selected stop, expected costs and
`expected_reward_to_risk` must still satisfy the frozen admission rules. If price has already moved far enough after
the confirmation close that the selected stop or the minimum `1:1` reward-to-risk is no longer admissible, the
entry is skipped rather than chased. Actual Market fill, slippage and latency must be recorded; allowable adverse
slippage/tolerance is `NEEDS VALIDATION` and belongs to execution-risk research rather than hindsight adjustment of
the setup.

#### Initial-stop candidates after lower-edge confirmation

Two initial protective-stop variants are retained as separate research policies; they must not be pooled in one
performance cohort:

* `STRUCTURAL_EXTREMUM_STOP`: place the stop beyond the latest relevant local downside extremum / rounded-arc low,
  with any tick/ATR tolerance defined before the trade. This variant gives the structure more room but usually
  admits a wider initial risk distance.
* `CONFIRMATION_CANDLE_OPEN_STOP`: after a hammer is followed by the first bullish confirmation candle, use the
  confirmation candle's opening price as the candidate invalidation reference, with the protective stop placed on
  the adverse side of that opening level. For a LONG this means below the opening price, with exact tick/ATR buffer
  `NEEDS VALIDATION`. This is a tighter tactical invalidation than the structural-extremum variant.

The second policy is recorded specifically for the user's hammer-plus-first-green-confirmation scenario. Extending
that exact opening-price rule to bullish engulfing, Morning Star or other candle formations is a separate variant and
must not be assumed without validation. Compare both stop families on realized loss, stop-out frequency, subsequent
MFE after stop-out, MAE, expectancy per admitted risk, tail loss and sensitivity to volatility/noise.

##### Candidate stop-policy selector by structural-stop distance

The user-proposed selector measures the planned structural-stop distance from the intended entry price:

```text
structural_stop_distance_pct = abs(entry_price - structural_extremum_stop_price) / entry_price * 100
```

Candidate policy:

* when `structural_stop_distance_pct <= 2%`, prefer `STRUCTURAL_EXTREMUM_STOP`;
* when `structural_stop_distance_pct > 2%`, prefer the tighter `CONFIRMATION_CANDLE_OPEN_STOP`.

The `2%` cutoff is a `NEEDS VALIDATION` research parameter, not an accepted universal risk limit. It should be tested
against neighboring thresholds and volatility-normalized alternatives rather than optimized on the final holdout.
The selector changes only which pre-defined stop reference is used; it does not authorize increasing position size,
maximum idea risk or aggregate exposure. If the tighter confirmation-candle stop itself violates the admitted
idea-risk budget or becomes economically/structurally invalid, the trade must be rejected rather than widening risk.

The user's purpose for tightening this selector is to avoid accepting a stop so wide that the available reward no
longer compensates the initial downside. A separate candidate admission check therefore requires at least `1:1`
expected reward-to-risk for this lower-edge entry after the selected stop is known:

```text
initial_risk_distance_after_costs = entry_price - selected_stop_price + expected_entry_exit_cost_distance
expected_reward_distance_after_costs = upper_wedge_boundary_price_at_decision - entry_price - expected_entry_exit_cost_distance
expected_reward_to_risk = expected_reward_distance_after_costs / initial_risk_distance_after_costs
candidate_admission     = expected_reward_to_risk >= 1.0
```

For this pre-breakout LONG, the primary `expected_reward` reference is the contemporaneous **upper boundary of the
same Falling Wedge** as known at the decision/entry time. It is the nearest structural objective available without
assuming that a breakout will happen. The boundary must be evaluated from the versioned geometry available at that
time; later boundary revisions may not rewrite the original admission calculation.

Potential beyond the upper boundary is deliberately excluded from the pre-breakout admission numerator. A projected
post-breakout target, measured-move potential, runner extension or later trend continuation may affect trade
management only after the corresponding breakout evidence exists; none may be used beforehand to make an otherwise
sub-`1:1` pre-breakout entry appear admissible. If the upper-boundary reward after expected costs is smaller than the
selected initial risk, the candidate entry is rejected.

The `1.0` minimum is itself `NEEDS VALIDATION`; a `2%` stop does not by itself guarantee `1:1`. Fees, spread,
slippage and expected execution costs must be included consistently on both sides of the comparison. Alternative
reward references may be studied only as separately versioned controls and must not silently replace the upper-edge
baseline after outcomes are known.

Required comparisons include fixed structural stop, fixed confirmation-candle-open stop and the threshold-based
selector, with stratification by wedge maturity, volatility, entry distance from the lower edge, confirmation type
and structural-stop distance bin. Measure expectancy per admitted risk, stop-out frequency, stop-out-then-MFE,
MAE/MFE, tail loss and sensitivity around the candidate `2%` boundary, and compare admission with versus without the
candidate `expected_reward_to_risk >= 1.0` gate.

#### Multi-timeframe candle aggregation

The same underlying lower-edge reversal episode may present differently after timeframe aggregation. A sequence
that appears as a `Morning Star` on the lower timeframe may aggregate into a bullish engulfing-type candle relation
on a higher timeframe, and at a still higher timeframe much of the same reversal may appear mainly as a pronounced
lower wick/shadow on one candle.

These are not automatically independent confirmations. The research model must preserve the source candle interval,
aggregation boundaries and parent/child candle relationship so one underlying move is not triple-counted as three
separate pieces of evidence. Multi-timeframe confluence should therefore distinguish:

* `SAME_EVENT_AGGREGATION`: different visual candle forms generated from substantially the same underlying trades;
* `INDEPENDENT_HIGHER_TF_CONTEXT`: genuinely additional evidence from price action outside the lower-timeframe event
  window.

Required comparisons must test whether higher-timeframe representation adds incremental information after the
lower-timeframe sequence is already known. A higher-timeframe engulfing body or long lower shadow is contextual
confluence only until that incremental value is demonstrated.

If price reaches and breaks the upper boundary without a prolonged accumulation phase, management is conditioned on
a versioned `breakout_strength_state`. Candidate states are `NORMAL`, `STRONG` and `EXPLOSIVE`; their thresholds
must be measurable at decision time from features such as ATR-normalized breakout displacement, volume ratio,
post-edge velocity, close location, range expansion, sequence persistence and pullback depth.

For `NORMAL` or `STRONG` breakout, the working comparison policy is to realize a large fraction of the pre-breakout
position and retain a smaller remainder protected at a cost-aware break-even or better level. The user's initial
candidate is approximately `75%` realized and `25%` retained. These fractions are unoptimized research parameters,
not accepted strategy constants.

If a subsequent retest of the broken upper boundary is confirmed as holding rather than a failed breakout, the
retained position may be rebuilt up to the pre-admitted total position ceiling. The user's initial candidate is to
rebuild the residual `~0.25 WV` up to `1 WV` total by adding at most `~0.75 WV`. Retest touch, hold/rejection,
reclaim, maximum depth, timing and continuation trigger all require validation. A simple return to the boundary is
not sufficient for an automatic add, and the original idea-level risk budget may not be increased.

After successful continuation, study delayed distribution rather than immediate repeated partial exits. The user's
initial candidate begins staged realization after roughly `70%` of the versioned pattern-potential path has been
traversed, then distributes approximately `0.25 + 0.25 + 0.25 WV` across the remaining path while leaving the final
`~0.25 WV` as a runner. The `70%/30%` split, grid geometry and fractions are unoptimized candidates. Pattern
potential itself remains only a `BASELINE` feature until validated as an economically meaningful target model.

The runner has no mandatory fixed target in this refinement. Candidate exits are volatility-adjusted trailing,
structure trailing, confirmed reversal, or exhaustion evidence. Each policy is a separate management variant.

For `EXPLOSIVE` breakout, study deferring the large early realization so that unusually strong momentum can expand.
Protection should move into profit when the selected rule permits, but not so tightly that ordinary volatility
invalidates the position. Exact profit-lock event, distance and trailing method require validation. Compare this
adaptive policy against the frozen `NORMAL/STRONG` realization policy; do not classify an explosive move with
future outcome information.

Required comparisons include: pre-breakout lower-edge entry versus breakout-only and breakout-plus-retest cohorts;
with versus without lower-edge rounded-arc/candlestick confluence; confirmation-strength-based initial sizing versus
fixed initial-size controls; immediate confirmation-close Market entry versus delayed/pullback control variants;
structural-extremum stop versus confirmation-candle-open stop and threshold selector; same-event multi-timeframe
aggregation versus genuinely independent higher-timeframe context; fixed early realization versus strength-
conditioned realization; retest rebuild versus no rebuild; runner versus full target realization; and alternative
stop/trailing policies. Measure expectancy after costs, MAE/MFE, drawdown, tail loss, missed continuation,
failed-breakout loss, realized-versus-left-on-table PnL and execution feasibility.

## 4.4 Structural pullback

Enter on a controlled pullback within an established directional setup, using a structural level or zone rather
than an arbitrary percentage. The antecedent impulse, retained structure, pullback depth, resumption evidence and
invalidation must all be recorded.

## 4.5 Exhaustion/reversal accumulation

Build a bounded position near a suspected exhaustion/reversal zone before complete confirmation. This is the
highest uncertainty entry family here. It requires a smaller or otherwise explicitly capped risk budget, structural
invalidation, ladder rules and separate performance reporting. It must not be described as a confirmed reversal
until reclaim/acceptance evidence exists.

---

# 5. POSITION BUILDING / LADDER ACCUMULATION

## H-012 STRUCTURAL LADDER ACCUMULATION

**Status:** `HYPOTHESIS`.

**Claim:** within a defined exhaustion/reversal zone, distributing a pre-limited intended position across a
structure-aware ladder may improve entry quality or risk-adjusted expectancy versus one full entry, without
increasing the original maximum idea risk.

Binding research invariants:

* total intended position and maximum risk are determined before the first leg;
* subsequent legs consume the same budget and never increase maximum allowed risk;
* the ladder is not martingale: adverse movement does not unlock extra capital or geometric size escalation;
* structural invalidation cancels unfilled legs and initiates the defined exit response for filled exposure;
* spacing derives from volatility or market structure, not arbitrary equal price percentages;
* costs, partial fills, gaps and the worst filled-leg combination are included in admission.

`BASELINE` research example only:

```text
1 WV total = 0.2 WV + 0.3 WV + 0.5 WV
```

These weights are not optimized and carry no preference over alternatives. Compare equal spacing, structural-level
spacing and ATR-based spacing against single-entry control. Measure average entry, MAE, MFE, full/partial fill
probability, expectancy after costs, drawdown and tail loss. Stratify by pattern, entry mode and regime.

---

# 6. POST-IMPULSE MIRROR RANGE

## H-011 POST-IMPULSE MIRROR RANGE / MIRROR-LEVEL BOUNCE HARVESTING

**Status:** `HYPOTHESIS`.

**Claim:** after a strong directional displacement and exhaustion/recovery sequence, a reclaimed significant area
may become a mirror support/resistance zone; once a sufficiently wide and repeatedly respected high-volatility
range forms, repeated zone reactions may offer multiple positive-expectancy trades after costs.

This claim includes two different opportunities—initial reversal and later repeated-bounce regime—and their
statistics must remain separate.

### A. DISPLACEMENT

Strong directional movement with elevated realized volatility and preferably volume expansion. Required research
features include direction, magnitude, duration, efficiency, ATR-normalized displacement and volume context.

### B. EXHAUSTION_CANDIDATE

Impulse deceleration, rejection or failure to continue. Structural or Fibonacci extension may be confluence.
`ACCEPTED DESIGN`: Fibonacci `1.618` is never an independent trigger.

### C. RECLAIM

Price returns through a significant area. A bullish candidate preferably closes/accepts back above it; a bearish
candidate mirrors this below it. Reclaim tolerance, duration and false-reclaim policy are `NEEDS VALIDATION`.

### D. MIRROR_FORMING

The prior area changes observed function and receives repeated reactions. The boundary is a zone with explicit
volatility/tick tolerance, not an infinitely precise line.

### E. RANGE_VALIDATION

The range must have economically tradable width after fees, funding, slippage and latency; multiple independent
reactions; adequate continuing volatility; identifiable high/low zones; and no active structural invalidation.
Minimum reactions and independence/window definitions are `NEEDS VALIDATION`.

### F. BOUNCE_HARVESTING

For bullish mirror support, seek LONG entries near the lower mirror zone only after the selected confirmation rule.
For bearish mirror resistance, mirror the rule for SHORT. Targets need not be the opposite extreme: fixed-R,
structural and partial exits are separate variants. No entry is admitted below a predefined minimum expected reward
or edge after costs.

### G. INVALIDATION

Invalidate on confirmed structural break, failed reclaim, volatility collapse, economically insufficient range
width or adverse regime change. After invalidation there is no automatic averaging. The setup turns off and a new
formation cycle and identity are required before another entry.

---

# 7. TOUCH-NUMBER DECAY

## H-013 MIRROR LEVEL TOUCH DECAY / TOUCH CONDITIONAL EXPECTANCY

**Status:** `HYPOTHESIS`.

No prior assumption is permitted that the first, second or third touch is best. Each independent bounce event must
record:

* `touch_number`;
* penetration depth relative to the zone and normalized by ATR/zone width;
* rejection magnitude;
* time since previous touch;
* volume at touch and its local baseline;
* local volatility;
* range age;
* MFE and MAE under a versioned observation horizon;
* outcome after fees, funding, realistic slippage and latency.

Expectancy must be reported separately for touch 1, touch 2, touch 3 and touch 4+, with confidence intervals and
sample sizes. The study must test both degradation and maturation explanations and control for range age, regime,
survivorship, changing volatility and event dependence.

---

# 7A. POST-IMPULSE CHANNEL MIDLINE HARVESTING

## H-014 POST-IMPULSE CHANNEL MIDLINE HARVESTING

**Status:** `HYPOTHESIS`.

**Relationship:** distinct setup geometry from H-011, with shared post-impulse context; H-012 may supply a
separately controlled position-building variant. Results must not be pooled across H-011, H-012 and H-014.

**Claim:** when a post-impulse rising or falling channel has economically meaningful width after costs, entry in a
defined lower channel fraction for LONG or upper fraction for SHORT, followed by primary realization near the
midline and an optional runner toward the opposite boundary, may produce better risk-adjusted outcomes than
requiring an absolute channel-extreme entry or always targeting the opposite boundary.

Required setup definition and invariants:

* channel identity requires versioned boundaries, direction, width, midline, lifecycle and structural validity;
* `normalized_channel_position` maps price location within the contemporaneously known channel without future
  boundary information;
* entry zones are expressed as fractions of channel width, normalized for direction, rather than fixed prices;
* the minimum harvestable distance from entry zone to intended realization point must remain positive and meet a
  predefined economic threshold after fees, spread, slippage and latency;
* channel failure, adverse boundary acceptance, loss of fit/structure, expiry and volatility collapse are candidate
  invalidations whose exact rules need validation;
* any ladder follows H-012's pre-limited total position and risk invariants and is analyzed as an explicit variant;
* primary and runner exit quantities are fixed by the tested policy, not optimized after observing the outcome.

Exit-policy candidates are `MID_100`, `MID_70_TOP_30`, `MID_50_TOP_50`, `OPPOSITE_BOUNDARY` and
`TRAIL_AFTER_MID`. Candidate entry bins such as `0–0.20` or `0.20–0.35` of normalized channel width are examples
for research design only, not accepted parameters.

Required comparisons include single entry versus H-012 ladder variants; absolute-extreme versus channel-fraction
eligibility; each exit policy; rising versus falling channels; post-impulse regime strata; full/partial fill rates;
and expectancy, MAE, MFE, drawdown and tail loss after costs.

---

# 7B. ROUNDED DECELERATION BREAKOUT

## H-015 ROUNDED DECELERATION BREAKOUT / PARABOLIC COMPRESSION REVERSAL

**Status:** `HYPOTHESIS`.

**Classification:** `NEW_SETUP`. It shares post-bearish-impulse context with H-011 and H-014 but does not require a
mirror level, range or approximately linear channel. It must remain a separate cohort from linear wedge/channel and
ordinary momentum-deceleration setups.

**Formalized claim:** after a strong bearish displacement, a decision-time sequence of diminishing downside
velocity, flattening fitted slopes and contracting structure may identify a reversal/compression regime in which a
bullish structural breakout has distinguishable post-cost expectancy versus matched non-curved controls. The study
must determine whether nonlinear curvature adds information beyond ordinary bearish-momentum deceleration and
compression; neither effect is assumed.

Competing explanations:

* `TRUE_CURVATURE`: nonlinear fitted geometry or curvature contributes incremental predictive information after
  controlling for displacement, slope decay, volatility, compression and regime;
* `DECELERATION_ONLY`: apparent curvature adds no usable information; any effect is explained by ordinary downside
  velocity decay and compression.

The visual arc is not a detector or ground-truth label. Candidate fit methods, windows, derivatives and thresholds
are `NEEDS VALIDATION` and must use only information available at decision time. Required features include rolling
high/low slopes; slope decay; first and second derivatives/curvature of versioned fits; downside velocity decay;
successive swing-amplitude contraction; ATR and range state; swing timing; volume evolution; rejection magnitude;
post-impulse age; breakout displacement, volume ratio and distance beyond the fitted structural boundary; retest;
BTC/broad-market regime; liquidity and spread.

Entry variants are `BREAKOUT_CLOSE`, `BREAKOUT_INTRABAR`, `BREAKOUT_RETEST` and
`EARLY_COMPRESSION_ENTRY`. None is a production/default mode, and their statistics must remain separate.
Invalidation candidates are a new structural low after flattening, renewed downside acceleration, failed breakout,
failed reclaim, insufficient follow-through and adverse regime change.

Exit comparisons include fixed R, nearest structural resistance, measured compression height, partial take plus
runner, volatility-adjusted trailing and time-based exit. No universal TAKE is accepted.

Required controls are matched strong bearish displacement followed by: ordinary sideways consolidation; a linear
descending channel; a wedge; deceleration without meaningful curvature; and random volatility/liquidity-matched
windows. Promotion requires the common historical, untouched holdout, walk-forward, after-cost robustness,
parameter-sensitivity and PAPER/shadow gates. Kill the hypothesis if curvature is not incrementally distinguishable,
the definition is unstable or look-ahead-dependent, or post-cost/tail-risk results fail the common gates.

### BTWUSDT 1m observation

**Status:** `OBSERVATION / CASE STUDY SOURCE`, not detector ground truth or evidence of edge.

User-reported observation: after a strong downside impulse, BTWUSDT on 1m formed a visually rounded descending
compression whose negative slope appeared to flatten over time, followed by a hypothesized bullish breakout
opportunity. No separate screenshot file was available for repository capture in this update. No example price,
subjective arc thickness or hand-drawn boundary is promoted into the generalized setup.

---

# 7C. UNPREPARED BREAKOUT DEEP RETEST

## H-016 UNPREPARED BREAKOUT DEEP RETEST / "NAKED" BREAKOUT CANDLE

**Status:** `HYPOTHESIS / NEEDS VALIDATION`.

**Classification:** `NEW_SETUP / CROSS-PATTERN BEHAVIOR`. The user's colloquial labels `голая свеча` / `наглая свеча`
are retained as research aliases for a sharp breakout candle that crosses a pattern boundary or significant level
without an observable preceding accumulation/acceptance phase.

**Claim:** an abrupt large breakout through a pattern boundary or level without prior local accumulation may have a
higher near-term probability of returning deeply toward that boundary/level, and in some cases closing back through
it in the opposite direction, than otherwise-matched prepared breakouts. Neither the elevated probability nor the
required depth is assumed; both must be measured.

The setup must be defined using decision-time information only. Candidate features include:

* pre-breakout accumulation/compression score and duration;
* distance/time from the last meaningful pause or base;
* breakout-candle range and body normalized by ATR;
* wick/body geometry and close location;
* displacement beyond the crossed boundary/level;
* volume ratio and short-horizon price velocity;
* boundary/level type, age, touch history and structural significance;
* immediate follow-through versus stall after the breakout;
* time to first return, retest penetration depth and maximum excursion through the level;
* whether price merely retests and holds, deeply retests, or closes/accepts back across the level.

`DEEP_RETEST` must not be defined using the eventual outcome. Its depth/timing threshold must be frozen before
holdout evaluation and normalized by ATR, local structure width or another versioned scale. A return that holds the
breakout side is distinct from `FAILED_BREAKOUT`; acceptance back through the level is a separate outcome class.

Required controls include breakouts preceded by measurable accumulation/acceptance, matched breakout candles of
similar ATR-normalized size and volume, and ordinary retests from the same pattern/level families. Stratify by
Falling/Rising Wedge, Triangle, horizontal levels, direction, regime, volatility, liquidity, timeframe and level
quality. Measure return-to-level probability, time-to-return, retest depth, failed-breakout probability, post-retest
MFE/MAE and after-cost expectancy for any later trading rule built on the behavior.

Promotion requires a stable, economically actionable difference versus frozen matched controls across holdout and
walk-forward samples, with no dependence on hindsight definitions. Kill or narrow the claim if the effect disappears
after controlling for breakout magnitude, volatility, level type, regime or costs, or if a robust decision-time
`without accumulation` definition cannot be established.

**Owner extension — 2026-10-18 (`MECHANICS_REFINEMENT / EXISTING_HYPOTHESIS_VARIANT`, not a new H-ID):**
the naked breakout itself requires a **full real-body crossing in one candle** (open and close strictly on opposite
sides of a frozen horizontal level or time-evaluated sloped boundary); wick-only or an already-crossed opening fails.
No additional acceptance/settlement candle is mandatory. Absence of pre-breakout compression is preferred, but its
measurable tolerance remains `NEEDS VALIDATION`. Observe static mirror/prior-extremum and horizontal pattern
boundaries as well as dynamic wedge/channel/triangle boundaries; preserve one identity for geometrically identical
levels from several detectors.

Research one bounded **RETEST CAMPAIGN** per naked-crossed boundary: repeatedly seek qualified Box, L-shape or
confirmed candle reversal entries toward the same level (at least three *possible* attempts, never compulsory
fills), with cumulative realized losses and worst-case pending exposure no greater than half the **remaining
after-cost reward** at permitted size, bounded also by the original fixed idea-risk ceiling. STOP ends an attempt,
not the hypothesis. The **first source-time-proven retest** permanently terminates that campaign (even if no entry
occurred); do not re-arm it on later taps. Preserve all account-wide/daily risk and fill/protection constraints.

After retest, a new reversal Box/SHORT or other subsequent setup belongs to a **different idea with a fresh
campaign-specific risk budget**, without forgiving historical account PnL. Detect nested/sequential Box formations
continuously as `BOX CHAIN` independent of any retest campaign; an observed Box is not automatic permission to
trade. Box F1.0 / L-shape standard-target 25% partial and 75% dynamic retest runner with fee-inclusive break-even
are **comparison candidates** until independently validated, not amendments to current executable strategies.

**Owning future design, external-engine comparison, bounded implementation slices and non-goals:**
[RETEST_BOX_CHAIN_IMPLEMENTATION_PLAN.md](RETEST_BOX_CHAIN_IMPLEMENTATION_PLAN.md). The user's BRUSDT 1m screenshots
from 2026-10-18 are an observation, not verified Gold or evidence of an out-of-sample edge. No current Robot or
PAPER_AUTO runtime change is authorized.

---

# 7D. HOURLY TRENDLINE AND FIVE-MINUTE REFERENCE-SLOPE RESEARCH (OWNER 2026-11-04)

## H-017 CONVERGING TRENDLINE / REFERENCE-SLOPE CONTINUATION AND REVERSAL

**Status:** `HYPOTHESIS / NEEDS VALIDATION`. **Classification:** `NEW_SETUP`, with separate entry-mode cohorts; no production authorization. Owner's ONUSDT 5m screenshots and oral drawing explanation are observation sources, not validated outcomes or a no-look-ahead detector.

* **Geometry — owner oral clarifications (2026-11-05):** The first H1 anchor is the reversal extreme terminating the preceding visually strong impulse (no owner-defined numeric impulse threshold); small intervening oscillations are ignored in favor of meaningful confirmed alternating pivots. Place all four anchors at the candle's actual extreme (`high` for peaks, `low` for troughs), regardless of whether it is the wick tip or body edge. In an uptrend, highs and lows rise; in a downtrend, highs and lows fall. The principal trendline passes through **1–3**, and the opposing **target line** (`целевая`) through **2–4**. These observations do **not** yet specify a precise objective significance threshold or pivot confirmation algorithm; validate against owner's TradingView annotations without hindsight. Converging lines form a narrowing corridor/wedge; a possible bounce from the main trendline targets the opposing line. Confirmation delays, expiration, boundary-tolerance and re-drawing rules need formalization. This proposal **does not supersede** existing Scanner Wedge geometry rules.
* **Continuously maintained lines:** Search for, version, confirm, update, invalidate and retire hourly trends and 5m reference slopes as newly available bars arrive. Replay historical states using only then-confirmed pivots; later lines cannot be back-painted into an earlier decision.
* **Distinct potential entry modes:** (A) **main-trendline breakout:** owner rule is a 5m candle **closing** beyond the time-evaluated sloping trendline, with the **next candle's opening** as signal time; (B) **main-trendline bounce: a separate WITH-H1-TREND entry point** when price rebounds from the principal hourly trendline 1–3 toward the opposing hourly target line 2–4 (LONG from rising H1 support, SHORT from falling H1 resistance); the exact bounce confirmation and execution timing are **not yet owner-defined**, so a touch alone must not be treated as an executed entry; (C) **blue reference-slope continuation:** owner criterion is a **new 5m candle opening beyond** its time-evaluated blue signal slope, even if the preceding candle did not clearly close beyond it; (D) **«последнее пятиминутное ускорение»** near the hourly target line is a **distinct five-minute reversal/correction setup** with its own closed-candle trigger, specified below. Do not conflate (A), (C), and (D), force an automatic reverse, or infer unapproved trade permissions.

* **Dow-theory-aligned interpretation, limited to the already-defined H-017 setups (external review 2026-11-05):** Higher highs/higher lows (or lower highs/lower lows) determine the H1 trend structure; the sloping 1–3 line is a dynamic support/resistance **reference**, not a sufficient trend-reversal verdict. A price **approach/touch** at 1–3 is only a bounce *candidate*; a subsequent observable move away is a distinct *reaction*, and any executable bounce trigger remains **owner-unspecified**. An apparent 1–3 line break is distinct from the owner's separately required confirmed break of the horizontal `приор`; do not merge these states. Construct lines solely from time-confirmed pivots and immutable anchor prices; never backdate an identified trend or reject a line merely to match future results. The external literature's additional touches, fixed buffer sizes, volume rules and breakout filters are **not imported** as H-017 requirements. Background: https://chartschool.stockcharts.com/table-of-contents/market-analysis/dow-theory ; https://chartschool.stockcharts.com/table-of-contents/chart-analysis/trend-lines ; open-source implementation references https://github.com/ednunezg/pytrendline and https://github.com/BennyThadikaran/SwingTrend .
* **ADX/DMI crossing evidence for EVERY H-017 entry — owner clarification 2026-11-05:** For **all** geometric entry types (H1 main-line breakout and bounce, with-H1-trend blue 5m reference/signal line breakout, and against-H1-trend «последнее пятиминутное ускорение» at the hourly target), inspect **crossings in standard ADX/DMI as an additional argument for or against entry**, alongside the primary geometric setup. The owner's **previously enumerated crossing types** are `+DI` versus `-DI`, a directional `DI` line versus the **blue ADX line**, and either directional `DI` line versus the **numeric 20 level**; inspect the direction of each crossing and whether **one, two, or three** events occur on the same closed candle or in nearby consecutive candles. These are the **only ADX/DMI corroborating events requested for the initial strategy review**, not a mandate for hard `ADX > 20`, a slope/strength filter, or any arbitrary new threshold. **Crossing of DI through numeric 20 is an event distinct from requiring ADX itself to exceed 20.** Preserve event details and timings for each geometric signal and compare their value in SIMULATION; a DI/ADX crossing is **not** an independent trade trigger and its absence is **not yet an owner-approved hard rejection**. Which crossing directions/combinations/time windows best corroborate each side and mode is to be tested rather than invented. Evaluate only information available on fully closed candles (and last closed H1/H4 when applicable); leave Scanner, Robot and PAPER/LIVE trade admission unchanged.
* **Explicit owner classification — trend-following versus countertrend (2026-11-05):** The **blue 5m reference/signal line breakout** is the **WITH-H1-TREND continuation mode**: LONG in a confirmed rising H1 trend, SHORT in a confirmed falling H1 trend, subject to the mode's existing 5m opening-based trigger. **«Последнее пятиминутное ускорение»** is the **AGAINST-H1-TREND correction/reversal mode** near the H1 target line: SHORT against an H1 uptrend, LONG against an H1 downtrend, subject to its own distinct closed-5m-candle breakout trigger. Do **not** treat this countertrend setup as proof that the hourly trend has ended: that state requires a separately established break beyond the `приор`. Classify and evaluate the two signal cohorts independently in SIMULATION; do not invent additional filters, merge modes or enable Scanner/Robot/PAPER trading.
* **Последнее пятиминутное ускорение — exact owner term and setup (oral explanation 2026-11-04, reaffirmed 2026-11-05):** While the hourly trend is moving toward its **target line 2–4**, inspect the latest locally accelerated **5m directional leg** for a potential counter-move (e.g. after a 5m upward acceleration near the hourly target line, look for a correction/reversal SHORT). Number the local extrema **backwards from the newest extreme**: most recent **4 → 3 → 2 → 1**; construct the 5m sloping breakout boundary through **points 1 and 3**. Fit the boundary to the actual extremes so **intervening wicks do not protrude across the candidate line before the breakout**; the emerging breakout itself is an exception. The **fourth extreme may be the still-forming candle's current high/low**, so it may be *shown provisionally* using only then-observed prices, but not retrospectively finalized or treated as a confirmed closed pivot. The **entry trigger** is a full **5m candle CLOSE beyond the breakout boundary**, followed by a candidate entry at the **OPEN of the next 5m candle**; an intrabar wick alone is not a confirmed entry. Consolidation/pressure toward the boundary and increased volume are **optional supporting signs**, not independently mandatory filters absent further owner definition. The setup is **not** generic price acceleration, is **not** the blue continuation slope's opening-based trigger, and is **not** by itself proof that the H1 trend has structurally broken behind the `приор`. Preserve this label, geometry, timing and reversal context verbatim in research examples; quantitative definition of the 'last acceleration', provisional-point handling and confirmation evidence remain for causal fixture validation.
* **Priority and target-line bounce condition — owner clarification 2026-11-05:** **Trading with the established H1 trend is the preferred default** (including breakout of the blue M5 reference/signal slope). The **countertrend «последнее пятиминутное ускорение»** is intended to be traded **primarily as a bounce from the H1 target line (2–4)**, **when its local M5 point 4 already TOUCHES the time-evaluated H1 target line or is CLOSE to it**. This point-4 proximity/contact is the owner's primary context for selecting this countertrend setup, **not** an instruction to trade arbitrary M5 accelerations elsewhere. For an H1 uptrend, this is a potential SHORT bounce down from the upper target; for an H1 downtrend, a potential LONG bounce up from the lower target. Contact/proximity alone is **not an entry fill or confirmation**: apply the distinct confirmed M5 breakout/next-open trigger already stated above, and keep this against-trend setup separate from with-trend blue-line continuation. The owner has **not specified a numerical distance tolerance**, so do not invent a percentage, ATR multiple, or wick-distance threshold or treat proximity as a validated scanner gate until examples and causal tests define it. Record point-4 timestamp/price, time-evaluated H1 target price and distance as research features, and use the owner's existing reference screenshots for visual acceptance before parameterizing the rule.
* **H-017 local-only capital/STOP/RR rule — OWNER DECISION 2026-11-05:** The experimental offline **SIMULATION** starts with **200 USDT** and **20 non-overlapping allocation slots of 10 USDT each**, for at most **20 simultaneous open positions**; entry fees are charged inside the slot budget, no leverage or PAPER capital is assumed. Long structural STOP may sit **one known price tick below an already confirmed relevant low**, short STOP **one known price tick above a confirmed high**, **only when the resulting STOP distance relative to the anticipated entry is strictly less than 0.7%**. When distance is >=0.7%, structural extremum/tick is unavailable, or the candidate does not provide a defensible price beyond the extremum, fall back to a fixed STOP at **exactly 0.7% of anticipated entry** (below LONG, above SHORT); do not infer a tick or widen the STOP. Require a *known existing structural target* giving **gross potential reward/risk >=1.0** from entry to target vs entry to STOP; do not fabricate a target at 1R if the owner's target line/wave objective is missing or insufficient. Re-evaluate 0.7%/1R at the **actual next-bar simulated opening price** and skip if a gap violates either limit. Slippage, commission, equity impacts and per-symbol minimum lot constraints remain separate realistic execution constraints; gross 1R does not guarantee net 1R after costs. A slot cannot be reused while occupied; insufficient cash blocks new fills. These are **H-017 candidate risk parameters only**, not the rule to find a trend or entry trigger, and not changes to the main Scanner/Robot/PAPER. Current MARKET_ONLY viewer still produces no fills; the one-symbol candle replay kernel may hold multiple open positions, but a synchronized multi-symbol portfolio backtest is not yet evidenced.
* **Measured-wave post-breakout potential:** Find the largest **already-known/confirmed** wave in the trend under a frozen wave definition. In the owner's illustrated **upward** wave from first to second extreme, the internal-side measurement reaches the **highest candle LOW in that wave** (`max(low)`), **not** its highest high nor necessarily the low of the highest-high candle. This yields a candidate distance from the first/lower pivot. The exact projection anchor after breakout, symmetric bearish rule, tie-breaking and stop/target mechanics remain unresolved; **do not assume** the potential is offset mechanically from breakout price.
* **Prior / `приор` — owner clarification (2026-11-05):** The **purple horizontal level** goes through the **penultimate extreme that touched the principal 1–3 trendline**; in the owner's earlier chart example it was drawn at **68.76 through point 3**. The owner hypothesizes stop concentration beyond that level (e.g. long holders' stops in the illustrated context), but stop placement is not verified. **A mere penetration of the sloping 1–3 line does NOT by itself terminate the hourly trend:** the trend remains active until price **establishes/holds beyond the prior** (`закрепится за приором`), thereby confirming a structural trend break. The exact meaning of confirmation (which candle timeframe, close(s), retest or duration) is **not yet owner-defined**; no arbitrary criterion may be introduced or used for an automatic trend-break decision. Distinguish this **trend-state invalidation role** from the prior's lower-priority optional scalp/acceleration/partial-realization research role: it is **not** a standalone entry, compulsory profit target or automatic add-on. A roughly 50% partial realization was illustrative, not a fixed rule; any risk-budget changes need separate approval.
* **Visible prior level in the local «Машина времени» replay — owner visual-acceptance requirement (2026-11-05):** Mark the `приор` explicitly with a **thin purple horizontal line at the exact price of its qualifying confirmed extremum**, not as a yellow trendline or blue M5 reference. Keep the corresponding extremum/time/price and trend version attributable in replay so the owner can see which level controls structural invalidation and observe candles crossing, closing and subsequently opening relative to it. The level must be visible through its applicable trend segment; when trend state changes, retain old levels as historical annotations rather than silently moving or erasing them. Show the break/confirmation state separately from a mere wick penetration or yellow-line break, using only confirmed closed candles and no future OHLC. This is a **required viewer behavior, not a claim that the current viewer implements it**. Until the owner's pending concrete screenshot defines/validates the break-confirmation and opposite-trend reconstruction case, do not invent a numerical threshold or auto-promote a cross to `TREND_REVERSED`, trading permission or an entry signal.

* **Unified candle-step rewind/forward — owner clarification (2026-11-05):** In «Машина времени», place `◀ Шаг назад` directly beside the existing forward-step control. One step moves exactly one completed M5 candle, with the **same virtual-time cursor** governing candlesticks, newly available yellow H1 / blue M5 geometry, purple prior, DMI, observations and all `SIMULATION` strategy events (signals, entry/exit fills, position state and later trade/report overlays). Rewinding hides events and objects not yet known at the earlier candle close; stepping forward replays their original immutable sequence and prices. Do not erase historical versions from the simulation log or retroactively refit anchors. UI rewind **must never undo or issue real orders**, mutate durable PAPER/Robot ledgers or depend on a running trading account; the current `MARKET_ONLY` mode contains no fills, and trade-event behavior is tested with isolated synthetic SIMULATION fixtures until an offline execution simulator is separately integrated.

* **Data and comparisons:** timestamped source OHLCV (hourly + 5m), versioned confirmed pivots/line endpoints and time-dependent line prices, breakout/open status, target-wave extrema, prior-level location, acceleration, candidate risk and realized MFE/MAE/costs. Compare each mode with simple trendline-only and matched non-signal controls; test geometry/target/prior ablations, missing-signal rates and stale-line failures by symbol and regime.
* **Accelerated historical trade simulator (owner requirement, not yet implemented):** Before the second local PAPER account trades, provide a separate **offline fast-forward market replay** for the experimental strategy. Preload historical Bybit OHLCV; feed the strategy one strictly time-ordered event at a time, without wall-clock candle waits. At a bar open, only that open and **previously closed** bars/confirmed pivots/indicator values may be read; at its close, the full OHLCV becomes available and any close-based decision is eligible **no earlier than the next bar**. For 1h/4h context, release values only after the entire source bar closes; never use a forming higher-timeframe candle's eventual high/low/close or the final pivot geometry. Reproduce signal/position/order lifecycle in **simulation only**, with explicitly configured risk policy, order latency, maker/taker fees, spread, adverse slippage, lot constraints and gap behavior. Within one coarse candle, unresolved STOP-versus-TAKE ordering must be marked ambiguous or use a declared conservative stop-first policy unless finer event-order data is available; never choose the favorable outcome by hindsight. Use a deterministic virtual clock, no real sleeps, controls for step/pause/fast run, isolated in-memory or research-only outputs, immutable trade ledger, PnL/equity/drawdown and missing-data report. No connection to order endpoints, no VPS/PAPER database/credentials mutation. **Strict simulation data/report segregation (owner requirement):** every replay uses a distinct `SIMULATION` source namespace and unique `simulation_run_id`, with its own research-only storage root, trade ledger, position/order identifiers, equity curve and report outputs. The simulator must never read/write the existing first or second PAPER account's trading/reporting database as an output destination, import simulated fills into PAPER executions/Robot trade history, reuse PAPER trade IDs, or append/overwrite normal PAPER CSV/JSON/SQLite reports. PAPER statistics and historical saved trade reports remain unchanged and exclude simulated trades by default. Any optional cross-run comparison must explicitly label and keep `SIMULATION` and `PAPER` cohorts separate; combined realized PnL/balance is forbidden. Fail closed on missing run identity, ambiguous output path, collision with any protected account/report path, or an attempt to write a simulation record into a PAPER ledger. Validate with fixture tests proving unchanged existing PAPER report bytes/rows/fingerprints before and after replay, disjoint identifiers and no accidental aggregation. **Acceptance:** deterministic replay of a known fixture, no-look-ahead tests including 5m/4h boundary cases, costs and gap/stop precedence; measured throughput on a bounded history sample. The owner's target is to process **hours/days/months of market time in minutes of computation**, but benchmark before promising a fixed speed. This is distinct from existing `tests/runtime_replay.py` (runtime event safety) and dedicated MIRROR historical research scripts (setup-specific studies), neither of which is the required full experimental trade replay.
* **Promotion / kill:** only robust holdout and walk-forward after-cost expectancy, causal reproducibility and acceptable tail risk may warrant separately authorized PAPER/shadow study. Reject/narrow when decisions require hindsight extrema, ambiguous candle timing, fragile lines, untradeable corridor or nonpositive incremental outcome.

---

# 7E. EXPERIMENTAL-ROBOT ADX/DMI AND FUTURE PRE-IMPULSE RESEARCH (OWNER 2026-11-04)

## H-018 EXPERIMENTAL DMI CROSSING CLUSTERS AND FOUR-HOUR IMPULSE CONTEXT

**Status:** `HYPOTHESIS / NEEDS VALIDATION`. **Classification:** `EXPERIMENTAL-SETUP CONFIRMATION / MECHANICS_REFINEMENT`, independent from H-017 geometry. **Owner-corrected immediate scope (2026-11-04):** use the **standard ADX/+DI/-DI indicator** initially **only for the second, experimental trendline Robot**, intended to run **locally on either the owner's laptop or desktop PC with its own separate second PAPER account**. Both host types are in scope; this does not authorize concurrent trading processes against that account. These are planned deployment/account boundaries, not claims that an account, local Robot or indicator integration already exists. The **main existing Robot remains untouched**. Any common ADX feature layer for other patterns/robots is a **future possibility only**, not part of this prototype or its near-term acceptance. The local prototype must not reuse/mutate the main Robot's PAPER DB, credentials, orders, positions, service controls, state or admission pathway; separate account/identity, persistence, order endpoints, safety policies and runtime lifecycle must be independently designed and proven before any owner-authorized PAPER trading. Current trade entry, Admission, STOP/TAKE, risk and PAPER/LIVE boundaries remain unchanged.

**Two-PAPER-account trade and report isolation (owner requirement):** Main VPS Robot and experimental local Robot are independent accounting domains. Every trade, candidate, order, fill, fee, funding event, realized/unrealized PnL, equity snapshot and generated report must carry and be validated against its immutable `account_id`/`robot_instance_id` and `environment=PAPER`. Separate credentials, account-bound storage roots/DB identities, trade/order ID namespaces, report destinations, and aggregation defaults are required; same symbol and time do not imply shared ownership. The experimental Robot cannot read/write the main Robot's mutable journals or replace, append to, or recalculate previously saved main-PAPER trade reports. Reports and statistics for each account must include only that account's fills and financial events by default, with independent balances, win rates, PnL, drawdowns and history. A deliberate comparison may show both cohorts side by side with explicit account labels, never combine balances or report a shared realized total. Reject missing/mismatched account identity, cross-account order/report destination or identifier collision before mutation. Test simultaneous same-symbol trades, restart/reconciliation, report export, account selection and unchanged fingerprints/rows/bytes of existing main-PAPER reports. `SIMULATION` remains a third, strictly non-PAPER source namespace, isolated per run as described in H-017. This is an architecture/acceptance requirement only, not a claim of implementation or authorization to create a second account or start trading.

**H-017 entry integration — owner clarified crossing-only scope (2026-11-05):** For every geometric potential entry in H-017, **review the previously specified directional crossings** `+DI ↔ -DI`, `+DI/-DI ↔ ADX`, and `+DI/-DI ↔ numerical 20` as **corroborating evidence**, including single, double and triple event clusters. Geometry remains the primary signal; owner calls crossings an **additional argument**, **not an unconditional entry veto**. Do not invent ADX-strength thresholds, slope filters, time windows, or require all three crossings. Only the experimental trendline strategy is in scope. The 4h crossing study below may enrich evaluation but does not authorize a 4h admission veto or changes to the main VPS Scanner/Robot/PAPER/LIVE.

**Indicator semantics and reproduction:** Green `+DI` represents positive directional movement, red `-DI` negative directional movement, blue `ADX` smoothed directional-trend strength regardless of direction. The owner's working heuristic is blue ADX **below 20 = weak**, **above 20 = strong**; treat threshold and actual predictive value as test candidates, not truth guarantees. Distinguish **a directional DI line** crossing numerical **20** from **ADX itself** crossing 20. Verify OHLC-derived Wilder-style calculation against TradingView DMI (`ta.dmi`) with versioned DI/ADX periods (14/14 as initial candidate, not asserted chart setting).

**Observed crossing hypotheses:** When green `+DI` crosses red `-DI`, blue `ADX`, or its own numerical `20` threshold **upward**, it may signal stronger positive directional movement; upward red `-DI` crossings are bearish analogues. When a DI line is **crossed by** another line from below, or crosses a comparator downward, the owner interprets that side's weakening and potentially opposite impulse. **These are candidate observations, not universal directional laws.** Test single crosses, two crosses (red/green plus numeric 20), and all **three comparator crosses** (opposite DI, blue ADX, numerical 20), both on the **same bar** and on **nearby consecutive bars**; distinguish one large impulse from separate consecutive impulses. Proximity window and comparison thresholds must be frozen prior to holdout. Mere convergence of red, green and blue is a *potential* leading feature, not entry permission.

**4h priority context — explicit owner hypothesis:** Study `240`-minute (4h) DMI crossings/clusters for association with the **largest subsequent price impulses** and test whether 4h context helps **rank** 5m/1h breakout/reference-slope candidates **for the experimental strategy only**. Evaluate ranking versus baseline/no-4h/ADX-only and avoid making a new hard admission veto before evidence. Align all 5m events to **last fully CLOSED 4h candle**; do not read a forming 4h candle's later value in historical backtests. Define top-tail impulse using predeclared horizon and future ATR-normalized excursion in a **label only**, never a feature.

**Deferred independent research, not a prerequisite to the first prototype — go beneath ADX to raw inputs (owner's stated objective):** ADX/DMI is built on **OHLC prices, not volume**. For bar `t`, calculate `upMove=high[t]-high[t-1]`, `downMove=low[t-1]-low[t]`; positive `+DM` is `upMove` only if it is positive and greater than `downMove`; negative `-DM` symmetrically selects `downMove`; `TR=max(high-low, abs(high-prevClose), abs(low-prevClose))`. Wilder-smoothed `+DM/-DM` divided by smoothed `TR` yields `+DI/-DI`; `DX=100*abs(+DI--DI)/(+DI+-DI)` (zero-denominator handled explicitly), and Wilder-smoothed `DX` yields `ADX`. Thus ADX describes normalized **directional range expansion/imbalance**, not traded volume, the order book or a causal explanation of an impulse.

**Later independent pre-impulse research beyond indicator crossings (not a blocker for standard ADX prototype):** From same raw data, test time-causal features such as `+DM/-DM` acceleration, directional dominance and changes in their ratio, `TR/ATR` contraction then expansion, range/body/wick structure, persistence, and relative position to confirmed trendlines — **including features that lead DI or ADX crossovers**. Compare against standard ADX/DMI-only and simple volatility/momentum baselines; use volume, executed trade flow, order-book imbalance or open interest **only as separate additional datasets with verified historical availability**, never pretend they were ADX inputs or causal proof. Study true conditional predictive value, lead time, false positives and incremental information after matched controls.

**Validation protocol:** Historical Bybit OHLCV is accessible through the repository's `bybit_api.py:get_candles` (`pybit.session.get_kline`, optional end-time); use safely paginated versioned history, closed-candle timestamp alignment, consistent symbol/market and indicator warm-up. Build all eligible signals across regimes; define baseline, single/double/triple/near-cross/4h and raw-feature variants **before** holdout. Quantify impulse probability, top-tail recall/precision, timing, MFE/MAE, drift, opportunity loss, fee/spread/slippage/funding-adjusted expectancy and tail drawdown. Use chronological holdout/walk-forward, guard repeated overlapping labels and train/test leakage, report per-pattern and per-timeframe results. A convincing chart or apparently accurate prediction is not an edge.

**Promotion / kill:** Promote **only** stable out-of-sample incremental value in identifying *future* impulses or improving a chosen pattern's after-cost expectancy while preserving risk contracts and separately authorized PAPER/shadow acceptance; narrow/kill if crossings primarily lag the move, 4h context worsens selection, raw features add no value, or effects vanish after leakage/cost/regime controls. No code, Robot, Scanner, deployment or LIVE authorization follows from this research record.

---

# 8. AKEUSDT CASE STUDY

**Status:** `OBSERVATION / HYPOTHESIS SOURCE`, not proof.

User observation: after a strong fall from a local high, AKEUSDT formed a local one-minute box/base near a
Fibonacci extension around `1.618`, recovered, then developed an approximate mirror-support area. Price reportedly
returned and bounced several times, with visually observed moves around 5% during high volatility.

No exact level, percentage, Fibonacci coefficient or reaction count from this example is a universal strategy
parameter. The observation may suffer hindsight, selection and execution-cost bias. It does not establish
profitability.

Research use:

* preserve the original chart and observation-time annotation under
  `training/reference_patterns/AKEUSDT/<CASE_ID>/` if separately supplied and authorized;
* preserve later outcome separately without rewriting the initial interpretation;
* label initial reversal and later repeated-bounce events separately;
* preserve rising-channel interpretation as an H-014 candidate without replacing the H-011 mirror-range
  interpretation; competing labels remain available for later arbitration;
* use the case to seed detector and event definitions, then validate on a broad multi-symbol dataset containing
  positive, negative and ambiguous examples.

Primary question: can the system detect both the initial reversal candidate and the subsequent repeated-bounce
regime without using future information?

---

# 9. TRADE MANAGEMENT

Trade management variants are independently testable policy components. They must be versioned and compared on
the same eligible-entry cohorts, including costs and censored/unresolved outcomes.

| Mechanism | Research definition |
| --- | --- |
| Initial structural stop | Stop derived from the setup's structural invalidation zone plus explicit tolerance and execution assumptions. |
| Hard invalidation | Evidence that the setup premise no longer holds; exits/locks apply even if a softer stop model disagrees. |
| Fixed-R take | Exit at a predetermined multiple of initial admitted risk. R definition must remain stable after entry. |
| Structural target | Target from an opposing zone, pattern structure or liquidity barrier; repository pattern potential is only a baseline candidate. |
| Partial take | Reduce predefined fractions at predefined conditions; remaining-risk accounting must be explicit. |
| Break-even | Move protection to a versioned cost-aware level after a specified event; never assume zero-price PnL equals zero after fees. |
| Trailing stop | Trail by a defined price/volatility distance. |
| Trailing by structure | Trail behind confirmed pivots, zones or other versioned structural evidence. |
| Time stop | Exit when the expected realization window expires without sufficient progress. |
| Volatility contraction exit | Exit or reduce when tradable movement collapses according to a calibrated measure. |

If `STOP -2%` or `TAKE +3%` appears in UX/PAPER configuration, it is a `BASELINE / DEFAULT`, not evidence of an
optimal or profitable strategy. Current Terminal protection mechanics and approved proposal behavior do not select
strategy parameters.

---

# 10. MARKET REGIME FILTERS

Each eligible event stores the regime classification available at decision time. Exact classifiers and thresholds
are `NEEDS VALIDATION`.

* **Trend:** direction and strength across the setup and one or more higher horizons.
* **Volatility:** realized/ATR state, expansion/contraction and percentile relative to the instrument.
* **Liquidity:** executable depth over the intended path, gaps and concentration zones; public L2 is aggregated
  liquidity, not exact queue truth.
* **Spread:** absolute, basis-point and tick-normalized spread at decision and execution.
* **Volume:** local/historical context, expansion/contraction and reliability.
* **Post-impulse state:** displacement, exhaustion, reclaim, mirror formation or ordinary market.
* **BTC/market correlation context:** benchmark direction, beta/correlation stability and market-wide impulse.
* **Abnormal/news-like volatility:** discontinuous, liquidation-like or event-like behavior maintained as a
  separate category; it may be an exclusion, risk-reduction or dedicated cohort, never silently ordinary data.

Filters must be tested for incremental out-of-sample value. A plausible narrative alone cannot justify excluding
losing observations or selecting regimes after the outcome.

---

# 11. TRADE AND SETUP STATE MACHINES

## 11.1 Research trade lifecycle

```text
CANDIDATE
  -> ARMED
  -> ENTRY_PENDING
  -> ACTIVE
  -> MANAGING
  -> PARTIAL_EXIT
  -> EXIT_PENDING
  -> CLOSED
```

`CANDIDATE` has a detected setup but no admitted entry. `ARMED` has satisfied a versioned setup policy and awaits
its trigger. `ENTRY_PENDING` represents order uncertainty and cannot be treated as a fill. `ACTIVE` requires
authoritative fill/position evidence. `MANAGING` applies only approved risk/exit policy. `PARTIAL_EXIT` retains an
authoritative remainder. `EXIT_PENDING` preserves ambiguity and prohibits blind retry. `CLOSED` requires
authoritative flat/outcome evidence.

Alternative transitions include `CANDIDATE/ARMED -> INVALIDATED|EXPIRED`, rejected entry back to an explicitly
defined state, and uncertain execution to `UNKNOWN/RECONCILING` under execution contracts. State names here are a
research model and must be reconciled with domain execution states before implementation.

## 11.2 Mirror-range lifecycle

```text
DISPLACEMENT
  -> EXHAUSTION_CANDIDATE
  -> RECLAIM
  -> MIRROR_FORMING
  -> RANGE_ACTIVE
  -> RANGE_DEGRADED
  -> INVALIDATED
```

`RANGE_DEGRADED` allows observation or risk reduction but no assumption that new entries remain valid. A materially
new formation after `INVALIDATED` receives a new setup instance; history is never rewritten into one continuous
successful range.

---

# 12. HYPOTHESIS REGISTRY

No authoritative numbered registry for `H-001` through `H-010` was found at version 1.0. Those identifiers remain
`RESERVED / UNKNOWN`; they are not backfilled from loosely related historical notes. New entries require an
explicit unique ID and evidence plan.

| ID | Name | Status | Setup | Claim | Required data | Validation method | Promotion criterion | Kill criterion |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| H-001–H-010 | Reserved / unknown | `RESERVED` | Unknown | No claim recorded. | None until defined. | Not applicable. | Approved, non-duplicative hypothesis record. | Identifier remains unused if no authoritative source is recovered. |
| H-011 | Post-Impulse Mirror Range / Mirror-Level Bounce Harvesting | `HYPOTHESIS` | Post-impulse reversal and repeated range bounce | A reclaimed mirror zone in a validated volatile range can support repeatable post-cost bounce trades. | State transitions, zone/range geometry, reactions, entries/exits, regimes, costs, MAE/MFE. | Event study, mode-specific historical test, holdout, walk-forward, PAPER/shadow. | Positive robust post-cost expectancy and controlled tail risk across held-out symbols/regimes, followed by PAPER and shadow gates. | Non-positive robust expectancy, economically untradeable width, unstable definition or unacceptable tail loss. |
| H-012 | Structural Ladder Accumulation | `HYPOTHESIS` | Exhaustion/reversal accumulation | A fixed-risk structural/volatility ladder improves risk-adjusted outcomes versus a single-entry control. | Leg plan/fills, structural levels, ATR, average entry, risk, MAE/MFE, costs and outcomes. | Matched-event comparison of equal, structural, ATR and single-entry variants with bootstrap uncertainty. | Repeatable out-of-sample improvement without higher admitted/tail risk and with operationally feasible fills. | No improvement after costs, increased tail risk, excessive missed/full-fill dependency or rule instability. |
| H-013 | Mirror Level Touch Decay / Touch Conditional Expectancy | `HYPOTHESIS` | H-011 bounce events | Bounce expectancy changes as a function of touch number; direction of change is unknown. | Touch fields in section 7 plus range/regime controls. | Conditional event study for touch 1/2/3/4+, clustered uncertainty, holdout and sensitivity tests. | Stable, actionable conditional effect with adequate sample size and out-of-sample replication. | No distinguishable effect, effect disappears under controls/costs, or sample dependence makes it unusable. |
| H-014 | Post-Impulse Channel Midline Harvesting | `HYPOTHESIS` | Post-impulse rising/falling channel | Channel-fraction entry with midline-first realization may outperform absolute-extreme entry or full opposite-boundary targeting after costs. | Channel version/boundaries/midline, normalized position, entry bin, ladder variant, exit policy, invalidation, fills, costs, MAE/MFE and outcomes. | Mode-specific event study and matched policy comparison across holdout symbols/regimes, then walk-forward and PAPER/shadow gates. | Robust positive post-cost expectancy with acceptable tail risk and an out-of-sample advantage over frozen control policies. | No robust advantage, insufficient harvestable width, unstable/no-look-ahead channel definition or unacceptable fill/tail-risk behavior. |
| H-015 | Rounded Deceleration Breakout / Parabolic Compression Reversal | `HYPOTHESIS` | Post-bearish-impulse nonlinear deceleration/compression | Measured curvature/deceleration followed by bullish structural breakout may have distinguishable post-cost expectancy, and curvature may or may not add information beyond deceleration alone. | Versioned fit/derivatives, slopes and decay, velocity, swing/ATR/range/volume contraction, breakout/retest, regime/liquidity, entry/exit variant, MAE/MFE, costs and outcome. | Curvature-versus-deceleration ablation and matched-control event study, then holdout, walk-forward, sensitivity and PAPER/shadow. | Robust post-cost result plus stable out-of-sample incremental value for the retained feature model with acceptable tail risk. | No incremental/stable effect, look-ahead-dependent geometry, non-robust parameters, or failed post-cost/tail-risk gates. |
| H-016 | Unprepared Breakout Deep Retest / "Naked" Breakout Candle | `HYPOTHESIS` | Cross-pattern breakout/retest behavior | Abrupt breakout without preceding accumulation may have a higher near-term deep-retest or failed-breakout probability than matched prepared breakouts. | Accumulation score, boundary/level metadata, breakout candle/volume/velocity, return timing, penetration, acceptance side, MAE/MFE and costs. | Matched-control event study by level/pattern/regime, then holdout, walk-forward and sensitivity analysis. | Stable economically actionable difference versus frozen matched prepared-breakout controls without hindsight-dependent definitions. | Effect disappears under controls/costs, definition is unstable/look-ahead-dependent, or no robust actionable difference remains. |
| H-017 | Hourly Trendline / 5m Reference-Slope Trades | `HYPOTHESIS` | Converging hourly lines and 5m slope entries | Distinct bounce, breakout, continuation and target-reversal modes can add after-cost value if built without hindsight. | Frozen hourly/5m lines, pivots, break/open, wave/potential, prior, event times, costs, MFE/MAE. | Mode-specific matched controls, no-look-ahead replay, holdout and walk-forward. | Stable after-cost improvement and implementable confirmed geometry with acceptable risk. | Hindsight dependency, unstable line rules, no incremental post-cost result. |
| H-018 | Experimental-Robot DMI Crossings and 4h Impulse Context | `HYPOTHESIS` | Experimental trendline strategy (second local PAPER Robot) | Standard ADX/DMI crossings and 4h context may improve selection of experimental 5m signals; raw OHLC precursors and shared use across other robots are deferred research. | Time-causal 5m/1h/4h OHLC, Wilder DI/ADX, cross events, lead times, top-tail impulse labels, costs, setup identity. | Matched DMI-only/no-4h controls, crossover ablations, raw-input feature study, holdout/walk-forward. | Stable out-of-sample lead and incremental after-cost signal value without harmful missed opportunities. | Lag-only explanation, poor precision, leakage, nonrobust features or no improvement. |


## 12.1 Research knowledge retention and reuse — owner 2026-12-01

[Owner decision and initial evidence index](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7307187419):
retain negative, inconclusive and positive findings from every research direction. A failed promotion gate
rejects the tested variant under its documented conditions, not every possible use of its component features.

Use existing owning issues/PRs and `DOCUMENTS/research/` for evidence and reusable artifacts. This registry links
to those records rather than duplicating reports or introducing another database or execution engine.
Record the exact hypothesis/rule version, source data and availability, experiment/code/config identity,
population and period, causal decision clock, baseline/holdout, measured results and actual or missing cost
assumptions, limitations, and potential reuse. Distinguish `NOT_SUPPORTED_IN_TESTED_CONDITIONS`,
`INSUFFICIENT_EVIDENCE` and supported findings; these are research-result descriptors, not production permissions.
Keep compact reproducible artifacts and verified dataset locations/checksums when available. Do not claim that
unverified local archives are retained, commit bulky raw feeds to Git, or publish private account data/secrets.
Preserve original findings when testing a different version or application.

Before a new investigation, consult relevant earlier findings. Reuse causal feature definitions, validated data
processing and appropriate evidence for new combinations, risk controls, entry or exit mechanisms, but do not
promote an unsuccessful feature as a trading rule without fresh applicable validation. Reused data is not an
untouched holdout. Repeat a parked experiment only for a materially new question, independent evidence or a
changed mechanism; never retune a failed holdout and present it as independent proof.

Initial pointers (full methods and limits in owning records):

- Liquidation decay/counterflow: [minute experiment](https://github.com/svobodaXXI/BybitScanner/pull/321#issuecomment-7305607472),
  [frozen 10-second holdout](https://github.com/svobodaXXI/BybitScanner/pull/321#issuecomment-7306617384).
  No incremental net edge demonstrated; park the tested variants, retain data and protocol.
- Forced-flow price-impact collapse / L2 replenishment: [exploratory event](https://github.com/svobodaXXI/BybitScanner/pull/321#issuecomment-7306944522)
  and [L2 inspection](https://github.com/svobodaXXI/BybitScanner/pull/321#issuecomment-7307156680).
  Insufficient independent evidence; possible future absorption context, not proof of participant intent.
- [Box early exit](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7303245681):
  tested aggregate exit result worsened; possible different use in pending-entry management remains unproven.
- [Turnover decay](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7304797418),
  [relative strength](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7304933503),
  [hourly concentration](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7305161259):
  no reproducible incremental benefit demonstrated in tested cohorts.
- H-018: [cascade result](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7305680294)
  and [causal calculation reuse](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7305773935);
  distinguish reusable computational correctness evidence from unproven trading edge.
- [Risk research and integration proposals](https://github.com/svobodaXXI/BybitScanner/issues/1306#issuecomment-7303697019):
  retain negative results alongside prospective changes.

Owning tracks maintain their records; the shared index stays compact. No automatic reactivation, additional
research gate, runtime authority, release, LIVE or reward follows from retention. Preserve existing approval
and safety requirements and continue current delivery priorities.


---

# 13. VALIDATION METHODOLOGY

## 13.1 Dataset and leakage controls

Build an immutable, versioned event dataset from information available at detection/decision time. Preserve all
eligible events, not only notified, traded or successful cases. Store algorithm/config/data versions and separate
features-at-decision from later outcome labels.

`LOOK_AHEAD_LEAKAGE_FORBIDDEN`: future candles, final extrema, later range boundaries, realized outcome or hindsight
labels must never alter the historical decision features. Closed-candle rules apply wherever the setup requires
closed candles. Intrabar/microstructure strategies need event-time ordering and explicit latency.

Use chronological train, validation and untouched holdout periods; walk-forward evaluation; purging/embargo where
overlapping horizons leak information; per-symbol and cross-symbol reporting; and regime stratification. Symbol
selection and delist/survivorship treatment must be documented.

## 13.2 Execution realism

Include maker/taker fees, funding, spread, realistic slippage, partial fills, minimum/step constraints and explicit
latency assumptions. Market simulation must use executable-side liquidity where available. A Limit touch is not a
guaranteed fill. Report results before and after all costs, with the after-cost result controlling promotion.

## 13.3 Robustness

Freeze primary definitions and metrics before holdout evaluation. Test parameter neighborhoods and report
sensitivity surfaces rather than selecting a single lucky point. Correct for repeated trials/model selection where
material. Use bootstrap or Monte Carlo when appropriate, preserving serial/event clustering and tail dependence.
Compare every complex rule against simple baselines and ablations.

## 13.4 Required metrics

At minimum report:

* expectancy per trade and per unit risk, with uncertainty;
* profit factor;
* win rate;
* average win and average loss;
* maximum drawdown and drawdown duration;
* MAE and MFE distributions;
* tail loss and adverse percentiles;
* exposure time;
* turnover and number of independent events;
* results after fees, funding, slippage and latency;
* Sharpe/Sortino only where return sampling and distribution make them meaningful.

Also report concentration by symbol, period, regime, side, setup, entry mode and touch number. Aggregate performance
must not conceal a failing subgroup that controls live risk.

---

# 14. PROMOTION PIPELINE

```text
HYPOTHESIS
  -> HISTORICAL_RESEARCH
  -> HOLDOUT_PASS
  -> WALK_FORWARD_PASS
  -> PAPER
  -> SHADOW
  -> TIGHTLY_GATED_MICRO_LIVE
  -> PRODUCTION_CANDIDATE
```

Each transition requires a versioned definition, required dataset, predefined metrics, objective gate result,
residual risks and explicit authorization. Failure returns the hypothesis to revision or kills it; it does not
permit tuning on the holdout and reusing the same data as untouched evidence.

`MICRO_LIVE` requires a separately authorized real-money gate, hard exposure/loss limits, kill switch,
reconciliation and monitoring. `PRODUCTION_CANDIDATE` is still subject to risk and deployment acceptance. No idea
becomes production strategy because it looks compelling on one chart or worked once.

---

# 15. RESEARCH DATA MODEL

The preferred research event is immutable or append-only, with stable IDs and explicit schema/algorithm versions.
Fields below are desired before implementation design; names and storage are not yet contracts.

## 15.1 Identity and provenance

* `event_id`, `candidate_id`, `setup_instance_id`, `trade_id`;
* `symbol`, `timeframe`, `setup_id`, `hypothesis_id`, `pattern`, `pattern_version`;
* `entry_mode`, `regime`, `direction`;
* `detection_time`, `source_candle_time`, `signal_time`, `order_time`, `fill_time`;
* data source, detector/config/schema versions and feature provenance.

## 15.2 Structure, context and intent

* geometry/boundary references, validation, quality and confirmations;
* `entry`, intended and actual fill price;
* `stop`, hard invalidation and `target`;
* intended `WV`, admitted idea risk and aggregate exposure;
* `ladder_plan`, `ladder_leg`, intended/filled leg quantity;
* mirror level/zone lower and upper bounds;
* range high/low, range age and width after expected costs;
* channel boundaries, midline, width, direction, lifecycle and `normalized_channel_position`;
* channel entry-zone/bin, exit-policy variant, primary/runner allocation and harvestable distance after costs;
* rounded-deceleration fit method/type, fit window/version, high/low slope start/end, slope decay, first/second
  derivative or curvature, downside-velocity decay, swing-amplitude contraction and post-impulse age;
* breakout type/displacement/distance, breakout volume ratio, retest flag and H-015 matched-control class;
* Falling Wedge maturity/apex position, lower-edge distance, local rounded-arc/deceleration features, candlestick
  formation identity/version and component OHLC, source timeframe and parent/child aggregation mapping,
  `same_event_aggregation` versus independent higher-timeframe context, confirmation-strength tier, independent
  evidence groups, planned initial WV, confirmation-candle close time, entry trigger, intended entry order type,
  pre-Market executable reference, initial-stop policy, relevant structural extremum, confirmation-candle open,
  stop buffer, `structural_stop_distance_pct`, candidate stop-selector threshold, selected stop policy and selector
  reason, upper-wedge-boundary price/version at admission, expected-reward reference, expected reward distance after
  costs, initial risk distance after costs, `expected_reward_to_risk`, reward-to-risk admission result, actual Market
  fill, entry slippage/latency, `breakout_strength_state`, post-edge velocity, pullback depth, realized fraction,
  retained fraction, retest/rebuild decision, target-path progress, runner policy and trailing/profit-lock state for
  the pre-breakout lower-edge refinement;
* H-016 pre-breakout accumulation/compression score, level/pattern identity, breakout candle ATR/body/wick/close,
  breakout volume/velocity, time-to-return, retest penetration, deep-retest class and acceptance/failure side;
* `touch_number`, penetration, rejection and time since previous touch;
* ATR/realized volatility and volume context;
* spread, liquidity/depth context, BTC/market context and abnormal-volatility flag.

## 15.3 Execution and outcome

* order types, acknowledgements, partial fills, latency and ambiguity/reconciliation states;
* MAE/MFE values and their versioned horizons;
* exit time, exit price, exit mechanism and remaining quantity;
* fees, funding, slippage and realized result before/after costs;
* normalized R outcome, exposure time and turnover contribution;
* invalidation/expiry/exit reason;
* outcome censoring and data-quality flags.

Detection-time fields must remain immutable after the outcome. Corrections append a versioned amendment with
reason rather than overwriting what the system knew.

---

# 16. OPEN RESEARCH BACKLOG

No item below authorizes code.

## P0 — definitions and evidence capture

* H-017: freeze owner-drawn hourly (1–3 / 2–4) anchor, 5m reference-slope, time-of-open, potential and low-priority prior definitions without inventing stop/entry parameters;
* H-018: verify standard ADX/+DI/-DI on Bybit OHLC for the **experimental second local PAPER Robot only**; capture single/double/triple and near-cross clusters and closed-4h alignment. Raw-price precursor investigation and any main-Robot cross-pattern use are **deferred**, not prerequisites for the prototype;

* formalize H-011 mirror-zone detector inputs, zone tolerance and formation identity;
* formalize economically valid range width, independent reactions and invalidation;
* define event dataset, timestamps, eligible-event denominator and cost/latency model;
* define H-013 touch numbering, independence, penetration and outcome horizons;
* define H-012 structural ladder budget, spacing variants and single-entry control;
* formalize H-014 channel identity, no-look-ahead normalized position, economic-width gate and invalidation;
* formalize H-015 decision-time fit, curvature/deceleration features, competing models and matched-control labels;
* complete the Falling Wedge pre-breakout lower-edge refinement: maturity, edge proximity, confirmation-close entry
  trigger, immediate Market execution, `0.5/0.75/1.0 WV` confirmation-strength sizing tiers and independent evidence
  groups, `STRUCTURAL_EXTREMUM_STOP` versus `CONFIRMATION_CANDLE_OPEN_STOP`, structural-stop-distance selector and
  candidate `2%` cutoff, candidate minimum `expected_reward_to_risk >= 1.0` using the contemporaneous upper wedge
  boundary as the primary pre-breakout reward reference, lower-edge rounded-arc and candle-confluence definitions,
  source-to-higher-timeframe candle aggregation mapping, Market slippage/latency tolerance, breakout-strength
  classification, retest-hold rule and trailing/profit-lock logic;
* formalize H-016 decision-time `without accumulation` definition, level/boundary taxonomy, `DEEP_RETEST` threshold
  and prepared-breakout matched controls;
* for H-016, record whole-body-crossing source-time geometry, first-touch campaign terminality, nested Box observations,
  confirmed candle-entry variants and a fixed-ceiling 1:2 cumulative after-cost risk-to-remaining-reward ledger;
  follow `RETEST_BOX_CHAIN_IMPLEMENTATION_PLAN.md` without changing Robot runtime;
* complete an end-to-end Falling Wedge strategy definition with separate context and entry-mode cohorts;
* preserve the AKEUSDT source/reference case only if original evidence and case identity are supplied.

## P1 — comparative validation

* H-017: historical matched event comparison of trendline breakout, bounce, 5m slope continuation and target reversal, with ablations for opposing line/potential/prior and realistic costs;
* H-018: measure 4h DI crossing/cluster strength, precision, lead time and post-cost incremental value **for experimental 5m signals**, versus a no-4h and no-DMI baseline. Only subsequently, as an independent research extension, test early raw OHLC features and possible application to the main Robot; holdout and walk-forward are required before any admission change;

* compare breakout, breakout-plus-retest and pre-breakout/corridor entries without cohort mixing;
* compare Falling Wedge lower-edge entries with versus without bullish engulfing, hammer-plus-confirmation,
  Morning Star and rounded-arc confluence, including correlated-evidence controls;
* compare `0.5`, `0.75` and `1.0 WV` confirmation-strength tiers against fixed-size controls and test whether the
  independent-evidence grouping adds out-of-sample value without merely scaling losses;
* compare immediate confirmation-close Market entry against frozen delayed/pullback and passive-entry controls,
  including fill rate, slippage, missed-move rate and after-cost expectancy;
* compare `STRUCTURAL_EXTREMUM_STOP`, `CONFIRMATION_CANDLE_OPEN_STOP` and the candidate distance-based selector;
  test the `2%` cutoff against neighboring thresholds and volatility-normalized alternatives, and test the candidate
  `expected_reward_to_risk >= 1.0` gate against nearby minimum-R variants, using the upper-wedge-boundary admission
  target as the frozen baseline, including stop-out-then-MFE analysis and volatility/noise sensitivity;
* test whether a higher-timeframe engulfing representation or long lower wick adds incremental information beyond
  the already-known lower-timeframe reversal sequence, without double-counting `SAME_EVENT_AGGREGATION`;
* compare Falling Wedge fixed versus breakout-strength-conditioned partial realization, retest rebuild versus no
  rebuild, candidate `75/25` and `70/30` distributions versus neighboring fractions, and runner/trailing variants;
* test H-016 return-to-level, deep-retest and failed-breakout rates against prepared-breakout and matched-strength
  controls across pattern/level families and regimes;
* compare H-016 single entry versus 3+ risk-capped attempts, Box-only versus Box/L-shape/candle confluence,
  and fixed pattern exits versus partial dynamic-boundary retest; measure execution costs, aborts and incomplete retests;
* evaluate structural pullback and exhaustion/reversal accumulation separately;
* optimize/compare trade-management mechanisms only after a stable eligible-entry dataset exists;
* compare H-014 entry fractions and `MID_100`, `MID_70_TOP_30`, `MID_50_TOP_50`,
  `OPPOSITE_BOUNDARY`, `TRAIL_AFTER_MID` policies, including H-012 ladder interaction;
* compare H-015 entry/exit variants and test `TRUE_CURVATURE` against `DECELERATION_ONLY` plus the five frozen
  matched-control families;
* stratify by trend, volatility, liquidity, volume, spread, BTC context and abnormal volatility;
* define Flag, HS/IHS and Double Top/Bottom labeled datasets and detector-family acceptance gates;
* test candlestick evidence for incremental value and correlated-feature double counting.

## P2 — later extensions

* candidate association/arbitration across overlapping and nested patterns;
* liquidity and public-trade evidence for entry/management timing;
* portfolio correlation, allocation and dynamic exposure research below the 19-WV cap;
* calibrated probability/expectancy models only after deterministic baselines and leakage controls exist;
* shadow and micro-live experiment design with operational kill criteria.

---

# 17. RULE AGAINST STRATEGY DRIFT

Every new trading idea follows this mandatory sequence:

```text
USER OBSERVATION / CASE STUDY
  -> RELATED OR NEW HYPOTHESIS ID
  -> REQUIRED DATASET
  -> PREDEFINED TEST PROTOCOL
  -> STATISTICAL RESULT
  -> PROMOTION, REVISION OR KILL
```

An observation records what was seen and when. It does not rewrite prior data, claim causality or become a rule.
The hypothesis states a falsifiable claim, population, setup and expected effect. The protocol defines eligible
events, splits, metrics, costs and promotion/kill criteria before final evaluation. Only a statistical PASS through
the promotion pipeline may change strategy status.

Any material change to setup identity, entry, sizing, risk, exit or promotion criteria creates a new version and
requires fresh validation. Production behavior must remain reproducible from the promoted version; experimental
features stay default-off and may not silently drift into admission.

---

# 18. OPEN QUESTIONS

1. What exact authoritative capital field should future AUTOPILOT use across PAPER and each Bybit account type, and
   at what refresh/fencing points?
2. What is the per-idea maximum loss and portfolio heat policy beneath the 19-WV exposure ceiling?
3. What deterministic event defines displacement end, exhaustion, reclaim acceptance and a new mirror-range cycle?
4. How many reactions count as independent, and how are zone width and reaction tolerance normalized?
5. Which entry confirmation and minimum post-cost reward rule is primary for each H-011 side and touch cohort?
6. How are overlapping range touches clustered so confidence intervals do not treat dependent events as independent?
7. What outcome horizon and censoring policy define MAE/MFE and a successful bounce?
8. Which single-entry and ladder variants are frozen as H-012 controls before holdout evaluation?
9. Which deterministic, no-look-ahead channel construction and normalization method is admissible for H-014?
10. Which fit family, window and curvature/deceleration ablation can identify H-015 without visual-label or
    look-ahead leakage?
11. Which archived notes, if any, legitimately own H-001 through H-010? Until recovered, the IDs remain reserved.
12. What minimum sample, effect size, uncertainty and tail-risk gates are required for each promotion stage?
13. For Falling Wedge lower-edge pre-breakout entry, does the candidate selector
    `structural_stop_distance_pct <= 2% -> STRUCTURAL_EXTREMUM_STOP; > 2% -> CONFIRMATION_CANDLE_OPEN_STOP` improve
    expectancy per admitted risk versus fixed stop policies, and does the candidate minimum
    `expected_reward_to_risk >= 1.0`, calculated to the contemporaneous upper wedge boundary after costs, improve
    outcomes without excluding too many valid entries? Are both thresholds robust across neighboring values and
    volatility regimes?
14. Which lower-edge candlestick formations add independent value after controlling for wedge maturity, local arc,
    volatility and volume, and how should overlapping candle evidence be deduplicated?
15. When the same reversal appears as Morning Star on a lower timeframe, engulfing on a higher timeframe and a long
    lower shadow on a still higher timeframe, which representation—if any—adds information beyond the shared
    underlying move?
16. What decision-time definition best separates an H-016 unprepared breakout from an ordinary momentum breakout,
    and what normalized depth/timing constitutes a `DEEP_RETEST` rather than normal boundary noise?
17. For the Falling Wedge lower-edge pre-breakout policy, which independent-evidence weighting and tier boundaries
    best separate `0.5`, `0.75` and `1.0 WV` initial sizes, and what maximum adverse Market-entry slippage/latency can
    be tolerated before the confirmation-close entry should be skipped?

---

# 19. REPOSITORY BASELINE TRACEABILITY

Version 1.0 was reconciled against these current facts:

* `DOCUMENTS/ARCHITECTURE.md`: Geometry/Wedge ownership and current pattern labels;
* `DOCUMENTS/PROJECT_CONTRACTS.md`: Geometry, Validation, Pattern and Signal boundaries;
* `DOCUMENTS/CHANGE_REQUESTS/CR-SCANNER-GEOMETRY-001.md`: direction-neutral Geometry and pattern-aware Wedge
  integrity decisions;
* `DOCUMENTS/CHANGE_REQUESTS/CR-TRADING-INTELLIGENCE-001.md`: candidate detector families, candlestick evidence,
  setup separation, Paper/realtime research and no implementation authorization;
* `DOCUMENTS/CHANGE_REQUESTS/CR-TRADING-WORKSPACE-001.md`: WV, 19-WV, account/risk/execution and Terminal mechanics;
* `wedge/classifier.py`, `wedge/detector.py`, `wedge/result.py`, `wedge/potential.py`: current labels, biases,
  result fields and structural-potential baseline;
* `confirmation.py` and `breakout.py`: current breakout, ATR, volume, volatility and retest baselines;
* `training/reference_patterns/`: canonical case-study storage and before/after integrity rules.

Version 1.1 adds the H-014 post-impulse channel research hypothesis and strategy-idea capture support.
Version 1.2 adds H-015 and the BTWUSDT 1m observation with curvature-versus-deceleration controls.
Version 1.3 records the Falling Wedge lower-edge pre-breakout entry and breakout-management mechanics as an existing
setup refinement, including candidate partial-realization, retest-rebuild, explosive-breakout and runner policies.
Version 1.4 adds Falling Wedge lower-edge rounded-arc/candlestick confluence and H-016 Unprepared Breakout Deep Retest,
including the user research aliases `голая свеча` / `наглая свеча`.
Version 1.5 adds Falling Wedge lower-edge initial-stop variants and multi-timeframe candle aggregation handling,
including the rule that one underlying reversal must not be counted as independent Morning Star, engulfing and
higher-timeframe lower-wick confirmations merely because timeframe aggregation changes its visual form.
Version 1.6 adds the Falling Wedge structural-stop-distance selector with a candidate `5%` cutoff between structural
extremum and confirmation-candle-open stop policies, plus explicit validation against neighboring thresholds.
Version 1.7 tightens that candidate selector to `2%` and adds a separate candidate minimum `1:1` expected
reward-to-risk admission gate after costs for Falling Wedge lower-edge pre-breakout entries.
Version 1.8 defines the contemporaneous upper Falling Wedge boundary as the primary pre-breakout expected-reward
reference for that `1:1` gate and explicitly excludes unconfirmed post-breakout potential from admission.
Version 1.10 records owner-defined H-017 trendline/5m-slope research and H-018 **standard DMI for a separate local experimental second PAPER Robot**, with 4h impulse prioritization; raw-input precursors and use in the main Robot are deferred proposals. Documentation only, with no deployed/trading effect.
Version 1.9 adds confirmation-strength-based `0.5/0.75/1.0 WV` initial sizing, closed-confirmation-candle entry
trigger and immediate whole-size Market execution, with no pullback wait and explicit slippage/latency research.
These revisions change documentation only and create no detector, signal, order, risk or runtime behavior.

# END_OF_DOCUMENT