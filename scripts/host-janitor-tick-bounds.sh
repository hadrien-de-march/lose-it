# shellcheck shell=bash
# host-janitor-tick.sh, part 1 of 8: the perl with_timeout program and the bounded-probe helpers.
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# A timeout is a safety bound, not a best-effort optimization: an unbounded
# pre-sweeps probe wedges launchd's one-instance slot while holding this lock.
# macOS lacks coreutils timeout, so use perl's alarm as the portable primitive.
# The perl program is DATA, defined once here, so ``with_timeout`` below stays
# a two-line wrapper rather than a shell function carrying an embedded program
# in its body (agent-review MEDIUM on #1688: the function cap counts what the
# reader has to hold in their head, and the perl is a separate language with
# its own control flow).
# Read with the ``read`` BUILTIN, not ``cat``: no external command runs to load
# the program, so nothing on PATH can shadow or wedge the step that creates
# every bound (agent-review HIGH on #1688). ``read -d ''`` returns 1 at end of
# input by design -- that is the only status the ``|| true`` swallows -- and
# the emptiness check right after fails loud if nothing was read.
IFS= read -r -d '' WITH_TIMEOUT_PROGRAM <<'PERL' || true
    use POSIX ();
    use Time::HiRes ();
    sub start_child {
      my ($ready_w) = @_;
      setpgrp(0, 0) or die "with_timeout: could not create process group: $!\n";
      print {$ready_w} "ready\n" or die "with_timeout: readiness write failed: $!\n";
      close $ready_w;
      exec @ARGV or die "with_timeout: could not exec $ARGV[0]: $!\n";
    }
    sub kill_group {
      # Nothing is ever signalled for an undefined or non-positive pid: a pid
      # of 0 would address this whole process group (the tick included), and
      # an undefined one is a child already reaped and forgotten (reap_child).
      my ($pid) = @_;
      return unless defined $pid && $pid > 0;
      kill "TERM", -$pid; select undef, undef, undef, 0.2; kill "KILL", -$pid;
    }
    sub terminate_group {
      my ($pid, $marker) = @_;
      # KILL FIRST. Ending the process group is the safety bound; recording
      # that it happened is bookkeeping. Dying on an unwritable marker -- a
      # read-only or failing temp filesystem -- left the bounded command
      # RUNNING while the wrapper exited, so a timed-out bootstrap could run
      # concurrently with the installer fallback: the exact overlap the bound
      # exists to prevent (agent-review HIGH on #1688).
      kill_group($pid);
      my $recorded = 0;
      if (open my $fh, ">", $marker) {
        $recorded = print {$fh} "timeout\n";
        $recorded &&= close $fh;
      }
      # Loud, and not fatal: the caller reads a missing marker as "not a
      # timeout", so this warning is the only trace of a bound that fired.
      warn "with_timeout: killed the timed-out process group but could not record it in $marker: $!\n"
        unless $recorded;
    }
    sub lifeline_handle {
      # The tick holds the write end of its probe lifeline on descriptor 9 and
      # hands every wrapper the read end on descriptor 8 (open_tick_lifeline in
      # the shell explains why a descriptor, and not a pid, is what ends a
      # probe). Outside the tick -- a harness, the program run on its own --
      # descriptor 8 is closed or is not a FIFO, and then the program behaves
      # exactly as it did before the lifeline existed: the alarm and the
      # forwarded signals bound the probe, and nothing here is touched. The
      # FIFO test is load-bearing: a stray descriptor 8 on a regular file or a
      # device reads EOF at once, and would otherwise end a healthy probe.
      my @st = POSIX::fstat(8);
      return undef unless @st && POSIX::S_ISFIFO($st[2]);
      open(my $fh, "<&=", 8) or die "with_timeout: could not adopt the lifeline on descriptor 8: $!\n";
      return $fh;
    }
    sub lifeline_cut {
      # True once no write end is left: the tick closed it on purpose in
      # cleanup, or the kernel closed it because the tick died -- by a signal
      # the traps handle, or by a SIGKILL that ran no cleanup at all. EOF on a
      # FIFO reaches every holder of a read end the instant the last write end
      # goes, so this needs no pid, no snapshot and no re-check.
      my ($lifeline) = @_;
      my $rin = "";
      vec($rin, fileno($lifeline), 1) = 1;
      my $ready = select($rin, undef, undef, 0.1);
      return 0 unless $ready > 0;
      my $got = sysread($lifeline, my $buf, 1);
      return defined $got && $got == 0;
    }
    my $seconds = shift @ARGV;
    my $timeout_marker = shift @ARGV;
    my $lifeline = lifeline_handle();
    # The write end belongs to the TICK, and only to the tick. A wrapper that
    # kept an inherited copy would hold the EOF of every other wrapper hostage
    # until it exited -- the cut would reach them one probe at a time, in the
    # order the wrappers happened to finish, instead of all at once.
    POSIX::close(9) if defined $lifeline;
    # The child is reaped in ONE masked step that also forgets its pid. After
    # waitpid returns, the number is a name the kernel may hand to anyone, and
    # a TERM/INT/HUP or ALRM handler that still found it in $pid would
    # kill_group a stranger -- the hazard the lifeline removed from the shell,
    # reappearing inside the wrapper (agent-review HIGH on #1688). So no
    # handler can run between the reap and the undef, and every handler treats
    # an undefined $pid as nothing to signal.
    my $pid;
    my $child_status;
    my $reap_mask = POSIX::SigSet->new(POSIX::SIGTERM(), POSIX::SIGINT(), POSIX::SIGHUP(), POSIX::SIGALRM());
    sub reap_child {
      # <flags> is 0 (block) or WNOHANG; returns what waitpid returned. A
      # signal held back by the mask is delivered on unmask, to a handler that
      # then sees no pid.
      my ($flags) = @_;
      my $saved = POSIX::SigSet->new();
      POSIX::sigprocmask(POSIX::SIG_BLOCK, $reap_mask, $saved)
        or die "with_timeout: could not block signals across the reap: $!\n";
      my $got = waitpid($pid, $flags);
      if ($got != 0) {
        $child_status = $got == -1 ? -1 : $?;
        $pid = undef;
      }
      POSIX::sigprocmask(POSIX::SIG_SETMASK, $saved)
        or die "with_timeout: could not restore the signal mask after the reap: $!\n";
      return $got;
    }
    # After a kill, the reap is BOUNDED. A child stuck in uninterruptible kernel
    # I/O takes the KILL but cannot die until that I/O returns, and a blocking
    # wait on it kept this wrapper -- and the tick, and its lock -- wedged past
    # the bound the wrapper exists to enforce (agent-review HIGH on #1688). The
    # promise is the bound, not the reap: the wrapper polls for the cap, then
    # gives the child up, says so, and exits anyway; init reaps it when it dies.
    # The cap comes from the tick (TICK_REAP_CAP_SECONDS, folded into the lock-
    # lifetime budget there) and defaults when the program runs on its own.
    my $reap_cap_seconds = $ENV{WITH_TIMEOUT_REAP_CAP_SECONDS};
    $reap_cap_seconds = 3 unless defined $reap_cap_seconds && length $reap_cap_seconds;
    $reap_cap_seconds =~ /^[0-9]+$/
      or die "with_timeout: WITH_TIMEOUT_REAP_CAP_SECONDS must be a non-negative integer, got [$reap_cap_seconds]\n";
    sub reap_child_bounded {
      # True once the child is reaped (masked, via reap_child); false when the
      # cap passed with the child still held by the kernel.
      my ($cap) = @_;
      my $deadline = Time::HiRes::time() + $cap;
      while (1) {
        return 1 if reap_child(POSIX::WNOHANG()) != 0;
        return 0 if Time::HiRes::time() >= $deadline;
        select(undef, undef, undef, 0.05);
      }
    }
    sub report_unreaped {
      my ($why) = @_;
      warn "with_timeout: $ARGV[0] $why and its process group was signalled, but pid $pid could not be reaped within ${reap_cap_seconds}s (a process in uninterruptible kernel I/O stays until that I/O returns; init reaps it when it dies); exiting without waiting for it, because the bound is the promise and the reap is not\n";
    }
    # The forwarding handlers are installed BEFORE the fork, over a $pid that is
    # still undef. Installing them afterwards left a window -- fork, setpgrp,
    # readiness, possibly the exec itself -- in which a TERM/INT/HUP killed this
    # wrapper by its DEFAULT disposition while the child survived, in its own
    # process group, with no alarm armed yet and now invisible to the
    # shell direct-child cleanup (agent-review HIGH on #1688).
    #
    # Inside the window $pid is undef and there is nothing to kill, so the
    # wrapper simply re-raises and dies -- which is correct, because the child
    # either does not exist yet or is about to find its parent gone. Once $pid
    # is set the closure sees it: the group is killed, and the direct pid is
    # killed too in case setpgrp has not run yet, which is the whole point of
    # arming this early.
    # The forwarded signals are BLOCKED across the fork and the assignment
    # below, then restored. Arming the handlers early is not enough on its own:
    # between fork() returning in the parent and $pid actually being stored,
    # the handler would see an undefined $pid, kill nothing, and re-raise --
    # leaving a child that had already run setpgrp and exec, unbounded, after
    # the wrapper and the shell cleanup were both gone (agent-review
    # HIGH on #1688). Blocking makes fork-and-record a single uninterruptible
    # step; the child unblocks before it execs, so the bounded command runs
    # with the mask it would normally have.
    # The POSIX constant FUNCTIONS, not bare names. Under ``use POSIX ();`` the
    # barewords SIGTERM/SIGINT/SIGHUP are unimported strings, and SigSet->new
    # numified them to signal 0 -- so the mask below blocked NOTHING and the
    # fork-and-record window was exactly as open as before it was "closed"
    # (agent-review HIGH on #1688). The test executes this line and asks the
    # resulting set whether TERM is a member, so a regression is a red test,
    # not a quiet zero.
    my $blocked_while_forking = POSIX::SigSet->new(POSIX::SIGTERM(), POSIX::SIGINT(), POSIX::SIGHUP());
    my $mask_before_fork = POSIX::SigSet->new();
    my $forward = sub {
      my ($received) = @_;
      # ``$pid > 0``, not merely defined. fork() returns 0 IN THE CHILD, and
      # this closure is inherited by it -- so between the fork and the child
      # resetting its handlers, a signal here would have called kill(0, ...),
      # which signals THE ENTIRE PROCESS GROUP: the tick itself, before its lock
      # and credential cleanup could run (agent-review HIGH on #1688). A pid of
      # 0 is never a child to kill; it is this process saying it IS the child.
      if (defined $pid && $pid > 0) {
        kill_group($pid);
        kill "KILL", $pid;
        reap_child_bounded($reap_cap_seconds) or report_unreaped("was cancelled");
      }
      $SIG{$received} = "DEFAULT";
      kill $received, $$;
    };
    $SIG{$_} = $forward for qw(TERM INT HUP);
    pipe(my $ready_r, my $ready_w) or die "with_timeout: pipe failed: $!\n";
    POSIX::sigprocmask(POSIX::SIG_BLOCK, $blocked_while_forking, $mask_before_fork)
      or die "with_timeout: could not block signals across the fork: $!\n";
    $pid = fork();
    if (!defined $pid) {
      POSIX::sigprocmask(POSIX::SIG_SETMASK, $mask_before_fork);
      die "with_timeout: fork failed: $!\n";
    }
    if ($pid == 0) {
      # Belt and braces with the ``$pid > 0`` guard above: the child drops the
      # inherited handlers before it does anything else, so the window in which
      # they could run there at all does not exist.
      $SIG{$_} = "DEFAULT" for qw(TERM INT HUP);
      # Unblock BEFORE exec: a mask is inherited across exec, and the bounded
      # command must not run deaf to the signals its own group is killed with.
      POSIX::sigprocmask(POSIX::SIG_SETMASK, $mask_before_fork)
        or die "with_timeout: could not restore the signal mask in the child: $!\n";
      close $ready_r;
      # The probe and everything it starts hold NO end of the lifeline: the
      # write end was closed above, before the fork, and the read end adopted
      # in lifeline_handle is close-on-exec (perl marks every descriptor above
      # $^F so when it opens it), so the exec below drops it. An explicit close
      # here changed nothing under mutation; the property itself is what the
      # test pins, by listing the descriptors the probe actually holds.
      start_child($ready_w);
    }
    POSIX::sigprocmask(POSIX::SIG_SETMASK, $mask_before_fork)
      or die "with_timeout: could not restore the signal mask after the fork: $!\n";
    close $ready_w;
    my $ready = <$ready_r>;
    defined $ready && $ready eq "ready\n"
      or die "with_timeout: child failed before process-group setup\n";
    close $ready_r;
    $SIG{ALRM} = sub {
      # An alarm delivered after the masked reap (it can only be one the mask
      # held back) finds no child: the probe finished inside the bound, so this
      # is not a timeout, and nothing is killed or recorded.
      return unless defined $pid && $pid > 0;
      terminate_group($pid, $timeout_marker);
      reap_child_bounded($reap_cap_seconds) or report_unreaped("timed out");
      exit 142;
    };
    alarm $seconds;
    # One loop for both shapes. A blocking waitpid reaps inside the call and
    # returns into an unmasked program, so the reap and the forgetting of the
    # pid could not be one step; the wrapper polls instead, 0.1s at a time, and
    # the alarm and the forwarded signals interrupt the pause exactly as they
    # interrupted the blocking wait. With a lifeline, the pause IS the watch on
    # it.
    while (reap_child(POSIX::WNOHANG()) == 0) {
      if (!defined $lifeline) {
        select(undef, undef, undef, 0.1);
        next;
      }
      next unless lifeline_cut($lifeline);
      # The tick is gone or leaving. The un-reaped child belongs to this
      # wrapper and nobody else can hold that pid, so the group it leads is
      # ended here, by the one process that can do it without a window. Not a
      # timeout: nothing is recorded in the marker, the status is distinct,
      # and the reason is on stderr.
      kill_group($pid);
      reap_child_bounded($reap_cap_seconds) or report_unreaped("lost its lifeline");
      warn "with_timeout: the lifeline was cut while $ARGV[0] was still running (the tick exited or died); ended its process group\n";
      exit 143;
    }
    alarm 0;
    my $status = $child_status;
    exit 255 if $status == -1;
    exit 128 + ($status & 127) if $status & 127;
    exit $status >> 8;
