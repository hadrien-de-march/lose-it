# gh-cached cache client, part 2 of 5: the dedup stamps: naming, sweeping, claiming, and the windowed warning.
# Run by gh_cached_client.py IN ITS OWN GLOBALS, in file order (size cap, #1489): this is one
# program cut into consecutive slices, so every name here is the same module global it was
# when the program ran inline from gh-cached. Not importable on its own.
# ruff: noqa: F821

def report_dedup_degraded(key, detail):
    """State, once per process, WHY repeat-suppression stopped working."""
    if key in DEDUP_CAUSE_SEEN:
        return
    DEDUP_CAUSE_SEEN.add(key)
    warn(
        f"gh-cached: repeat-suppression for cache diagnostics is DEGRADED — "
        f"{detail}. Every occurrence of the condition below is now reported "
        f"instead of being deduped. This is a SEPARATE fault from the cache "
        f"outage itself; fix it or the log stays noisy."
    )


def report_stamp_cleanup_degraded(key, detail):
    """State, once per process, WHY stale dedup stamps cannot be removed.

    A separate condition from a degraded dedup and therefore a separate
    message: repeat-suppression still WORKS here, so claiming it stopped would
    send a reader looking for noise that is not there. What is broken is only
    the housekeeping behind it, and its whole visible consequence is
    accumulation.
    """
    if key in DEDUP_CAUSE_SEEN:
        return
    DEDUP_CAUSE_SEEN.add(key)
    warn(
        f"gh-cached: cleanup of stale dedup stamps is DEGRADED — {detail}. "
        f"Repeat-suppression itself still works, so the diagnostics below are "
        f"unaffected, but one leftover directory per dedup window now "
        f"accumulates under that path and nothing here will remove it. This is "
        f"a SEPARATE fault from the cache outage itself."
    )


def is_stamp_name(name, prefix):
    """True only for a name this client could itself have written.

    The stamp grammar is ``<base>.w<window>s.<bucket>``, both fields decimal.
    Matching the PREFIX instead swept anything whose name merely began the same
    way: with a socket at /tmp/cache, an unrelated empty directory called
    /tmp/cache.nocache-warned.work was silently rmdir-ed. A cleanup that
    removes other people objects because their names start alike is a
    destructive answer to a question it never asked.

    Spelled out rather than done with a regex so the client keeps importing
    exactly what the preflight imports -- that equality is the whole reason the
    preflight is a proof about THIS program.
    """
    opener = prefix + ".w"
    if not name.startswith(opener):
        return False
    window, separator, bucket = name[len(opener):].partition("s.")
    if not separator:
        return False
    # The test is not "does this look like a number" but "is this the EXACT
    # spelling this client would have written for that number", which is the
    # only question a destructive sweep may act on. Both fields are produced by
    # an f-string over an int, so they are ASCII, decimal, and CANONICAL --
    # unpadded, no sign, no leading zero except the single digit 0.
    #
    # Each of those clauses closed a real over-match, and the pattern is that a
    # nearly-specific test keeps finding one more alphabet: str.isdigit() is
    # true for Unicode numerals, so an Arabic-Indic name matched and was
    # deleted; then a zero-PADDED window matched, so an unrelated directory
    # named with a padded number was deleted -- and 0900 is a spelling this
    # client cannot even be configured to write, because the knob validator
    # above refuses a padded value before it ever reaches a stamp name.
    # Comparing against the round-trip is what ends that sequence rather than
    # narrowing it once more: str(int(field)) IS the writer, so anything it
    # does not reproduce is by construction not a name this client wrote.
    if not all(
        # The length test comes FIRST because int() is not total: CPython
        # refuses to convert a decimal string longer than 4300 digits and
        # raises ValueError. A sibling directory named with 5000 digits is
        # something anyone can create in the cache directory, and it made the
        # sweep die mid-run -- after the warning, before exec_gh, so gh never
        # ran at all and the caller got an interpreter traceback (round-14
        # review). No name this client writes comes close: window and bucket
        # are epoch-derived, so the cap is generous by orders of magnitude and
        # a longer field is by construction not ours.
        len(field) <= MAX_STAMP_FIELD_DIGITS
        and field.isascii()
        and field.isdigit()
        and field == str(int(field))
        for field in (window, bucket)
    ):
        return False
    return fields_are_in_the_writers_range(int(window), int(bucket))


