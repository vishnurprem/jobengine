"""Submit gate. Only owner-approved applications, and only from Phase 4 on (R2). The browser work is in apply.py,
which calls this immediately before clicking Submit."""

from __future__ import annotations

from .db import Application, Status
from .phases import require_phase


def assert_submittable(app: Application) -> None:
    require_phase(4, "submit")
    if app.status != Status.approved or app.approved_at is None:
        raise PermissionError(f"application {app.id} is '{app.status}', not approved by the owner")
