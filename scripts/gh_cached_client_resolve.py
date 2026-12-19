# gh-cached cache client, part 3 of 5: announcement markers, repo and socket resolution, and becoming gh (exec_gh, fall_back).
# Run by gh_cached_client.py IN ITS OWN GLOBALS, in file order (size cap, #1489): this is one
# program cut into consecutive slices, so every name here is the same module global it was
# when the program ran inline from gh-cached. Not importable on its own.
# ruff: noqa: F821

ANNOUNCED_MARKER = "announced"


def stamp_is_a_directory(stamp):
    """Whether this path is the directory mkdir would have made.

    Asked again, separately from the claim test, because the two questions
    have different answers: a directory whose announcement has aged out is NOT
    a live claim, and is still the thing this client may refresh. A directory
    another user owns is neither: refreshing it would write our marker into
    somebody elses directory, and the claim test refuses it anyway.
    """
    try:
        stamp_stat = os.lstat(stamp)
    except OSError:
        return False
    return stat.S_ISDIR(stamp_stat.st_mode) and stamp_stat.st_uid == os.geteuid()


def claim_is_within_the_window(stamp):
    """Whether the announcement this claim stands for is still recent.

    The bucket index in the stamp NAME bounds the silence only while the clock
    that produced it ADVANCES. A pinned clock -- the knob whose whole purpose
    is to make the window testable -- names one bucket forever, so a single
    announcement suppressed the condition for as long as that value stayed
    set: not a window, permanent silence, which is the one outcome this file
    exists to prevent (round-15 review).

    REAL elapsed time is therefore the second half of the test, read from the
    marker the announcement itself wrote. A claim older than the window stops
    standing for anything, whatever clock named it, so the bound holds under
    every setting rather than under most of them.

    A marker that cannot be read, or one dated in the FUTURE, is not evidence
    of recency: both re-announce, because noise is the cost this file always
    chooses over silence.
    """
    marker = os.path.join(stamp, ANNOUNCED_MARKER)
    try:
        # lstat: the AGE of a planted symlink is the age of whatever it points
        # at, which is not this claim. A non-regular marker is not a claim.
        marker_stat = os.lstat(marker)
        if not stat.S_ISREG(marker_stat.st_mode):
            raise OSError(f"marker is not a regular file (st_mode {oct(marker_stat.st_mode)})")
        announced_at = marker_stat.st_mtime
    except OSError as exc:
        report_dedup_degraded(
            f"stampage:{stamp}",
            f"the dedup stamp [{stamp}] carries an announcement marker whose "
            f"age could not be read, so nothing here can tell whether the "
            f"window it stands for has passed. It said: [{exc}]",
        )
        return False
    age = time.time() - announced_at
    return 0 <= age < WINDOW


def announcement_marker_exists(stamp):
    """Whether the announcement this claim stands for actually went out.

    lstat, and a REGULAR file only. ``os.path.exists`` followed a symlink
    named ``announced`` inside a pre-created stamp (stamp names under a shared
    TMPDIR are predictable), so a link to any recently-touched file was
    accepted as a live claim and the cache-outage warning stayed silent for
    the window (round-19 review). record_announcement refuses to WRITE
    through such a link; this is the read side of the same rule.
    """
    try:
        return stat.S_ISREG(os.lstat(os.path.join(stamp, ANNOUNCED_MARKER)).st_mode)
    except FileNotFoundError:
        return False
    except OSError as exc:
        report_dedup_degraded(
            f"stampmarker:{stamp}",
            f"the dedup stamp [{stamp}] has an announcement marker that could "
            f"not be inspected by lstat, so it cannot stand for a claim. It "
            f"said: [{exc}]",
        )
        return False