def fields_are_in_the_writers_range(window, bucket):
    """Whether these values are ones warn_windowed could itself have produced.

    Canonical decimal spelling was the whole test, and spelling is not the
    whole grammar: cache.nocache-warned.w86401s.1 round-trips through int()
    perfectly and names a window one second past the ceiling the knob
    validator enforces, so this client can never write it. The sweep deleted
    that unrelated empty directory anyway, and unlinked an announced file
    inside it on the way (round-17 review).

    The ranges are read off the WRITER rather than chosen here:

    * window comes from dedup_window, which returns a default, or a knob it
      has already refused at 0 and above MAX_WINDOW_SECONDS. So 1 through the
      ceiling, inclusive, and nothing else reaches a stamp name.
    * bucket is CLOCK // window, and CLOCK is a non-negative epoch, so the
      bucket for a given window can never exceed the CURRENT bucket for that
      same window. A larger one was written by something else -- or by a host
      whose clock then went backwards, and leaving that directory alone is the
      correct answer to a case this client cannot distinguish.

    Without a clock there is no current bucket to compare against, so only the
    floor applies. That is the direction that fails safe: an unswept stamp is
    one leftover directory, while a wrongly swept one is somebody elses data.
    """
    if not 1 <= window <= MAX_WINDOW_SECONDS:
        return False
    if bucket < 0:
        return False
    if CLOCK is None:
        return True
    return bucket <= CLOCK // window


def sweep_stale_stamps(base, keep):
    """Remove every stamp for this key except the one just claimed.

    The glob spans window SIZES as well as bucket indexes, because the window
    is a knob and a changed knob renames the stamp into a shape no fixed-window
    sweep would look at. Which failures are worth naming, and why, is settled
    per stamp in remove_stale_stamp.
    """
    parent = os.path.dirname(base) or "."
    prefix = os.path.basename(base)
    try:
        names = os.listdir(parent)
    except OSError as exc:
        report_stamp_cleanup_degraded(
            f"listdir:{parent}",
            f"the stamp directory [{parent}] could not be listed by listdir. "
            f"It said: [{exc}]",
        )
        return
    for name in names:
        path = os.path.join(parent, name)
        # Compared by NAME, not by path spelling. keep is built by string
        # concatenation from the caller base while path is rebuilt from
        # listdir, so an override spelled /tmp//cache produced two spellings of
        # one file: the sweep then deleted the stamp it had just claimed and
        # every call warned again inside its own window.
        if not is_stamp_name(name, prefix) or name == os.path.basename(keep):
            continue
        remove_stale_stamp(path)


