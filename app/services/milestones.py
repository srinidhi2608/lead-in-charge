"""Delivery milestones: Dev complete, then QA automation, then QA sign-off.

The lead plans a date for each milestone in the target dates sheet (``app/services/target_dates.py``). QA sign-off
is the delivery date: without a sheet date it falls back to ADO's own target date (``ado.target_date_fields``).

An item's stage comes only from its ADO state, through the :class:`StageMap`: ``ado.stage_states`` in the YAML, with
the stage the lead picked for a state on the dashboard (table ``state_stages``) on top. A state in neither is in Dev.
The stage says which milestones the item has reached: an item in Dev is working towards Dev complete, an item in QA
automation has reached Dev complete, and so on. The drift engine checks the dates of the milestones still ahead
(``delta_engine.check_milestones``). Everything here is plain Python; no LLM is involved.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app import db
from app.config import STAGE_NAMES, AppConfig, StageStatesConfig

MS_DEV, MS_AUTOMATION, MS_SIGNOFF = "dev_complete", "qa_automation", "qa_signoff"
MILESTONES: tuple[tuple[str, str], ...] = (
    (MS_DEV, "Dev complete"),
    (MS_AUTOMATION, "QA automation"),
    (MS_SIGNOFF, "QA sign-off"),
)
MILESTONE_KEYS: tuple[str, ...] = tuple(key for key, _ in MILESTONES)
MILESTONE_LABELS: dict[str, str] = dict(MILESTONES)

STAGE_DEV, STAGE_AUTOMATION, STAGE_SIGNOFF, STAGE_SIGNED_OFF = "dev", "qa_automation", "qa_signoff", "signed_off"
STAGES: tuple[tuple[str, str], ...] = (
    (STAGE_DEV, "Dev"),
    (STAGE_AUTOMATION, "QA automation"),
    (STAGE_SIGNOFF, "QA sign-off"),
    (STAGE_SIGNED_OFF, "Signed off"),
)
STAGE_LABELS: dict[str, str] = dict(STAGES)
STAGE_ORDER: dict[str, int] = {key: i for i, (key, _) in enumerate(STAGES)}
# The stage an item is in while it works towards each milestone.
STAGE_OF_MILESTONE = {MS_DEV: STAGE_DEV, MS_AUTOMATION: STAGE_AUTOMATION, MS_SIGNOFF: STAGE_SIGNOFF}

# One milestone's status, and an item's overall drift status (the worst of the milestones still ahead).
REACHED, LATE, AT_RISK, ON_TRACK, NO_DATE, DONE = "reached", "late", "at_risk", "on_track", "no_date", "done"
MILESTONE_STATUS_LABELS = {REACHED: "Reached", LATE: "Late", AT_RISK: "At risk", ON_TRACK: "On track",
                           NO_DATE: "No date"}
DRIFT_STATUSES: tuple[tuple[str, str], ...] = (
    (LATE, "Late"),
    (AT_RISK, "At risk"),
    (ON_TRACK, "On track"),
    (NO_DATE, "No date"),
    (DONE, "Signed off"),
)
DRIFT_LABELS: dict[str, str] = dict(DRIFT_STATUSES)
DRIFT_RANK = {LATE: 4, AT_RISK: 3, NO_DATE: 2, ON_TRACK: 1, DONE: 0}

# What ``target_date_field`` says when a date came from the lead's sheet instead of an ADO field.
SHEET_SOURCE = db.MANUAL_TARGET_FIELD
assert db.MILESTONE_KEYS == MILESTONE_KEYS


assert tuple(key for key, _ in STAGES) == STAGE_NAMES
# Where a state's stage came from.
SOURCE_DASHBOARD, SOURCE_YAML, SOURCE_DEFAULT = "dashboard", "yaml", "default"


def fold(state: str) -> str:
    return state.strip().casefold()


@dataclass(frozen=True)
class StageMap:
    """ADO state → delivery stage. States are matched case-insensitively; a state that is in neither list is Dev."""

    yaml: Mapping[str, str] = field(default_factory=dict)  # folded state → stage, from ado.stage_states
    dashboard: Mapping[str, str] = field(default_factory=dict)  # folded state → stage, picked on the dashboard
    names: Mapping[str, str] = field(default_factory=dict)  # folded state → the state as written

    @classmethod
    def build(cls, states: StageStatesConfig, dashboard: Mapping[str, Mapping[str, str]] | None = None) -> StageMap:
        yaml: dict[str, str] = {}
        names: dict[str, str] = {}
        for stage in STAGE_NAMES:
            for state in getattr(states, stage):
                yaml[fold(state)] = stage
                names.setdefault(fold(state), state.strip())
        picked = {key: row["stage"] for key, row in (dashboard or {}).items() if row["stage"] in STAGE_ORDER}
        for key, row in (dashboard or {}).items():
            names.setdefault(key, row["state"])
        return cls(yaml=yaml, dashboard=picked, names=names)

    def stage(self, state: str) -> str:
        key = fold(state)
        return self.dashboard.get(key) or self.yaml.get(key) or STAGE_DEV

    def yaml_stage(self, state: str) -> str:
        return self.yaml.get(fold(state), STAGE_DEV)

    def source(self, state: str) -> str:
        key = fold(state)
        return SOURCE_DASHBOARD if key in self.dashboard else SOURCE_YAML if key in self.yaml else SOURCE_DEFAULT

    def reached(self, state: str) -> int:
        """How many milestones (0–3) an item in ``state`` has reached."""
        return STAGE_ORDER[self.stage(state)]


def load_stage_map(conn: sqlite3.Connection, cfg: AppConfig) -> StageMap:
    """The stage map in effect: the YAML's ``ado.stage_states`` with the dashboard's choices on top."""
    return StageMap.build(cfg.ado.stage_states, db.state_stages(conn))


def milestones_reached(state: str, stages: StageMap) -> int:
    """How many milestones (0–3) an item in ``state`` has reached; later milestones imply the earlier ones."""
    return stages.reached(state)


def stage_for(reached: int) -> str:
    """The stage of an item that has reached ``reached`` milestones."""
    if reached >= len(MILESTONE_KEYS):
        return STAGE_SIGNED_OFF
    return STAGE_OF_MILESTONE[MILESTONE_KEYS[reached]]


def item_stage(state: str, stages: StageMap) -> str:
    return stages.stage(state)


def planned_dates(item: Mapping[str, Any]) -> dict[str, tuple[str | None, str | None]]:
    """``milestone → (date, source)`` for a ``db.list_work_items`` row.

    ``source`` is ``"Manual"`` for a sheet date, the ADO field name for QA sign-off taken from ADO, else None.
    """
    dev, automation = item.get("dev_complete_date"), item.get("qa_automation_date")
    return {
        MS_DEV: (dev, SHEET_SOURCE if dev else None),
        MS_AUTOMATION: (automation, SHEET_SOURCE if automation else None),
        MS_SIGNOFF: (item.get("target_date"), item.get("target_date_field") if item.get("target_date") else None),
    }
