"""The prose the runner-capability guard prints: its --help and its remedy.

Split out of ``check_runner_capability_labels.py`` when that file reached the
fleet's 400-line cap for the third time and every further fix broke it. The
seam is the one it already had: nothing here decides anything, and the two
blocks below are the only parts of that file a person ever reads on screen --
``USAGE`` is the ``--help`` text and ``HOW_TO_FIX`` is printed once after a
list of violations (round-1 review of hstack#1736).

Imported by path by its sibling, which is loaded by path itself.
"""

from __future__ import annotations

USAGE = """Refuse a self-hosted job that never says what it needs from a host.

A one-machine pool hides this: every runner is the same machine, so
``runs-on: [self-hosted, macOS, ARM64]`` always lands somewhere that works. The
moment a pool spans two machines it does not -- a job naming only an operating
system and an architecture tells GitHub "any idle listener will do", and GitHub
believes it. The heavy suite lands on the laptop with no Docker, or the reviewer
lane lands on the box already running the heavy suite, and nothing in the
workflow file said otherwise.

So every self-hosted job must carry at least one CAPABILITY label -- one token
beyond the operating-system and architecture selectors. Which token does not
matter (``light``, ``db``, ``hstack``, ``review`` are the fleet's vocabulary);
that one EXISTS is the check, because a label is the only thing a queued job can
use to refuse a host.

WHY DECLARATION AND NOT DETECTION
---------------------------------
The narrower guard is to infer which jobs are heavy -- pytest, Docker, Postgres
-- and demand a label only from those. That was the first design, abandoned
after measuring the fleet it would police: lose-it's
``pytest-services`` runs its suite as ``bash
"$GITHUB_WORKSPACE/scripts/gated-pytest.sh" --paths ...``, with no ``pytest``
token in command position anywhere in the job. A text scan cannot see it, and
widening patterns does not fix the general case -- any job may invoke anything
through a wrapper. A detector that misses the job it exists to catch is worse
than none, because its green check reads as proof.

PROVE ACCEPTABLE, ELSE REFUSE
-----------------------------
The default is refusal, and that ordering is the design rather than a detail.
Four rounds of review each found the same defect in the opposite arrangement --
something passed that had not been proved: an interpolated label counted as a
capability because its SOURCE TEXT was not a selector; visible GitHub-hosted
literals taken as proof that an invisible operand was hosted too; a bare
``[macOS, ARM64]`` treated as not-self-hosted merely for lacking the token.

A label set is therefore accepted only when it is PROVEN acceptable: every label
names a GitHub-hosted image, or a real capability token is present whatever else
resolves to. ``BASE_LABELS`` is what can never prove anything -- ``self-hosted``
plus the OS and architecture selectors -- so the guard cannot be satisfied by
adding ``X64``, and needs no list of blessed capability names to go stale.

DYNAMIC ``runs-on``
-------------------
The guard does not evaluate expressions. It does two things:

1. Every literal that can BECOME the runs-on is checked on its own terms,
   because the guard cannot know which branch runs. This can only ADD failures,
   so it runs first and unconditionally, even for a declared job.

   THE EXCEPTION, and it is a real one: this check applies only where the
   expression is a flat ``condition && value || value`` chain, which is where
   the set of reachable values is exact. If the expression GROUPS with
   parentheses, no such set can be computed and the check ABSTAINS -- so a
   DECLARED grouped expression containing a visibly bare label set is accepted.
   An UNDECLARED one is still UNRESOLVED, so abstaining is not approving; but if
   you declare a grouped expression you are vouching for it alone.
2. Approval comes from a declaration and nothing else: the job, or every job
   whose ``runner`` output it reads, must be listed in
   ``ci_runner_expression_jobs`` in ``.hstack.yaml`` as ``<workflow-file>:<job-id>``.

Anything else is UNRESOLVED and fails. "I could not read this" and "this is
fine" must not produce the same exit status. The ``{group: ..., labels: ...}``
mapping is held to the same rule; ``labels`` may be a list or a single string.
"""


# Printed once after the list, not repeated per job: the remedy is the same for
# every violation, and the ORDER in it is the part that matters. Adding a label
# to a workflow before the runners carry it strands the job in ``queued`` with
# no error anywhere -- the failure mode this guard exists to prevent.
HOW_TO_FIX = """
Each job above accepts any self-hosted runner this repository has. To fix one:

  1. Decide what it needs. The fleet's vocabulary today is 'light' for control
     and watchdog jobs, and a capability name for the rest -- 'db' for anything
     touching Postgres or Docker, 'review' for reviewer lanes, the repo slug for
     a heavy suite that must stay on a host prepared for it.
  2. Add that label TO THE RUNNERS FIRST that can serve it:
       gh api -X POST repos/<owner>/<repo>/actions/runners/<id>/labels \\
         -f 'labels[]=<label>'
     Extra labels never make a runner ineligible for a job it already matched,
     so this step is additive and safe to do ahead of any workflow change.
  3. THEN add the label to the job's runs-on. Doing it in the other order leaves
     the job queued forever against a label nothing carries.

Jobs routed through a select-runner output take their labels from
ci_self_hosted_runner_labels in .hstack.yaml -- set the capability there once and
every such job in the repository is fixed at the same time.

A job whose runs-on is a ${{ }} expression is never approved by reading it -- the
guard cannot evaluate one. Name the job, or the job whose output it reads, once a
human has confirmed every value it can take carries a capability:

  ci_runner_expression_jobs: ["ci.yml:select-runner", "deploy.yml:deploy"]

Entries are <workflow-file>:<job-id> because GitHub scopes job ids per workflow.
"""
