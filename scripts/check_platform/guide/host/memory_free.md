| Row | Grades |
|---|---|
| `memory_free_disk/<machine>` | Free disk at the newest measure. FAIL under its floor (this host's default: 20 GiB or more), WARN under what its work needs. Another machine with no floor: WARN at 90 % used, FAIL at 95 %; a CI box also WARN under 8 GiB free, FAIL under 3. PASS otherwise. UNKNOWN: that measure is missing, failed, damaged or over `max_age_hours` old. Detail: `memory_free.py`. |
| `memory_free_ram/<machine>` | Free RAM of each measured machine. This host on macOS: the kernel's pressure level, 1 PASS, 2 WARN, 4 FAIL, another UNKNOWN. Elsewhere FAIL under `ram_floor_gib`, or under 10 % of its RAM, and PASS otherwise. UNKNOWN as above, or when the measure holds no RAM size and no floor is declared. Detail: `memory_free.py`. |
