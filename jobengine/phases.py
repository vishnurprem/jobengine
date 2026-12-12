"""Phase gates (rule R10). Raised by hand in code when Vishnu says "go Phase N" — not a config flag."""

CURRENT_PHASE = 2


class PhaseLocked(RuntimeError):
    pass


def require_phase(n: int, what: str) -> None:
    if CURRENT_PHASE < n:
        raise PhaseLocked(f"'{what}' is enabled in Phase {n}; current phase is {CURRENT_PHASE}.")