def remove_stale_stamp(path):
    """Remove one superseded stamp, naming any failure that is not a race.

    A stamp another caller removed concurrently is the one ORDINARY failure
    here and stays quiet: the goal for that path has been met by somebody
    else, and it says nothing about the condition being reported. Every other
    failure is real -- a parent that permits mkdir but not listdir accumulates
    a directory per bucket forever -- and nothing else in this process would
    ever say so, so it is named with its cause.
    """
    try:
        # The marker inside comes out first: a stamp that ANNOUNCED carries one
        # and rmdir refuses a non-empty directory, so skipping this would turn
        # every successful announcement into a permanent leftover and report a
        # cleanup fault on every later call. Missing is ordinary -- an
        # unannounced claim has no marker.
        #
        # Opened with O_NOFOLLOW and unlinked RELATIVE to that descriptor. The
        # join followed a directory symlink, so a stamp-shaped link pointing at
        # any other directory deleted THAT directory announced file -- rmdir
        # would have refused the link a moment later, but by then the unlink
        # had already happened somewhere else entirely (round-17 review).
        #
        # A descriptor rather than an lstat test because the two are not the
        # same guarantee: a check followed by a path operation can be raced in
        # between, while O_NOFOLLOW refuses the symlink AT open and every later
        # step names the directory that descriptor already holds. There is no
        # window left to lose.
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            # Not a directory this client can hold open -- a symlink, a plain
            # file, or gone. rmdir below reports whatever it really is.
            fd = None
        if fd is not None:
            try:
                os.unlink(ANNOUNCED_MARKER, dir_fd=fd)
            except FileNotFoundError:
                pass
            finally:
                os.close(fd)
        os.rmdir(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        report_stamp_cleanup_degraded(
            f"rmdir:{path}",
            f"the stale stamp [{path}] could not be removed by rmdir. It "
            f"said: [{exc}]",
        )


def existing_stamp_is_a_real_claim(stamp):
    """Whether what already sits at ``stamp`` is the claim mkdir would make.

    EXISTENCE is not evidence. mkdir refuses on ANY object at that name, so a
    plain file or a symlink left there by something else -- a logger, an
    editor, a stray redirect, a collision under a shared TMPDIR -- used to be
    read as this client own stamp and silenced the condition for the whole
    bucket, for as long as that object stayed. That is the same shape as the
    outage this wrapper exists to reveal, so the only thing the claim may rest
    on is a DIRECTORY, tested with lstat so a symlink pointing AT one is not
    mistaken for one. Anything else is a fault of its own, with its own
    remedy, and it is reported and then announced through.

    Nor is the DIRECTORY evidence on its own. mkdir is the atomic claim and
    necessarily runs BEFORE the announcement, so a claim exists for a moment
    during which nothing has been said yet -- and if the announcement then
    fails and the release of the claim ALSO fails, the directory stands for a
    warning that reached nobody and silences the whole window. Releasing on a
    best-effort rmdir was answering that with another best-effort step. The
    evidence is therefore a MARKER written INSIDE the claim after the
    announcement actually landed: a bare claim is a claim in progress or a
    claim abandoned, and either way the next caller announces.
    """
    try:
        stamp_stat = os.lstat(stamp)
    except OSError as exc:
        report_dedup_degraded(
            f"stampstat:{stamp}",
            f"the dedup stamp path [{stamp}] already exists but could not be "
            f"inspected by lstat, so nothing here can tell whether it is the "
            f"stamp this client writes. It said: [{exc}]",
        )
        return False
    mode = stamp_stat.st_mode
    if stat.S_ISDIR(mode):
        return (
            stamp_is_owned_by_this_user(stamp, stamp_stat)
            and announcement_marker_exists(stamp)
            and claim_is_within_the_window(stamp)
        )
    report_dedup_degraded(
        f"stampkind:{stamp}",
        f"the dedup stamp path [{stamp}] is occupied by a non-directory "
        f"(st_mode {oct(mode)}) rather than by the directory mkdir would have "
        f"created, so its presence is no evidence that this condition was ever "
        f"announced. Remove whatever holds that name",
    )
    return False


def stamp_is_owned_by_this_user(stamp, stamp_stat):
    """Whether this stamp directory is one THIS user could have claimed.

    Ownership is the property that separates our claim from anybody elses.
    Stamp names under a shared TMPDIR are predictable, so another local user
    can pre-create the directory and a fresh regular `announced` file inside
    it; every shape test on the marker passes, and the no-daemon diagnostic
    stayed silent for the whole window on the strength of a claim this client
    never made. Narrowing the marker shape again would only move the gap, so
    the owner of the directory is asserted directly instead. A foreign stamp
    is reported and then announced through, like every other occupied name.
    """
    if stamp_stat.st_uid == os.geteuid():
        return True
    report_dedup_degraded(
        f"stampowner:{stamp}",
        f"the dedup stamp directory [{stamp}] is owned by uid "
        f"{stamp_stat.st_uid}, not by this user (uid {os.geteuid()}), so it "
        f"is no evidence that this client announced anything. Remove it, or "
        f"point TMPDIR at a directory only you can write",
    )
    return False


def warn_windowed(base, message):
    """Announce a persistent condition, at most once per bounded window.

    The window is folded into the STAMP NAME as a bucket index, so a stamp can
    never outlive the window it was written for: past the window the lookup
    simply names a different path, which does not exist yet. There is no expiry
    to compute and nothing to garbage-collect. mkdir is the atomic claim, so N
    simultaneous callers do not all pass a check-then-act test and all warn.

    Suppression takes a usable window AND a usable clock, because the stamp
    name is built from both. Either one missing means announce every time: a
    bucket index computed from a value that was refused would silence real
    degradations on behalf of a setting this wrapper has already rejected.

    EXISTENCE is not evidence. mkdir refuses on ANY object already sitting at
    that name, so a plain file or a symlink left there by something else — a
    logger, an editor, a stray redirect, a name collision under a shared
    TMPDIR — used to be read as the stamp this client writes and silenced the
    condition for the whole bucket, permanently as long as the file stayed.
    That is the same shape as the outage this wrapper exists to reveal, so the
    only thing the claim may rest on is what mkdir itself would have produced:
    a DIRECTORY, tested with lstat so a symlink pointing AT one is not
    mistaken for one. Anything else is an occupied name, which is a fault of
    its own with its own remedy, and it is reported and then announced through.
    """
    if WINDOW is None or CLOCK is None:
        warn(message)
        return
    stamp = f"{base}.w{WINDOW}s.{CLOCK // WINDOW}"
    try:
        # 0o700 so no other user can plant a marker inside a claim that IS
        # ours; the owner check on read covers a claim that is not.
        os.mkdir(stamp, 0o700)
    except FileExistsError:
        if existing_stamp_is_a_real_claim(stamp):
            return
        if not warn(message):
            return
        # This invocation ANNOUNCED, so the window restarts here. The stamp
        # already exists -- an aged-out claim, or one abandoned before its
        # announcement landed -- and leaving its marker alone meant every later
        # call in this bucket announced too: the suppression this function
        # promises would be gone for as long as the stamp stayed, which is the
        # opposite failure from the permanent silence the age check fixed
        # (round-16 review). Only a DIRECTORY is refreshed; an occupied name is
        # somebody else fault and has its own report.
        if stamp_is_a_directory(stamp):
            record_announcement(stamp)
        return
    except OSError as exc:
        report_dedup_degraded(
            f"stamp:{stamp}",
            f"the dedup stamp [{stamp}] could not be created by mkdir. It "
            f"said: [{exc}]",
        )
        warn(message)
        return
    # The diagnostic goes out immediately after the claim and BEFORE the
    # sweep. mkdir is what makes later callers quiet for this bucket, so
    # every operation placed between the two is a window in which a killed
    # or stalled process leaves a claim standing for a warning nobody saw --
    # silence bought with no announcement, which is the condition this
    # wrapper exists to reveal. The sweep is housekeeping and can wait.
    if not warn(message):
        # The write is best effort, but the CLAIM is not: this invocation ran
        # with stderr closed, so nothing was announced, and the stamp it just
        # made would tell the next invocation in this bucket -- one with a
        # working stderr -- that the condition had already been reported. A
        # dead cache would then stay silent for the rest of the window on the
        # strength of a warning that reached nobody. Ordering cannot fix this
        # (warning first would let N callers all warn, which is what mkdir is
        # here to prevent), so the claim is RELEASED instead, leaving the
        # bucket exactly as this invocation found it.
        release_unannounced_claim(stamp)
        return
    record_announcement(stamp)
    sweep_stale_stamps(base, stamp)
