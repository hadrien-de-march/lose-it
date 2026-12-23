"""Where a repository's issues come from, how many are open against each source's cap, and how fast they flow.

Every verb only reads GitHub, except ``close --apply`` (``gh_write.py``), ``open-pr --apply`` (``open_pr.py``) and
``hourly``, which runs both. The sources are declared in the ``issue_flow`` block of ``.hstack.yaml``
(``config.py`` holds the grammar). Run ``python3 scripts/issue_flow --help``; guide: hstack's ``docs/issue-flow.md``.
"""