PERL
[[ -n "${WITH_TIMEOUT_PROGRAM}" ]] || fail \
  "the with_timeout perl program is empty — pre-sweeps probes would run unbounded"

# The interpreter that RUNS the bound is pinned, exactly as /bin/ps and
# /usr/bin/awk are a few lines down. Resolving it through PATH meant a shadowed
# or wedged ``perl`` earlier in PATH could prevent the alarm program from
# starting at all -- so a one-second bound would still hang forever, which is
# the one failure mode this whole mechanism exists to rule out (agent-review
# HIGH on #1688). Overridable for a host that keeps perl elsewhere, and
# validated before use either way.
_ov_perl="${HOST_CI_ENV_PREFIX}_HOST_JANITOR_PERL_BIN"
PERL_BIN="${!_ov_perl:-/usr/bin/perl}"
[[ -x "${PERL_BIN}" ]] || fail \
  "${_ov_perl}=${PERL_BIN} is not an executable perl; pre-sweeps probes cannot be bounded without it"

with_timeout() { # with_timeout <seconds> <timeout-marker> <cmd...>
  WITH_TIMEOUT_REAP_CAP_SECONDS="${TICK_REAP_CAP_SECONDS}" "${PERL_BIN}" -e "${WITH_TIMEOUT_PROGRAM}" "$@"
}

