| Row | Grades |
|---|---|
| `ci_revert_proof` | PR branches whose newest revert proof of 7 days found a new or changed test that still passes with the merge base's source. WARN if any, naming up to 10; never FAIL. Else PASS. UNMEASURED with no branch judged. UNKNOWN when a list of verdicts cannot be read whole. NA when PRs do not start `revert-proof.yml` (`agent_pytest.revert_proof`). Detail: `revert_proof_rows.py`. |
