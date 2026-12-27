| Row | Grades |
|---|---|
| `consumer_size_check/<name>` | Per listed consumer: does the size check run at the push, the merge, on pull requests and on main? PASS when all four do and the newest run on main is green. FAIL names what is missing or the open violation. WARN: no run on main yet. UNKNOWN when a read fails or main was not judged. UNMEASURED with `adopted: false`. Detail: `consumer_size_check.py`. |
