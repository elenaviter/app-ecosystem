# Python client test coverage

## Baseline measured on 5 December 2026

The run measured commit `82c56457a7a8275edf26d9969896679931e6c03e`,
tree `054f2ee0b403eb5bafd78597f4a37d655a6c8f5b`. Coverage.py collected
line and branch data across four pytest workers and Python subprocesses.
The test outcome was 3,860 passed, 5 failed, and 9 skipped. These numbers
describe that revision and test outcome.

| Area | Statements | Missed | Line coverage | Branch directions | Missed | Branch coverage |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Client | 41,814 | 8,432 | 79.8% | 14,542 | 4,441 | 69.5% |
| Shared contract | 2,583 | 946 | 63.4% | 1,050 | 533 | 49.2% |
| Package root | 2 | 0 | 100% | 0 | 0 | — |
| Total | 44,399 | 9,378 | 78.9% | 15,592 | 4,974 | 68.1% |

The largest gaps, ordered by missed statements plus missed branch
directions, were in `client/store.py` (2,236), `client/cli.py` (1,695),
and `client/relay.py` (1,278). Those modules accounted for 36% of the
combined gap.

The [coverage runner](../packages/project-board/scripts/measure-coverage.sh)
produces per-module line and branch counts and records the measured
revision and test outcome. Use the same revision and counts when comparing
results between runs.
