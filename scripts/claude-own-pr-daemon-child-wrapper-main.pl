    # BOUNDED. A child stuck in uninterruptible kernel I/O takes the KILL but
    # cannot die until that I/O returns; waiting for ever on it would wedge this
    # wrapper, and with it the supervisor waiting on this wrapper and the stop
    # waiting on that. The promise is that the group was ended, not that it was
    # reaped: past the cap the wrapper says so and exits, and init reaps it.
    # End the child's process group, run the accounting, and do both in the
    # order that is correct for whether this wrapper is IN that group.
    #
    # The group id is saved BEFORE the reap. ``reap_child`` sets ``$pid =
    # undef`` the moment the child is collected -- deliberately, since after
    # that the NUMBER may belong to anyone -- so a KILL addressed to ``$pid``
    # after the bounded reap signalled nothing at all. An obedient child with a
    # TERM-IGNORING DESCENDANT therefore left that descendant running while the
    # wrapper reported a completed stop, and cleanup released the worktree slot
    # under it (agent-review HIGH on hstack#1633 round 42, on the split round 41
    # introduced).
    #
    # Saving the number is sound for the reason the wrapper already relies on
    # everywhere else -- but ONLY when it joined: this wrapper's own membership
    # pins the group id for as long as it lives, so the group cannot become
    # some other session's. Hence two orders, not one:
    #
    #   JOINED     TERM, accounting, KILL. The KILL ends this wrapper along with
    #              the group, so nothing may follow it -- and the pin means the
    #              saved id is still ours when we get there.
    #   NOT JOINED TERM, KILL, accounting. Nothing pins the id but the CHILD, so
    #              the KILL must land while the child is still un-reaped. We are
    #              not in that group, so the KILL does not end us and the
    #              accounting still runs.
    sub end_child_group {
      my ($group, $why) = @_;
      return unless defined $group && $group > 0;
      signal_group_term($group);
      if ($joined) {
        reap_child_bounded() or report_unreaped($why);
        end_group($group);
        return;
      }
      end_group($group);
      reap_child_bounded() or report_unreaped($why);
    }
    sub reap_child_bounded {
      my $deadline = time + $reap_cap;
      while (1) {
        return 1 if reap_child(POSIX::WNOHANG()) != 0;
        return 0 if time >= $deadline;
        select undef, undef, undef, 0.05;
      }
    }
    sub report_unreaped {
      my ($why) = @_;
      warn "own-pr child wrapper: $why and the claude process group was signalled, but pid "
        . (defined $pid ? $pid : "?")
        . " could not be reaped within ${reap_cap}s; ending that group now anyway -- init reaps what is left when it dies\n";
    }
    # Wait for the child's readiness line, under the signal mask, for at most
    # $seconds. Returns the line, or undef when the deadline passed or the pipe
    # reached EOF -- the child having died or exec'd without ever announcing its
    # process group. ``select`` rather than a blocking read, because a blocking
    # read with the forwarded signals held back is a wrapper an operator cannot
    # stop at all.
    sub read_readiness {
      my ($fh, $seconds) = @_;
      my $deadline = time + $seconds;
      my $buf = "";
      while (1) {
        my $left = $deadline - time;
        return undef if $left <= 0;
        my $rin = "";
        vec($rin, fileno($fh), 1) = 1;
        my $ready = select($rin, undef, undef, $left > 1 ? 1 : $left);
        next unless defined $ready && $ready > 0;
        my $got = sysread($fh, my $chunk, 64);
        return undef unless defined $got && $got > 0;
        $buf .= $chunk;
        return $buf if $buf =~ /\n/;
      }
    }
    # The forwarding handlers are installed BEFORE the fork, over a $pid that is
    # still undef: installing them afterwards leaves a window in which a TERM
    # kills this wrapper by its default disposition while the child survives in
    # its own group with nobody holding the lifeline for it.
    for my $sig (qw(TERM INT HUP)) {
      $SIG{$sig} = sub {
        return unless defined $pid && $pid > 0;
        end_child_group($pid, "was asked to stop");
        # Reached only when the join FAILED and this wrapper is therefore not
        # in the group it just ended.
        exit 143;
      };
    }
    # The forwarded signals are BLOCKED across the fork and the assignment, then
    # restored: between fork() returning and $pid being stored, a handler would
    # see an undefined pid, kill nothing, and leave a child that had already run
    # setpgid and exec with no wrapper holding it.
    # The child says READY once its process group exists, before it execs. Both
    # halves of this wrapper need that instant: a group signal sent before the
    # child ran setpgid would go to a group that does not exist yet (ESRCH) and
    # the child would survive it, and the parent cannot JOIN the group before it
    # is created either.
    pipe(my $ready_r, my $ready_w) or die "own-pr child wrapper: pipe failed: $!\n";
    my $saved = POSIX::SigSet->new();
    POSIX::sigprocmask(POSIX::SIG_BLOCK, $reap_mask, $saved)
      or die "own-pr child wrapper: could not block signals across the fork: $!\n";
    my $forked = fork();
    die "own-pr child wrapper: fork failed: $!\n" unless defined $forked;
    if ($forked == 0) {
      POSIX::sigprocmask(POSIX::SIG_SETMASK, $saved);
      close $ready_r;
      # The child leads its OWN process group, so ending that group reaches
      # claude and every descendant it spawned, including ones reparented to
      # init after an intermediate shell exited.
      POSIX::setpgid(0, 0)
        or die "own-pr child wrapper: setpgid failed: $!\n";
      syswrite($ready_w, "ready\n");
      close $ready_w;
      # claude has no use for the lifeline and must not hold a read end.
      POSIX::close(8) if defined $lifeline;
      exec @ARGV
        or die "own-pr child wrapper: exec failed: $!\n";
    }
    $pid = $forked;
    close $ready_w;
    # THE MASK STAYS ON until the child has PROVED its process group exists and
    # this wrapper has joined it. A stop landing in that window is QUEUED, not
    # lost: perl delivers it the moment the mask is restored, and the handler
    # then signals a group that is provably there.
    #
    # Restoring the mask here instead was the round-30 HIGH: a TERM arriving
    # while the child was still between fork and setpgid signalled the group
    # a group that did not exist yet, both signals answered ESRCH, the bounded
    # reap gave up on a child that was merely slow, and the wrapper exited 143 --
    # after which cleanup released the worktree slot with claude running on in
    # it, orphaned. The window is closed by the PROOF now, never by a timer.
    my $ready = read_readiness($ready_r, $ready_timeout);
    close $ready_r;
    if (!defined $ready || $ready ne "ready\n") {
      # No proof, so NOTHING here may signal a process group. The child is still
      # this wrapper's own un-reaped child -- the one pid it can always signal
      # without a window -- so it is ended DIRECTLY. The session is reported
      # UNACCOUNTED even when that reap succeeds, because a child that reached
      # setpgid but not the write would leave a group whose id this wrapper
      # never learned: "signalled, exiting" is exactly the false clean stop this
      # PR exists to remove.
      warn "own-pr child wrapper: the child did not report its process group within ${ready_timeout}s; ending the child directly (it is this wrapper's own un-reaped child, so that pid cannot have been reused) and reporting this session as UNACCOUNTED so its record, marker and worktree slot are KEPT\n";
      kill "TERM", $pid;
      select undef, undef, undef, 0.2;
      kill "KILL", $pid;
      reap_child_bounded() or report_unreaped("never reported its process group");
      exit 144;
    }
    # JOIN the child's group. A pgid is reusable only once its group has no
    # members left, so this wrapper's own membership PINS the number for as long
    # as it lives -- which is what makes ending the group sound even after the
    # child has been reaped and its pid forgotten. Ownership of that group needs
    # no check, no snapshot and no identity: we are in it.
    $joined = POSIX::setpgid(0, $pid) ? 1 : 0;
    warn "own-pr child wrapper: could not join the claude process group $pid ($!); a descendant that outlives claude itself will be REPORTED rather than ended, because nothing would then pin that group id\n"
      unless $joined;
    # The launch is proved; a stop queued during it is delivered NOW, to a
    # handler whose group signal has a group to reach.
    POSIX::sigprocmask(POSIX::SIG_SETMASK, $saved)
      or die "own-pr child wrapper: could not restore the signal mask after the launch: $!\n";
    # One loop for both shapes. A blocking waitpid would reap inside the call
    # and return into an unmasked program, so the reap and the forgetting of the
    # pid could not be one step; this polls instead, and with a lifeline the
    # pause IS the watch on it.
    while (reap_child(POSIX::WNOHANG()) == 0) {
      if (!defined $lifeline) {
        select undef, undef, undef, 0.1;
        next;
      }
      next unless lifeline_cut($lifeline);
      # The loop is gone or leaving. The un-reaped child belongs to this wrapper
      # and nobody else can hold that pid, so the group it leads is ended here,
      # by the one process that can do it without a window.
      warn "own-pr child wrapper: the lifeline was cut while claude was still running (the daemon loop exited or died); ending its process group\n";
      end_child_group($pid, "lost its lifeline");
      # Reached only when the join FAILED (see above).
      exit 143;
    }
    # claude itself has exited -- but its group may not have. A shell it
    # spawned can exit and reparent a long-lived ``git`` or test process to
    # init, which is the shape rounds 11 and 13 of hstack#1633 were about, and
    # nothing else would ever reach it: the supervisor is waiting on THIS
    # wrapper, and the daemon signals no process group by name.
    #
    # Ending it here is sound because the group id is pinned by this wrapper's
    # own membership. When the join failed there is no such proof, so the
    # survivors are REPORTED and left alone -- the same rule the sweeps follow.
    my ($left, $why) = group_members_besides_me($forked);
    if (!defined $left) {
      # INDETERMINATE, and it must not read as "nothing left". With the group
      # PINNED by this wrapper's own membership, ending it is sound whether or
      # not anything is in it -- an empty group just answers ESRCH -- so the
      # safe move is to end it and die with it (status 137), which costs the
      # child's exit status on a day ps is broken and costs nothing else.
      # Without the pin nothing can be proved OR ended, so the session is
      # reported UNACCOUNTED (status 144) and the supervisor keeps its record,
      # its marker and its worktree slot.
      if ($joined) {
        warn "own-pr child wrapper: claude exited and the process table could not be read ($why), so it is unknown whether its process group still holds anything; this wrapper is a member of that group, so ending it is sound either way and is what happens now\n";
        signal_group_term($forked);
        end_group($forked);
      } else {
        warn "own-pr child wrapper: claude exited, the process table could not be read ($why), and this wrapper never joined its process group, so nothing can be proved and nothing is signalled; reporting this session as UNACCOUNTED so its record, marker and worktree slot are kept -- inspect: ps -o pid=,pgid=,lstart=,command= -g $forked\n";
        exit 144;
      }
    } elsif (@$left) {
      if ($joined) {
        warn "own-pr child wrapper: claude exited but its process group still holds @$left; ending that group (this wrapper is a member of it, so the group id cannot have been reused)\n";
        signal_group_term($forked);
        end_group($forked);
      } else {
        warn "own-pr child wrapper: claude exited and its process group still holds @$left, but this wrapper never joined that group, so the id cannot be proved to be the same one; NOT signalling it and reporting this session as UNACCOUNTED -- inspect: ps -o pid=,pgid=,lstart=,command= -p @$left\n";
        exit 144;
      }
    }
    my $status = $child_status;
    exit 255 if $status == -1;
    exit 128 + ($status & 127) if $status & 127;
    exit $status >> 8;
