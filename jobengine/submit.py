"""Submit step. Locked until Phase 4; even then only for owner-approved applications (R2)."""

from __future__ import annotations

from .db import Application, Status
from .phases import require_phase


def assert_submittable(app: Application) -> None:
    require_phase(4, "submit")
    if app.status != Status.approved or app.approved_at is None:
        raise PermissionError(f"application {app.id} is '{app.status}', not approved by the owner")


def submit(app: Application):
    assert_submittable(app)
    raise NotImplementedError("submit is built in Phase 4")
