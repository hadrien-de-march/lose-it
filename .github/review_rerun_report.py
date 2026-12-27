"""What one re-run tick decided, on the job log and in the step summary.

No pull request is left without a review in silence: the summary has a row, with the reason, for each open one whose
head has no review yet, whether its review was started or not. Those that have one are only counted.
"""

from __future__ import annotations

import sys
from pathlib import Path

_LOG = "review-infra-rerun:"
#: The longest text of one row. A longer one keeps its start and its end, where the cause is; the job log has it all.
ROW = 400


class Report:
    """The outcomes of a tick, in the order they came; ``errors`` counts what could not be read or done."""

    def __init__(self) -> None:
        self.errors = 0
        self.general: list[str] = []
        self.rows: dict[int, list[str]] = {}
        self.reviewed: set[int] = set()
        self.warnings: list[str] = []

    def warn(self, text: str) -> None:
        """What did not work and was done in another way."""
        print(f"::warning::{_LOG} {' '.join(text.split())}", file=sys.stderr)
        self.warnings.append(text)

    def say(self, number: int, text: str, *, reviewed: bool = False) -> None:
        """What was decided for one pull request; ``reviewed`` when its head has the answer of a reviewer."""
        print(f"{_LOG} #{number} {text}", flush=True)
        if reviewed:
            self.reviewed.add(number)
        self.rows.setdefault(number, []).append(text)

    def failed(self, number: int | None, error: object) -> None:
        """A read or a call that failed; ``None`` when it concerns no single pull request."""
        self.errors += 1
        print(f"::error::{_LOG} {'' if number is None else f'PR #{number}: '}{error}", file=sys.stderr)
        if number is None:
            self.general.append(str(error))
        else:
            self.rows.setdefault(number, []).append(f"failed: {error}")

    def markdown(self) -> str:
        """The step summary."""
        def cell(text: str) -> str:
            said = " ".join(text.split())
            said = said if len(said) <= ROW else f"{said[:ROW // 3]} ... {said[5 - 2 * ROW // 3:]}"
            return said.replace("|", "\\|")

        open_rows = {number: said for number, said in self.rows.items() if number not in self.reviewed}
        lines = ["### Agent Review re-runs", "", f"{len(self.rows)} open pull requests were looked at, "
                 f"{len(self.reviewed)} of them have a review of their head."]
        lines += [f"\n**Not read:** {cell(text)}" for text in self.general]
        lines += [f"\n**Read in another way:** {cell(text)}" for text in self.warnings]
        if open_rows:
            lines += ["", "| Without a review yet | What this tick did, and why |", "|---|---|"]
            lines += [f"| #{number} | {cell('; then '.join(said))} |" for number, said in open_rows.items()]
        return "\n".join(lines) + "\n"

    def write(self, summary: Path | None) -> None:
        """Append the summary to the step's own file; nothing outside a workflow run, where there is none."""
        if summary is not None:
            with summary.open("a", encoding="utf-8") as file:
                file.write(self.markdown())
