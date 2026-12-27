| Row | Grades |
|---|---|
| `looked_after_main/<name>` | The newest decided run of each workflow file among the newest 100 finished runs of the default branch (pull request runs and `agent-pytest.yml` left out; a cancelled or skipped run decides nothing, so the previous one counts). FAIL names each red run and its link. UNMEASURED: no decided run. Detail: `looked_after.py`. |
| `looked_after_prs/<name>` | The open PRs and the oldest one's age. WARN names each one that conflicts or has been green over 4 h without a merge, and says when only the oldest 50 were read. Else UNKNOWN when the checks of one could not be judged, UNMEASURED when GitHub has not settled whether one conflicts, PASS otherwise. Detail: `looked_after.py`. |
| `looked_after_issues/<name>` | The open issues against the fleet goal: under 10 PASS, else FAIL. Detail: `looked_after.py`. |
| `looked_after_version/<name>` | The hstack pin against the newest release, as `consumer_up_to_date`. UNMEASURED with the action to adopt hstack when the repository has no `.hstack.yaml`. Detail: `looked_after.py`. |
