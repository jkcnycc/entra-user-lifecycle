"""Sync an HR export into Microsoft Entra ID - plan first, apply on request.

    python sync.py --source data/hr_sample.csv                 # dry run
    python sync.py --source data/hr_sample.csv --apply         # execute

The dry run is the default and produces exactly the plan the apply would
follow, so the file a client approves is the file that runs.
"""
import argparse
import csv
import json
import logging
import secrets
import string
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from src.gates import blocked, check                    # noqa: E402
from src.graph import GraphClient, GraphError           # noqa: E402
from src.model import SourceError, load_people          # noqa: E402
from src.plan import build_plan                         # noqa: E402

USER_FIELDS = ["id", "displayName", "givenName", "surname", "department",
               "jobTitle", "userPrincipalName", "accountEnabled", "employeeId"]
OUT = Path("out")


def settings() -> dict:
    values = {}
    try:
        for line in Path(".env").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        print("no .env - copy .env.example and fill it in")
        raise SystemExit(1)
    missing = [k for k in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID",
                           "AZURE_CLIENT_SECRET") if not values.get(k)]
    if missing:
        print(f"missing in .env: {', '.join(missing)}")
        raise SystemExit(1)
    return values


def new_password() -> str:
    """Only ever sent to Graph, never logged or written to the plan."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    return "".join(secrets.choice(alphabet) for _ in range(20))


def read_current(client: GraphClient) -> tuple:
    users = client.list_users(USER_FIELDS)
    groups = client.list_groups()
    memberships = {}
    for group in groups:
        name = group["displayName"].lower()
        if name.startswith(("dept-", "all-")):
            memberships[group["id"]] = client.group_member_ids(group["id"])
    return users, groups, memberships


def add_member_when_visible(client: GraphClient, group_id: str, user_id: str,
                            fresh: bool, attempts: int = 4) -> None:
    """Entra replicates newly created objects across replicas asynchronously.

    A group created a second ago returns its id from the create call, and the
    endpoint that adds members can still answer 404 for that same id. The
    create said 201 and the id was not usable yet - so a 404 here is retried
    when we made the object ourselves, and failed immediately when we did not,
    because then it really is missing.
    """
    for attempt in range(1, attempts + 1):
        try:
            client.add_member(group_id, user_id)
            return
        except GraphError as exc:
            if exc.status != 404 or not fresh or attempt == attempts:
                raise
            wait = 3 * attempt
            logging.warning("group or user not visible yet, waiting %ss "
                            "(attempt %d)", wait, attempt)
            time.sleep(wait)


def apply_plan(client: GraphClient, plan, domain: str) -> list:
    """Each action stands alone: one failure is recorded and the rest continue.

    Stopping at the first error would leave the directory in a state that
    matches neither the old nor the new plan, which is harder to recover from
    than a handful of named failures.
    """
    results = []
    group_ids = {g["displayName"].lower(): g["id"]
                 for g in client.list_groups()}
    user_ids = {}
    fresh_ids = set()   # objects created in this run, so a 404 means lag

    for action in plan.actions:
        record = {"kind": action.kind, "subject": action.subject,
                  "detail": action.detail, "status": "ok", "error": ""}
        try:
            if action.kind == "create_group":
                body = {"displayName": action.subject,
                        "mailEnabled": False,
                        "mailNickname": action.subject.replace("-", ""),
                        "securityEnabled": True}
                created = client.create_group(body)
                group_ids[action.subject.lower()] = created["id"]
                fresh_ids.add(created["id"])

            elif action.kind == "create_user":
                body = dict(action.payload)
                body["passwordProfile"] = dict(body["passwordProfile"],
                                               password=new_password())
                created = client.create_user(body)
                user_ids[action.subject.lower()] = created["id"]
                fresh_ids.add(created["id"])

            elif action.kind == "update_user":
                client.update_user(action.payload["id"], action.payload["body"])

            elif action.kind == "disable_user":
                client.update_user(action.payload["id"],
                                   {"accountEnabled": False})

            elif action.kind == "enable_user":
                client.update_user(action.payload["id"],
                                   {"accountEnabled": True})

            elif action.kind == "add_member":
                group_id = group_ids.get(action.payload["group"].lower())
                user_id = (action.payload.get("user_id")
                           or user_ids.get(action.subject.lower()))
                if not group_id or not user_id:
                    raise GraphError(0, "group or user not created earlier",
                                     "add_member")
                add_member_when_visible(
                    client, group_id, user_id,
                    fresh=(group_id in fresh_ids or user_id in fresh_ids))

            elif action.kind == "remove_member":
                client.remove_member(action.payload["group_id"],
                                     action.payload["user_id"])
        except GraphError as exc:
            record["status"] = "failed"
            record["error"] = str(exc)
            logging.error("%s %s failed: %s", action.kind, action.subject, exc)
        results.append(record)
    return results


def write_audit(plan, gates, results, dry_run: bool) -> Path:
    OUT.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    path = OUT / f"{'plan' if dry_run else 'applied'}-{stamp}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["kind", "subject", "detail", "status", "error"])
        if results:
            for row in results:
                writer.writerow([row["kind"], row["subject"], row["detail"],
                                 row["status"], row["error"]])
        else:
            for action in plan.actions:
                writer.writerow([action.kind, action.subject, action.detail,
                                 "planned", ""])
    (OUT / f"gates-{stamp}.json").write_text(
        json.dumps([{"name": g.name, "passed": g.passed, "detail": g.detail}
                    for g in gates], indent=2), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, help="HR export CSV")
    parser.add_argument("--apply", action="store_true",
                        help="execute the plan; without this it is a dry run")
    parser.add_argument("--force", action="store_true",
                        help="apply even though a safety gate blocked")
    parser.add_argument("--demo-domain",
                        help="show this domain in the output instead of the "
                             "real one - for screenshots and documentation, "
                             "it changes nothing that is sent to Graph")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING,
                        format="%(levelname)s %(message)s")

    config = settings()
    domain = config.get("ENTRA_DOMAIN") or ""
    try:
        client = GraphClient(config["AZURE_TENANT_ID"],
                             config["AZURE_CLIENT_ID"],
                             config["AZURE_CLIENT_SECRET"])
        if not domain:
            # Reading /domains needs Domain.Read.All, and this tool is
            # deliberately limited to User.ReadWrite.All and
            # Group.ReadWrite.All. One config line is a fair trade for two
            # fewer permissions on the app registration.
            print("set ENTRA_DOMAIN in .env, e.g. contoso.onmicrosoft.com")
            raise SystemExit(1)
        print(f"tenant domain: {args.demo_domain or domain}\n")

        try:
            people = load_people(args.source, domain)
        except SourceError as exc:
            print(f"source rejected: {exc}")
            raise SystemExit(1)
        active = [p for p in people if p.is_active]
        print(f"source: {len(people)} rows, {len(active)} active, "
              f"{len(people) - len(active)} leavers")

        users, groups, memberships = read_current(client)
        print(f"directory: {len(users)} users, {len(groups)} groups\n")

        plan = build_plan(people, users, groups, memberships, domain,
                          new_password())
    except GraphError as exc:
        print(f"Graph call failed: {exc}")
        raise SystemExit(1)

    if plan.is_empty:
        print("nothing to do - the directory already matches the source")
        raise SystemExit(0)

    print(f"{'action':<14}{'subject':<50}detail")
    print("-" * 96)
    for action in plan.actions:
        line = str(action)
        if args.demo_domain:
            line = line.replace(domain, args.demo_domain)
        print(line)
    print("-" * 96)
    print(f"{plan.summary()}, {plan.unchanged} already correct\n")

    managed = sum(1 for u in users if u.get("employeeId"))
    gates = check(plan, len(active), managed)
    for gate in gates:
        print(gate)

    if blocked(gates) and not args.force:
        write_audit(plan, gates, [], dry_run=True)
        print("\na safety gate blocked this run. Nothing was changed. "
              "Re-run with --force only if the source is genuinely correct.")
        raise SystemExit(2)

    if not args.apply:
        path = write_audit(plan, gates, [], dry_run=True)
        print(f"\ndry run - nothing was changed. Plan written to {path}")
        raise SystemExit(0)

    results = apply_plan(client, plan, domain)
    failed = [r for r in results if r["status"] == "failed"]
    path = write_audit(plan, gates, results, dry_run=False)
    print(f"\napplied {len(results) - len(failed)} of {len(results)} actions")
    for row in failed:
        print(f"  failed: {row['kind']} {row['subject']} - {row['error']}")
    print(f"audit written to {path}")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
