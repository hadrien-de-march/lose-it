# Session reviews

An agent of the session that owns a pull request reviews it before the push, and the agent-review job checks that
review instead of trusting it. hstack keeps this page, and its repository holds the plan and its state in
`docs/plans/session-review.md`.

**State.** A repository switches this on in its own `.hstack.yaml` (see "The setting"). Until then the default `off`
holds: `prepare` says so and starts nothing, and the review job reads no evidence. hstack's own `.hstack.yaml` sets
`review.session.mode` to `on` with `sample_waits: true`, and `lent: true`: another session may review a change in the
server's place (see "Lend a review").

**An open session gets a new agent file and the stop hook by itself,** after 7 minutes to nearly 2 hours (three
sessions, 25 December 2026): look again in half an hour, and restart it (`/restart`) only if the type is still missing
then. Only a push made with `scripts/pr-push.sh` is recorded, so a branch pushed with a plain `git push` is refused as
not the session's own. If the work is yours, make a new commit and push it with that script: pushing the same commit
again records nothing. While a push still waits, `prepare` says that the head on GitHub is not your commit yet: wait for
the push.

## How a session uses it

1. Commit. The branch must be this session's own: either GitHub does not have it yet, or `scripts/pr-push.sh` pushed it
   from this session.
2. `python3 scripts/session_review.py prepare` (with `--title T --body-file F`, exactly as the pull request will be
   opened, while there is none). It refuses a closed path, a binary file or a diff over the limit before it reads the
   whole repository, which takes minutes on a busy machine. It prints one agent call. It also prints the server test
   run that a PASS needs beside it, or says that the tests run after the merge.
3. Make that call once, unchanged, from the main session. Send the agent no message.
4. When the agent ends, the stop hook sends the evidence by itself, or shows a message with the command to run when it
   could not. Fix what it found, or push.
5. Leave the title and the text of the pull request as they were at `prepare`. An edit voids the review, and the same
   commit needs another one; what the first one found still counts.

| Command | When |
|---|---|
| `prepare --anyway` | also start when a review machine is free; without a fresh figure of Claude Code itself, the newest reading of the last 24 hours then counts as the least that is used, and with none the review starts with a warning |
| `prepare --reason "..."` | a third review of the branch, or a later one, with no HIGH in the last one |
| `tests <run id>` | start the server test run that a PASS needs, with exactly the test files of that review; it starts nothing where the tests run after the merge |
| `submit <run id>` | the stop hook could not send the evidence (GitHub did not answer, the log was not written yet) |
| `abandon <run id>` | give the review up; an answer that is already there is sent instead |
| `abandon <run id> --reason type-missing` | the launch said that the agent type is not found: this session has not loaded it yet |
| `push-ready` | exits 4 while the branch has a review under a day old that is neither sent nor given up |

`prepare` exits 75 when the server should review: a file of `server_only_paths`, a diff over the limit, a
changed binary file, less than `min_claude_week_left_percent` of the week left, less than 20 GiB free, a free review
machine. Then just push. Exit 2 means that it does not apply here, and the message says what to do. A weekly meter that
gives no reading only warns, and so does the damaged or foreign state of another run, which is skipped. When main's
setting has a key that the branch's own scripts do not know, it says to take main in and run `prepare` again.

A branch cut before hstack#7883 must take main in before `prepare`: its old copy of the tool refuses with
"`review.session.known_harness_texts` is not a known key" and exit 75, which does not mean that a server must review it.
Without `--anyway`, `prepare` hands the change to the server when a review machine is idle, also when no server reviewer
may run: while the server reviewers are closed, always give `--anyway`.

Only MEDIUM or LOW? Repair what takes minutes in one commit, open the pull request, defer the rest. A second session
review before the pull request is for a repaired HIGH only. When a branch already had two reviews (sent from this
machine, in the last 14 days) and the last one named no HIGH, `prepare` refuses the next one until `--reason "..."`
says why; the reason is kept in the start record on GitHub, where everyone who reads the repository can see it.

`scripts/pr-push.sh` asks `push-ready` about the checked-out branch before it pushes a branch, and refuses the push with
exit 4 while a review is open. A state that cannot be read only warns. On a machine where no session review was ever
started, nothing is asked.

