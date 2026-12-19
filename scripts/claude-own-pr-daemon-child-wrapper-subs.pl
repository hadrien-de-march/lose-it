    use strict;
    use warnings;
    use POSIX ();
    # The read end, adopted only when descriptor 8 really is a FIFO. Outside
    # the daemon -- a test harness, the daemon run by hand -- descriptor 8 is
    # closed or is something else, and then this wrapper behaves exactly as the
    # bare ``perl -e 'setpgrp; exec'`` launcher did: it forks, sets the group,
    # and waits. The FIFO test is load-bearing: a stray descriptor 8 on a
    # regular file reads EOF at once and would end a healthy session.
    sub lifeline_handle {
      my @st = POSIX::fstat(8);
      return undef unless @st && POSIX::S_ISFIFO($st[2]);
      open(my $fh, "<&=", 8)
        or die "own-pr child wrapper: could not adopt the lifeline on descriptor 8: $!\n";
      return $fh;
    }
    # True once no write end is left: the loop closed it on purpose, or the
    # kernel closed it because the loop died -- by a signal its traps handle, or
    # by a SIGKILL that ran no cleanup at all. EOF on a FIFO reaches every
    # holder of a read end the instant the last write end goes, so this needs no
    # pid, no snapshot and no re-check.
    sub lifeline_cut {
      my ($lifeline) = @_;
      my $rin = "";
      vec($rin, fileno($lifeline), 1) = 1;
      my $ready = select($rin, undef, undef, 0.1);
      return 0 unless $ready > 0;
      my $got = sysread($lifeline, my $buf, 1);
      return defined $got && $got == 0;
    }
    my $lifeline = lifeline_handle();
    # The WRITE end belongs to the loop, and only to the loop. A wrapper that
    # kept an inherited copy would hold the EOF of every other wrapper hostage
    # until it exited.
    POSIX::close(9) if defined $lifeline;
    my $pid;
    my $child_status;
    # Declared HERE, not at the setpgid below, because the forwarding handler
    # is installed before the fork and has to read it: whether this wrapper is
    # a MEMBER of the child's group decides the order in which that group is
    # ended (see end_child_group).
    my $joined = 0;
    # An operator value that is PRESENT and malformed is a mistake to REPORT,
    # not a default to take in silence: the wrapper then runs with a bound the
    # operator did not choose and nothing anywhere says so. An absurdly large
    # one is the same mistake pointing the other way -- it disables the bound it
    # names, and a digit string long enough becomes inf, so the wait it guards
    # never ends (agent-review HIGH on hstack#1633).
    #
    # An UNSET value is not a mistake and stays silent: that is the default
    # being the default.
    my $bounded_seconds = sub {
      my ($name, $raw, $fallback, $ceiling) = @_;
      return $fallback unless defined $raw && $raw ne '';
      if ($raw !~ /^[0-9]+$/) {
        warn "own-pr child wrapper: $name='$raw' is not a whole number of seconds; using the default ${fallback}s\n";
        return $fallback;
      }
      if ($raw > $ceiling) {
        warn "own-pr child wrapper: $name='$raw' is above the ${ceiling}s ceiling this wrapper will wait; using ${ceiling}s\n";
        return $ceiling;
      }
      return $raw;
    };
    # One hour. Both values bound a wait on a child that has already been told
    # to stop, so anything beyond this is indistinguishable from never.
    my $seconds_ceiling = 3600;
    my $reap_cap = $bounded_seconds->(
      'OWN_PR_CHILD_REAP_CAP_SECONDS', $ENV{OWN_PR_CHILD_REAP_CAP_SECONDS}, 5, $seconds_ceiling);
    # How long the launch may take to PROVE the child's process group exists.
    # Generous, because the work being waited on is one setpgid and one write,
    # and the cost of running out is a session reported UNACCOUNTED rather than
    # finished -- never a signal aimed at a group that may not be there.
    my $ready_timeout = $bounded_seconds->(
      'OWN_PR_CHILD_READY_TIMEOUT_SECONDS', $ENV{OWN_PR_CHILD_READY_TIMEOUT_SECONDS}, 30, $seconds_ceiling);
    # Ending the group is TWO steps, and they are separate because this wrapper
    # is IN the group (see the fork below), so the KILL ends the wrapper along
    # with everything else in it.
    #
    # While they were one ``kill_group``, every caller wrote its accounting on
    # the lines AFTER the call -- the bounded reap, ``report_unreaped``, the
    # completion log, an intended exit status -- and none of it could ever run:
    # the wrapper had already died inside the callee, at the KILL. A promise
    # the code could not keep, and the supervisor saw a group signal reported
    # as verified cleanup that nothing had verified (agent-review MEDIUM on
    # hstack#1633 round 41).
    #
    # Split, the order says what is true: everything a caller must still do
    # happens between the two calls, and ``end_group`` is the LAST statement
    # that is promised to run.

    # TERM the group and stop reacting to the forwarded signals. Survivable:
    # this wrapper ignores TERM from here on, so it lives to do its accounting.
    sub signal_group_term {
      # Nothing is ever signalled for an undefined or non-positive pid: 0 would
      # address this wrapper's own group, and undefined means the child is
      # already reaped and forgotten, so the number belongs to whoever the
      # kernel gave it to next.
      my ($p) = @_;
      return unless defined $p && $p > 0;
      # Every caller is already on its way out, so a second TERM has nothing
      # left to add and would only interrupt the accounting below.
      $SIG{$_} = "IGNORE" for qw(TERM INT HUP);
      kill "TERM", -$p;
      # The same grace the single call gave a well-behaved child before the
      # KILL. A child that takes it exits here and is reaped by the caller,
      # which is the ordinary path and is no slower than before.
      select undef, undef, undef, 0.2;
    }

    # KILL the group. For a wrapper that JOINED it this call DOES NOT RETURN,
    # and that is the intended outcome, not a failure: the session is over
    # either way and the supervisor's ``wait`` returns. Nothing may be written
    # after a call to this that a caller still needs -- put it above.
    sub end_group {
      my ($p) = @_;
      return unless defined $p && $p > 0;
      $SIG{$_} = "IGNORE" for qw(TERM INT HUP);
      kill "KILL", -$p;
    }
    # The pids in process group $1 other than this wrapper, once claude itself
    # has been reaped. Returns ``(\@members, undef)`` when the process table was
    # read, and ``(undef, $why)`` when it could NOT be -- three answers, not two,
    # because an unread table is not an empty group.
    #
    # ``close`` on a piped open is the only place ps's status appears: a failed
    # ``ps`` used to be discarded here, so a claude that had exited while a
    # descendant kept running was reported as a clean session, its record was
    # dropped and its worktree slot released with that descendant still in it
    # (agent-review HIGH on hstack#1633 round 29). ``close`` returning false
    # means either the reap failed (``$!``) or ps exited non-zero (``$?``), and
    # both are named.
    sub group_members_besides_me {
      my ($pgid) = @_;
      my @out;
      # The reader itself is a CHILD of this wrapper and inherits its process
      # group -- which, after the join below, is the very group being counted.
      # Measured while porting: without excluding it, EVERY session ended by
      # killing a group whose only member was the ``ps`` that had just looked.
      my $reader = open(my $ph, "-|", "ps", "-Ao", "pid=,pgid=");
      return (undef, "ps could not be started: $!") unless $reader;
      while (my $line = <$ph>) {
        next if $line =~ /^\s*$/;
        # A row that does not parse is not a row to SKIP. Skipping it silently
        # meant that if the discarded row was the only surviving group member,
        # the wrapper reported a clean session and cleanup released the record
        # and the worktree slot with that descendant still running
        # (agent-review HIGH on hstack#1633 round 31). A truncated or
        # unexpected row makes the whole enumeration indeterminate, exactly as
        # a non-zero ps does.
        my ($p, $g) = $line =~ /^\s*(\d+)\s+(\d+)\s*$/;
        unless (defined $p && defined $g) {
          chomp(my $row = $line);
          close $ph;
          return (undef, "ps produced a row this reader cannot parse: '$row'");
        }
        next if $g != $pgid || $p == $$ || $p == $reader;
        push @out, $p;
      }
      unless (close $ph) {
        return (undef, $! ? "ps could not be reaped: $!"
                          : sprintf("ps exited with status %d", $? >> 8));
      }
      return (\@out, undef);
    }
    # The child is reaped in ONE masked step that also forgets its pid. After
    # waitpid returns, the number is a name the kernel may hand to anyone, and a
    # TERM/INT/HUP handler that still found it in $pid would signal and end a
    # stranger -- the hazard the lifeline removes from the shell, reappearing
    # inside the wrapper (agent-review HIGH on hstack#1688). So no handler can
    # run between the reap and the undef, and every handler treats an undefined
    # $pid as nothing to signal.
    my $reap_mask = POSIX::SigSet->new(POSIX::SIGTERM(), POSIX::SIGINT(), POSIX::SIGHUP());
    sub reap_child {
      my ($flags) = @_;
      my $saved = POSIX::SigSet->new();
      POSIX::sigprocmask(POSIX::SIG_BLOCK, $reap_mask, $saved)
        or die "own-pr child wrapper: could not block signals across the reap: $!\n";
      my $got = waitpid($pid, $flags);
      if ($got != 0) {
        $child_status = $got == -1 ? -1 : $?;
        $pid = undef;
      }
      POSIX::sigprocmask(POSIX::SIG_SETMASK, $saved)
        or die "own-pr child wrapper: could not restore the signal mask after the reap: $!\n";
      return $got;
    }
