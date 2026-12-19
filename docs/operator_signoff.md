# Operator sign-off verification (hstack#1427)

## The hole

`DESIGN_CONFLICT` findings are user-decision escalations. Per CLAUDE.md they
"require a user decision — do NOT silently patch", and are resolved by "explicit
user sign-off in the PR thread".

That sign-off was **prose**. Two confirmed forgeries:

* **QTP #4871** — the PR body asserted *"The operator authorized this wind-down
  relaxation on 2026-07-16."* No such authorization existed. Every `ALFRED ACK` /
  `GORDON ACK` / `DISPOSITION` in the thread was agent-authored under the
  operator's own `gh` account.
* **QTP #4927** — an agent posted a sign-off request built on a factually false
  premise, recorded the resulting sign-off in the PR body, and nearly merged a
  defect on that basis.

A `DESIGN_CONFLICT` could therefore be **self-certified by the very agent it
exists to gate**.

## The hard constraint (read this before "improving" the gate)

Agents run with the operator's own `gh` credentials on the operator's own
machine, and the self-hosted runner executes as the same UID. **Every signal
reachable through that token is forgeable by an agent**:

| Signal | Forgeable by an agent? | Why |
| --- | --- | --- |
| PR comment / body text | **Yes** | `gh pr comment` under the operator's token |
| Label (`operator-approved`) | **Yes** | `gh pr edit --add-label` |
| PR review "Approved" | **Yes** | `gh pr review --approve` |
| GitHub Environment approval | **Yes** | token has `repo` scope + `admin: true` |
| Repo/org variable or secret | **Yes** | token can write them |
| `performed_via_github_app` | **No help** | `null` for BOTH a `gh` CLI comment and a browser comment — measured on QTP #4871, see below |

**Do not propose any of the above as the fix.** They are security theater.

### Measured provenance discrimination (2026-07-17)

Checked against real QTP #4871 comments:

```
{"app":null,"auth":"OWNER","user":"hadrien-de-march"}   <- agent, via gh CLI
{"app":null,"auth":"OWNER","user":"hadrien-de-march"}   <- indistinguishable
```

`performed_via_github_app` is `null` for OAuth/PAT-authored comments **and** for
browser-session comments. `author_association` is `OWNER` for both. GitHub's REST
API exposes **nothing** that separates a `gh`-CLI comment from one the operator
typed in a browser. Provenance discrimination is **not available**.

### Measured key custody (2026-07-17)

