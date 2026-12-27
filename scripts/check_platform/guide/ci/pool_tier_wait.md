| Row | Grades |
|---|---|
| `ci_pool_tier_wait_<tier>` | p90 wait for a box over 7 days, per tier (`review`, `quality`, `control`, `tests`), from sampled GitHub job times. PASS up to `pool_tier_wait_quality_seconds` (quality) or `pool_tier_wait_warn_seconds` (others). WARN past it or if the sample was cut. UNMEASURED without a job. NA when none was served or without `pool_served_ledger`. Detail: `pool_tier_wait.py`. |
