"""Owner-confirmed sequential handoff between independent PAPER installations.

Only the desktop owner can invoke transport callbacks. No copying databases,
implicit Autopilot activation, rollback START, Close All, or mutation replay.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

HEX = re.compile(r"[0-9a-f]{64}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")


class SwitchBlocked(RuntimeError):
    pass


@dataclass(frozen=True)
class Evidence:
    state: str
    build: str
    database: str
    process: str
    version: int
    updated: int
    ready: bool

    @classmethod
    def parse(cls, raw):
        if type(raw) is not dict or set(raw) != {
            "state", "build", "database", "process", "version", "updated", "ready"
        }:
            raise SwitchBlocked("OBSERVATION_UNPROVEN")
        value = cls(**raw)
        if (value.state not in ("RUNNING", "STOPPED")
                or type(value.build) is not str or not SHA.fullmatch(value.build)
                or type(value.database) is not str or not HEX.fullmatch(value.database)
                or type(value.process) is not str
                or (value.state == "RUNNING" and not HEX.fullmatch(value.process))
                or (value.state == "STOPPED" and value.process != "")
                or type(value.version) is not int or value.version < 1
                or type(value.updated) is not int or value.updated < 0
                or type(value.ready) is not bool
                or (value.state == "STOPPED" and value.ready)):
            raise SwitchBlocked("OBSERVATION_UNPROVEN")
        return value


def direction(pair):
    if not pair or set(pair) != {"PC", "VPS"}:
        return None
    pc, vps = pair["PC"], pair["VPS"]
    if (not isinstance(pc, Evidence) or not isinstance(vps, Evidence)
            or pc.database == vps.database or pc.state == vps.state):
        return None
    return ("PC", "VPS") if pc.state == "RUNNING" else ("VPS", "PC")


def same_install(left, right):
    return left.build == right.build and left.database == right.database


def transfer(pair, read, stop, start, progress=lambda _message: None):
    """Precisely one STOP and one START, with fresh proof at every boundary.

    The caller serializes GUI commands and pins both routes. A separate owner
    launching outside this GUI is not a distributed lock participant.
    """
    route = direction(pair)
    if route is None:
        raise SwitchBlocked("DIRECTION_UNPROVEN")
    source, target = route
    progress("Перепроверка обоих контуров")
    current = {name: read(name) for name in (source, target)}
    if current != pair:
        raise SwitchBlocked("CONFIRMED_OBSERVATION_CHANGED")
    if read(source) != current[source]:
        raise SwitchBlocked("CONFIRMED_SOURCE_CHANGED")
    progress("STOP: " + source)
    if stop(source, current[source]) is not True:
        raise SwitchBlocked("STOP_UNPROVEN_NO_START")
    progress("Проверка STOPPED: " + source)
    stopped = read(source)
    if (stopped.state != "STOPPED" or not same_install(stopped, current[source])
            or stopped.version <= current[source].version
            or stopped.updated < current[source].updated):
        raise SwitchBlocked("SOURCE_STOPPED_UNPROVEN_NO_START")
    if read(target) != current[target]:
        raise SwitchBlocked("TARGET_CHANGED_NO_START")
    if read(source) != stopped:
        raise SwitchBlocked("SOURCE_CHANGED_NO_START")
    progress("START: " + target)
    if start(target, current[target]) is not True:
        raise SwitchBlocked("START_UNPROVEN_NO_RETRY")
    final = read(target)
    if (final.state != "RUNNING" or not final.ready
            or not same_install(final, current[target])
            or final.version <= current[target].version
            or final.updated < current[target].updated
            or read(source) != stopped):
        raise SwitchBlocked("FINAL_STATE_UNPROVEN_NO_RETRY")
    return target
