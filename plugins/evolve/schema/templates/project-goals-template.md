# Project Goals: {{PROJECT_NAME}}

- **Updated:** {{DATE}}
- **Budget:** Keep <= 80 lines. Every goal MUST tie to a measurable metric or zero-work verification command — no prose wishes.

## North Star
- **Outcome:** <!-- Single measurable end-user or business success predicate -->
- **Verify:** <!-- Runnable test, health check, or metric command in backticks -->

## Priority Order
1. <!-- Highest-priority tie-breaker when subsystem goals compete (e.g., Correctness & funds safety > Latency > Feature breadth) -->

## Subsystems
### <!-- Subsystem Name (e.g., API / Auth / Settlement / UI) -->
- **Metric:** <!-- Numeric target or invariant (e.g., p95 < 300ms, 0 double-charges) -->
- **Verify:** <!-- Exact fail-closed command or live probe (must fail if 0 tests run or silently skipped) -->
- **Alert / Rollback:** <!-- Condition that blocks shipping or triggers rollback -->
