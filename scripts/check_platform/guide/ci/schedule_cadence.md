| Row | Grades |
|---|---|
| `ci_schedule_cadence/<workflow>` | PASS when a run served the `cron` within 3 of its longest intervals, else, its own listing read too, FAIL. A `schedule_catchup.targets` workflow's catch-up dispatch counts; its limit and `freshness_workflow`'s can be longer. NA when disabled or newer than the limit. UNKNOWN when GitHub does not list it or older runs are unread. Detail: `schedule_cadence.py`. |
| `ci_schedule_tick_kick` | Whether the catch-up of missed schedules still runs. PASS when its newest run, of any event, is at most 6 h old. FAIL when it is older or the workflow is disabled; start it with `gh workflow run schedule-catchup.yml --ref <branch>`. UNKNOWN without a readable run. NA without `schedule_catchup.targets`. Detail: `schedule_cadence.py`. |
