"""Turn desired state plus current state into an explicit list of changes.

Nothing here talks to the network. The plan is the artefact the client reads
before anything happens, so it has to be readable on its own and produced the
same way whether or not it is going to be applied.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .model import Person

TRACKED = ("displayName", "givenName", "surname", "department", "jobTitle")


@dataclass
class Action:
    kind: str            # create_user | update_user | disable_user |
                         # enable_user | create_group | add_member |
                         # remove_member
    subject: str         # the UPN or group name a human would recognise
    detail: str = ""
    payload: dict = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.kind:<14}{self.subject:<50}{self.detail}"


@dataclass
class Plan:
    actions: List[Action] = field(default_factory=list)
    unchanged: int = 0
    directory_size: int = 0

    def of_kind(self, *kinds: str) -> List[Action]:
        return [a for a in self.actions if a.kind in kinds]

    @property
    def is_empty(self) -> bool:
        return not self.actions

    def summary(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for action in self.actions:
            counts[action.kind] = counts.get(action.kind, 0) + 1
        return counts


def _user_body(person: Person, domain: str, password: str) -> dict:
    return {
        "accountEnabled": True,
        "displayName": person.display_name,
        "givenName": person.given_name,
        "surname": person.surname,
        "department": person.department,
        "jobTitle": person.job_title,
        "mailNickname": person.upn.split("@")[0],
        "userPrincipalName": person.upn,
        "employeeId": person.employee_id,
        "passwordProfile": {
            "forceChangePasswordNextSignIn": True,
            "password": password,
        },
    }


def build_plan(people: List[Person], users: List[dict], groups: List[dict],
               memberships: Dict[str, List[str]], domain: str,
               password: str) -> Plan:
    """`users` and `groups` are what Graph currently reports.

    Existing users are matched on employeeId first and UPN second - a person
    who marries and changes surname keeps their employeeId, and matching on
    name alone would create a duplicate account for them.
    """
    plan = Plan(directory_size=len(users))

    by_employee = {u.get("employeeId"): u for u in users if u.get("employeeId")}
    by_upn = {(u.get("userPrincipalName") or "").lower(): u for u in users}
    group_by_name = {g["displayName"].lower(): g for g in groups}

    wanted_groups = sorted({name for person in people for name in person.groups})
    for name in wanted_groups:
        if name.lower() not in group_by_name:
            plan.actions.append(Action("create_group", name,
                                       "does not exist yet"))

    for person in people:
        existing = (by_employee.get(person.employee_id)
                    or by_upn.get(person.upn.lower()))

        if person.is_active and existing is None:
            plan.actions.append(Action(
                "create_user", person.upn,
                f"{person.display_name}, {person.department or 'no dept'}",
                _user_body(person, domain, password)))
            for name in person.groups:
                plan.actions.append(Action("add_member", person.upn,
                                           f"-> {name}", {"group": name}))
            continue

        if existing is None:
            continue  # a leaver who never had an account: nothing to do

        if not person.is_active:
            if existing.get("accountEnabled"):
                plan.actions.append(Action(
                    "disable_user", existing.get("userPrincipalName", ""),
                    "marked as a leaver in the source",
                    {"id": existing["id"]}))
            else:
                plan.unchanged += 1
            continue

        changes = {}
        desired = {"displayName": person.display_name,
                   "givenName": person.given_name,
                   "surname": person.surname,
                   "department": person.department,
                   "jobTitle": person.job_title}
        for key in TRACKED:
            if (existing.get(key) or "") != (desired.get(key) or ""):
                changes[key] = desired[key]
        if not existing.get("accountEnabled", True):
            plan.actions.append(Action(
                "enable_user", existing.get("userPrincipalName", ""),
                "active in the source but disabled in the directory",
                {"id": existing["id"]}))
        if changes:
            plan.actions.append(Action(
                "update_user", existing.get("userPrincipalName", ""),
                ", ".join(f"{k}: {existing.get(k) or 'blank'} -> {v}"
                          for k, v in changes.items()),
                {"id": existing["id"], "body": changes}))
        if not changes and existing.get("accountEnabled", True):
            plan.unchanged += 1

        user_id = existing["id"]
        for name in person.groups:
            group = group_by_name.get(name.lower())
            current = memberships.get(group["id"], []) if group else []
            if not group or user_id not in current:
                plan.actions.append(Action("add_member", person.upn,
                                           f"-> {name}", {"group": name,
                                                          "user_id": user_id}))
        for group in groups:
            name = group["displayName"]
            if not name.lower().startswith(("dept-", "all-")):
                continue  # only groups this tool owns
            if name in person.groups:
                continue
            if user_id in memberships.get(group["id"], []):
                plan.actions.append(Action(
                    "remove_member", person.upn, f"<- {name}",
                    {"group": name, "user_id": user_id,
                     "group_id": group["id"]}))

    return plan
