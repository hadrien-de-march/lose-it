| Row | Grades |
|---|---|
| `ci_revert_proof` | PR branches whose newest revert proof of 7 days found a new or changed test that passes without the PR's source. WARN if any, never FAIL; else PASS. After the merge a branch leaves once `main` repaired, marked or removed the test. UNMEASURED: none judged. UNKNOWN: a list cut short. NA: `agent_pytest.revert_proof` off, or no test to judge. Detail: `revert_proof_settled.py`. |
