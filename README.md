# entra-user-lifecycle

Sync an HR export into Microsoft Entra ID: create joiners, update movers,
disable leavers, and keep group membership in step — with a plan you read
before anything happens, and gates that refuse the runs that would do damage.

Built and run against a real tenant on Microsoft Entra ID **Free**. No P1
licence, and exactly two Graph permissions.

## The problem this is actually about

An identity sync that does precisely what its input says is dangerous, because
the input is occasionally wrong in a way nobody notices until a few hundred
people cannot sign in on Monday. The two classic shapes:

- **The export runs but produces no rows.** Every account looks like a leaver.
- **A column shifts or a filter breaks.** Everyone is suddenly in one
  department, or nobody is active.

Both parse cleanly. Both return success at every step. So the interesting part
of this tool is not the writing, it is the refusing.

**A file that says every employee has left.** It parses, it is well formed,
and it is wrong. Two gates trip and not one account is touched.

![Safety gates blocking a run that would disable every account](screenshots/01.png)

**An export that came back empty.** The commonest failure of all, and the one
that reads as "everybody resigned" to a tool that trusts its input.

![An empty HR export is rejected rather than treated as every employee leaving](screenshots/02.png)

**A real change, for contrast.** Grace Hopper moves from Operations to
Finance: the fields that differ are named with their before and after, one
group is joined and one is left, and the other six people are already correct.

![A departmental move planned field by field](screenshots/03.png)

## How it runs

```bash
python check_connection.py                          # read-only, run this first
python sync.py --source data/hr_sample.csv          # dry run, writes a plan
python sync.py --source data/hr_sample.csv --apply  # execute that plan
```

The dry run is the default and produces exactly the plan `--apply` follows, so
the file a client approves is the file that runs. Both write a timestamped
audit CSV to `out/` — one row per action, with the outcome and the error text
if there was one.

```
action        subject                                            detail
create_group  dept-engineering                                   does not exist yet
create_user   ada.lovelace@contoso.onmicrosoft.com               Ada Lovelace, Engineering
add_member    alan.turing@contoso.onmicrosoft.com                -> all-managers
update_user   grace.hopper@contoso.onmicrosoft.com               jobTitle: Analyst -> Operations Manager
disable_user  mary.jackson@contoso.onmicrosoft.com               marked as a leaver in the source
```

## What it does

| | |
| --- | --- |
| Joiners | create the account, set employeeId, force a password change at first sign-in |
| Movers | patch only the fields that differ, and show the before and after |
| Leavers | disable rather than delete, and only once |
| Groups | create what the rules need, add and remove membership to match |
| Rejoiners | re-enable an existing account instead of making a second one |

**People are matched on `employeeId` first and UPN second.** Someone who
changes surname keeps their employee id; matching on name would quietly give
them a second account.

**Group rules are ordinary code** (`src/model.py:groups_for`). Dynamic group
membership is an Entra ID P1 feature; the same rules evaluated here run on the
free tier, are unit tested, and appear in a diff before they take effect.

## Safety gates

| Gate | Blocks when |
| --- | --- |
| source has rows | the export parsed but contains no people |
| source has active people | nobody in the file is active |
| bulk disable within limit | more than 20% of managed accounts would be disabled |
| bulk create within limit | more than 50% growth against managed accounts |
| group removals within limit | an implausible number of memberships would be stripped |

Volume gates measure against **accounts this tool manages**, not the whole
directory. Measuring against directory size blocks every first run into an
empty tenant, and hides a genuine doubling of the source inside a large
directory full of accounts the tool does not own.

`--force` overrides them, and says so in the audit file.

## Two things the live tenant taught that a mock would not

**A created object is not immediately usable.** `POST /groups` returns 201 with
an id, and `POST /groups/{id}/members/$ref` can still answer **404** for that
same id seconds later — Entra replicates new directory objects
asynchronously. Five membership writes failed this way on the first real run.
Now a 404 is retried with backoff *when this run created the object*, and
failed immediately when it did not, because then the object really is missing.

**Application permissions are not in the token's `scope`.** They are in the
`roles` claim. An earlier version of `check_connection.py` read `scope`,
reported both permissions missing, and printed "connection is good" in the same
breath while Graph was answering reads perfectly well. A check that is wrong is
worse than no check.

## Setup

One app registration, single tenant, no redirect URI. Grant **application**
permissions `User.ReadWrite.All` and `Group.ReadWrite.All`, then admin consent.
Copy `.env.example` to `.env`:

```
AZURE_TENANT_ID=
AZURE_CLIENT_ID=
AZURE_CLIENT_SECRET=
ENTRA_DOMAIN=contoso.onmicrosoft.com
```

`ENTRA_DOMAIN` is configuration rather than a lookup on purpose: reading
`/domains` would need `Domain.Read.All`, and one config line is a fair trade
for a smaller permission set. Client secrets expire — six months is a sensible
maximum, and rotating one is a thirty-second job.

## Tests

```bash
python -m pytest tests -q
```

![18 tests passing without a tenant](screenshots/04.png)

No tenant, no token, no network. The source rules, the naming, the group
rules, the plan and the gates are all pure functions over data, so the
dangerous cases — the empty file, the file that says everybody left — are
tested rather than hoped for.
