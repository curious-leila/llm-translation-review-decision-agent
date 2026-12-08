"""V3 entry point: same frozen evaluator contracts, with case-failure isolation."""

from __future__ import annotations

import run_day2_formal_development_v2 as runner


runner.OUT = runner.ROOT / "artifacts/day2_formal_v3"


if __name__ == "__main__":
    raise SystemExit(runner.main())
