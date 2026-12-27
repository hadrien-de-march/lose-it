"""The ``merge_flow`` section: is the merge flow moving, and is main still green behind it?

Programme qtp-reference-2026-12, rows b4b and a35, ported from the reference consumer's merge-flow board. Its rows,
in print order:

* ``merge_flow_open_prs`` (:mod:`merge_flow_open`): the open PRs against the goal bound;
* ``merge_hold`` (:mod:`merge_hold_row`): the live merge hold, only while there is one;
* ``merge_flow_dirty`` (:mod:`merge_conflicts`, row b4b): each conflicting PR's age and owner, from its notice;
* ``merge_flow_green_to_merge_latency`` (:mod:`merge_flow_latency`): minutes from a verdict to its merge, 24 h;
* ``merge_flow_clean_reviews_open`` and ``merge_flow_deferred_unmerged`` (:mod:`merge_flow_clean`,
  :mod:`merge_flow_deferred`): the open PRs that could merge now, by a clean review or by postponed findings;
* ``main_post_merge_shards`` (:mod:`main_post_merge`): the post-merge refresher's newest verdict on main's shards;
* ``main_deploy_candidate_dispatches`` (:mod:`main_dispatch_outcomes`): producer dispatches not ending in success.
* ``urgent_lane_review/<pr>`` (:mod:`urgent_lane_reviews`, danger plan row H3): each urgent-lane merge of 7 days and
  its post-merge review verdict; none in a repository that never used the lane.

The knobs are the ``merge_flow`` block of `.hstack.yaml` (:mod:`merge_flow_config`); an unreadable block makes each
row that needs it UNKNOWN, naming the key. Every read here is REST except those of
``merge_flow_open_prs``, ``merge_flow_dirty`` and ``merge_flow_green_to_merge_latency``.
"""

from __future__ import annotations

from typing import Final

from check_platform import (
    main_dispatch_outcomes,
    main_post_merge,
    merge_conflicts,
    merge_flow_clean,
    merge_flow_config,
    merge_flow_deferred,
    merge_flow_latency,
    merge_flow_open,
    merge_hold_row,
    urgent_lane_reviews,
)
from check_platform.context import Context, guarded
from check_platform.rows import Row

SECTION: Final = "merge_flow"
PLACE: Final = 10
CONFIG_NAME: Final = ".hstack.yaml"


def collect(ctx: Context) -> list[Row]:
    memo: dict[str, merge_flow_config.Settings] = {}

    def settings() -> merge_flow_config.Settings:
        if "settings" not in memo:
            memo["settings"] = merge_flow_config.load(ctx.repo_root / CONFIG_NAME)
        return memo["settings"]

    def post_merge() -> Row:
        refresher = settings().post_merge
        return main_post_merge.na_row() if refresher is None else main_post_merge.build(ctx, refresher)

    workflow = ctx.evidence.producer_workflow
    return [
        *guarded(merge_flow_open.ROW, SECTION, merge_flow_open.target(merge_flow_config.DEFAULT_OPEN_PR_BOUND),
                 lambda: merge_flow_open.build(ctx, settings().open_pr_bound)),
        *guarded(merge_hold_row.ROW, SECTION, merge_hold_row.TARGET, lambda: merge_hold_row.build(ctx)),
        *merge_conflicts.collect(ctx),
        *guarded(merge_flow_latency.ROW, SECTION, merge_flow_latency.target(merge_flow_config.DEFAULT_GREEN_TO_MERGE),
                 lambda: merge_flow_latency.build(ctx, settings().green_to_merge_minutes)),
        *guarded(merge_flow_clean.ROW, SECTION, merge_flow_clean.target(merge_flow_config.DEFAULT_GREEN_TO_MERGE),
                 lambda: merge_flow_clean.build(ctx, settings().green_to_merge_minutes)),
        *guarded(merge_flow_deferred.ROW, SECTION, merge_flow_deferred.target(merge_flow_config.DEFAULT_GREEN_TO_MERGE),
                 lambda: merge_flow_deferred.build(ctx, settings().green_to_merge_minutes)),
        *guarded(main_post_merge.ROW, SECTION, main_post_merge.TARGET, post_merge),
        *guarded(main_dispatch_outcomes.ROW, SECTION,
                 main_dispatch_outcomes.target(workflow, merge_flow_config.DEFAULT_DISPATCH_TARGET),
                 lambda: main_dispatch_outcomes.build(ctx, settings().dispatch_target_per_day,
                                                      settings().dispatch_classes)),
        *urgent_lane_reviews.collect(ctx),
    ]