def record_announcement(stamp):
    """Mark a claim as having ANNOUNCED, after the write landed.

    Written after the diagnostic rather than before, so the marker means what
    it says. A failure here costs one extra announcement in the next
    invocation of this window -- noise -- where the opposite ordering would
    cost silence, and this whole file exists to prefer noise.
    """
    try:
        # Opened relative to a descriptor for the stamp, with O_NOFOLLOW on
        # both. Through a path, this followed a SYMLINK named `announced` and
        # truncated whatever it pointed at: stamp names under a shared TMPDIR
        # are predictable and a pre-created directory is accepted as a claim,
        # so another local user could plant the link and have this program
        # empty a file of their choosing (round-18 review).
        #
        # O_NOFOLLOW on the directory refuses a stamp that is itself a link;
        # O_NOFOLLOW on the marker refuses the planted one. O_CREAT without
        # O_EXCL because re-announcing an existing marker is ordinary -- what
        # must not happen is following a link out of the stamp.
        stamp_fd = os.open(stamp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            marker_fd = os.open(
                ANNOUNCED_MARKER,
                os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
                0o644,
                dir_fd=stamp_fd,
            )
            try:
                # Re-announcing an EXISTING marker must restart the window.
                # O_CREAT on a file that already exists neither writes nor
                # truncates it, so its mtime stayed at the aged value and
                # every later call in the bucket saw an expired claim and
                # announced again -- the no-suppression failure
                # test_a_re_announced_window_starts_a_FRESH_one guards
                # (round-19 review). Touch it through the descriptor that
                # O_NOFOLLOW already vetted.
                os.utime(marker_fd)
            finally:
                os.close(marker_fd)
        finally:
            os.close(stamp_fd)
    except OSError as exc:
        report_dedup_degraded(
            f"stampmark:{stamp}",
            f"the dedup stamp [{stamp}] was claimed and announced, but the "
            f"marker recording that could not be written, so the next caller "
            f"in this window announces again. It said: [{exc}]",
        )


def release_unannounced_claim(stamp):
    """Give the bucket back after an announcement that never reached anybody.

    Failure is absorbed and NOT reported, uniquely in this file. The only
    channel for reporting it is the stderr that was just proven unwritable, so
    a report here is a guaranteed no-op; and the consequence of a failed rmdir
    -- this window stays quiet -- is precisely the state that would have held
    had the release never been attempted. Nothing is lost by silence here that
    was not already lost by the closed channel.
    """
    try:
        os.rmdir(stamp)
    except OSError:
        return


def read_repo_field(path, field):
    """Read one field out of the ``repo:`` block of a .hstack.yaml.

    The surrounding quotes come off as a CHARACTER SET, matching the daemon
    strip of both quote characters at once. Stripping one and then the other
    is not the same function: a value written as a single-quoted double-quoted
    string loses only the outer pair here and both pairs in the daemon, and a
    repo path that differs by two characters is a different sha1, a different
    socket name, and a repo that is uncached while its daemon runs.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except (OSError, UnicodeDecodeError) as exc:
        warn(
            f"gh-cached: {path} could not be read for repo.{field} "
            f"({type(exc).__name__}: {exc}), so the cache socket name falls "
            f"back to the checkout directory instead of the canonical repo "
            f"path. Sibling worktrees will not share this repo cache until it "
            f"is readable."
        )
        return ""
    in_repo = False
    for line in lines:
        if not in_repo:
            in_repo = line.strip() == "repo:"
            continue
        if line and not line[0].isspace():
            break
        text = line.strip()
        if text.startswith(field + ":"):
            return text[len(field) + 1:].strip().strip(chr(39) + chr(34))
    return ""


def current_dir():
    """The directory this call is being made from, as the DAEMON sees it.

    Deliberately the LOGICAL path bash exported in PWD rather than the physical
    path os.getcwd() reports. The socket name has to agree with
    gh-cache-daemon.sh, which derives it from the same logical PWD, and under a
    symlinked checkout the two differ — disagreeing here would name a socket no
    daemon ever binds, which is a permanently uncached repo reported as a
    missing daemon. samefile is the check that the exported value still
    describes this process, so a stale or forged PWD cannot redirect the key.

    The physical path is read ONCE and OUTSIDE the comparison guard, because
    the two failures inside it are not one failure. A PWD that cannot be
    compared is recoverable — the physical path is a worse key but it is a key,
    and the reason it was chosen is stated. A cwd that cannot be read at all is
    not recoverable HERE, and repeating the very call that just failed as the
    answer is what turned a deleted working directory into a python traceback
    and a status gh never produced. That failure leaves this function and
    reaches the resolver guard below, which names the cause and execs gh, so
    every path the client cannot serve still ends in gh running.
    """
    physical = os.getcwd()
    logical = os.environ.get("PWD", "")
    if not logical:
        return physical
    try:
        same = os.path.samefile(logical, physical)
    except OSError as exc:
        warn(
            f"gh-cached: PWD is [{logical}] but it could not be compared with "
            f"the directory this process is actually in "
            f"({type(exc).__name__}: {exc}), so the cache key is derived from "
            f"[{physical}] instead. Under a symlinked checkout that names a "
            f"different socket than the daemon binds, which shows up below as "
            f"a missing daemon."
        )
        return physical
    return logical if same else physical


def repo_from_hstack_yaml(start):
    """Walk up for a .hstack.yaml and promote to its canonical repo path.

    Promotion to ``$<PREFIX>_REPO`` is what makes a worktree of a tracked repo
    land on the SAME socket as the canonical checkout. A slug like ``my-repo``
    yields no such variable and simply does not promote — in the shell this
    used to be an invalid indirect expansion that had to be guarded by a
    regex, and here it is an ordinary dict lookup that misses.
    """
    probe = start
    while probe and probe != "/":
        yaml_path = os.path.join(probe, ".hstack.yaml")
        if os.path.isfile(yaml_path):
            prefix = read_repo_field(yaml_path, "env_var_prefix")
            if not prefix:
                slug = read_repo_field(yaml_path, "slug")
                prefix = slug.upper() if slug else ""
            if prefix:
                canonical = os.environ.get(prefix.upper() + "_REPO", "")
                if canonical:
                    return canonical
            return probe
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return ""


def is_repo_var_name(name):
    """The [A-Z][A-Z0-9_]*_REPO shape the daemon matches with a regex.

    Spelled with character sets because the preflight above proves only the
    modules this client imports, and re is not among them.
    """
    return (
        len(name) > len("_REPO")
        and name.endswith("_REPO")
        and name[0] in REPO_VAR_HEAD
        and set(name) <= REPO_VAR_BODY
    )


def repo_env_vars():
    """Every <PREFIX>_REPO holding an absolute path, HSTACK_REPO first.

    Enumerated, never a fixed list of names (hstack#1675): a fixed list goes
    stale as peers are added, and hstack sync rewrites each donor prefix to
    the consumer one, so a TVM render named TVM_REPO twice and dropped a peer.
    The rest follow in byte order, exactly as repo_env_vars() in the daemon
    and _repo_env_vars in its manager enumerate, so all three pick one socket.
    """
    named = sorted(
        name
        for name, value in os.environ.items()
        if name != "HSTACK_REPO" and is_repo_var_name(name) and value.startswith("/")
    )
    head = ["HSTACK_REPO"] if os.environ.get("HSTACK_REPO", "").startswith("/") else []
    return head + named


def resolve_repo_path(here):
    """The repo whose cache this call belongs to, by the daemon own order."""
    longest = -1
    repo = ""
    candidates = repo_env_vars()
    for var in candidates:
        val = os.environ.get(var, "")
        # Written to mirror the daemon test character for character. The
        # daemon asks [[ "$PWD/" == "$val/"* ]], which does NOT normalize a
        # trailing slash: a var set to /outer/loseit/ compares against the
        # pattern /outer/loseit//* and matches nothing below it. The rstrip()
        # this replaces DID normalize, so with HSTACK_REPO=/outer,
        # LOSEIT_REPO=/outer/loseit/ and a cwd under /outer/loseit/work the daemon
        # bound the outer repo socket while this client computed the QTP
        # digest -- an uncached fallback on every call with a healthy daemon
        # sitting right there, and no diagnostic naming the disagreement,
        # because from each side alone the answer looked right. Whether the
        # daemon SHOULD tolerate a trailing slash is a real question, but it
        # is one answer for both sides, changed in one place; a client that
        # quietly guesses the friendlier rule is how the two drifted apart.
        # The comparison appends "/" to both sides rather than testing
        # equality separately, which is the same shape as "$PWD/" == "$val/"*
        # and keeps here == val matching, exactly as the daemon does.
        if val and (here + "/").startswith(val + "/"):
            # Longest prefix wins: the four-var shell snapshot exports all of
            # them at once, so an unordered first match would collapse a QTP
            # checkout onto the HSTACK socket. Measured on the RAW value, the
            # daemon ${#val}, so the two rank candidates identically too.
            if len(val) > longest:
                repo, longest = val, len(val)
    if not repo:
        repo = repo_from_hstack_yaml(here)
    if not repo:
        for var in candidates:
            if os.environ.get(var, ""):
                return os.environ[var]
    return repo or here


def resolve_socket_path():
    """The socket this repo daemon binds. Mirrors default_socket_path().

    The digest is hashlib, not a subprocess: there is no tool to be absent, no
    stderr to swallow, no exit status to misread and no empty result to
    collapse every checkout on the host onto one shared name.

    The directory and the file name are joined the way default_socket_path()
    joins them — pathlib — rather than by a separator rule written out again
    here. The rewritten rule was rstrip("/"), which is correct for /tmp/ and
    wrong for the single value where a trailing slash is the whole path: a
    TMPDIR of / stripped to the empty string, os.path.join produced a RELATIVE
    name, and the client then looked for a socket beside the current directory
    while the daemon, which does not strip anything, bound /hstack-gh-cache-
    <digest>.sock. Every call in that configuration is uncached with a daemon
    running and a notice that names a path no daemon was ever asked to bind.
    The daemon is not changed to match: it is not in this diff, so the client
    matches IT, and it matches by using its construction rather than by
    reproducing its effect.
    """
    override = os.environ.get("HSTACK_GH_CACHE_SOCK", "")
    if override:
        return override
    repo = resolve_repo_path(current_dir())
    tmpdir = os.environ.get("TMPDIR", "") or "/tmp"
    digest = hashlib.sha1(
        repo.encode("utf-8"), usedforsecurity=False
    ).hexdigest()[:12]
    return str(pathlib.PurePath(tmpdir) / f"hstack-gh-cache-{digest}.sock")


def exec_gh():
    """Replace this process with gh. Never returns.

    There is no status handed back and no file written, because there is no
    reader: this process replaces itself, so the caller gets gh own stdout, gh
    own stderr and gh own exit status directly from gh. No other code has to
    preserve that property and no channel can confuse it with a cached
    response that happens to carry the same number.
    """
    try:
        os.execvp("gh", ["gh", *argv])
    except OSError as exc:
        write_stderr(
            f"gh-cached: gh could not be executed at all "
            f"({type(exc).__name__}: {exc}). The 126 below is this wrapper "
            f"saying gh never ran; it is not a status gh produced.\n"
        )
        sys.exit(126)


def fall_back(message):
    """State why the cache cannot serve this call, then BECOME gh.

    Safe at every call site by construction: nothing has been written to
    stdout on any path that reaches here, so the exec can never truncate a
    partially delivered response. The message goes through write_stderr, so a
    caller who shut stderr loses the message and still gets gh.
    """
    write_stderr(message + CONSEQUENCE)
    exec_gh()
