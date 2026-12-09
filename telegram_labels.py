"""Shared Telegram emoji labels for Scanner and Robot posts."""

from collections.abc import Mapping
import math


SCANNER_EMOJI = "📡"
ROBOT_EMOJI = "🤖"


def mirror_origin_label(source: str | None, pattern: str | None) -> str:
    """Presentation of the proven selected level, independent of retest state."""
    from mirror_levels.levels import SOURCE_PATTERN_BOUNDARY, SOURCE_SWING_ZONE

    if source == SOURCE_SWING_ZONE:
        return "Горизонтальный зеркальный уровень"
    if source == SOURCE_PATTERN_BOUNDARY:
        return "Граница паттерна · " + (
            pattern.strip() if isinstance(pattern, str) and pattern.strip() else "тип не установлен"
        )
    return "Источник не подтверждён"


def mirror_role_label(source: str | None, *, retest_confirmed: bool) -> str:
    """Do not infer a role change from the origin category."""
    from mirror_levels.levels import SOURCE_SWING_ZONE

    if source != SOURCE_SWING_ZONE:
        return ""
    return ("Смена роли подтверждена" if retest_confirmed
            else "Смена роли не подтверждена")



def attached_mirror_metadata(state: object) -> Mapping | None:
    """Read the existing ATTACHED attestation, not rejected decisions or aliases."""
    execution = state.get("execution") if isinstance(state, Mapping) else None
    mirror = execution.get("mirror") if isinstance(execution, Mapping) else None
    return mirror if isinstance(mirror, Mapping) and mirror.get("decision") == "ATTACHED" else None


def mirror_boundary_type_label(mirror: Mapping | None) -> str:
    """Describe the selected attached level, not the host pattern or a fresh chart."""
    from mirror_levels.levels import SOURCE_PATTERN_BOUNDARY, SOURCE_SWING_ZONE

    unknown = "Тип не подтверждён"
    if mirror is None or mirror.get("decision") != "ATTACHED":
        return unknown
    source = mirror.get("mirror_level_source")
    boundary = mirror.get("boundary")
    if boundary is None:
        # A swing zone is horizontal by the canonical source contract.
        return "Горизонтальная граница" if source == SOURCE_SWING_ZONE else unknown
    if source not in (SOURCE_SWING_ZONE, SOURCE_PATTERN_BOUNDARY) or not isinstance(boundary, Mapping):
        return unknown
    slope = boundary.get("slope_per_ms")
    if type(slope) not in (int, float):
        return unknown
    try:
        if not math.isfinite(slope):
            return unknown
    except OverflowError:
        return unknown
    if source == SOURCE_SWING_ZONE and slope != 0:
        return unknown
    # Same zero-slope definition as the canonical frozen Boundary.is_horizontal.
    return "Горизонтальная граница" if slope == 0 else "Наклонная граница"