# The wrapper reports that the bound (or the lifeline) ended a probe in TWO
# ways: its exit status -- 142 when the alarm fired, 143 when the lifeline was
# cut -- and the timeout marker it writes AFTER killing the group. The status
# cannot be lost; the marker can (an unwritable or full temp filesystem), and a
# caller that read the marker alone then saw a timeout as an ordinary failure:
# a hanging launchctl print whose stderr happened to look like an absence was
# classified "unloaded" and remediated with its state unknown (agent-review
# HIGH on #1688). So the status is the SIGNAL and the marker the RECORD. A
# command that exits 142 or 143 on its own cannot be told apart from a timeout
# whose record failed, and is treated the same way -- not an answer, fail
# closed -- with the detail naming which evidence exists.
probe_ended_by_bound() { # <wrapper status> <timeout marker>; true when the probe did not answer on its own
  [[ "$1" -eq 142 || "$1" -eq 143 || -s "$2" ]]
}
bound_outcome_detail() { # <wrapper status> <timeout marker>; names the evidence for the log line
  if [[ -s "$2" ]]; then
    printf 'killed at the bound (timeout recorded, wrapper status %s)' "$1"
  elif [[ "$1" -eq 143 ]]; then
    printf 'wrapper status 143: ended by the lifeline cut or by TERM before it answered'
  else
    printf 'wrapper status 142 with no timeout record: killed at the bound but the record could not be written, or the command exited 142 on its own'
  fi
}

