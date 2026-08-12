"""The checks that stand between a plan and the directory.

A sync tool that does exactly what the data says is dangerous, because the
data is occasionally wrong in ways nobody notices until four hundred people
cannot sign in. These gates assume the source can be broken and make the
damaging cases stop and ask.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

from .plan import Plan


@dataclass
class Gate:
    name: str
    passed: bool
    detail: str

    def __str__(self) -> str:
        verdict = "PASS" if self.passed else "BLOCK"
        return f"{verdict:<7}{self.name:<34}{self.detail}"


def check(plan: Plan, people_count: int, managed_count: int = 0,
          max_disable_share: float = 0.20,
          max_create_share: float = 0.50) -> List[Gate]:
    """`managed_count` is how many accounts this tool already owns.

    Both volume gates measure against that rather than the whole directory.
    Comparing to directory size blocks every first run - populating an empty
    tenant is not the failure these gates are for - while an established
    tenant full of accounts the tool does not manage would hide a genuine
    doubling of the source behind a small-looking percentage.
    """
    gates: List[Gate] = []
    base = max(managed_count, 1)

    disables = len(plan.of_kind("disable_user"))
    share = disables / base
    gates.append(Gate(
        "bulk disable within limit",
        managed_count == 0 or share <= max_disable_share,
        f"{disables} of {managed_count} managed accounts "
        f"({share:.0%}, limit {max_disable_share:.0%})"))

    creates = len(plan.of_kind("create_user"))
    create_share = creates / base
    gates.append(Gate(
        "bulk create within limit",
        managed_count == 0 or create_share <= max_create_share,
        f"{creates} new accounts against {managed_count} managed"
        + (" (first run)" if managed_count == 0 else "")))

    # A source that lists nobody as active is the empty-file failure wearing a
    # different hat: the file parsed, it just says everyone left.
    gates.append(Gate(
        "source has active people",
        people_count > 0,
        f"{people_count} people in the source"))

    removals = len(plan.of_kind("remove_member"))
    gates.append(Gate(
        "group removals within limit",
        removals <= max(10, base),
        f"{removals} membership removals"))

    return gates


def blocked(gates: List[Gate]) -> bool:
    return any(not gate.passed for gate in gates)
