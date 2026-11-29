"""Shared Telegram emoji labels for Scanner and Robot posts."""

from collections.abc import Mapping


SCANNER_EMOJI = "📡"
ROBOT_EMOJI = "🤖"


def mirror_origin_label(source: str | None, pattern: str | None) -> str:
    """Presentation of the proven selected level, independent of retest state."""
    from mirror_levels.levels import SOURCE_PATTERN_BOUNDARY, SOURCE_SWING_ZONE

    if source == SOURCE_SWING_ZONE:
        return "Зеркальные уровни"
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
