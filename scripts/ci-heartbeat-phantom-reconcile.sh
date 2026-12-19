# shellcheck shell=bash
# ci-heartbeat.sh, section 11: the phantom-busy reconciler proper (the branch that runs when the runner
# list parsed and the phantom state dirs are writable). Sourced IN PLACE from that branch (split for the
# size cap, #1489), so it runs as top-level code of ci-heartbeat.sh's shell: same variables, options and
# traps. Its lines keep their original indentation. Not executable on its own.

      # Only page 1 was fetched; a >100-runner roster hides page-2 busy runners.
      append_truncation_problem "$runners_json" runners "phantom-busy runner-list"
      phantom_kicked=()
      # One observation epoch for every runner this tick — the sidecar the shared
      # time-anchor reads/writes below. A non-numeric `date +%s` is surfaced once
      # here; the shared helper then RESETS any streak whose freshness cannot be
      # proven on a bad "now" (round-9 finding 1 — the staleness check is no
      # longer pre-guarded on `$_pnow` numeric, so a bad now fails toward reset,
      # never advances a count), and the per-runner timestamp refresh self-skips
      # (still guarded on `$_pnow` numeric) so the next tick also sees no fresh
      # stamp and treats the streak as stale (fail-safe toward NOT kicking).
      _pnow="$(date +%s)"
      if ! [[ "$_pnow" =~ ^[0-9]+$ ]]; then
        problems+=("phantom-busy reconciler: 'date +%s' returned non-numeric '${_pnow}' — cannot time-anchor phantom streaks this tick; skipping the staleness reset and the per-runner timestamp refresh (fail-safe toward NOT kicking)")
      fi
      # ── Phase 1: verifiability PRE-PASS (round-9 finding 2) ──
      # The kick gate requires >=PHANTOM_THRESHOLD CONSECUTIVE VERIFIED
      # observations across the WHOLE roster. A runner whose tick is UNVERIFIABLE
      # *and* UNKEYABLE — an unreadable plist (cannot derive the root), an
      # unreadable/empty agentName, or an unsafe agentName (round-9 findings 3 &
      # 4) — cannot have just its own counter reset (we do not know the key) and
      # can also HIDE a runner from enumeration, so it poisons the ENTIRE tick,
      # exactly like the fleet-wide JSON-parse / API-list / no-token branches.
      # That verdict MUST precede any mutation: deciding it INLINE (the round-8
      # shape) let an EARLIER runner already at threshold be kicked before a LATER
      # unreadable runner forced the fleet-wide reset, and let runners AFTER the
      # reset re-accrue in the SAME unverifiable tick. So scan every candidate
      # first, collecting the VERIFIED ones into parallel arrays (bash 3.2 has no
      # associative arrays; each plist is read exactly once), and let a single
      # unkeyable runner flip the whole-tick verdict. Word-split on the glob is
      # deliberate (bash 3.2 has no mapfile); it yields whole plist paths.
      _phantom_tick_verifiable=1
      _phantom_cand_proot=(); _phantom_cand_pdir=(); _phantom_cand_agent=()
      for _pp in "$LAUNCH_AGENTS"/actions.runner.${HOST_CI_REPO//\//-}.*.plist; do
        [[ -e "$_pp" ]] || continue
        # Exclude burst plists by matching the burst-plist LABEL shape against the
        # plist BASENAME — NOT the full absolute path (round-14 MEDIUM 2). Matching
        # `*"${BURST_PREFIX}"*` against the whole path let a directory component
        # containing the slug (e.g. a `/Users/<slug>-temp-admin` home) silently skip
        # EVERY base plist, blinding the phantom reconciler. `${_pp##*/}` is the
        # basename; the pattern mirrors §10's burst-plist enumeration glob.
        case "${_pp##*/}" in actions.runner."${HOST_CI_REPO//\//-}"."${BURST_PREFIX}"*) continue ;; esac
        if ! _pprog="$(_read_plist_program "$_pp" 2>&1)"; then
          # Unreadable plist → cannot derive this runner's root or agentName, so
          # its tick is UNVERIFIABLE and its streak is unkeyable. §1 already
          # surfaced the plist error loudly this tick; mark the WHOLE tick
          # unverifiable so no runner (early or late in the roster) can chain a
          # stale streak into a premature kick.
          _phantom_tick_verifiable=0
          problems+=("phantom-busy reconciler: unreadable plist ${_pp} — tick UNVERIFIABLE; resetting ALL phantom streaks and kicking nothing this tick (§1 already flagged the plist error loudly)")
          continue
        fi
        _proot="${_pprog%/bin/*}"; _proot="${_proot%/runsvc.sh}"
        _pdir="$(basename "$_proot")"
        # agentName (the GitHub registration name) from the runner's .runner
        # config — written with a UTF-8 BOM, so decode utf-8-sig.
        _pagent="$(python3 -c '
