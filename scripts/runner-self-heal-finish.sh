# shellcheck shell=bash
# runner-self-heal.sh, part 5 of 5 (finish). Sourced by runner-self-heal.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

if [[ "$integrity_failed" -gt 0 ]]; then
  log "INTEGRITY error for ${integrity_failed} runner(s): ${integrity_runners} — configured but unevaluable (unreadable .service / unreadable or empty plist Label / unreadable _diag / unrecordable cancellation-loop observation / a Worker pid whose identity could not be read or that had been recycled), still OFFLINE or unhealable, manual attention required"
fi
if [[ "$kick_failed" -gt 0 || "$kill_failed" -gt 0 ]]; then
  exit 3
fi
if [[ "$integrity_failed" -gt 0 ]]; then
  exit 4
fi
