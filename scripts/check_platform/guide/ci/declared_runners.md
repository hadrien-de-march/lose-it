| Row | Grades |
|---|---|
| `ci_declared_runners_online`, `ci_declared_runners_labels` | Whether each permanent runner of `expected_runners` is registered and online, and carries its declared labels. WARN names each that is not, or the label it lacks. No other runner is graded. UNKNOWN when GitHub's list cannot be read whole. NA when none is declared. Detail: `declared_runners.py`. |
