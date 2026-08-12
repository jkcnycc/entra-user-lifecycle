"""Every rule tested without a tenant, a token or a network call."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.gates import blocked, check                      # noqa: E402
from src.model import Person, SourceError, groups_for, load_people, make_upn  # noqa: E402
from src.plan import build_plan                           # noqa: E402

DOMAIN = "example.onmicrosoft.com"
PASSWORD = "Placeholder-1"

HEADER = "employee_id,given_name,surname,department,job_title,status\n"


def write(tmp_path, body: str) -> str:
    path = tmp_path / "hr.csv"
    path.write_text(HEADER + body, encoding="utf-8")
    return str(path)


def person(**kw) -> Person:
    base = dict(employee_id="1", given_name="Ada", surname="Lovelace",
                department="Engineering", job_title="Engineer",
                status="active")
    base.update(kw)
    return Person(**base)


# ---- the source file ----------------------------------------------------

def test_empty_file_is_refused_not_treated_as_everyone_leaving(tmp_path):
    with pytest.raises(SourceError, match="no rows"):
        load_people(write(tmp_path, ""), DOMAIN)


def test_missing_column_is_named(tmp_path):
    path = tmp_path / "hr.csv"
    path.write_text("employee_id,given_name\n1,Ada\n", encoding="utf-8")
    with pytest.raises(SourceError, match="missing columns"):
        load_people(str(path), DOMAIN)


def test_duplicate_employee_id_points_at_both_lines(tmp_path):
    body = ("1,Ada,Lovelace,Eng,Engineer,active\n"
            "1,Alan,Turing,Eng,Engineer,active\n")
    with pytest.raises(SourceError, match="already used on line 2"):
        load_people(write(tmp_path, body), DOMAIN)


def test_unknown_status_stops_the_run(tmp_path):
    body = "1,Ada,Lovelace,Eng,Engineer,on holiday\n"
    with pytest.raises(SourceError, match="neither active nor leaver"):
        load_people(write(tmp_path, body), DOMAIN)


def test_blank_lines_are_ignored_but_real_rows_survive(tmp_path):
    body = "1,Ada,Lovelace,Eng,Engineer,active\n,,,,,\n"
    people = load_people(write(tmp_path, body), DOMAIN)
    assert len(people) == 1


# ---- naming -------------------------------------------------------------

def test_upn_is_stable_for_the_same_person():
    taken = {f"ada.lovelace@{DOMAIN}": "1"}
    assert make_upn(person(), DOMAIN, taken) == f"ada.lovelace@{DOMAIN}"


def test_clash_with_a_different_person_gets_a_suffix():
    taken = {f"ada.lovelace@{DOMAIN}": "999"}
    assert make_upn(person(), DOMAIN, taken) == f"ada.lovelace.1@{DOMAIN}"


def test_accents_and_punctuation_are_folded(tmp_path):
    body = "1,José,O'Neill-Smith,Eng,Engineer,active\n"
    people = load_people(write(tmp_path, body), DOMAIN)
    assert people[0].upn == f"jose.oneillsmith@{DOMAIN}"


# ---- group rules --------------------------------------------------------

def test_department_and_manager_groups():
    assert groups_for(person(department="Data Science",
                             job_title="Head of Data")) == [
        "all-managers", "dept-datascience"]


def test_leaver_gets_no_groups(tmp_path):
    body = "1,Ada,Lovelace,Eng,Head of Eng,leaver\n"
    people = load_people(write(tmp_path, body), DOMAIN)
    assert people[0].groups == []


# ---- the plan -----------------------------------------------------------

def test_new_person_creates_user_and_memberships():
    people = [person(upn=f"ada.lovelace@{DOMAIN}", groups=["dept-eng"])]
    plan = build_plan(people, [], [], {}, DOMAIN, PASSWORD)
    kinds = plan.summary()
    assert kinds["create_user"] == 1
    assert kinds["add_member"] == 1
    assert kinds["create_group"] == 1


def test_existing_person_matched_on_employee_id_after_a_name_change():
    people = [person(surname="Byron", upn=f"ada.byron@{DOMAIN}")]
    current = [{"id": "u1", "employeeId": "1", "accountEnabled": True,
                "userPrincipalName": f"ada.lovelace@{DOMAIN}",
                "displayName": "Ada Lovelace", "givenName": "Ada",
                "surname": "Lovelace", "department": "Engineering",
                "jobTitle": "Engineer"}]
    plan = build_plan(people, current, [], {}, DOMAIN, PASSWORD)
    assert "create_user" not in plan.summary()
    update = plan.of_kind("update_user")[0]
    assert "surname" in update.payload["body"]


def test_leaver_is_disabled_once_and_then_left_alone():
    people = [person(status="leaver", upn=f"ada.lovelace@{DOMAIN}")]
    enabled = [{"id": "u1", "employeeId": "1", "accountEnabled": True,
                "userPrincipalName": f"ada.lovelace@{DOMAIN}"}]
    assert len(build_plan(people, enabled, [], {}, DOMAIN,
                          PASSWORD).of_kind("disable_user")) == 1

    already = [dict(enabled[0], accountEnabled=False)]
    plan = build_plan(people, already, [], {}, DOMAIN, PASSWORD)
    assert plan.is_empty and plan.unchanged == 1


def test_no_changes_produces_an_empty_plan():
    people = [person(upn=f"ada.lovelace@{DOMAIN}", groups=[])]
    current = [{"id": "u1", "employeeId": "1", "accountEnabled": True,
                "userPrincipalName": f"ada.lovelace@{DOMAIN}",
                "displayName": "Ada Lovelace", "givenName": "Ada",
                "surname": "Lovelace", "department": "Engineering",
                "jobTitle": "Engineer"}]
    plan = build_plan(people, current, [], {}, DOMAIN, PASSWORD)
    assert plan.is_empty


def test_membership_is_removed_when_the_department_changes():
    people = [person(department="Sales", upn=f"ada.lovelace@{DOMAIN}",
                     groups=["dept-sales"])]
    current = [{"id": "u1", "employeeId": "1", "accountEnabled": True,
                "userPrincipalName": f"ada.lovelace@{DOMAIN}",
                "displayName": "Ada Lovelace", "givenName": "Ada",
                "surname": "Lovelace", "department": "Sales",
                "jobTitle": "Engineer"}]
    groups = [{"id": "g1", "displayName": "dept-engineering"},
              {"id": "g2", "displayName": "dept-sales"}]
    plan = build_plan(people, current, groups, {"g1": ["u1"], "g2": []},
                      DOMAIN, PASSWORD)
    assert [a.detail for a in plan.of_kind("remove_member")] == \
        ["<- dept-engineering"]
    assert plan.of_kind("add_member")[0].detail == "-> dept-sales"


# ---- the gates ----------------------------------------------------------

def test_mass_disable_is_blocked():
    people = [person(status="leaver", employee_id=str(i),
                     upn=f"u{i}@{DOMAIN}") for i in range(30)]
    current = [{"id": f"u{i}", "employeeId": str(i), "accountEnabled": True,
                "userPrincipalName": f"u{i}@{DOMAIN}"} for i in range(30)]
    plan = build_plan(people, current, [], {}, DOMAIN, PASSWORD)
    gates = check(plan, len(people), managed_count=30)
    assert blocked(gates)
    assert not [g for g in gates if g.name.startswith("bulk disable")][0].passed


def test_a_couple_of_leavers_pass():
    people = ([person(status="leaver", employee_id="1", upn=f"u1@{DOMAIN}")]
              + [person(employee_id=str(i), upn=f"u{i}@{DOMAIN}")
                 for i in range(2, 30)])
    current = [{"id": f"u{i}", "employeeId": str(i), "accountEnabled": True,
                "userPrincipalName": f"u{i}@{DOMAIN}",
                "displayName": "Ada Lovelace", "givenName": "Ada",
                "surname": "Lovelace", "department": "Engineering",
                "jobTitle": "Engineer"} for i in range(1, 30)]
    plan = build_plan(people, current, [], {}, DOMAIN, PASSWORD)
    assert not blocked(check(plan, len(people), managed_count=29))


def test_first_run_into_an_empty_directory_is_allowed():
    people = [person(employee_id=str(i), upn=f"u{i}@{DOMAIN}")
              for i in range(50)]
    plan = build_plan(people, [], [], {}, DOMAIN, PASSWORD)
    assert not blocked(check(plan, len(people)))
