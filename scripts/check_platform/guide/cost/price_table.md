| Row | Grades |
|---|---|
| `cost_pool_price_table` | Only with `linux_runners.price_table_eur_per_hour`: PASS while each server type is counted at no less than the provider's dearest gross hourly price in the newest cost snapshot. FAIL when one is counted lower: the spend ceiling then lets through more than it says. NA when none of them was billed. UNMEASURED without a snapshot. Detail: `price_table.py`. |
