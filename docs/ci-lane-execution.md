# Declared lane execution evidence

`ci_lane_execution_verdict.py` is the result reducer for the planned reusable
lane execution graph. Its CLI accepts `--policy <JSON>` and `--receipt <JSON>`.
Graph rendering and CI/Main CI integration remain separate P37 work.

A version-1 policy contains a nonempty `jobs` list. Each job declares a unique
safe `name`, nonempty `modes` drawn from `pr`, `full`, `delta`, and optional
`lanes`, `needs` and `optional_needs` lists. Empty `lanes` means always required
in applicable modes. Dependencies must exist and be acyclic. Optional needs must
be declared dependencies; they permit only a proved inapplicable/unselected skip,
never failure or unreadable evidence. At least one job must apply to full mode.

The receipt contains `mode`, exact lowercase 40-character `sha`,
`policy_sha256`, `selection` and `jobs`. `policy_digest` computes the SHA-256 over
the validated policy's deterministic JSON encoding. The controller must provide
its protected selection receipt. PR/delta selection covers every bound lane with
literal booleans. Job results cover every policy job exactly, including skips.
Each successful required job supplies native `result: success`, `head_sha` and
`mode` evidence matching the request. The future execution wrapper owns these
outputs and exact-SHA checkout verification.

Full mode executes every full-applicable job regardless of selection. PR mode
can intentionally exclude preparation/DB jobs declared only for Main CI. Delta
selection with no applicable execution for a selected lane is unknown and calls
for full fallback. A required skipped job fails. A job running outside its
applicability/selection fails. Failed, missing or wrong-identity prerequisites
cannot be credited through a successful child.

The JSON decision retains one row per declared job for valid receipts:
`PASS` for discharged obligations, `NA` for proved policy skips, `FAIL` for
undischarged obligations and `UNKNOWN` for unreadable/contradictory evidence.
The CLI returns 0 for `PASS`, 1 for `FAIL` and 3 for `UNKNOWN`. Unreadable policy
or receipt files also return 3. This reducer does not establish a full-run proof
alone; the complete execution graph and its surrounding gates own that proof.
