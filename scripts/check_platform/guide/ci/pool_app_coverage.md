| Row | Grades |
|---|---|
| `ci_pool_app_coverage` | Whether the scaler's GitHub App covers the owner of every pool member, read from the settings. FAIL names each other member, which the scaler skips: add its owner to `github_app.installations`. PASS when all are covered or no `github_app` is set. It cannot see which repositories an installation selects. NA without `linux_runners.pool`. Detail: `pool_app_coverage.py`. |
