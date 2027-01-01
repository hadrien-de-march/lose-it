# Automated PR review — operator's guide

A plain-language guide to how the `agent-review` gate actually works in a
consumer that renders the `ci` template group, and to reproducing the same
pattern from scratch on a repo hstack has never touched. Ported from a donor
consumer's doc of the same name (MPP Prompt 34/37,
`coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md`);
the donor described a single-engine, hand-rolled workflow — this version
describes the canonical multi-engine cascade that actually ships, so nothing
here is aspirational.

## The big picture (no jargon)

Someone proposes a code change as a pull request. Two things must go green
before it can merge:

- **Tests** — the CI job(s) declared by `ci_lanes` / the rendered `ci.yml`.
- **An AI reviewer** reads the diff and posts a verdict comment: `PASS`,
  `FAIL` (one or more blocking findings), or `DESIGN_CONFLICT` (the diff no
  longer matches the PR's stated purpose — see `docs/pr-authoring.md`).

A `FAIL` or `DESIGN_CONFLICT` blocks merge through the merge-gate scripts
(`scripts/pr-merge-preflight.sh`, `scripts/guarded-gh-pr-merge.sh`) — there is
no GitHub-side branch-protection rule to configure; the gate is these scripts
plus the reviewer's comment, called from every merge path.

## What ships today

| Component | File | What it does |
|---|---|---|
| Reviewer cascade | `scripts/agent-review.sh` (canonical: `templates/scripts/agent-review.sh`) | Tries each configured CLI reviewer in order until one returns a parseable verdict |
| Prompt | `scripts/agent-review-prompt.md` | What the reviewer looks for — HIGH/MEDIUM/LOW triggers, code-size limits, the escalation and deferral rules |
| CI wiring | the `agent-review` job inside the rendered `ci.yml` | Runs after tests pass; posts the verdict as a PR comment |
| Manual re-run | `.github/workflows/agent-pr-review.yml` | `workflow_dispatch` re-run of the same reviewer on one PR, without a no-op commit |

**The cascade, not one engine.** The donor's guide assumed a single `codex
exec` call. The canonical script tries an ordered list of reviewer CLIs
(`AGENT_REVIEW_REVIEWERS`, default order `codex, grok, claude, ...`)
and falls through to the next one on a quota error, a crash, or unparseable
output. Only when every configured reviewer fails does the run synthesize an
`INFRASTRUCTURE` verdict (never a silent `PASS`). The consolidated comment
names which reviewer actually produced the verdict, plus the fallback chain
if it fell through.

**Two rotation guards** (founders' decision, 2026-12-16, hstack#6573):

- **Claude rungs run last.** Every rung whose CLI is `claude` (`claude`,
  `claude2`, `claude3`, `claude4`) runs after every other rung, whatever order
  `AGENT_REVIEW_REVIEWERS`, the policy file or the default writes; the order
  inside each group is kept. When that changes the configured order the run
  logs the configured and the effective order, and the verdict carries
  `**Reviewer order:** Claude rungs moved last (hstack#6573)`. An
  `AGENT_REVIEW_PRIMARY` naming a Claude rung while a non-Claude rung is in the
  rotation falls back to the rotation's head, loudly; with
  `AGENT_REVIEW_FALLBACKS=0` it refuses. A rotation of Claude rungs only is
  allowed.
- **A rung can be disabled and stay configured.**
  `AGENT_REVIEW_DISABLED_REVIEWERS` (policy file, default empty; space- or
  comma-separated) takes rungs out of the rotation while their credentials and
  config stay in place: a disabled rung is never probed and never invoked,
  `--healthcheck` prints `<rung>: DISABLED (configured, not probed)`, and the
  verdict lists it on a `**Disabled reviewers:**` line. The disabled set is the
  UNION of the policy file's value and the environment's: a repository
  variable can disable a rung at once and can never re-enable one, unlike
  every other policy key, where the environment wins. An unknown name, or a
  rotation left empty, refuses the run. `claude-fallback` is `claude2`'s
  subscription, so disabling `claude2` keeps it out too.

**The Claude review approval gate** (founders' decision, 2026-12-16,
hstack#6573): a Claude rung is invoked only on a slot of a founders'
approval, a `/approve-claude-reviews` comment by the founders' account on the
fleet ledger's open request, worth `AGENT_REVIEW_CLAUDE_GRANT_REVIEWS` (20)
reviews. Before a Claude rung's probe, the cascade asks the sibling
`claude_review_grants.py` (staged from trusted `main` like the headroom
helper) for this run's slot. With no approval left, the rung is skipped as
`CLAUDE-REVIEW-APPROVAL-NEEDED`, the review is listed on the request, and when
no other rung answered the verdict is INFRASTRUCTURE, "waiting for approval",
naming the request. This gate only skips; two separately installed services
re-run the review: the approval relay (`hstack review-grant relay`) after the
founders' approval, and the re-run janitor once another reviewer answers
again. Where neither runs, re-run the job by hand once a grant is available.
An unreadable ledger skips the rung as
`CLAUDE-REVIEW-APPROVAL-UNPROVABLE` (fail closed). No variable turns the gate
off. The ledger is `review.claude_grants.ledger_repo` (rendered as
`AGENT_REVIEW_CLAUDE_GRANT_LEDGER_REPO`; empty = the repository itself); its
token lives in its own file on each review host, read by the helper only.
Triage: `docs/reviewer-healthcheck-triage.md`, "Claude review approval gate".
Runbook (how the founders approve, the ledger, the token, a repository with its own
review script): `docs/claude-review-approvals.md`.

**Two checkouts, never one.** The reviewer script itself is copied from a
**trusted** checkout of the base branch before it runs, and the diff is
computed against the **PR head** checked out separately with
`persist-credentials: false`. A PR that edited the review script to always
say `PASS` would have its edit ignored, because the trusted copy — not the
PR's copy — is what executes.

**One copy of each mirror group.** A file kept byte-identical at several
paths (hstack's `scripts/X`, `templates/.../X` and
`src/hstack/resources/templates/.../X`) reaches the reviewer once. The script
collapses a group only when it proves the members identical at base and at
head: their diff sections match byte for byte once the path lines are set
aside, and a modified member's head blob, read from the tree of the reviewed
commit, is the same object. The kept copy (`scripts/` first, then the shortest
path) carries a `# agent-review mirror group:` line naming every other member.
A member that differs in any byte never joins a group, and a rename or copy,
a binary file and a `docs/dispositions/` record always stay in full, so a
mirror someone forgot to update still reaches the reviewer. The size bounds apply to the collapsed
input. If the tree cannot be fetched, every section stays and the job log says
so; an unreadable diff or tree stops the review.

**A near mirror as its line changes.** A section whose file shares its name
with a section shown in full, a trailing `.j2` set aside (a script and the
template it is rendered from, which differ by a template escape and their hunk
line numbers), reaches the reviewer as the exact line changes from that
section, under a `# agent-review near mirror:` line naming it, when those
changes are under a quarter of the section. They come from the diff text itself
and rebuild it exactly, so no tree is needed and every line that differs still
reaches the reviewer. A section further from the shown one, or with a line that
lacks its newline, stays in full.

**A verified render as one line; a deleted file never shortened.** A managed
path whose bytes and ledger hash match the trusted hstack render reaches the
reviewer as one `# verified hstack render:` line (hstack#6054), judged only
against a loaded trusted render. A deleted file always reaches the reviewer in
full (hstack#6120): an earlier rule that named a deletion in one line when the
diff rendered it elsewhere was dropped after four review rounds on the same
lever, because identical code at another path can still hide a removed
safeguard. A large sync may come out bigger; the size bounds report that
honestly.

**The consumer's own lines a render overwrites.** A stub says what a file
became, not what it lost. For every stubbed file that loses lines, the runner
rebuilds the previous version from the diff (proven by the blob ids the diff
names), renders the previous pin with the merge base's `.hstack.yaml`, and
lists beside the stubs the removed lines that render did not have (hstack#6128).
A clean re-render lists nothing and its input does not change. When the
previous render cannot be proven, the block says why; it then lists a file's
removed lines as `UNCLASSIFIED`, except a file whose previous bytes equal the
hash the merge base's ledger records. The whole block takes at most 60,000 bytes,
and less (never under 2,000) when the review request would otherwise pass the
single-call bound; every cut is counted in it. When the runner cannot read what
the stubs would hide, it stubs nothing. While it lists lines, the `hstack-sync` label cannot turn
an oversize sync into a PASS without a review.

**Unchanged lines of a large file.** In a long file with many changes git's
default comparison gives up its search early and shows unchanged lines as
removed and added again. When the input is over what one reviewer call can
carry, the runner draws each file section of 20,000 bytes or more again with
git's histogram comparison, between the same two contents: the reviewed file and
that file with the section taken back, each proven by the blob id the diff
names. A section that cannot be proven, or would not get shorter, stays in full,
and the job's log names it with the reason. Nothing has to be set.

**Structured verdict, not prose.** The reviewer is required to return JSON
matching a fixed schema with `additionalProperties: false` at every level: a
top-level `verdict`, a `findings` array, and an optional `redirect_to_hstack`
array — no other top-level keys (no free-form `summary`). Each finding is
`{severity, file, line, description, fix_proposal}` (not `title`/`details`);
`fix_proposal` is required present-but-nullable on every finding and is
requested on EVERY severity (OPERATOR RULING 2026-11-23): a `prompt` for the
agent that fixes it plus a `snippet`, the exact change as a unified-diff hunk
or new code, on every HIGH, MEDIUM and LOW (a DESIGN_CONFLICT carries
`options` instead). A missing proposal or snippet is flagged in band as a
reviewer-output defect. Every rung reads the same prompt and schema; grok,
which has no schema flag, gets the schema appended to its prompt. The script validates that shape before
trusting it; malformed output — including an extra property the schema
doesn't allow — is a cascade failure, not a laundered `PASS`.

## Configuring it for a consumer

Nothing above is consumer-specific by default. The knobs a consumer actually
turns live in `.hstack.yaml`, not in the workflow or script:

- `review.medium_blocks_merge` (default `true`) — whether a MEDIUM finding
  blocks merge the same as a HIGH, or is advisory (see
  `docs/pr-authoring.md` / CLAUDE.md "Agent PR Review").
- `review.medium_classes` (a default list of 12) — the ids and definitions a
  MEDIUM finding is classed by. The verdict comment prints them in one line
  above its sections, `**MEDIUM classes:** <id>, <id>, ...`, in the order of the
  `### MEDIUM` section: `unlabelled` for a MEDIUM with no class or an id outside
  the list, `_none_` when the verdict has no MEDIUM.
- `ci_review_runner_labels` — which self-hosted runner pool the `agent-review`
  job asks for (kept separate from the heavier test-lane pool so review
  throughput is never starved by test-lane contention).
- `AGENT_REVIEW_REVIEWERS`, `AGENT_REVIEW_DISABLED_REVIEWERS`, `AGENT_REVIEW_REVIEWER_TIMEOUT_SECONDS`,
  `AGENT_REVIEW_TOTAL_TIMEOUT_SECONDS` — environment overrides read by
  `agent-review.sh` itself (see the script's own header comment for the full
  list; it is the source of truth, not this doc).
- `AGENT_REVIEW_COST_CAP_TOKENS` (default and ceiling `900000`) and
  `AGENT_REVIEW_COST_WEIGHTS` (default `1,1,0,5` = input, cache write, cache read,
  output) — the hard per-review cost cap across every reviewer rung. The cost is
  estimated before the first call and metered per call from each CLI's usage
  (codex is stopped mid-call; claude and grok between calls). Over the cap the
  review stops with an `INFRASTRUCTURE` verdict naming the spend and the cap
  (hstack#3328). The cap can only be lowered and the weights can only be raised
  (each at least its default), so an override never loosens the limit.
- **Consumer-specific HIGH triggers** — a domain overlay block appended to
  `scripts/agent-review-prompt.md` under `## Consumer-specific HIGH triggers`,
  never folded upstream (see CLAUDE.md "Consumer-customized review prompts").

## Reproducing the pattern on a repo without hstack

If a project cannot adopt `hstack sync`, the same shape can be built by hand:

1. A CI job that runs tests, and a second job gated on `needs: <test-job>`
   that runs only on `pull_request` events, skips drafts and cross-repo
   (fork) PRs, and posts a comment.
2. Two checkouts inside that job: the base branch's reviewer script (trusted)
   and the PR head (untrusted, no persisted credentials).
3. A reviewer invocation with a read-only sandbox, a fixed output schema, and
   a prompt that states review priorities, tells the model to prefer no
   findings over weak ones, and defines exactly when `verdict` is `fail`.
4. A merge gate that reads the posted verdict rather than trusting the CI
   job's own exit code, so a reviewer crash cannot be silently read as a pass.

None of this requires a specific vendor's CLI — the requirement is only a
tool that accepts a prompt and returns structured JSON on request.

## Security considerations

1. Run the reviewer script from the trusted base-branch checkout, never from
   the PR's own copy.
2. Give the reviewer a read-only sandbox; it must not be able to modify the
   repository during review.
3. Never pass live secrets into the review prompt — the diff is normally
   sufficient context.
4. Check out the PR head with `persist-credentials: false` so untrusted code
   cannot push back to the repo from inside the job.
5. Pass every value a contributor chooses (a branch name, a PR title, a skip reason) to a step through `env:` and
   read it as a quoted shell variable. Never write such a `${{ }}` expression inside a `run:` block: it is pasted
   into the script before the shell reads it, so a branch name can run a command.

## Severity calibration per reviewer model

Every rung reads the same HIGH bar (tests A and B in the prompt's "Severity guidance"), and the operator's target is
the same ratio for every model: 0.15-0.25 HIGH and at most about 1 MEDIUM per review (OPERATOR RULING 2026-11-23:
on a similar PR, every model gives the same ratios). Models miss that bar in different
directions, so the prompt carries a short calibration block per model rung, between
`<!-- CALIBRATION model=<reviewer>:<model>[,<reviewer>:<model>] BEGIN -->` and the same marker with `END`, each
alone on its line. The rung is the string the verdict prints in its `**Used reviewer:**` line and the board grades,
for example `codex:gpt-6.2-sol`. The runner keeps a block for exactly the rungs it names, at the stage that runs that
model; a rung no block names gets the shared prompt, so a new model is still reviewed. A malformed, unclosed, nested
or repeated marker fails the review before any reviewer runs. The older `<!-- CODEX-ONLY-BEGIN -->` block still
reaches every model behind the codex CLI.

Each block cites its model's measured rates and is a check on the labels, never a quota. To re-measure after a
change to a block, run `check-platform` and read `review_rung_high/<rung>` and `review_rung_medium/<rung>` with
their n, against the BEFORE figures the block cites. Read them 24 h after the merge: the board's window is the PRs
merged in the last 7 days, so that first reading still holds six days of verdicts from before the change and shows
only the direction. The full reading is 7 days after the merge. A rung still outside the band then gets its block
revised from the new figures.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Verdict is `INFRASTRUCTURE` | Every configured reviewer CLI failed (quota, crash, or malformed output) — see CLAUDE.md "Agent PR Review" and the runner's CLI auth state before assuming the code is fine |
| Review always passes | The prompt (`scripts/agent-review-prompt.md`) is too permissive for this consumer — check whether a HIGH trigger needs a consumer-specific overlay block |
| Comment never appears | `GH_TOKEN` used by the job lacks PR-comment permission, or the job never reached the post-comment step (check the job's own log, not just the check-run status) |
| Merge went through despite a FAIL | A bare `gh pr merge` bypassed the gate — CLAUDE.md forbids this; every merge path must go through `scripts/guarded-gh-pr-merge.sh` |

## Not yet canonical

The donor's ownership-map idea (parsing an `AGENTS.md`-style file to flag
"this PR touches the database layer but was opened by someone who owns the
frontend") has no canonical equivalent today. It is not tracked under any MPP
prompt; a consumer wanting it would need to propose it as a canonical
`agent-review-prompt.md` addition rather than a per-consumer hack.
