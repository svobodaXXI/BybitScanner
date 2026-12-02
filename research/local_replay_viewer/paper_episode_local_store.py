"""Explicit owner-imported PAPER episode facts: immutable local research cache.

No VPS requests, credential handling, Robot execution or PAPER DB connection.
Files are addressed only by validated episode ID, not arbitrary request paths.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import tempfile

EPISODE_ID = re.compile(r"te_[a-f0-9]{24}\Z")
MAX_BYTES = 4 * 1024 * 1024


class LocalEpisodeConflict(ValueError):
    pass


def _record(raw: bytes) -> tuple[str, bytes]:
    if not 2 <= len(raw) <= MAX_BYTES:
        raise ValueError("invalid_episode_size")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid_episode_json") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid_episode_json")
    episode_id = payload.get("trade_episode_id")
    if not isinstance(episode_id, str) or not EPISODE_ID.fullmatch(episode_id):
        raise ValueError("invalid_episode_id")
    if (payload.get("ok") is not True
        or payload.get("schema") != "BYBITSCANNER_CLOSED_EPISODE_FACTS_V1"
        or payload.get("namespace") != "PAPER_READ_ONLY"
        or payload.get("account_id") != "paper"
        or payload.get("source") != "PAPER_EXECUTIONS_ATTRIBUTED"
        or payload.get("replay_evidence") != "EXECUTION_FACTS_ONLY_NO_DECISIONS_OR_CANDLES"
        or payload.get("owner") not in ("ROBOT", "MANUAL")
        or not isinstance(payload.get("execution_allocations"), list)
        or not payload["execution_allocations"]):
        raise ValueError("invalid_episode_evidence")
    # Write the exact bytes, not normalized or rounded financial values.
    return episode_id, raw


def _root(directory: Path) -> Path:
    if directory.is_symlink():
        raise ValueError("symlink_archive_forbidden")
    directory.mkdir(parents=True, exist_ok=True)
    if not directory.is_dir():
        raise ValueError("invalid_episode_archive")
    return directory


def _read_exact(path: Path, episode_id: str) -> bytes | None:
    if path.is_symlink():
        raise ValueError("symlink_episode_forbidden")
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError("invalid_episode_file")
    raw = path.read_bytes()
    found_id, _ = _record(raw)
    if found_id != episode_id:
        raise ValueError("local_episode_corrupt")
    return raw


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _box_update(previous: bytes, incoming: bytes) -> bool:
    """Only an exact unchanged autonomous episode plus the new frozen plan.

    The global source_revision may advance independently of this closed
    episode. All other fields, including the complete allocation list and
    existing D2 context, must be identical. This is a local consistency gate,
    not independent cryptographic verification of the remote plan.
    """
    try:
        old, new = json.loads(previous), json.loads(incoming)
        old_revision, revision = old["source_revision"], new["source_revision"]
        if (type(old_revision) is not int or type(revision) is not int
                or not 0 < old_revision <= revision
                or new.get("owner") != "ROBOT" or new.get("cohort") != "ROBOT"
                or "candidate_geometry" in new or "geometry_revisions" in new
                or new["setup_context"]["status"] not in {
                    "D2_STORE_ABSENT", "NO_EXACT_EPISODE_LINK"}
                or new["setup_context"]["geometry_status"] != "NOT_EXPORTED"):
            return False
        old_plan = old.pop("box_plan_geometry", None)
        plan = new.pop("box_plan_geometry")
        old.pop("source_revision")
        new.pop("source_revision")
        if _canonical(old) != _canonical(new):
            return False
        if (not isinstance(plan, dict)
                or plan.get("schema") != "BYBITSCANNER_FROZEN_BOX_PLAN_GEOMETRY_V1"
                or plan.get("source") != "VERIFIED_DURABLE_BOX_PLAN_NOT_ORIGINAL_ARCHIVE"
                or plan.get("trade_episode_id") != new["trade_episode_id"]
                or type(plan.get("source_revision")) is not int
                or plan["source_revision"] != revision
                or plan.get("symbol") != new["symbol"] or plan.get("side") != new["side"]
                or plan.get("side") not in {"LONG", "SHORT"}
                or plan.get("timeframe") not in {"1", "5"}):
            return False
        source = plan["source_candidate_id"]
        if (not isinstance(source, str) or not re.fullmatch(r"box-plan-[a-f0-9]{64}", source)
                or plan.get("robot_candidate_id") != "box-robot-" + source[9:]
                or not isinstance(plan.get("source_snapshot_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", plan["source_snapshot_sha256"])):
            return False
        stamps = [plan[k] for k in ("a_time_ms", "b_time_ms", "decision_time_ms")]
        opened = new["opened_at_ms"]
        if (any(type(x) is not int for x in (*stamps, opened))
                or not 0 <= stamps[0] < stamps[1] <= stamps[2] <= opened):
            return False
        anchors, fib, prices = plan["anchors"], plan["fibonacci"], plan["limit_prices"]
        if (not isinstance(anchors, dict) or set(anchors) != {"a_price", "b_price"}
                or not isinstance(fib, dict) or set(fib) != {"f1", "f1618", "f2618"}
                or not isinstance(prices, list) or len(prices) != 4):
            return False
        for price in (*anchors.values(), *fib.values(), *prices):
            if not isinstance(price, str) or len(price) > 100:
                return False
            number = Decimal(price)
            if not number.is_finite() or number <= 0:
                return False
        if anchors["b_price"] != fib["f1"]:
            return False
        from signal_geometry_snapshot import validate_box_plan_original
        original = plan.get("original_geometry")
        if "original_geometry" in plan and not validate_box_plan_original(
            plan, original, opened_at_ms=opened,
        ):
            return False
        # A later global revision may add the verified original archive, but
        # never replace an existing plan, original snapshot, or economic fact.
        if old_plan is not None:
            if not isinstance(old_plan, dict) or old_plan.get("source_revision") != old_revision:
                return False
            old_original = old_plan.get("original_geometry")
            if "original_geometry" in old_plan and _canonical(old_original) != _canonical(original):
                return False
            excluded = {"source_revision", "original_geometry"}
            return _canonical({k: v for k, v in old_plan.items() if k not in excluded}) == _canonical({
                k: v for k, v in plan.items() if k not in excluded
            })
        return True
    except (KeyError, TypeError, ValueError, InvalidOperation, AttributeError):
        return False


def _mirror_update(previous: bytes, incoming: bytes) -> bool:
    """Authenticated exact-episode enrichment; never replace existing evidence."""
    from signal_geometry_snapshot import validate_snapshot

    try:
        old, new = json.loads(previous), json.loads(incoming)
        old_revision, revision = old.pop("source_revision"), new.pop("source_revision")
        if (type(old_revision) is not int or type(revision) is not int
                or not 0 < old_revision <= revision
                or new.get("owner") != "ROBOT" or new.get("cohort") != "ROBOT"
                or any(k in new for k in ("candidate_geometry", "box_plan_geometry", "geometry_revisions"))
                or new["setup_context"]["status"] not in {
                    "D2_STORE_ABSENT", "NO_EXACT_EPISODE_LINK"}
                or new["setup_context"]["geometry_status"] != "NOT_EXPORTED"):
            return False
        old_original = old.pop("mirror_original_geometry", None)
        original = new.pop("mirror_original_geometry")
        if _canonical(old) != _canonical(new):
            return False
        proof, lineage, geometry = (original[k] for k in
                                    ("verified_signal", "mirror_lineage", "geometry"))
        snapshot = geometry["snapshot"]
        origin = snapshot["mirror_origin"]
        level_id, level_tf, entry_tf = (lineage[k] for k in
                                       ("level_id", "level_timeframe", "entry_timeframe"))
        durations = {"1": 60_000, "5": 300_000, "15": 900_000,
                     "60": 3_600_000, "240": 14_400_000}
        signal, sent, opened = original["signal_time_ms"], geometry["sent_at_ms"], new["opened_at_ms"]
        confirmation_open, confirmation_close = (lineage[k] for k in
                                                  ("confirmation_open_ms", "confirmation_close_ms"))
        archive_id = geometry["signal_id"]
        if (proof["status"] != "PROVEN" or proof["pattern"] != "MIRROR"
                or proof["provenance"] != "DURABLE_ROBOT_TRADE_METADATA_NOT_ORIGINAL_GEOMETRY"
                or proof["evidence_scope"] != "EXACT_ROBOT_CANDIDATE_ENTRY_ORDER_EXECUTION_EPISODE"
                or proof["trade_episode_id"] != new["trade_episode_id"]
                or type(proof["source_revision"]) is not int or proof["source_revision"] != revision
                or not isinstance(proof["candidate_id"], str) or not proof["candidate_id"]
                or proof["candidate_id"] == archive_id
                or proof["source_timeframe"] not in {entry_tf, entry_tf + "m"}
                or not re.fullmatch(r"[a-f0-9]{64}", lineage["candidate_snapshot_sha256"])
                or not re.fullmatch(r"lvl-[a-f0-9]{24}", level_id)
                or not re.fullmatch(r"mirror-origin:[a-f0-9]{24}", archive_id)
                or geometry["schema"] != "BYBITSCANNER_ARCHIVED_SIGNAL_GEOMETRY_V1"
                or geometry["source"] != "ORIGINAL_TELEGRAM_SIGNAL_ARCHIVE"
                or geometry["linkage_basis"] != "EXACT_MIRROR_FROZEN_ENTRY_BREAKOUT_ARCHIVE"
                or geometry["integrity"] != "LOCAL_ARCHIVE_HASH_ONLY_NOT_CRYPTOGRAPHIC_PROOF"
                or any(type(v) is not int for v in (signal, sent, opened, confirmation_open, confirmation_close))
                or not 0 < signal <= sent <= opened
                or not signal <= confirmation_open < confirmation_close <= opened
                or confirmation_close - confirmation_open != durations[entry_tf]
                or origin["level_id"] != level_id or origin["retest_confirmed"] is not False
                or origin["source"] not in {"swing_zone", "pattern_boundary"}
                or (origin["source"] == "swing_zone" and origin["pattern"] is not None)
                or (origin["source"] == "pattern_boundary" and not origin["pattern"])):
            return False
        _, digest = validate_snapshot(snapshot, candidate_id=archive_id,
                                      symbol=new["symbol"], timeframe=level_tf)
        boundary = next(b for b in snapshot["boundaries"] if b["boundary_id"] == level_id)
        if (digest != geometry["sha256"]
                or snapshot["bars"][-1]["open_time_ms"] + durations[level_tf] != signal
                or boundary["kind"] not in {"ray", "horizontal-ray"}
                or (origin["source"] == "swing_zone" and boundary["kind"] != "horizontal-ray")):
            return False
        if old_original is not None:
            if old_original["verified_signal"]["source_revision"] != old_revision:
                return False
            old_original["verified_signal"].pop("source_revision")
            proof.pop("source_revision")
            return _canonical(old_original) == _canonical(original)
        return True
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, StopIteration, ArithmeticError):
        return False


def _with_mirror_original(directory: Path, episode_id: str, base: bytes | None) -> bytes | None:
    supplement = _read_exact(directory / (episode_id + ".mirror-original.json"), episode_id)
    if supplement is None:
        return base
    if base is None or not _mirror_update(base, supplement):
        raise LocalEpisodeConflict("episode_mirror_original_conflict")
    return supplement


def _publish_exclusive(directory: Path, target: Path, exact: bytes) -> bool:
    fd, temp_name = tempfile.mkstemp(prefix=".episode-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(exact)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp_name, target)
        except FileExistsError:
            return False
        return True
    finally:
        Path(temp_name).unlink(missing_ok=True)


def _with_box_plan(directory: Path, episode_id: str, base: bytes | None) -> bytes | None:
    for suffix in (".box-plan.json", ".box-original.json"):
        supplement = _read_exact(directory / (episode_id + suffix), episode_id)
        if supplement is None:
            continue
        if base is None or not _box_update(base, supplement):
            raise LocalEpisodeConflict("episode_box_plan_conflict")
        if suffix == ".box-original.json" and (
            "box_plan_geometry" not in json.loads(base)
            or "original_geometry" not in json.loads(supplement)["box_plan_geometry"]
        ):
            raise LocalEpisodeConflict("episode_box_original_conflict")
        base = supplement
    return base


def _same_episode_at_newer_revision(previous: bytes, incoming: bytes) -> bool:
    """The authenticated bridge may reopen identical evidence after unrelated trades.
    Retain the original bytes and compare every field except the global revision.
    """
    try:
        old, new = json.loads(previous), json.loads(incoming)
        old_revision = old.pop("source_revision")
        revision = new.pop("source_revision")
        return (type(old_revision) is int and type(revision) is int
                and 0 < old_revision < revision
                and _canonical(old) == _canonical(new))
    except (KeyError, TypeError, ValueError):
        return False


def _exit_actions_update(previous: bytes, incoming: bytes) -> bool:
    """Append exact execution labels, never replace any existing evidence."""
    try:
        old, new = json.loads(previous), json.loads(incoming)
        old_revision, revision = old.pop("source_revision"), new.pop("source_revision")
        old_actions = old.pop("robot_exit_actions", None)
        actions = new.pop("robot_exit_actions")
        old_stop = old.pop("robot_breakeven_stop", None)
        stop = new.pop("robot_breakeven_stop", None)
        old_unchanged = old.pop("robot_breakeven_stop_unchanged", None)
        unchanged = new.pop("robot_breakeven_stop_unchanged", None)
        if (stop is not None and unchanged is not None
                or old_stop is not None and old_unchanged is not None):
            return False
        if (type(old_revision) is not int or type(revision) is not int
                or not 0 < old_revision <= revision or old != new
                or new.get("owner") != "ROBOT" or not isinstance(actions, list)
                or not 0 < len(actions) <= len(new["execution_allocations"])):
            return False
        if (old_stop is not None and old_stop != stop
                or old_unchanged is not None and old_unchanged != unchanged):
            return False
        if old_actions is not None:
            if not isinstance(old_actions, list) or len(old_actions) != len(actions):
                return False
            for before, after in zip(old_actions, actions):
                if (not isinstance(before, dict) or not isinstance(after, dict)
                        or {k: v for k, v in before.items() if k != "partial_reason"}
                           != {k: v for k, v in after.items() if k != "partial_reason"}
                        or ("partial_reason" in before
                            and before["partial_reason"] != after.get("partial_reason"))):
                    return False
        seen = set()
        for row in actions:
            eid = row["execution_id"]
            matches = [a for a in new["execution_allocations"] if a["execution_id"] == eid]
            if len(matches) != 1 or eid in seen:
                return False
            allocation = matches[0]
            action = row["action"]
            if ("partial_reason" in row and (action != "WEDGE_PARTIAL"
                    or row["partial_reason"] not in ("PLUS_TWO_R", "IMPULSE_FADE"))):
                return False
            if (allocation["order_id"] != row["order_id"] or allocation["controller"] != "ROBOT"
                    or not ((action == "WEDGE_PARTIAL" and allocation["allocation_role"] == "REDUCE")
                            or (action in ("CATAPULT_FULL", "CATAPULT_REMAINDER")
                                and allocation["allocation_role"] == "CLOSE"))):
                return False
            seen.add(eid)
        if stop is not None:
            if (new.get("cohort") != "ROBOT" or new.get("side") not in ("LONG", "SHORT")
                    or not isinstance(stop, dict)
                    or set(stop) != {"action_id", "partial_execution_id", "occurred_at_ms",
                                    "previous_stop", "stop_price"}
                    or not re.fullmatch(r"robot-be-stop-[a-f0-9]{32}", stop["action_id"])):
                return False
            matches = [a for a in actions if a["execution_id"] == stop["partial_execution_id"]
                       and a["action"] == "WEDGE_PARTIAL"]
            if len(matches) != 1:
                return False
            allocation = next(a for a in new["execution_allocations"]
                              if a["execution_id"] == stop["partial_execution_id"])
            stamp = stop["occurred_at_ms"]
            previous, target = Decimal(stop["previous_stop"]), Decimal(stop["stop_price"])
            if (type(stamp) is not int or not allocation["occurred_at_ms"] <= stamp <= new["closed_at_ms"]
                    or not previous.is_finite() or not target.is_finite() or min(previous, target) <= 0
                    or not (target > previous if new["side"] == "LONG" else target < previous)):
                return False
        if unchanged is not None:
            if (new.get("cohort") != "ROBOT" or new.get("side") not in ("LONG", "SHORT")
                    or not isinstance(unchanged, dict)
                    or set(unchanged) != {"kind", "partial_execution_id", "occurred_at_ms", "stop_price"}
                    or unchanged["kind"] != "NO_CHANGE"):
                return False
            matches = [a for a in actions if a["execution_id"] == unchanged["partial_execution_id"]
                       and a["action"] == "WEDGE_PARTIAL"]
            if len(matches) != 1:
                return False
            allocation = next(a for a in new["execution_allocations"]
                              if a["execution_id"] == unchanged["partial_execution_id"])
            stamp = unchanged["occurred_at_ms"]
            price = Decimal(unchanged["stop_price"])
            if (type(stamp) is not int or not allocation["occurred_at_ms"] <= stamp <= new["closed_at_ms"]
                    or not price.is_finite() or price <= 0):
                return False
        return True
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError, StopIteration):
        return False


def _with_exit_actions(directory: Path, episode_id: str, base: bytes | None) -> bytes | None:
    first = _read_exact(directory / (episode_id + ".exit-actions.json"), episode_id)
    if first is not None:
        if base is None or not _exit_actions_update(base, first):
            raise LocalEpisodeConflict("episode_exit_actions_conflict")
        base = first
    stop = _read_exact(directory / (episode_id + ".be-stop.json"), episode_id)
    reason = _read_exact(directory / (episode_id + ".partial-reason.json"), episode_id)
    # Either optional proof may have been learned first. Retain the exact
    # bytes and accept only a monotonic chain, never merge conflicting facts.
    for chain in ((("stop", stop), ("reason", reason)),
                  (("reason", reason), ("stop", stop))):
        current = base
        for kind, supplement in chain:
            if supplement is None:
                continue
            if current is None or not _exit_actions_update(current, supplement):
                break
            before, after = json.loads(current), json.loads(supplement)
            if "robot_exit_actions" not in before:
                break
            if kind == "stop" and not any(k in after for k in
                    ("robot_breakeven_stop", "robot_breakeven_stop_unchanged")):
                break
            if kind == "reason" and not any("partial_reason" in row
                    for row in after["robot_exit_actions"]):
                break
            current = supplement
        else:
            return current
    raise LocalEpisodeConflict("episode_exit_actions_conflict")


def store_episode(directory: Path, raw: bytes, *, trusted_box_enrichment: bool = False,
                  trusted_revision_reopen: bool = False,
                  trusted_mirror_enrichment: bool = False,
                  trusted_exit_action_enrichment: bool = False) -> str:
    episode_id, exact = _record(raw)
    target = _root(directory) / (episode_id + ".json")
    supplement = directory / (episode_id + ".box-plan.json")
    previous = _read_exact(target, episode_id)
    effective = _with_mirror_original(directory, episode_id,
                                      _with_box_plan(directory, episode_id, previous))
    effective = _with_exit_actions(directory, episode_id, effective)
    if previous is not None:
        if any(exact == old or json.loads(exact) == json.loads(old)
               for old in (previous, effective) if old is not None):
            return episode_id
        if (trusted_revision_reopen and effective is not None
                and _same_episode_at_newer_revision(effective, exact)):
            return episode_id  # no overwrite or replacement of historical evidence
        if trusted_exit_action_enrichment and effective is not None and _exit_actions_update(effective, exact):
            old = json.loads(effective)
            new = json.loads(exact)
            suffix = ".exit-actions.json"
            if "robot_exit_actions" in old:
                stop_fields = ("robot_breakeven_stop", "robot_breakeven_stop_unchanged")
                if not any(key in old for key in stop_fields) and any(key in new for key in stop_fields):
                    suffix = ".be-stop.json"
                elif old["robot_exit_actions"] != new["robot_exit_actions"]:
                    suffix = ".partial-reason.json"
                else:
                    return episode_id
            if not _publish_exclusive(directory, directory / (episode_id + suffix), exact):
                return store_episode(directory, exact, trusted_box_enrichment=trusted_box_enrichment,
                                     trusted_revision_reopen=trusted_revision_reopen,
                                     trusted_mirror_enrichment=trusted_mirror_enrichment,
                                     trusted_exit_action_enrichment=True)
            return episode_id
        if trusted_mirror_enrichment and effective is not None and _mirror_update(effective, exact):
            if "mirror_original_geometry" in json.loads(effective):
                return episode_id  # identical original at a newer source revision
            target_mirror = directory / (episode_id + ".mirror-original.json")
            if not _publish_exclusive(directory, target_mirror, exact):
                return store_episode(directory, exact, trusted_box_enrichment=trusted_box_enrichment,
                                     trusted_revision_reopen=trusted_revision_reopen,
                                     trusted_mirror_enrichment=trusted_mirror_enrichment,
                                     trusted_exit_action_enrichment=trusted_exit_action_enrichment)
            return episode_id
        if not trusted_box_enrichment or effective is None or not _box_update(effective, exact):
            raise LocalEpisodeConflict("episode_identity_conflict")
        old_plan = json.loads(effective).get("box_plan_geometry")
        if old_plan is not None:
            new_plan = json.loads(exact)["box_plan_geometry"]
            if "original_geometry" in old_plan or "original_geometry" not in new_plan:
                return episode_id  # same immutable evidence at a later revision
            supplement = directory / (episode_id + ".box-original.json")
        if not _publish_exclusive(directory, supplement, exact):
            return store_episode(directory, exact, trusted_box_enrichment=trusted_box_enrichment,
                                 trusted_revision_reopen=trusted_revision_reopen,
                                 trusted_mirror_enrichment=trusted_mirror_enrichment,
                                     trusted_exit_action_enrichment=trusted_exit_action_enrichment)
        return episode_id
    if not _publish_exclusive(directory, target, exact):
        return store_episode(directory, exact, trusted_box_enrichment=trusted_box_enrichment,
                             trusted_revision_reopen=trusted_revision_reopen,
                             trusted_mirror_enrichment=trusted_mirror_enrichment,
                                     trusted_exit_action_enrichment=trusted_exit_action_enrichment)
    return episode_id


def load_episode(directory: Path, episode_id: str) -> bytes | None:
    if not EPISODE_ID.fullmatch(episode_id) or directory.is_symlink():
        raise ValueError("invalid_episode_lookup")
    target = directory / (episode_id + ".json")
    if target.is_symlink():
        raise ValueError("symlink_episode_forbidden")
    if not target.is_file():
        return None
    raw = target.read_bytes()
    found_id, _ = _record(raw)
    if found_id != episode_id:
        raise ValueError("local_episode_corrupt")
    return raw

def release_archive_root(here: Path) -> Path:
    """Share facts only across verified installed desktop release layouts."""
    here = here.resolve()
    sha = here.parent.name
    marker = here / "desktop-build-sha.txt"
    if (here.name == "MachineTime" and here.parent.parent.name == "releases"
            and here.parent.parent.parent.name == "MachineTime"
            and re.fullmatch(r"[0-9a-f]{40}", sha)
            and marker.is_file() and not marker.is_symlink()
            and marker.read_text(encoding="ascii").strip() == sha):
        root = here.parent.parent.parent / "paper-episode-facts"
        return root
    return here / "paper-episode-facts"


def recover_release_episode(here: Path, episode_id: str) -> bytes | None:
    """Read immutable facts from verified predecessors, never choose conflicts."""
    root = release_archive_root(here)
    result = load_episode(root, episode_id)
    if root == here.resolve() / "paper-episode-facts":
        return _with_exit_actions(root, episode_id, _with_mirror_original(root, episode_id, _with_box_plan(root, episode_id, result)))
    releases = here.resolve().parent.parent
    for version in sorted(releases.iterdir()):
        if version.is_symlink() or not re.fullmatch(r"[0-9a-f]{40}", version.name):
            continue
        app = version / "MachineTime"
        if app.is_symlink() or not app.is_dir() or release_archive_root(app) != root:
            continue
        raw = load_episode(app / "paper-episode-facts", episode_id)
        if raw is not None:
            if result is not None and json.loads(result) != json.loads(raw):
                raise LocalEpisodeConflict("episode_identity_conflict")
            if result is None:
                result = raw
    if result is not None:
        store_episode(root, result)
    return _with_exit_actions(root, episode_id, _with_mirror_original(root, episode_id, _with_box_plan(root, episode_id, result)))