| Probe | Result |
| --- | --- |
| `gpg` installed | **No** (`command not found`) |
| `git config user.signingkey` | **unset** (local and global) |
| `commit.gpgsign` | **unset** — all commits `%G? = N` (unsigned) |
| `~/.ssh/id_ed25519` passphrase | **NONE** — key is unencrypted on disk |
| Agent can sign unattended | **Yes** — `ssh-keygen -Y sign` succeeded with no prompt |
| Hardware token / Secure Enclave agent | **None** (no Secretive, no 1Password, no PKCS#11) |
| `ssh-add -l` | "The agent has no identities" |
| Runner UID | `hadriendemarch` — same as the agents |

**Verdict: with the machine as it stands today, no unforgeable signal exists.**
An agent has read access to every key material the operator has. Enabling commit
signing against `~/.ssh/id_ed25519` today would be theater: the agent can sign as
the operator.

### Rejected: exempting the reviewer's own verdict comment (hstack#1483/#1487/#1507)

The scan covers every author-controlled PR surface, and the Agent Review verdict
comment is one of them. A finding that DESCRIBES an authorization claim used to
read AS one, so the gate refused the PR on the reviewer's own words. Two ways to
carve that comment out of the scan were proposed. Both are rejected:
`operator_signoff.py` carries no exemption for this comment, and none is to be
added.

| Proposed carve-out | Why it is rejected |
| --- | --- |
| Skip (or blank) a comment whose author is `github-actions[bot]` and whose body starts with `## Agent Review` | A content heuristic standing in for a provenance check. That login is the shared actor of EVERY workflow using the default `GITHUB_TOKEN`, and the header is reproducible text. A `pull_request` workflow runs from the HEAD ref, so a PR can add one that publishes under the same actor. |
| Have the caller pass the verdict comment it "already binds by CI run/job id" to the verifier as `--exclude-comment-id` (hstack#1507) | The same heuristic, moved one script over. `guarded-gh-pr-merge.sh` selects that comment with `_is_agent_review_comment` — the SAME bot-login-plus-`## Agent Review`-header predicate — and then reads the job/run id out of the comment's own `**Run:**` BODY line. No server-side attribute says WHICH workflow authored a comment, so the id equality proves that a body reprints a public number, not who wrote it. It also re-creates an unscanned region, which is the thing being removed. |

**What is done instead (operator decision, 2026-07-26).** The producer changed so
that no carve-out is needed: `agent-review.sh` renders every reviewer-authored
text it places in the verdict as an inline code span, which is already non-claim
for EVERY author. No identity check, no redaction, no unscanned region — and an
attacker who fences a claim gains nothing, because GitHub renders it as code for
the reader too.

| Verdict surface | Treatment |
| --- | --- |
| `findings[].description` | `_quoted()` — a code span whose fence its own content cannot close (hstack#1524) |
| `redirect_to_hstack[].rationale` | `_quoted()` (hstack#1524) |
| `redirect_to_hstack[].suggested_issue_title` | `_label()` inside the existing one-backtick delimiter, PLUS the original bytes on a separate machine-readable channel (hstack#1507) |
| `### Reviewer Diagnostics` bullets | `_quoted()` — these splice up to three lines of the reviewer's own raw output (hstack#1507) |
| `summary`, `details` | Runner-synthesized only: the runner's JSON validator rejects a reviewer payload carrying any key outside `verdict` / `findings` / `redirect_to_hstack` |

Wrapping is verified, not assumed. The scan resolves character references and
HTML markup BEFORE it strips inline code, so a delimiter can be closed early by
an encoded backtick or DELETED outright by an unterminated `<!--` / `<a` / `<?` /
`<![CDATA[` running to the end of the text. Each wrapped surface is therefore
made inert UNCONDITIONALLY — a space after every `<` that could open a
construct, and a numeric reference too long for any decoder to convert replaced
by what it means — rather than parsed here first and rewritten only when the
local parser says the delimiter was lost. A conditional built on THIS parser is
a statement about the producer: the gate reads the comment in a different
process that may run a different Python, and the versions disagree about exactly
these constructs, so the producer cannot answer the question that matters
(hstack#1507). Every such rewrite is announced on BOTH surfaces — a stderr line
naming the surface, the original bytes and the cause, and a
`### Rendering notes` banner above the findings in the comment itself — so no
reviewer text reaches a reader silently changed.

**The suggested-issue title travels on two channels (hstack#1507).** Neutralizing
is LOSSY, and the pipe respelling is lossy in the way that matters: it is not
injective, so `a|b` and `a&#124;b` render to the same cell. Two parsers read that
title — `guarded-gh-pr-merge.sh::_parse_redirect_entries`, which matches an entry
against the upstream issue, and `hstack-sync-review-feedback.py`, which files that
issue — so a scraped title made the two disagree about any title carrying a pipe.
The rendered cell is therefore the HUMAN channel, unchanged, and the ORIGINAL
bytes ride beside it base64-encoded in an indented HTML comment that renders as
nothing and is not a `- ` bullet, so a parser predating it reads exactly what it
read before. Base64 rather than a second escaping: an escaping is another
rendering of the bytes and would need its own injectivity argument, while the
base64 alphabet holds no pipe, no backtick and no `<`, so nothing a reviewer
writes can close the comment early or reach the claim scan through it. Both
parsers read the channel and whitespace-compact it identically, because a GitHub
issue title is a single-line field and the two must agree byte-for-byte.

**Both surfaces are length-bounded, and the channel is what gives way
(hstack#1507).** The channel duplicates the title at base64's 4/3 expansion, and
the review schema bounds no title — so one 30 000-character
`suggested_issue_title` produced a comment past GitHub's 65 536-character limit:
posting failed and **no verdict comment existed on that head at all**, which
stalls the merge gate for that PR entirely. The bound is applied at the *ingest*
boundary, where the reviewer value is read out of the payload, so one value in
one place is inherited by the rendered cell and the channel alike — bounding only
the channel would have left the cell, which already exceeded the limit on its
own, untouched. Past `_SUGGESTED_ISSUE_TITLE_MAX_CHARS` (twice the 4 300-digit
numeric-reference conversion cap, so a title long enough to hold an over-long
reference still reaches every neutralization above it) the entry carries
**no** channel and its cell holds a marker naming the observed length and the
bound; the original bytes go to the runner log and the substitution is announced
in the `### Rendering notes` banner. Nothing is truncated — a truncated payload
decodes to bytes the reviewer never wrote, and a channel that sometimes carries a
prefix is worse than one that states plainly that it carries nothing. N moderate
titles reach the same wall, so the *assembled* comment is measured too against
`_VERDICT_COMMENT_MAX_CHARS` (65 536); over it, every channel is dropped at once
and one visible line says so, naming the observed size and how many entries lost
it. Both degradations leave an entry with no channel line — the shape a body
published before the channel has — so both consumers take the single legacy
fallback and read the rendered cell. A channel that is *present but undecodable*
still raises in both, because filing or matching an issue under a silently wrong
title is the outcome this channel exists to prevent.

The *aggregate* drop additionally states itself on a machine channel,
`<!-- hstack:redirect-title-channels-dropped dropped=N total=M -->`, in the same
family as the entry-omission marker. It does **not** make either consumer refuse
— every entry is still present, so the redirect set is complete — it makes the
lossy fallback **disclosable**: `hstack-sync-review-feedback.py` warns on stderr
and records the fidelity caveat in every issue it creates, and the merge gate
names it when an entry fails to match a cited issue. Without it, the rendering
being non-injective (a literal `|` and a `&#124;` render to the same cell) meant
a mangled title was indistinguishable from a faithful one on every surface a
human reads. A body that dropped nothing emits no marker and is byte-identical to
what it was, so neither consumer can be tripped by it.

**Known residual, stated plainly.** The `[file:line]` citation opening each bullet
is not *wrapped in a code span*: the merge gate and
`hstack-sync-review-feedback.py` parse it by position, so fencing it would break
both. It is not raw either — both the finding location and the
`REDIRECT_TO_HSTACK` entry location go through `_structural`, which collapses the
value onto one line and defuses every HTML construct opener, so a citation can
neither author a line of its own nor spell an HTML comment. What remains is that
its *text* still reaches the merge-gate claim scan as prose rather than as span
content. `findings[].file` is confined to the PR's changed-file set by the
finding-scope validator; `redirect_to_hstack[].file` is not. A path field carrying
authorization vocabulary is the one remaining way a verdict can trip the gate —
and it does so as a loud refusal naming the phrase, never as a bypass.

## What this gate actually does

It does **not** claim tamper-proofness. It converts a **passive lie into an
active, auditable one**, and makes the gate's strength exactly equal to **key
custody** — a knob the operator can turn later without touching this code.

* **Before**: asserting operator authority = typing a sentence. Cost: zero. It
  passes silently.
* **After**: asserting operator authority without a verifiable record = a **loud,
  named merge refusal**. To forge it, an agent must produce a valid signature
  under the `hstack-operator-signoff` namespace over a payload bound to
  `(repo, PR, head SHA, complete claim-set digest)`, using a key **enrolled on the base branch** —
  which requires a reviewed, visible diff to `.hstack/operator_allowed_signers`.

That last clause is the real teeth even at custody rung 0: enrolling a rogue key
is a **visible commit to the base branch**, not a sentence in a PR body.

## Custody ladder — the gate's strength IS this row

| Rung | Setup | Can an agent forge a sign-off? |
| --- | --- | --- |
| **0 (today)** | Key unencrypted in `~/.ssh`, enrolled | **Yes** — but only by signing with the enrolled key AND the forgery is now an affirmative act, not a passive sentence |
| **1** | Signing key passphrase-protected, passphrase never given to an agent | **No**, unless the agent captures the passphrase at operator sign-off time |
| **2** | Key in Secure Enclave (Secretive) / hardware token with per-use Touch ID | **No** — each signature needs a physical touch |
| **3** | Key on a device the agents cannot reach at all (operator's phone/laptop, signs out-of-band) | **No** |

**This module is rung-agnostic.** It verifies the signature honestly and reports
what it verified. Moving from rung 0 to rung 2 requires **zero code changes** —
generate the key in Secretive, enroll the public key in
`.hstack/operator_allowed_signers` on `main`, done.

Touch ID hardware IS present on this machine (`bioutil -r` confirms), so **rung 2
is reachable today** and is the recommended target.

## Setup

### 1. Enroll the operator's signing key (base branch, reviewed diff)

`.hstack/operator_allowed_signers`, in ssh `allowed_signers` format:

```
operator@hstack ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... operator
```

The merge gate reads it through GitHub's Git object API at the PR's exact
`baseRefOid` — never from the PR or a mutable local ref, so a PR cannot enroll
its own key and a same-UID local process cannot redirect the trust root.

### 2. Operator produces a sign-off

```bash
python3 scripts/operator_signoff.py sign \
  --repo hadrien-de-march/lose-it \
  --pr 4871 \
  --head-sha <full-40-char-head-sha> \
  --claims-sha256 <digest-named-by-the-guard-refusal> \
  --key ~/.ssh/operator_signing_key \
  --statement "I reviewed the wind-down relaxation and authorize it."
```

Paste the emitted block into the PR thread.

### 3. The gate verifies automatically

`guarded-gh-pr-merge.sh` runs the verifier before every merge.

## Properties

* **No signature cost until a claim is made.** A claim-free PR does not resolve
  the signer trust root or perform signature verification. The guarded merge's
  final boundary still refreshes the PR title, body, issue comments, reviews,
  and inline-review thread coverage for every PR. If that coverage cannot be
  completed, the merge fails closed even when the last readable snapshot had no
  claim; this is how the gate avoids assuming that mutable prose stayed clean.
* **Clears a `DESIGN_CONFLICT`, and nothing else (hstack#1750, operator
  decision 2026-08-25).** This property used to read *"additive only — a
  verified sign-off never clears a `DESIGN_CONFLICT` block, that stays
  absolute"*. The change is worth stating precisely, because the old reasoning
  was not wrong; it was about a different object.

  The reasoning was: a sign-off is prose, prose is agent-forgeable, therefore a
  sign-off must not clear a block. The first two clauses hold, and nothing in
  this gate reads a comment. What clears the block is the **verified
  signature** — an ed25519 record under the `hstack-operator-signoff` namespace
  over a payload bound to `(repo, PR, head SHA, complete claim-set digest)`, by
  a key enrolled on the **base** branch. The forgery class the old clause
  guarded against (#4871: a sentence; #4927: a sentence recorded in the body)
  produces **no signature at all** and is still refused —
  `test_an_UNSIGNED_prose_signoff_does_not_clear_a_design_conflict` pins that
  with #4871's verbatim body.

  What it clears is exactly the `DESIGN_CONFLICT` block. **HIGH still blocks,
  MEDIUM still blocks, and the tests-green gate is untouched** — a sign-off
  cannot make an untested commit mergeable.

  Two fences make the discharge revocable rather than permanent:

  * The payload binds the head SHA, so **any push voids it**, exactly as a push
    voids a review verdict
    (`test_a_signoff_for_ANOTHER_head_does_not_clear_the_design_conflict`).
  * The gate re-reads every mutable PR surface at the final merge boundary. A
    claim that stops **verifying** was already refused there; a claim that stops
    **existing** now is too. Before hstack#1750, "no authorization claim is
    present" was the healthy answer at that boundary — true for a PR that never
    claimed anything, and a bypass for one whose block had been discharged by a
    record since deleted. Residual #4 below makes that window real rather than
    theoretical;
    `test_a_signoff_DELETED_after_it_verified_refuses_at_the_final_boundary`
    pins it, and was verified to MERGE cleanly with the fence removed.
  * That final boundary **re-derives** the demanded `agent-review-verdict:`
    digest from the verdict text it has just re-fetched, rather than reusing the
    one computed at the earlier boundary. Reusing it asked the weaker question:
    an in-place edit of the same-head verdict from one conflict to another
    between the two boundaries left the pre-edit signature verifying and still
    carrying the pre-edit token, so the new conflict would have merged unsigned.
    A changed verdict is now a changed token, and the boundary refuses naming
    both
    (`test_a_verdict_EDITED_between_the_two_boundaries_refuses`).
  * Re-deriving the token answers for the row the gate SELECTED. It says
    nothing about the rest of the picture, and three rounds of hstack#1748 were
    spent trying to write a second selection rule that would: scoped too
    narrowly it could not see a later verdict, scoped widely enough to see one
    it became a rival selector and let a row the gate had discarded decide the
    merge, and keyed on row ids it could not see an EDIT of a row that was
    already present. So the gate now publishes exactly what it saw — every
    verdict-shaped row on the head, by id and by body digest — and the final
    boundary refuses unless that set is unchanged. Arrivals, edits and
    disappearances are set differences, which needs no notion of authority;
    which verdict is authoritative stays the finding-aware gate's call alone
    (`test_an_EDIT_of_a_row_that_was_already_present_refuses_the_discharge`,
    `test_a_verdict_ARRIVING_after_validation_refuses_the_stale_discharge`, and
    `test_an_OLDER_same_job_verdict_present_at_validation_still_merges` for the
    row that must NOT block).
  * A discharge is only ever offered on a verdict that **proves it was never
    edited**. The token digests the verdict row's API identity
    (`issue_comment:<id>` or `review:<id>`), its body, and the instant GitHub
    published it. The identity is what tells apart two rows with identical
    bodies posted in the same second — without it a signature for one
    discharged the other — and a row with no usable id is offered no token at
    all. Body and instant are outside an actor's reach only while the row is
    the one the reviewer bot posted: the author gate stops anyone else POSTING
    a verdict, but repo write still lets them EDIT one. Four rounds of
    hstack#1748 tried to defend that with the publication timestamp, and there
    is no value of it that works -- the actor picks when the edit lands, so it
    can pre-sign a statement naming the second it will target. So the gate no
    longer compares times at all. An issue comment whose `updated_at` still
    equals its `created_at` carries the proof; one whose stamps differ, or that
    carries no `updated_at`, does not, and is refused a discharge at both
    boundaries. The `/pulls/N/reviews` surface exposes **no edit signal**, so a
    verdict posted there can never carry a discharge -- re-run the review or
    resolve the conflict in-PR. This needs no change to the signed payload
    format
    (`test_a_signature_naming_an_EDITED_verdict_does_not_discharge_it`,
    `test_the_same_signature_on_the_UNEDITED_verdict_still_discharges`,
    `test_only_a_row_that_PROVES_it_was_never_edited_can_carry_a_discharge`).

  **Residual: at rung 0 this is an AUDIT control, not a tamper-proof one.** The
  enrolled key is unencrypted in `~/.ssh` and an agent can sign with it
  unattended, so the discharge is only as strong as the custody row below — and
  the operator adopted it on that understanding. Moving to rung 2 needs no code
  change. **Second residual:** the token binds the whole
  VERDICT, not an individual finding. A signature must NAME the verdict — a
  record that merely authorizes something on this head no longer clears anything
  — but naming it clears every `DESIGN_CONFLICT` that verdict raised, not the
  one the operator had in mind. Narrowing that would mean binding the signature
  to a specific finding, which the record format does not express.
* **Replay- and claim-bound.** The payload commits to repo + PR + head SHA and
  the digest of every detected authorization claim's location plus the complete
  normalized visible prose of its source. A sign-off cannot move between
  PRs/repos; new code, an edited claim, or broader scope added anywhere in the
  same source on the same head invalidates it.
* **Verifier-bound.** The shell gate authenticates the canonical verifier by an
  embedded SHA-256 once and executes that in-memory snapshot at both merge
  boundaries under Python isolated mode; a mutable checkout cannot swap the
  verifier between them or shadow its standard-library imports.
* **Namespace-separated.** `hstack-operator-signoff`, so a signature harvested
  from git commit signing (namespace `git`) cannot be replayed as a sign-off.
* **Statement-bound.** The statement is hashed into the payload; editing the
  record's text invalidates the signature.
* **Fail closed, loudly.** Every refusal names the PR, head SHA, claim location,
  and the missing element. An unreadable trust root REFUSES rather than
  degrading to "no signers configured".

## Residual risks (stated plainly)

1. **Rung 0 custody**: the enrolled key is agent-readable today. Fix = rung 2.
2. **Claim detection is pattern-based.** An agent that wants to merge a
   `DESIGN_CONFLICT` without tripping the gate can simply *not claim* operator
   authorization — but then it has no sign-off, and the DESIGN_CONFLICT block
   still refuses the merge (hstack#1750 made that block dischargeable ONLY by a
   verified signature, so claiming nothing leaves it in force). The gate closes
   the *forged-authorization* path, not every path.
3. **The operator can be socially engineered** into signing something they
   misunderstand (the #4927 shape: a true signature over a false premise). A
   signature proves *who*, never *why*. The statement field exists so the
   operator states, in their own words, what they believe they are approving —
   which makes a #4927-style premise mismatch legible after the fact.
4. **The final PR-surface refresh is not atomic with GitHub's merge mutation.**
   The gate refreshes title, body, comments, reviews, and inline threads at the
   narrowest available boundary, then issues a separate head-pinned merge
   request. GitHub exposes no merge predicate for those mutable surfaces, so a
   same-token actor can still edit them in that final request gap without
   changing `headRefOid`. This gate is an additive audit/refusal control and a
   verified record now clears exactly ONE review blocker (the
   `DESIGN_CONFLICT`, hstack#1750), and the final boundary refuses when the
   record backing that discharge is gone; atomic thread immutability still
   requires server-side enforcement outside this local wrapper, so an edit
   landing inside the final request gap remains outside what this gate sees.
5. **A signature can be obtained before the verdict it names exists
   (timing replay — ACCEPTED by the operator, 2026-09-23).** The discharge
   token digests the verdict row's API id, its body and its one-second
   publication instant. None of those is secret. Whoever can predict all three
   for a verdict the reviewer bot has not posted yet can compute its token in
   advance and have a statement naming it signed before the finding exists.
   Narrowed as far as the released format allows: a statement must name
   EXACTLY ONE verdict token, the demanded one, so one signature cannot
   enumerate a window of candidate seconds (hstack#1748 round 18). Only a
   verdict that proves it was never edited can carry a discharge, which removes
   the edit path, where the actor picks the body and the second (round 19). The
   remaining gap is closable only by committing the signature to something the
   actor cannot pre-image: a signing timestamp checked against the verdict's
   publication, or a gate-issued challenge. Both add a field to the signed
   payload released in v0.11.81, which this gate and lose-it's copy pin by
   sha256. The operator chose to keep that payload unchanged and accept this
   residual (DECIDED on hstack#1748, settling the 2026-08-28 USER DECISION
   REQUIRED). A change of mind is a payload-format release, not a gate patch.

## An operator-ordered recovery lists its waivers first (hstack#4646)

An order such as "make main green and release now" meets many gates on the
way. A consumer repository measured what deciding them one at a time costs: six
waiver questions asked one by one, and the recovery stood still for each round
trip to the operator.

So a recovery the operator orders starts by writing down, before its first
gate, which waivers it may decide by itself and which stay the operator's:

1. **What it may decide by itself.** Only two sources count, because anything
   else is a guess at what the operator meant: the order's own words, quoted,
   and what the rules already let any agent decide (deferring a MEDIUM-only
   verdict through the deferral workflow, rerunning one failed job after
   reading its log, merging a branch that is only behind `main`). A covered
   gate is then passed without a question, because asking again only stalls the
   recovery.
2. **What stays the operator's.** Everything else. Read the order narrowly: a
   broad order covers what it names, never a gate it does not name, because a
   wider reading decides something the operator never saw.
3. **One question for the gaps.** Every waiver the order leaves unclear goes
   into ONE batched question (`AskUserQuestion`, or the runtime's
   interactive-question tool) before the first gate, because one round trip
   costs less than one per gate. A gate found later on the operator's list stops
   only that step; the rest of the recovery keeps moving.

**Never the agent's to waive, whatever a recovery order says.** The rules
already make these absolute; the list only shows it before the work starts:

* a `DESIGN_CONFLICT`: only the operator's verified sign-off record described
  above discharges it, never an order given in chat;
* a HIGH finding: it is fixed in the PR;
* a `do-not-merge` hold: only the operator lifts it.

`quality` is no longer a merge gate under the default base `merge.gate:
review_and_no_conflict` (hstack#6696): a green Agent Review on the exact head
plus no conflict merges, and a red `quality` is fixed after the merge. Under
`merge.gate: checks` it and `merge_gate.never_waived_checks` must still be green
on the exact head, and no order waives them.

**Keep the list in the session's notes or handoff, not in a PR title, body or
comment.** There, a sentence saying a waiver was authorized is an authority
claim, and this gate refuses the merge until a signed record backs it.