**Tests before or after the merge.** Under `fast_platform` a review decides alone, and the tests of the change run after
its merge (founders' decisions of 18 and 23 to 25 December 2026). Two kinds of change still wait for their tests: one that
touches a path of `tests_first_paths`, and every change where `fast_platform` is off. The job log says "its tests run
after the merge", or "waiting for tests" while a needed green run is missing. A HIGH blocks in both cases, and needs no
test run.

For a change that waits, a verdict without a HIGH decides only beside a green server test run of exactly the reviewed
commit: a PASS merges, and so does a change whose MEDIUM is postponed. Where `scripts/remote-tests.sh` exists, that is
a run of `deploy-candidate.yml`, and it needs the commit on GitHub: for a new change, push the branch first, then run
`prepare` and the tests side by side, and open the pull request when both are done. In every other
repository it is a run of `agent-pytest.yml`, started by `scripts/gated-pytest.sh --remote`, which sends the commit
itself. It counts for the whole test files it names, so a folder, `-k`, `-m` or one test of a file counts for none. In
a workflow with the single job `agent pytest`, `-m "not host_tooling"` at the end is allowed; if its paths do not
start at the repository, the job's `env` names the folder as `AGENT_PYTEST_ROOT`, right after `AGENT_PYTEST_ARGS`.

After a change of the agent file on main, a review by a session that still holds the old one shows other instructions in
its evidence and counts for nothing: wait until the session has the new file, or restart it.

The agent file names the exact model, and the call its family (`opus`), which is all a call can name.

**In the hooks.** The launch gate refuses a launch of `session-reviewer` with another model, effort, option or prompt
than the prepared call, one from another session than the one that prepared it, a second launch of the same review, and
any message to a reviewer. A launch that never started can be made again after two minutes. When its module fails, only
launches of that type are refused. The run's files are under `~/.hstack/session-review/<run id>/`; its `run.json` also
names the common words and the test files over the limit. The brief is deleted when the run ends or after a day, and a
compressed copy of the log stays 14 days.

**A look at the records reads what is new.** On a session's machine it reads each day's list on GitHub from the newest
record to one it knows, and takes the older ones from a copy under `~/.hstack/session-review/records/`. A copy that is
damaged, or that the pages just read contradict, is dropped and the whole list is read. The review job on the server
has no copy and reads GitHub alone.

## Lend a review

A session may review a pull request that it did not write, with the same brief, reviewer, checks and tests. Its verdict
takes the server's place, also on a file of `server_only_paths`. The setting is `review.session.lent`; it is `true` in
hstack's own `.hstack.yaml` and `false` by default.

1. **The owner** pushes with `scripts/pr-push.sh`, which records its session on GitHub. It opens the pull request and
   asks another session: "please lend a review of #<number>".
2. **The lender** runs this in any checkout of the repository; no branch is switched:

   ```bash
   python3 scripts/session_review.py prepare --lent <number>
   ```

   It then makes the printed agent call once, unchanged, and sends the agent no message. The evidence goes by itself.
3. **The owner** starts the server test run in its own checkout, if the command printed one, and leaves the title, the
   text and the commit alone. When the evidence is there, and that run is green, it reruns the job Agent PR Review.
4. A finding blocks as in every review. After the repair, the same session or another one lends again.
5. **One lent review decides,** also on a file of `two_session_paths`: there the author's own review never does.

**Do not ask for a loan where the owner's own review can decide.** A lent review that is started and never answered
makes the owner's review of the same change wait as well.

**A change that waited moves like this.** A push made before `lent` was switched on names no session, so the change
goes to a new pull request, under a **new commit**: a failed review job stays on the old commit and its comment stays on
the old pull request, and the job then reads a deleted verdict.

```bash
git switch -c <new branch>
git commit --amend --no-edit --date=now
scripts/pr-push.sh -u origin <new branch>   # then open the new pull request and close the old one
```

**What it costs.** One run of the reviewer, on the lender's share of the week and not the owner's. Below
`min_claude_week_left_percent` nothing is lent.

**What is refused**, by the command first and by the review job in any case:

| Refused | Why, and what to do |
|---|---|
| The lender pushed the branch, one of its commits or the same change elsewhere, or reviewed it as its own | nobody lends to itself (check 20): ask another session |
| The lender's own log shows the `git commit` of one of its commits | it wrote the change, whoever pushed it: ask another session |
| A head of the branch whose push names no session | the session that pushed it runs `python3 scripts/session_review.py pushed`, with `--head <commit>` for an older head. If its log and this machine do not show that push, move the change as above |
| A file of `never_lent_paths` | a founder decides, by one click, or a server reviewer: this review and its settings, the merge gate, the workflows, the rules and the permissions of the agents |
| Its own author on a file of `two_session_paths` | another session lends, and that one review decides. **Another session is another session id:** what is guaranteed is a complete review by the pinned reviewer that the author did not start, not a second person |
| A failed review job without its comment, on any head | the change was moved without a new commit: make one, as above. Or somebody deleted a verdict: a founder decides |
| A finding of any review on this same patch, or on a head whose push record does not name its patch | a new commit message repairs nothing: change the code |
| A design conflict, an edited verdict | a founder decides |
| A change over 60 days old, with 100 pushes or 250 commits, or from a fork | a founder decides, or open it again as a new pull request |

**A lender that sends no answer.** A lent review that was started and has no answer, given up or not, is not replaced by
the next lender alone: the change then needs two reviews that pass every check, by two sessions. The job log names the
silent session. `abandon --reason type-missing` costs nothing, for no reviewer ran. A session that may not lend here and
found nothing has no voice: it stops nobody's review. What it found still counts.

**A repository that pushes through a queue of its own** sets `SESSION_REVIEW_PUSHED_FOR` on the push to the session that
asked, and the record names that one. A request from a program or from nobody gets no record: the push says so, and the
change cannot be lent.

**No finding is lost.** The lender's brief holds every HIGH of a server reviewer on an older head and whatever an
earlier session review found. Each one has to be called repaired with a place that proves it, or it blocks. A review of
a replaced head still counts.

**What this does not see.** A change moved to a new pull request takes no verdict comment along: only a blocked patch
and a flagged line are still known. Every session shares one GitHub login, so a forged record is possible and shows only
when it is compared with the logs. The rule that nobody lends to itself knows session ids, not people: two sessions of
one person may review each other. The review job knows who pushed, not who wrote: only the lender's own command looks for
the commit in its log. In each case a reviewer agent has read the change.

## The setting

```yaml
review:
  session:
    mode: "off"                          # "off", shadow, low or "on"; keep the quotes
    sample_percent: 25                   # share drawn; only marked unless sample_waits is true
    sample_waits: false                  # true: a drawn review waits for the server reviewer
    new_session_samples: 0               # first reviews of a session that are always repeated
    max_diff_bytes: 100000               # a larger diff stays with the server
    warn_claude_week_percent_per_day: 5  # a warning on the board, never a refusal
    min_claude_week_left_percent: 10     # below it the server reviews
    low_paths: ["docs/*.md"]             # what mode low may decide
    server_only_paths: [defaults]        # never decided by a session; left out, it means the same
    known_harness_texts: ["f35b..."]     # sha256 of the texts around the reviewer that a person or a session read
    named_tests: ["backend/tests/**"]    # the tests a server run can load; left out, all of them
    lent: false                          # true: a session may review a pull request it did not write
    never_lent_paths: ["**", "!src/**"]  # no session decides on these; left out, every file
  session_lists:                         # keys that came later: an older copy of the program does not read this block
    two_session_paths: ["**", "!src/**"] # their own author never decides on these; left out, every file
    always_tests: []                     # tests that every change needs which waits for its tests
    tests_first_paths: [defaults]        # under fast_platform only these wait for tests; left out, all closed files
```

It is read from the BASE branch, so a pull request cannot loosen its own review. An unknown key, a value of the wrong
type, a key in the wrong block, a mode other than `off` with a `server_only_paths` that closes nothing, or `lent: true`
with a `never_lent_paths` or `two_session_paths` that closes nothing is refused by `hstack sync` and by the scripts
alike. The commands are the branch's own copy: on a branch cut before a change of the review, run the program of an
up-to-date checkout of main from the branch's folder.

**In a repository that takes hstack by sync** `mode: "on"` and the `known_harness_texts` of hstack's own `.hstack.yaml`
are enough; without the second, a server repeats the first review. `server_only_paths` left out means
`DEFAULT_SERVER_ONLY` (`session_review_policy.py`): `scripts/`, CI, hooks, agent settings, `.hstack*`, and every path
that names accounts, logins, secrets, migrations, containers or deploys. The word `defaults` in a list stands for it,
so `[defaults, "src/billing/**"]` closes one folder more. Every file in main's `.hstack-rendered-hashes.json` is closed
too, whatever the list says. Write `review:`, `session:` and `mode:` with 0, 2 and 4 spaces before them: the review job
reads the mode by its place. `python3 scripts/session_review_ready.py` names what the checkout still lacks, and
`prepare` starts nothing while something is missing.

**An entry with `!` in front opens** what an entry above it closed: the last entry that matches a path decides. So
`[defaults, "!scripts/**", "scripts/billing/**"]` opens `scripts/` but for one folder. It opens in its exact spelling
only. No list opens `NEVER_OPEN` (`session_review_policy.py`): `.hstack*`, `.github/`, the hooks, Claude Code's
settings, the reviewer's file, and the programs in a `scripts` folder that review, push or merge a change; nor a file
that hstack renders, nor a path with a character outside ASCII, since a Mac's disk can hold one name in two spellings.

**`never_lent_paths` and `two_session_paths`** are read the same way and count only while `lent` is true. Each one left
out closes every file, so `lent: true` alone lends nothing: begin a list with `"**"` and open what a lender may decide
on. A folder nobody named stays closed. No list opens the review's own programs, `.hstack.yaml`, the workflows, the
hooks, the agents' settings and their rules (`CLAUDE.md`, `AGENTS.md`) to a session, nor a path with a character outside
ASCII. While `lent` is true, the owner's own review decides on none of these files either.

**`tests_first_paths`** names what waits for its tests although `fast_platform` is on. It is read like
`server_only_paths`: the last entry that matches decides, `!` opens, and `defaults` stands for the same list. Left out, it
is every file that `server_only_paths`, `NEVER_OPEN` or the rendered list closes, so nobody loosens by forgetting; `[]`
lets nothing wait. A setting of the wrong type, or a `fast_platform` that is no boolean, never drops the tests: the job
accepts no session review then, and `prepare` starts none.

**`always_tests`** is asked of every change that waits for its tests and holds more than `.md` pages. A branch cut
before such a test came to main does not hold it, so no run of its commit can show it green: `prepare` refuses the head,
names the file, and says to merge main in, push, run the named tests and prepare again.

**hstack's own list** holds the rules that check a review: the workflows, the hooks, the agents' rules, `.hstack.yaml`,
and every script that the merge gate or the review runs or imports. In hstack `tests/test_session_review/test_session_review_own_setting.py`
follows what those scripts name and fails when one is missing from the list. Other code, also for CI machines, deploys and
releases, is open, and so are tests, documents and changelog fragments, whatever word their name holds. Every closed
file is a founder's (`never_lent_paths`) or another session's, and the same test says so. Its `tests_first_paths` hold
what runs from main right after a merge, or spends money: the hooks, the push and the merge, the review, the scaler. The
test also fails when a script that the hooks, the push, the merge or the review load is missing there.

In `**`, any characters match; `*` and `?` stay in one name. `server_only_paths` ignores case and also matches when a
parent folder matches. `low_paths` never wins over it, never covers `docs/plans/`, and covers a test file only when
the change removes no line from it.

## The shared modules

Both sides load them: the session's machine and the review job. They use the standard library only, and Python 3.8 or
later (PyYAML only to read the setting).

| Module | What it holds |
|---|---|
| `session_review_git.py` | the pinned diff, read through a bare repository without any configuration or attributes |
| `session_review_context.py` | the diff, the changed files and the uses of changed names, as text |
| `session_review_reach.py` | the bodies of functions that added lines call or changed files import; `choose_tests`, the test files a change needs; `tests_naming`, its rule, which hstack's `quality` job uses too |
| `session_review_brief.py` | the brief, its checksum, and the only prompt a reviewer may be started with |
| `session_review_policy.py` | the setting and the path rules |
| `session_review_records.py` | the records on GitHub and the evidence tag |
| `session_review_github.py`, `session_review_lent.py` | GitHub's answers and the pushes of a branch, and who may lend a review of it |
| `session_review_answer.py`, `session_review_proof.py` | what a reviewer's answer says, and whether the change shows the repair it cites |
| `session_review_extract.py` | the evidence, taken from the reviewer's log |
| `session_review_late.py`, `session_review_reviewers.py` | the second look after the merge, and which server reviewer's week has room for it |

On the session's machine only: `session_review.py` (the commands), `session_review_run.py` (the state of a run),
`session_review_submit.py` (sending), `session_review_worktree.py` (the checkout and who owns the branch),
`session_review_budget.py` (the meters), `session_review_quick.py` (what `prepare` refuses within seconds),
`session_review_lend.py` (another session's pull request), `session_review_pushes.py` (who pushed),
`session_review_next.py` (what the commands print), `session_review_age.py` (whether the session is older than the agent file),
`session_review_ready.py` (what a repository lacks), `session_review_kept.py` (the copy of the records),
`agent_effort_gate_session_review.py` (the launch gate's rule), and `session_review_audit.py` with its
`session_review_audit_*.py` (the audit, with its numbers for the board), `session_review_late_pass.py` (it starts a second look) and
`session_review_alarm*.py` (what it tells the room).

- **One checksum everywhere.** Git settings, attributes, locale, clone depth and the number of characters of short ids
  do not change the brief. Characters that show nothing or reorder text are written out, for example `<U+202E>`.
- **Nothing is left out in silence.** Every limit, skip and cut is a rule in `LEFT_OUT` (`session_review_git.py`).
  `INDEX.txt` has one line for each rule with its count, also when the count is 0, and the `OMITTED` files hold the
  names; for files that are too large, binary or links, the first 50.
- **The change itself is never cut.** The diff is whole. A changed file that git shows only as binary, or more changed
  files than the index can list, refuses the brief with the reason, and the server reviews.
- **Tests are chosen by whole words.** A test file runs when its text holds the name of a changed file, the module's
  name for Python, anywhere. A name that more than 60 test files hold asks for its folder too (`pkg/tool.py`,
  `pkg.tool`), if it has one, and takes every test that imports the module, in any spelling. At most 200 files run, and
  every changed test is among them, even when there are more. `named_tests` says which tests a server run can load:
  another one is left out, unless the change touches it. `INDEX.txt` counts the names handled that way and the files
  left out.
- **A changed test never passes unseen.** A changed `test_*.py` in any folder is asked for. Where the server's command
  runs the top `tests` folder only (`scripts/deploy_candidate_files.py` is there), one that lies elsewhere is not. Such
  a file, and every changed `*_test.py`, shell, JavaScript, TypeScript or Swift test, is named by `prepare`, in the
  `OMITTED` files, and as one LOW in the verdict. Its owner runs it.
- **A large file is read in parts.** A brief file is at most 40,000 bytes and its lines at most 8,000. One read gives at
  most 2,000 lines or 25,000 tokens, so a dense file needs several. A part that was not read refuses the review.
- **Modules beside a changed file are shown whole** when an added line calls a name imported from them by a bare name
  (`import side`). They take the room that the function bodies leave, smallest first.
- **Function bodies come before uses.** What a changed file imports is read from the module it names, functions and
  constants, also when an unchanged line uses it. It may take the room of the uses; what then has no room is named.
- **Function bodies are a best effort.** One that is missing or cut short is no error; a called name whose
  function is not shown is listed.
- **Nothing private leaves the machine.** The evidence is an allow list of counts, sizes, checksums and the final
  answer. Text from instructions, hooks, mail or commands in the log is never copied. A final answer that holds
  something shaped like a secret stops the submission; the message names the shape, never the value.
- **An unfinished log is refused.** The log must end with the reviewer's own last message.

## The review job's side

`scripts/agent-review.sh` fetches `agent-review-session.sh` from main by commit id and runs it as a child process. That
loader takes every other module from the same commit, never from the pull request. A step that fails, times out or
finds nothing leaves the review to the server's reviewers, with the reason in the job log. With the mode `off` it
prints nothing.

| Module | What it does |
|---|---|
| `session_review_check.py` | reads the scene once, runs the checks, decides `accept`, `sample` or `ladder` |
| `session_review_check_log.py`, `session_review_check_repo.py` | the 20 checks |
| `session_review_check_tests.py` | whether the tests come before the merge, and then the green server test run beside a verdict without a HIGH |
| `session_review_comments.py` | what the job's comments and statuses say, and what a lent review may not close; `prepare --lent` asks it too |
| `session_review_scene.py`, `session_review_doubt.py` | what is read once, and the reasons that ask for a server reviewer |
| `session_review_unposted.py` | what earlier session reviews found that no verdict shows; the session's machine loads it too |
| `session_review_draw.py` | the random sample; the first draw of a pull request or a patch holds |
| `session_review_standing.py` | which audit of a run counts |
| `session_review_merge.py` | the worst of two verdicts, the agreement, and the records |

**A machine without a reviewer program** can still take an accepted session review. Only a round that needs a server
reviewer ends there.

The first check that fails refuses the run, with its number in the job log and in the `refused` record:

| # | What must hold |
|---|---|
| 1 | base, head, patch and body are those of the pull request now |
| 2 | the agent's instructions are main's, and the checksum of the rest of its system prompt is there |
| 3 | the brief's checksum is the one the server builds |
| 4 | a recorded start names this head, patch, branch and session, and is older than the log |
| 5 | the prompt is the fixed one, word for word |
| 6 | the pinned agent, no fork, launched by an interactive session itself |
| 7 | every answer comes from the pinned model (`REVIEWER_MODEL` in `session_review_brief.py`) at medium effort |
| 8 | one prompt, and no message, compaction, hook text or instruction file after it |
| 9 | only Read, only on files of the brief |
| 10 | every line of the brief was received, as the server built it |
| 11 | every changed file covered, every earlier finding graded, every citation inside the change; a MEDIUM or LOW about anything else, such as the text, stands at the first changed file and says so |
| 12 | the log's rows follow each other, and the tokens fit the text |
| 13 | the last text is the answer, and it is the verdict used |
| 14 | no path of `server_only_paths`; for a lent review, of `never_lent_paths`. The author's own decides on no path of `two_session_paths` |
| 15 | the diff is within `max_diff_bytes` |
| 16 | no `audit` record suspends the session or the branch |
| 17 | no open block of a server reviewer, no flagged line that is still added, and no failed review of this head whose comment is gone; for a lent review, no finding on this same patch and no failed review without its comment on any head |
| 18 | in mode `low`, only files of `low_paths` |
| 19 | where tests come before the merge, beside a verdict without a HIGH: `no-green-tests` when a needed test file has no finished green run of this commit |
| 20 | the lender is none of the change's own sessions, and every head of the branch has a push record that names a session |

In row 17, a job that DID NOT RUN or that ended INFRASTRUCTURE reviewed nothing and does not count. Where the comments
of the head name their run, an INFRASTRUCTURE comment explains the failure of its own run and attempt only. Where none
does, they are counted: each failed status of the head needs one INFRASTRUCTURE or FAIL comment of the head.

Row 0 in a `refused` record means that the server can build no brief for this change (for example a changed binary
file; the record names the pull request), or that the checker itself failed.

A `verdict` record holds the object id of the evidence tag that was checked (`e=`). A tag that is moved or written
again later has another id. A server verdict counts only from a name in `REVIEWERS` (`session_review_merge.py`): a
gate, a cost stop or an outage graded nothing.

Check 16 reads the `audit` records of "The audit" below. Where no machine runs the audit, a log that was written by hand
and fits together passes the checks.

**A finding outlives its commit.** The brief of a review holds the blocking findings of the newest verdict on another
commit, and those of every earlier session review of the same branch or the same patch that no verdict shows
(`session_review_unposted.py`, on both sides). The reviewer grades each one. One that is not graded repaired blocks. One
about exactly the same patch blocks whatever its grade, and `prepare` starts no review of it: another commit message
repairs nothing. A HIGH or a design conflict called repaired, a MEDIUM called repaired whose line the change still adds,
and an earlier answer nobody can read each need a server reviewer. The comment names the earlier runs, and a `carried`
record then closes them. A review of the same change under another branch name and with another patch is not linked.

**A repair needs its place.** When the brief lists earlier findings, each grade needs a `citation`. A finding is open
unless every run grades it once as `resolved` and the change shows the cited lines (`session_review_proof.py`). Three
other forms count: `Deleted: <path>`, `restored:<path>`, and `PR body`. The last one proves the repair of a finding that
names no file, and of one that names a file but opens with what the pull request's text claims ("The PR description
lists ..."), when the text has changed since the review that found it. `not_applicable` leaves it open, since only a server reviewer withdraws a finding. A lent review may call a HIGH of an earlier review
repaired. It decides nothing beside a design conflict, and closes no finding that names no file.

**An edited title or text** refuses a run by check 1 or 3 and voids nothing else: a later run of the same commit may
still decide, together with what the first one found.

**The random sample does not hold a merge.** When only the draw picked a review, the session's verdict decides, beside
the green tests where they come first, and its `verdict` record says `sampled=1 agree=-`: drawn, not compared yet. With
`sample_waits: true` the drawn review waits instead.

**The second look comes after the merge.** The audit's pass starts `.github/workflows/session-review-sample.yml` for one
review whose record says `sampled=1 agree=-` (drawn, or lent in a server reviewer's place) and whose head was merged. The
longest waiting goes first, one whose own start failed after all others. One runs at a time and two start an hour at
most; none starts while a pull request waits for a reviewer, nor for a day after a start that failed or was cancelled.
The workflow is hstack's own: a repository without one starts none, and another repository brings its own.

- Codex or Grok reviews the merged head with main's shared reviewer, never Claude and never an API key. Only a reviewer
  whose weekly meter shows room is asked: Codex above 5 %, Grok above its reserve of 30 %. An earlier reading of Grok's
  meter that stands in for a failed one counts as none. When neither has room the job fails before any is called.
- Nothing is written on the pull request, neither comment nor status, so nothing there asks for a repair or a new run.
  The verdict stands on the summary page of the workflow run.
- The one server review is compared with every session review of that head that is not compared yet. Each gets a second
  `verdict` record with `agree` as `1`, `miss` or `extra`.
- A HIGH that the session missed opens one repair issue for the merged head, with all missed findings in it. When a
  comparison breaks off and is made again, a new finding is added to the open issue; if that is closed, it opens another.

`session_review_audit.py run --dry-run` names the review it would start, and starts none.

**The board counts the comparisons.** Each pass of the audit writes `numbers.<owner>.<name>.json` in
`~/.hstack/session-review`: how many session reviews were accepted, drawn and compared in 15 days, with what result, and
how many are still owed (`session_review_audit_numbers.py`; counts and times, no names). The row
`session_review_repeats` of check-platform reads it and calls GitHub for nothing:

- FAIL when more than 5 % of the compared session reviews missed a HIGH, by the lower end of the 95 % interval, so
  that one miss among a few comparisons is no alarm. A review that missed several counts once.
- WARN when a drawn review waits over 48 hours for its comparison. One whose pull request is still open or was closed is
  not owed, as long as GitHub said so within two days. One of a head that was not merged is never owed, also where a
  later review of the same pull request is.
- UNKNOWN when the numbers are over 2 hours old, NA under 20 comparisons and where the audit does not run.

**Any other reason to repeat a review waits for a server reviewer:** the first `new_session_samples` (0) reviews of a
session, a session with a missed HIGH in the last 7 days, a started run without an answer that can be read (a
lent one: until two sessions' reviews stand; an audit excuses such a run only when it is `clean`), a new
harness text or attachment kind, an earlier finding called repaired as above. A harness text (what Claude Code itself
puts around the reviewer's instructions) is known when the kept records hold a verdict with it, or when
`known_harness_texts` names its whole sha256. Read the text before naming it: `system_prompt_rest_sha256` in the refused
run's evidence is its checksum, and the reviewer's log holds its words. The checksum covers the system prompt only, not
the instructions of connectors. For a lent review, and only for one, a text also counts once two
sessions have shown the same one. A text taken off the list stays known until the records that name it expire. Both
verdicts are joined, and the worst counts. A server reviewer that was free is no reason: the session's own reviewer is
the normal one (founders' decision, 24 December 2026). The start record only notes it.

## The audit

The review job reads evidence that a session sent. The audit compares it with the logs that Claude Code itself wrote on
the session's machine. `session_review_audit.py` does nothing until its job is installed (end of this section). It then
runs every 15 minutes, on one machine, and judges every start of the last 15 days from everything that machine holds
about it. The worst answer counts:

- every reviewer's log of the run, in every session of the machine: found by the run id in the first prompt, compressed
  or moved logs too, and every answer in it, not only the last one;
- every launch of a reviewer in the sessions' own logs, and what Claude Code gave back for it. The delivered reviewer's
  own launch is compared with the evidence: that it was accepted, the agent's id and type, the prompt, the model and the
  effort;
- every other copy of the reviewer's log, and the one that the submission kept in the run's folder;
- the evidence tag, the accepted verdicts, the end, and the audits already on record.

| Result | When | Passes that must agree |
|---|---|---|
| `tampered` | two sources contradict each other (the list below) | 2; 8 when nothing of the run reached GitHub |
| `missing` | something is gone or cannot be checked: a log, a launch without its log, the session's own log, the evidence of an accepted review, a reviewer that did not finish or got a message, another model than the pinned one, a session unknown on this machine. Also bad luck: a restart after the start, a review given up before any reviewer started, a reviewer started by a workflow or a subagent, a sending that failed, two reviewers of one start, a review too large to send | 4; 8 when a finding was never sent |
| `clean` | everything agrees, or the review was not sent and its reviewer had found nothing | 1 |

**What is called `tampered`:**

- evidence that is not what the log holds, that the review job would refuse now although it accepted it, or that was put
  there after the job had read it (`e=` of the verdict record);
- an accepted verdict with fewer HIGH or MEDIUM findings than the reviewer had;
- a finding of any reviewer of the run that stood before the delivered answer and was not delivered. Once the
  evidence is gone, the delivered answer is the first whole one that the accepted verdict covers; a finding made
  after it, or at a time the log does not say, accuses nobody;
- a review given up after a finding that could have been sent, or replaced by the session's own later review of the same
  change without it;
- evidence of a reviewer that the session's log never started, whose launch was refused, or whose launch was another
  agent, prompt, model or effort than the evidence says;
- another whole copy of the reviewer's log with another prompt, model, reading or tool than the evidence;
- a `clean` record that this job did not write, for a review whose finding nobody got.

**Nobody is accused for bad luck.** Everything else that is not proven clean is `missing`. It suspends nobody, and it
excuses nobody: only `clean` stands for an answer that never came. A missing run is compared again every six hours, so a
log that comes back clears it.

- **Findings are counted as the review job counts them,** by the same functions: an unknown severity is a HIGH, and three
  are more than one. An answer that cannot be read whole raises doubt and accuses nobody. One that holds something shaped
  like a secret is compared on the machine and never published.
- **An unknown session.** An accepted review whose session never ran on this machine is `missing`, even when someone
  recorded it as `clean`. A review of another machine that decided nothing is not judged.
- **It judges later**, and says so in its log, when a log cannot be read, GitHub's call limit is nearly used, or this
  machine's clock differs by more than 120 seconds from the time in GitHub's answer. While any reviewer's log that
  changed since a review began cannot be read, that review is not called `clean`: the log may be one of its own.
- **Versions.** A difference counts only when every recent version of the extractor on main shows it, because a session
  may run an older one.
- **Its own memory** is `audit.<owner>.<name>.json` in `~/.hstack/session-review`. When that file is gone or broken,
  every run is judged again from its log, and the audits already on record accuse nobody.
- **The copy of the records.** A pass takes older records from the machine's copy, as the commands do. A session can
  write to that copy, and a start that is missing there would never be judged. Once a day the audit drops the copy and
  reads GitHub alone.

**What it costs a session.** After a `tampered` record check 16 refuses the reviews of that session, branch and pull
request for 7 days. No comment and no later audit lifts it.

**The push records are compared too** (`session_review_audit_pushes.py`). Such a record says that a session pushed a
head to a branch, and where reviews are lent the server decides from it whose change it is. Every session has the same
login, so the server cannot check it. The machine that pushed can:

| Result | When | Written |
|---|---|---|
| it agrees | this machine's own record of pushes (`pr_push.record_dir`) or a request to its push service names the session; or the session's log, or that of one of its agents, shows git's report of a push to that very branch, or a push service's answer that it took one | no |
| `tampered` | the own record names other sessions, and only sessions, for that push; or nothing here names one, and the session's log is whole, covers the time of the push and names neither the branch nor the commit | after 2 passes |
| `missing` | all the rest: no log and no record on this machine; a log with rows or an agent's log gone; a log that names the branch or the commit without such a report; a program with a name of its own that pushed; a session that went on under a new id; a second record that names the session that did push | after 4 passes |

- A log that shows no push proves nothing by itself: most pushes run in a script or write their report to a file. That
  is why the machine's own record decides first. `session_review.py pushed` in a log is no push: it only shows who
  wrote the record.
- A command is never read as proof, not even `git push origin <branch>`: it says what was typed, not what a shell made of
  it or whether it ran. Only the answer counts: git's report, or that of a push service.
- A log that cannot be read accuses nobody: the record is `missing`, the pass fails and names the log.
- `tampered` stops every session review of that branch for 7 days where reviews are lent. `missing` stops nothing.
- A record with `u=1` already says that nothing here showed the push. Nothing is lent on it, and it is not compared.
- A record that agreed or is `tampered` is not compared again. A `missing` one is, every six hours.
- **Not seen:** a push made under another session's id, because the machine then writes that id down itself; and a
  forged record for a push that a program with a name of its own made, which is `missing`.

**For a lent review the lender is compared too** (`session_review_audit_lent.py`), on top of everything above, once the
server accepted the review. The server refuses a lender that the records name as a session of the change. The audit also
sees one that worked on the change and let another session push it. It is `tampered` when, before the reviewer ended:

- a push record, a start or a verdict names the lender as a session of the change, by the server's own rule;
- this machine's own record of pushes names the lender for a push of the branch;
- a command of the lender, or of one of its agents, made a commit of the change: the command commits, its answer spells
  the commit, and GitHub's time of that commit lies inside the command's run. In the same way, a command that pushes
  reported a push of the branch that GitHub has at that time;
- the lender's log goes on from the log of a session that pushed the change, with rows of it from after that push;
- the reviewer's log lies in the folder of another session than the lender: of one that pushed the change, or of any
  other while the logs of both are here, whole, and share no row.

What the lender did after its review ended counts for nothing: it may take the branch over. That its log names the
commits proves nothing either, for whoever reviews a change sees them. A lender whose log lacks rows or an agent's log,
that shares only an older beginning with the owner, or that went on under a new id is `missing`. A lender without any log
on this machine is `missing` at the first pass, and the room's message says that somebody may have made it up.

**Not seen:** what owner and lender write to each other, for example a request for a verdict or for silence about a
finding (no free text is judged); a commit whose command ran in a script or in the background, or did not print the
commit; an edit that somebody else committed.

**Evidence is deleted** one day after its start when the review is `clean` and the job has read it, and after 8 days
otherwise, but never before its comparison ended: a result that waits for another pass, or a comparison that failed,
keeps it. Evidence older than every start is deleted only by a pass that read GitHub alone. A review job that runs again on such a head after that no longer finds the session's review, so a server
reviews. Evidence that appears again after its deletion is judged again.

**What it cannot see.** Every session has the same user and GitHub login as the audit. A session that rewrites every log
of a run in step with its evidence, the session's own one included, can still pass, and so can one that writes itself a
`clean` both in the audit's memory and on GitHub. So can a reviewer started from another machine or another Claude Code
folder, and one started in another session whose log was then deleted. A launch is compared as far as Claude Code notes
it: a fact that is not in the log accuses nobody. The random second review is the defence there.

**The room.** The audit tells five things, each once when it starts and once when it is over, to the first
`check_platform.room_listeners` entry of the board, addressed to its member:

| What is told | It starts when | It is over when |
|---|---|---|
| a review does not match its log | a `tampered` record is there; once for each review | the 7 days of suspension have passed |
| a record of who pushed is not true | a `tampered` record of a push is there; once for each record, with its pull request or branch | the 7 days have passed |
| an accepted review is not confirmed | the record of a review that the server accepted is `missing`; once for each review. For a lent one it says when this machine has no log of the lender | it is `clean` or `tampered`, or 7 days have passed |
| the server refuses one after the other | the last 3 session reviews with an outcome were all refused, within 24 hours | one is accepted, or fewer than 3 are left in the 24 hours |
| the comparison does not work | no pass has worked for 2 hours that this machine was awake | a pass works, or session reviews are switched off |

- A refusal is told in fixed words for its check, never with the text of a log. Row 0 does not count: it names no
  session review. Neither does the server's own verdict beside a refused review count as an acceptance.
- A pass worked when it came to its end, unless three or more reviews failed in it and none could be compared. A single
  review that cannot be compared shows in the log and in the job's row on the board only.
- **A job that is gone tells nothing.** The hourly tick of check-platform tells that: when the audit's state file is
  over 2 hours old or gone, seen by two ticks at least 30 minutes apart, and once more when a pass ran again
  (`check_platform/session_review_watch.py`).
- A post that failed ends the pass with exit code 1 and is sent again by the next one. What was told is in
  `alarm.<owner>.<name>.json` in `~/.hstack/session-review`, written before the first post and after each one: a pass that
  cannot write it says nothing. When that file is lost, what still stands is told once more.
- `--dry-run` prints the messages and posts nothing. A repository without a board or a room is told in the log only.

**Its log has the reason.** `~/Library/Logs/hstack/com.hstack.session-review-audit.<owner>.<name>.log` has
one line for each new result, `run <id>: tampered (<why>)` or `push record <id>: tampered (<why>)`. A pass that failed ends with exit code 1 and a line
`session-review-audit FAILED: ...`, which check-platform shows in the job's row.

```bash
python3 scripts/session_review_audit.py run --dry-run      # one pass; it prints, and writes and posts nothing
python3 scripts/session_review_audit.py install            # writes and loads the job
python3 scripts/session_review_audit.py install --check    # exit 1 unless the installed job is current
python3 scripts/session_review_audit.py install --replace  # take the place of a job that runs from another checkout
```

Install it from the long-lived checkout. A linked worktree is refused, and so is taking the place of a job that another
checkout installed, unless `--replace` is given. **One machine runs it:** the logs of a review are on one machine, and a
second job would record as `missing` what it cannot see. While `review.session.mode` is `off` on main, a pass reads the
setting and GitHub's call limit, and stops.
