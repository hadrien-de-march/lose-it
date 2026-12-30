# PR Authoring Principles

Canonical, fleet-wide. Write PRs so the agent reviewer cannot mix anything up. The reviewer only sees the diff, the title, and the body — it does NOT inspect the surrounding state of `main` unless you put it in front of them. Most false-positive FAIL verdicts come from the reviewer assuming context that the PR didn't make explicit. Apply these conventions to every PR.

## 1. Titles state the full situation, not just the action

A title like "fix: rename A to B" reads as "one rename" — the reviewer assumes A is the only file in play. Better: "fix: TWO files at revision X on main; rename one to Y while keeping the other at X". Spell out the "two of" / "N of" so a quick scan can't miss it.

## 2. PR body shows the BEFORE state of `main`, not just the diff

When context outside the diff matters, paste a `git ls-tree origin/main <path>` snapshot showing the surrounding files. The reviewer cannot assume what isn't in the diff exists.

## 3. Add an explicit "Files NOT touched (and why)" section

When the unchanged files are part of why the change is correct. E.g. "the first-arrival migration stays at its original revision (it merged first; this PR renumbers the second arrival)."

## 4. Inline cross-references in the file's own docstring

When a file's docstring/comment depends on a sibling's existence, name the sibling and the relationship. E.g. "Renumbered from revision N → N+1 because TWO migrations landed at revision N: this one and the lineage-backfill migration (merged first). Chain is now N-1 → N (backfill) → N+1 (this)."

## 5. Constants and helper names spell out the WHY

`_REQUIRED_SOURCES` is opaque; `_ACTION_SOURCES_THAT_REQUIRE_INSTANCE_ID` makes the predicate obvious from the name alone, no docstring needed.

## 6. Test names spell out the invariant being checked, not the call site

`test_revision_chain` tells you nothing; `test_chains_off_the_first_arrival_backfill_migration` makes the parent expectation visible in the test list.

## 7. "Why this is safe" call-out at the top of risky PRs

For migrations, schema changes, or call-site removals: a one-paragraph "Why this is safe" up top covering the surrounding context. The reviewer reads this once and can't miss it.

## 8. Source canonical constants from one module instead of duplicating literals

When a guard depends on a set of action sources / status names / source markers, import them from the module that owns them so renames stay in sync. The reviewer sees the imports and trusts the linkage.

## 9. A behaviour-spec document is a BEHAVIOUR change — never call it "doc-only"
`CLAUDE.md`, `AGENTS.md` and the files under `.claude/` (and `.codex/`) are not documentation about the system: every line in them is an instruction an agent executes, so a diff there is a behaviour diff *by construction*. A body that says "No code, no schema, no behaviour change" over a `CLAUDE.md` edit describes a scope narrower than what shipped, and the reviewer catches it every time — at the cost of a round. State the transition plainly instead: "this makes `AskUserQuestion` mandatory after two stalled turns" is the honest scope, and it is not a weaker claim than "doc-only". The same applies to any file that is *read as a rule* rather than *read for background*: the agent-review prompt, the skills and commands under `.claude/commands/`, the canonical policy docs under `docs/` that agents follow (git workflow, engineering standards, this file), and a plan document whose prompts an agent dispatches verbatim. The changelog fragment for such a PR goes under `changed` and says what the agent now does differently.

## 10. A PR that grows a second commit owes its description the same edit
The body is written against the branch as it stood; a later commit — a review fix, a second cause, a fixture refresh — silently invalidates it. Re-read the description against `git diff origin/main...HEAD` before every push, and correct in place any claim the new diff contradicts: the file count ("1 file changed"), the "why only one file" argument, the "NOT fixed here" list, the head SHA, and any per-cluster failure count. This is a **recurring** class, not a one-off: across the fleet it has burned a review round on a body that had gone stale while the code was already correct many times over.

Two shapes deserve naming, because they are how a stale body becomes a real defect rather than an untidy one:

- **An unclaimed fixture or snapshot refresh.** A body saying "one file, the other cause still needs judgement" over a diff that also refreshes the guard's fixture makes a judgement-gated guard pass silently — which is precisely the failure that guard exists to prevent. If a snapshot value moved, say so and say *why it is an answer*, not a refresh.
- **A post-review scope correction.** When findings shrink or grow the diff, do not quietly restate the new scope as if it were always the scope. Keep the correction visible — a short "Scope correction (agent-review <severity>, addressed here)" block naming what the earlier revision claimed, what the diff is now, and why the difference is right. Rewriting history to make the first claim look correct is worse than the stale claim was.

## 11. Do not cite a code-size cap against a Markdown file
`docs/engineering-standards.md` ("Code size limits", scope by language) settles it: the 30-executable-line function cap and the 400-line file cap are CODE conventions, scoped to source in any executable language, and **Markdown is exempt from both**. Do not write "split for the 400-line cap" as a rationale in a plan or design doc, and do not accept that finding when a review raises it — cite the standard instead. Split a document by READER or by SUBJECT when the split earns its keep, and say that that is the reason. When correcting an earlier false cap rationale, quote the old claim and mark it corrected rather than quietly restating the split's reason (§10). Two limits remain. Fix the claim, not the document: a false cap rationale is no reason to join the files again. And the 2,000-line limit of "No regrowth" does cover Markdown.

## 12. A retro finding's fix PR maps each clause of the finding's Action to the diff
Where the `retro` group is synced, a PR that closes a retro-finding issue quotes the finding's Action verbatim in its body, then gives one line per clause of that Action naming the hunk that delivers it. `Closes #<issue>` stands as plain text: inside a code span or a fence GitHub closes nothing. A clause the diff does not deliver turns the line into `Refs #<issue>`, and the finding stays open. The reviewer grades the close on that map, so a missing clause costs a round. The ledger side of the close is in `docs/retrospective.md`.

## 13. A test that passes without the change says why it is there
Where `agent_pytest.revert_proof` is on, the check `revert proof (warning only)` runs each test a PR adds or changes twice: on the PR, and with its source files put back to `main`. It warns about each test that passes both times, because that test would not notice if the change were lost. Read the warning before the merge; it blocks nothing, so nobody else will. To have it before the pull request exists, when a repair costs no second review, start `revert-proof.yml` by hand on the pushed branch (hstack's own `scripts/remote-tests.sh` does it with every test run and prints the answer). For each test it names, do one of two things:

- The test is meant to guard the change: make it fail without the change.
- The test holds what already worked (another account is still refused, an old file is still read): write `# revert-proof: exempt <reason>` in it or on the line above it. Without a reason the mark does not count.
