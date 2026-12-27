| Row | Grades |
|---|---|
| `ci_pool_spend_by_member` | What each member was charged for pool boxes over 24 hours and 7 days, in box-hours and in EUR at `linux_runners.price_table_eur_per_hour`. PASS when the record is current: amounts are not graded (hstack#4121). UNMEASURED when it is missing or over 30 min old. UNKNOWN for an unreadable or unpriced line. NA without `pool_served_ledger`. Detail: `pool_spend.py`. |
