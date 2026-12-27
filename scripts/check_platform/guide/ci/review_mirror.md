| Row | Grades |
|---|---|
| `ci_review_mirror_tag` | Whether every review box carries the newest hstack release tag. PASS when all do, or the tag was staged at most 16 min ago. WARN past that, naming each late box and its last attempt. UNMEASURED before the first record. NA without a review box, or unless `linux_runners.pool_mirror.enabled` is on. Detail: `review_mirror.py`. |