# ── The lifeline: how this tick ends its bounded probes without naming a pid ──
#
# A pid is a NAME, and the kernel reuses names. Between "this pid is still my
# live child" and "kill <pid>" the child can exit and the number can be handed
# to an unrelated process, which then receives the TERM meant for the child.
# Three rounds narrowed that window -- a liveness filter, then a parentage
# re-check at the moment of signalling -- and each time a window remained,
# because on POSIX without pidfd a signal sent to a pid AFTER a check always has
# one (agent-review HIGH on #1688, three times over).
#
# So cleanup does not signal pids at all. A dedicated HOLDER process owns the
# WRITE end of an unnamed FIFO on descriptor 9; every bounded-probe wrapper (the
# perl program above) inherits the READ end on descriptor 8 and watches it while
# its probe runs. The holder closes the write end -- on purpose when
# terminate_tick_children asks it to (cut_tick_lifeline), or by itself the
# instant this shell dies by any means, SIGKILL included -- which delivers EOF to
# exactly the processes holding the read end, and each wrapper then ends the
# process group of its OWN, still un-reaped child. A pid that is your un-reaped
# child cannot be recycled, so there is no snapshot and no window: the set of
# processes ended is the set that inherited the lifeline, by construction.
#
# THE WRITE END IS NOT HELD BY THIS SHELL (hstack#1701). A descriptor open here
# is inherited by everything this shell starts -- a python3 helper, a hung gh,
# anything THOSE leave running -- and each copy holds the FIFO open, so a
# SIGKILLed tick would not deliver EOF until that unrelated process happened to
# exit. Closing it per spawn was an enumeration nobody could keep complete, so it
# is done by CONSTRUCTION instead: the holder takes the write end, this shell
# closes its own copy before open_tick_lifeline returns, and from then on no
# descendant of this shell can inherit what this shell does not have. The same
# shape already ended the same hazard in claude-own-pr-daemon.sh (hstack#1633).
#
# Fixed descriptor numbers, because bash 3.2 has no {fd} allocation; 7, 8 and 9
# are used nowhere else in this script. The FIFO is opened read-write first so
# that neither dedicated open can block (a FIFO open waits for the other side),
# the read and write ends are then opened on their fixed numbers, the read-write
# descriptor is closed and the path is unlinked at once: the lifeline lives in
# descriptors only. The holder keeps a small control directory (its readiness
# file and the cut request) and removes it itself when it exits, so a SIGKILLed
# tick leaves nothing behind there either.
TICK_LIFELINE_HOLDER_MAX_SECONDS=30
LIFELINE_HOLDER_PID=""
LIFELINE_CONTROL_DIR=""
open_tick_lifeline() {
  local lifeline_dir
  lifeline_dir="$(mktemp -d)" || fail "mktemp -d failed while creating the probe lifeline"
  mkfifo "${lifeline_dir}/lifeline" || fail "mkfifo failed while creating the probe lifeline in ${lifeline_dir}"
  # A regular file where the FIFO should be reads EOF at once and would end
  # every probe on the spot; the wrapper refuses a non-FIFO on descriptor 8,
  # which would silently leave the tick WITHOUT a lifeline. Neither is allowed
  # to happen quietly.
  [[ -p "${lifeline_dir}/lifeline" ]] || fail "mkfifo did not leave a FIFO at ${lifeline_dir}/lifeline; every bounded probe would run without a lifeline"
  exec 7<>"${lifeline_dir}/lifeline" || fail "could not open the probe lifeline ${lifeline_dir}/lifeline read-write"
  exec 8<"${lifeline_dir}/lifeline" || fail "could not open the read end of the probe lifeline ${lifeline_dir}/lifeline on descriptor 8"
  exec 9>"${lifeline_dir}/lifeline" || fail "could not open the write end of the probe lifeline ${lifeline_dir}/lifeline on descriptor 9"
  exec 7>&-
  if ! rm -f "${lifeline_dir}/lifeline" || ! rmdir "${lifeline_dir}"; then
    echo "host-janitor-tick: WARNING -- could not unlink the probe lifeline ${lifeline_dir}/lifeline; both descriptors are open and the lifeline works, only the path is left behind" >&2
  fi
  # Hand the write end to the holder, then DROP it here. A holder that never
  # came up is fatal: descriptor 9 dropped with nobody holding it would put
  # every reader at EOF, and every bounded probe would end the moment it began.
  start_lifeline_holder || fail "the probe lifeline holder did not start; refusing to run probes whose lifeline would already be cut"
  exec 9>&-
}
