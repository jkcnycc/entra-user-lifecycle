"""What the directory *should* look like, derived from the HR export.

Kept free of network calls so every rule here can be tested without a tenant.
"""
from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List

REQUIRED_COLUMNS = {"employee_id", "given_name", "surname", "department",
                    "job_title", "status"}
ACTIVE = {"active", "employed", "current"}
LEAVER = {"leaver", "terminated", "left", "inactive"}


class SourceError(ValueError):
    """The HR file cannot be trusted, so nothing downstream should run."""


@dataclass
class Person:
    employee_id: str
    given_name: str
    surname: str
    department: str
    job_title: str
    status: str
    upn: str = ""
    groups: List[str] = field(default_factory=list)

    @property
    def display_name(self) -> str:
        return f"{self.given_name} {self.surname}".strip()

    @property
    def is_active(self) -> bool:
        return self.status.strip().lower() in ACTIVE


def _slug(text: str) -> str:
    """ASCII, lowercase, no punctuation - safe for the left of an @."""
    folded = unicodedata.normalize("NFKD", text)
    folded = folded.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", folded.lower())


def make_upn(person: Person, domain: str, taken: Dict[str, str]) -> str:
    """first.last@domain, with the employee id appended only on a real clash.

    `taken` maps upn -> employee_id, so the same person keeps the same address
    across runs and only a genuinely different person gets a suffix.
    """
    base = f"{_slug(person.given_name)}.{_slug(person.surname)}"
    if not base.strip("."):
        raise SourceError(f"employee {person.employee_id} has no usable name")
    candidate = f"{base}@{domain}"
    owner = taken.get(candidate.lower())
    if owner in (None, person.employee_id):
        return candidate
    return f"{base}.{_slug(person.employee_id)}@{domain}"


def groups_for(person: Person) -> List[str]:
    """The rule Entra ID P1 charges for, evaluated here instead.

    Deliberately plain: department membership plus a managers group. A client's
    real rules go here, and because it is ordinary code it can be unit tested
    and shown in a diff before it runs.
    """
    names = [f"dept-{_slug(person.department)}"] if person.department else []
    if re.search(r"\b(manager|head|director|lead)\b", person.job_title, re.I):
        names.append("all-managers")
    return sorted(set(names))


def load_people(path: str, domain: str) -> List[Person]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = set(reader.fieldnames or [])
        missing = REQUIRED_COLUMNS - columns
        if missing:
            raise SourceError(f"{path} is missing columns: "
                              f"{', '.join(sorted(missing))}")
        rows = [row for row in reader if any((v or "").strip()
                                             for v in row.values())]

    if not rows:
        # The headline safety property. An empty export is the failure mode
        # that quietly disables an entire directory, so it stops here rather
        # than being treated as "everybody left".
        raise SourceError(f"{path} has a header but no rows - refusing to "
                          f"treat that as every employee having left")

    people: List[Person] = []
    seen_ids: Dict[str, int] = {}
    for line, row in enumerate(rows, start=2):
        person = Person(
            employee_id=(row.get("employee_id") or "").strip(),
            given_name=(row.get("given_name") or "").strip(),
            surname=(row.get("surname") or "").strip(),
            department=(row.get("department") or "").strip(),
            job_title=(row.get("job_title") or "").strip(),
            status=(row.get("status") or "").strip(),
        )
        if not person.employee_id:
            raise SourceError(f"line {line}: employee_id is blank")
        if person.employee_id in seen_ids:
            raise SourceError(f"line {line}: employee_id {person.employee_id} "
                              f"already used on line {seen_ids[person.employee_id]}")
        state = person.status.lower()
        if state not in ACTIVE | LEAVER:
            raise SourceError(f"line {line}: status {person.status!r} is "
                              f"neither active nor leaver")
        seen_ids[person.employee_id] = line
        people.append(person)

    taken: Dict[str, str] = {}
    for person in people:
        person.upn = make_upn(person, domain, taken)
        taken[person.upn.lower()] = person.employee_id
        person.groups = groups_for(person) if person.is_active else []
    return people