import json, sys
print(json.load(open(sys.argv[1], encoding="utf-8-sig")).get("agentName", ""))
' "$_proot/.runner" 2>"$HB_DIR/.runner-parse.err")"
        if [[ -z "$_pagent" ]]; then
          # UNVERIFIABLE and UNKEYABLE (the streak is keyed by the very agentName
          # we cannot read), same shape as the unreadable-plist branch: poison
          # the whole tick rather than let an unreadable-.runner tick chain a
          # stale streak into a premature kick.
          _phantom_tick_verifiable=0
          problems+=("phantom-busy reconciler: cannot read agentName from ${_proot}/.runner ($(head -1 "$HB_DIR/.runner-parse.err" 2>/dev/null | tr -d '\r')) — ${_pdir} tick is UNVERIFIABLE; resetting ALL phantom streaks this tick")
          continue
        fi
        # agentName safety guard (round-8 finding 1 + round-9 findings 3 & 4):
        # agentName is read from `.runner` and used VERBATIM as the streak-counter
        # (and timestamp-sidecar) FILENAME under PHANTOM_DIR, so an unsafe value is
        # BOTH a path-traversal risk AND an unkeyable streak. `*/*` rejects every
        # path separator — which already covers every `..` traversal component,
        # since a `..` component is always slash-bounded (`../x`, `x/..`, `x/../y`).
        # `.*` rejects every leading-dot / hidden name (`.`, `..`, `.mac-2`): a
        # hidden counter file would SURVIVE `_phantom_reset_all`'s `$PHANTOM_DIR/*`
        # glob (which skips dotfiles) and hoard a streak the fleet-wide reset can
        # never clear (round-9 finding 3). A legitimate GitHub runner name is
        # never hidden and never contains a separator. An unsafe name is
        # UNKEYABLE, so — like a `../../victim` corrupting one runner's .runner for
        # a single tick (round-9 finding 4) — it poisons the whole tick, which
        # resets ALL streaks (INCLUDING this runner's PRIOR, correctly-keyed
        # counter) so a later restored candidate cannot jump straight to the
        # threshold. `-*` rejects a leading dash: agentName is also passed to the
        # busy-name `grep` below, and macOS grep parses a leading-dash argument as
        # OPTIONS (`--version` returns success regardless of input), manufacturing a
        # false phantom streak and a kickstart (round-10 finding 3; the grep also
        # gets a `--` end-of-options as defense in depth). `*[[:cntrl:]]*` rejects
        # any control character (newline/CR/tab) — never in a real runner name and
        # a corruption risk in every downstream use. A NUL cannot reach here — bash
        # command substitution truncates at the first NUL — so the
        # separator/dot/dash/control check is the complete guard.
        case "$_pagent" in
          */* | .* | -* | *[[:cntrl:]]* )
            _phantom_tick_verifiable=0
            problems+=("phantom-busy reconciler: agentName '$(printf '%s' "$_pagent" | tr '\n' ' ' | tr -d '\r')' from ${_proot}/.runner is not a safe single filename (path separator, '..' traversal, leading dot, leading dash, or control character) — tick UNVERIFIABLE; resetting ALL phantom streaks this tick (path-traversal guard, extended to reject leading dash / control chars for grep-option-injection safety)")
            continue
            ;;
        esac
        # Duplicate agentName across two plists (round-15 HIGH 2): Phase 2 keys the
        # streak counter SOLELY by agentName ($PHANTOM_DIR/$_pagent), so two plists
        # sharing a name increment ONE counter twice in a single tick and reach the
        # >=PHANTOM_THRESHOLD kick gate in fewer than PHANTOM_THRESHOLD *consecutive*
        # ticks. It is also UNKEYABLE (which plist owns the streak?), so — like the
        # unsafe-agentName case above — it poisons the whole tick. Scan the already
        # collected candidates for the same name BEFORE pushing this one.
        _dup=0; _dci=0
        while [[ "$_dci" -lt "${#_phantom_cand_agent[@]}" ]]; do
          if [[ "${_phantom_cand_agent[$_dci]}" == "$_pagent" ]]; then _dup=1; break; fi
          _dci=$(( _dci + 1 ))
        done
        if [[ "$_dup" -eq 1 ]]; then
          _phantom_tick_verifiable=0
          problems+=("phantom-busy reconciler: duplicate agentName '$(printf '%s' "$_pagent" | tr '\n' ' ' | tr -d '\r')' across two plists (this ${_pdir} and an earlier candidate) — the streak counter is keyed by agentName alone, so it would double-count in a single tick and reach the kick gate in fewer than ${PHANTOM_THRESHOLD} consecutive ticks; tick UNVERIFIABLE, resetting ALL phantom streaks this tick")
          continue
        fi
        _phantom_cand_proot+=("$_proot")
        _phantom_cand_pdir+=("$_pdir")
        _phantom_cand_agent+=("$_pagent")
      done
      # Vanished-runner guard (round-10 finding 2): the pre-pass above only sees
      # plists that EXIST this tick. A runner mid-streak — with a counter under
      # PHANTOM_DIR — whose plist DISAPPEARS for one tick, then reappears within
      # PHANTOM_STALE_SECS, would otherwise skip a verification tick yet keep its
      # streak and chain candidate,GAP,candidate,candidate straight to the kick
      # threshold on a NON-consecutive streak. A tracked counter with NO enumerated
      # runner this tick IS exactly that missing observation, so it poisons the
      # whole tick like an unreadable plist: reset ALL streaks and kick nothing.
      # (Counters live directly under PHANTOM_DIR; the `.ts` sidecar dir is a
      # dotfile the `$PHANTOM_DIR/*` glob skips, so only real counters are scanned.
      # Indexed comparison — an agentName may legally contain spaces.)
      # `_dir_state` (not a bare `-d`) so an UNREADABLE PHANTOM_DIR cannot fail
      # OPEN here: `[[ -d ]]` passes on an unreadable dir but the `$PHANTOM_DIR/*`
      # glob then lists nothing, so a tracked counter whose plist vanished would go
      # UNDETECTED and Phase 2 could kick on a non-consecutive streak. A blocked dir
      # means the vanished-runner cross-check cannot run, so it poisons the tick
      # (fail closed), exactly like a tracked counter with no plist.
      if [[ "$_phantom_tick_verifiable" -eq 1 ]]; then
        case "$(_dir_state "$PHANTOM_DIR")" in
          absent) ;;
          enumerable)
            for _cf in "$PHANTOM_DIR"/*; do
              [[ -e "$_cf" ]] || continue
              _cf_name="$(basename "$_cf")"
              _cf_seen=0
              _csi=0
              while [[ "$_csi" -lt "${#_phantom_cand_agent[@]}" ]]; do
                if [[ "${_phantom_cand_agent[$_csi]}" == "$_cf_name" ]]; then
                  _cf_seen=1
                  break
                fi
                _csi=$(( _csi + 1 ))
              done
              if [[ "$_cf_seen" -eq 0 ]]; then
                _phantom_tick_verifiable=0
                problems+=("phantom-busy reconciler: tracked runner '${_cf_name}' (streak counter ${_cf}) has NO enumerable plist this tick — its observation is MISSING, so the streak is non-consecutive; tick UNVERIFIABLE, resetting ALL phantom streaks and kicking nothing (a vanished-then-restored runner must not chain a stale streak into the >=${PHANTOM_THRESHOLD}-tick kickstart gate)")
                break
              fi
            done
            ;;
          *)
            _phantom_tick_verifiable=0
            problems+=("phantom-busy reconciler: streak-counter dir ${PHANTOM_DIR} is NOT enumerable (unreadable/unsearchable) — cannot cross-check tracked counters against enumerated plists, so a vanished-then-restored runner could chain a stale streak into the >=${PHANTOM_THRESHOLD}-tick kickstart gate; tick UNVERIFIABLE, resetting ALL phantom streaks and kicking nothing")
            ;;
        esac
      fi
      if [[ "$_phantom_tick_verifiable" -eq 0 ]]; then
        # A single unverifiable/unkeyable runner poisons the whole tick: reset
        # EVERY accrued streak so no runner (early or late in the roster) can
        # chain an unverified tick into a premature kick, and kick nothing.
        _phantom_reset_all "unverifiable tick (unreadable/unsafe runner in the roster)"
      fi
      # ── Phase 2: MUTATION (verified candidates only) ──
      # Gated on the whole-tick verdict: when the tick was unverifiable the loop
      # body never runs (we reset above and kick nothing), so a single unkeyable
      # runner can NEVER leave an earlier runner kicked. Every candidate here has
      # a readable plist and a safe, keyable agentName. Indexed iteration (bash
      # 3.2 has no associative arrays); the agentName may legally contain spaces,
      # so read each field from its array element, never by re-splitting a joined
      # string. `_pi` advances at the TOP of the body, before any `continue`.
      _pi=0
      while [[ "$_phantom_tick_verifiable" -eq 1 && "$_pi" -lt "${#_phantom_cand_agent[@]}" ]]; do
        _proot="${_phantom_cand_proot[$_pi]}"
        _pdir="${_phantom_cand_pdir[$_pi]}"
        _pagent="${_phantom_cand_agent[$_pi]}"
        _pi=$(( _pi + 1 ))
        _counter="$PHANTOM_DIR/$_pagent"
        _counter_ts="$PHANTOM_TS_DIR/$_pagent"
        # Is GitHub reporting this runner busy? Capture grep's rc explicitly: rc 0
        # = in the busy list; rc 1 = the benign no-match (idle); rc>1 = a FATAL
        # grep status (I/O/exec failure). The old `if ! grep` collapsed rc 1 and
        # rc>1 together, so a fatal grep read a busy runner as idle and REMOVED its
        # counter silently. A FATAL grep (rc>1) cannot VERIFY the phantom state, so
        # — exactly like the indeterminate Worker probe below — it breaks the
        # consecutive-observation invariant and must RESET the streak (round-10
        # finding 1): the old "NOT clearing the streak" let
        # candidate,grep-failure,candidate,candidate reach the >=3 kick gate on a
        # NON-consecutive streak. `--` ends grep option parsing so a leading-dash
        # agentName can never be read as OPTIONS (round-10 finding 3; the Phase-1
        # guard already rejects such names — this is defense in depth).
        printf '%s\n' "$phantom_busy_names" | grep -qxF -- "$_pagent"
        _pbusy_rc=$?
        if [[ "$_pbusy_rc" -gt 1 ]]; then
          # Unverifiable busy state → RESET the streak (same loud-clear contract as
          # the idle / indeterminate-Worker branches) so a stale streak cannot
          # chain across a transient grep glitch into a premature kick.
          # NOTE (round-13 sweep): every streak-counter clear in this pass drops the
          # former `[[ -e "$_counter" ]] && ! rm` guard. `[[ -e ]]` on an unsearchable
          # PHANTOM_DIR reads FALSE (EACCES → "absent"), which would SKIP the rm and
          # leave a surviving streak unreported; `rm -f` is a no-op (rc 0) on a truly
          # absent counter but fails LOUD on an unremovable/unsearchable one — so the
          # bare `if ! rm -f` distinguishes confirmed-absent from cannot-determine.
          if ! _prm_err="$(rm -f "$_counter" 2>&1)"; then
            problems+=("phantom-busy reconciler: cannot reset streak counter ${_counter} for ${_pagent} after a FAILED busy-name grep (rc=${_pbusy_rc}): $(printf '%s' "${_prm_err:-<no stderr>}" | tr '\n' ' ') — a stale streak could trigger a PREMATURE kickstart next episode")
          fi
          problems+=("phantom-busy reconciler: busy-name match FAILED for ${_pagent} (grep rc=${_pbusy_rc}) — cannot determine GitHub busy state; resetting the streak (unverifiable tick) and NOT kicking")
          continue
        elif [[ "$_pbusy_rc" -eq 1 ]]; then
          # idle on GitHub → clear any accrued streak. A clear that FAILS on an
          # EXISTING counter is loud (#4972): a stale surviving counter seeds
          # the next phantom episode early — a premature kick, the forbidden
          # direction.
          if ! _prm_err="$(rm -f "$_counter" 2>&1)"; then
            problems+=("phantom-busy reconciler: cannot clear streak counter ${_counter} for idle ${_pagent}: $(printf '%s' "${_prm_err:-<no stderr>}" | tr '\n' ' ') — a stale streak could trigger a PREMATURE kickstart next episode")
          fi
          continue
        fi
        # GitHub says busy. Is there a live Worker locally? VERSIONED-dir match.
        # Trailing boundary (end-of-arg or whitespace) so a `Runner.Worker.log`
        # tail cannot read as a live Worker and suppress a real phantom kick.
        capture_cmd pgrep -f "$(ere_escape "$_proot")/bin[^/]*/Runner\.Worker($|[[:space:]])"
        _wrc="$CAP_RC"
        if [[ "$_wrc" -eq 0 ]]; then
          # busy WITH a live Worker → healthy → clear streak (same loud-clear
          # contract as the idle branch).
          if ! _prm_err="$(rm -f "$_counter" 2>&1)"; then
            problems+=("phantom-busy reconciler: cannot clear streak counter ${_counter} for healthy-busy ${_pagent}: $(printf '%s' "${_prm_err:-<no stderr>}" | tr '\n' ' ') — a stale streak could trigger a PREMATURE kickstart next episode")
          fi
          continue
        elif [[ "$_wrc" -gt 1 ]]; then
          # Worker probe indeterminate → this tick cannot VERIFY the phantom
          # state, so it breaks the consecutive-observation invariant: RESET the
          # streak (loud-clear contract) so candidate,unverifiable,candidate,
          # candidate can never reach the kick threshold.
          if ! _prm_err="$(rm -f "$_counter" 2>&1)"; then
            problems+=("phantom-busy reconciler: cannot reset streak counter ${_counter} for ${_pagent} after an indeterminate Worker probe: $(printf '%s' "${_prm_err:-<no stderr>}" | tr '\n' ' ') — a stale streak could trigger a PREMATURE kickstart next episode")
          fi
          problems+=("phantom-busy reconciler: Worker probe FAILED for ${_pdir} (pgrep rc=${_wrc}: $(printf '%s' "$CAP_ERR" | tr '\n' ' ')) — cannot confirm ${_pagent} is phantom-busy; not kicking")
          continue
        fi
        # rc==1: busy on GitHub, NO live Worker locally → phantom candidate.
        # Streak read (#4972): a MISSING counter is the benign first tick; an
        # EXISTING counter that cannot be read, or holds garbage, is a LOUD
        # problem and skips the runner — never kick on a streak we could not
        # prove, and never silently restart it (the silent stuck-at-tick-1 /
        # premature-kick failure modes this fix exists to surface).
        _ticks_base=0
        if [[ -e "$_counter" ]]; then
          capture_cmd cat "$_counter"
          if [[ "$CAP_RC" -ne 0 ]]; then
            problems+=("phantom-busy reconciler: cannot READ streak counter ${_counter} for ${_pagent} (rc=${CAP_RC}: $(printf '%s' "$CAP_ERR" | tr '\n' ' ')) — streak unknowable, not kicking and not resetting")
            continue
          fi
          # Validate the RAW content — no whitespace collapsing. tr -d
          # '[:space:]' turned corrupt '1 2' / '1\n2' into '12', which passed
          # the numeric check and could jump the >=3-tick gate to an
          # insta-kick (#4992 review HIGH). capture_cmd's command substitution
          # already strips trailing newlines, so a healthy write reads back as
          # bare digits; anything else IS corruption.
          _ticks_base="$CAP_OUT"
          # Bounded digits only, then an EXPLICIT base-10 normalization before
          # any arithmetic: bash reads a leading-zero '08' as octal and the
          # -ge / $(( )) evaluations abort on it instead of restarting the
          # streak (#4992 round-2 HIGH). 10# forces decimal; the 1-9 digit
          # bound keeps the value far inside intmax so nothing can overflow.
          if ! [[ "$_ticks_base" =~ ^[0-9]{1,9}$ ]]; then
            problems+=("phantom-busy reconciler: streak counter ${_counter} for ${_pagent} holds non-numeric/malformed '$(printf '%s' "$_ticks_base" | tr '\n' ' ')' — resetting the streak to 0 (surfaced, not silent)")
            _ticks_base=0
          else
            _ticks_base=$((10#$_ticks_base))
            if [[ "$_ticks_base" -ge "$PHANTOM_THRESHOLD" ]]; then
              # The writer only ever persists 1..THRESHOLD-1 (the streak
              # resets at the threshold), so a value >= THRESHOLD is
              # corruption or stale state from an older scheme — never a
              # licence to skip the >=3-tick gate. Same loud-restart contract
              # as non-numeric.
              problems+=("phantom-busy reconciler: streak counter ${_counter} for ${_pagent} holds anomalous '${_ticks_base}' (>= threshold ${PHANTOM_THRESHOLD}; the writer never persists that) — resetting the streak to 0 (surfaced, not silent)")
              _ticks_base=0
            fi
          fi
        fi
        # Time-anchor the phantom streak with the SAME shared helper as the §10
        # thrash governor (round-8 findings 2 + 3 + round-9 finding 1). A
        # persisted count of e.g. 2 must NOT survive a reboot/daemon-outage gap:
        # without a FRESH sidecar timestamp the first later candidate tick would
        # chain straight to PHANTOM_THRESHOLD and kickstart on a non-consecutive
        # streak — and neither a corrupt FUTURE-dated timestamp NOR a bad `date
        # +%s` "now" may masquerade as fresh (the helper rejects all three). Reset
        # the count to 0 when the current epoch is non-numeric, or the per-counter
        # timestamp is missing/unreadable/non-numeric/future/stale. The helper now
        # validates the "now" itself (round-9 finding 1), so this call is NO
        # LONGER pre-guarded on `$_pnow` numeric — a bad now flows through to RESET,
        # never past it to advance. Only reset a REAL streak (count>0) — a fresh
        # count==0 needs no note (and a corruption reset above already zeroed it).
        if [[ "$_ticks_base" -gt 0 ]] \
           && ! _pts_why="$(_streak_ts_fresh "$_pnow" "$_counter_ts" "$PHANTOM_STALE_SECS")"; then
          problems+=("phantom-busy reconciler: streak counter ${_counter} for ${_pagent} reset — ${_pts_why}; a stale/corrupt-timestamp/non-numeric-now count cannot chain into the >=${PHANTOM_THRESHOLD}-tick kickstart gate, starting over (surfaced, not silent)")
          _ticks_base=0
        fi
        _ticks=$(( _ticks_base + 1 ))
        if [[ "$_ticks" -lt "$PHANTOM_THRESHOLD" ]]; then
          # Streak write (#4972): a failed write means the streak can NEVER
          # accumulate — the runner would sit phantom-busy forever with the
          # reconciler silently inert. Loud, and skip (nothing else to do).
          if ! _pwr_err="$( { echo "$_ticks" > "$_counter"; } 2>&1 )"; then
            problems+=("phantom-busy reconciler: cannot WRITE streak counter ${_counter} for ${_pagent}: $(printf '%s' "${_pwr_err:-<no stderr>}" | tr '\n' ' ') — the streak cannot accumulate, so ${_pagent} would NEVER be kicked while this persists")
          # Persist THIS observation's epoch alongside the count (the sidecar the
          # time-anchor reads next tick). A failed ts write means the next tick
          # sees no fresh timestamp and treats the streak as stale (fail-safe
          # toward NOT kicking) — loud, but the count still persisted above.
          elif [[ "$_pnow" =~ ^[0-9]+$ ]] \
               && ! _pts_err="$( { echo "$_pnow" > "$_counter_ts"; } 2>&1 )"; then
            problems+=("phantom-busy reconciler: cannot WRITE streak timestamp ${_counter_ts} for ${_pagent}: $(printf '%s' "${_pts_err:-<no stderr>}" | tr '\n' ' ') — the next tick cannot confirm a consecutive streak and will treat the count as stale")
          fi
          continue
        fi
        # Sustained >=PHANTOM_THRESHOLD ticks → kickstart to free the slot, then
        # reset the counter (backoff). --timeout 0: refuse rather than wait/kill
        # if a Worker raced in. A failed backoff-reset is LOUD (#4972): the
        # stale streak would re-trigger a kickstart EVERY tick (spam, the exact
        # thing the reset exists to prevent).
        if ! _prm_err="$(rm -f "$_counter" 2>&1)"; then
          problems+=("phantom-busy reconciler: cannot clear streak counter ${_counter} for ${_pagent} after the kick decision: $(printf '%s' "${_prm_err:-<no stderr>}" | tr '\n' ' ') — the stale streak will re-trigger a kickstart EVERY tick while this persists")
          continue
        fi
        if _pk_err="$(with_timeout 60 "$RUNNER_MAINTAIN" "$_pdir" kickstart --timeout 0 --verify-timeout 20 2>&1)"; then
          phantom_kicked+=("$_pagent")
        else
          problems+=("phantom-busy reconciler: kickstart did not complete for ${_pdir} (${_pagent}) after ${PHANTOM_THRESHOLD} ticks busy-with-no-Worker: $(printf '%s' "${_pk_err:-<no stderr>}" | tr '\n' ' ') — if a real job raced in, --timeout 0 correctly refused and next tick self-clears; otherwise the slot is still held")
        fi
      done
      if [[ "${#phantom_kicked[@]}" -gt 0 ]]; then
        remediations+=("kickstarted ${#phantom_kicked[@]} phantom-busy runner(s) [${phantom_kicked[*]}] — GitHub reported them .busy with a leased job but NO live Runner.Worker for >=${PHANTOM_THRESHOLD} ticks (dead Listener/Worker holding a dispatch slot). Freed job re-queues; janitor retriggers runless heads.")
      fi
