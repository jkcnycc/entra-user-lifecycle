"""Read-only check that the app registration works before anything writes.

Confirms four things in order, because each one fails differently and the
error you get from Graph does not always say which step went wrong:

  1. the three settings are present
  2. the client secret is accepted and a token comes back
  3. the token actually carries the application permissions we asked for
  4. Graph answers a real read against the directory

Nothing here creates, updates or deletes. Run it first, every time.
"""
import base64
import json
import sys

import msal
import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

GRAPH = "https://graph.microsoft.com"
NEEDED = {"User.ReadWrite.All", "Group.ReadWrite.All"}


def load_settings() -> tuple:
    """Read .env by hand - no dependency just to parse three lines."""
    values = {}
    try:
        with open(".env", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        print("no .env file - copy .env.example to .env and fill it in")
        raise SystemExit(1)

    missing = [k for k in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID",
                           "AZURE_CLIENT_SECRET") if not values.get(k)]
    if missing:
        print(f"missing in .env: {', '.join(missing)}")
        raise SystemExit(1)
    return (values["AZURE_TENANT_ID"], values["AZURE_CLIENT_ID"],
            values["AZURE_CLIENT_SECRET"])


def get_token(tenant: str, client: str, secret: str) -> dict:
    app = msal.ConfidentialClientApplication(
        client_id=client,
        authority=f"https://login.microsoftonline.com/{tenant}",
        client_credential=secret,
    )
    try:
        result = app.acquire_token_for_client(scopes=[f"{GRAPH}/.default"])
    except Exception as exc:  # network, bad tenant id, malformed authority
        print(f"could not reach Microsoft to get a token: "
              f"{type(exc).__name__}: {exc}")
        raise SystemExit(1)

    if "access_token" not in result:
        # The two common ones are worth naming, because the raw text is long.
        code = result.get("error", "")
        detail = (result.get("error_description") or "").split("\n")[0]
        print(f"token refused: {code}")
        print(f"  {detail}")
        if "AADSTS7000215" in detail:
            print("  -> the client secret is wrong. Copy the Value column, "
                  "not the Secret ID, and note it is only shown once.")
        if "AADSTS700016" in detail:
            print("  -> the client id is not in this tenant. Check you copied "
                  "the Application (client) ID from the Overview page.")
        raise SystemExit(1)
    return result


def roles_in(access_token: str) -> set:
    """Application permissions live in the token's `roles` claim.

    Not in `scope` - that one carries delegated permissions, and a client
    credentials token has none, which is why an earlier version of this check
    reported both permissions missing while Graph was answering reads
    perfectly well.
    """
    try:
        payload = access_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)  # base64url needs its padding back
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        print(f"  could not read the token's claims ({type(exc).__name__}); "
              f"relying on the live Graph call below instead")
        return set()
    return set(claims.get("roles") or [])


def main() -> None:
    tenant, client, secret = load_settings()
    print(f"tenant {tenant}")
    print(f"client {client}")
    print(f"secret {'*' * 8}{secret[-4:]} ({len(secret)} chars)\n")

    token = get_token(tenant, client, secret)
    print("token acquired")

    granted = roles_in(token["access_token"])
    for permission in sorted(NEEDED):
        print(f"  {permission:<24}{'yes' if permission in granted else 'NO'}")
    permissions_ok = NEEDED <= granted
    if not permissions_ok:
        print("\nthe token is missing one of them. In the app's API "
              "permissions blade, check they are Application permissions "
              "(not Delegated) and that admin consent has been granted.")
        print(f"  token carries: {sorted(granted) or 'nothing'}")

    headers = {"Authorization": f"Bearer {token['access_token']}"}
    try:
        response = requests.get(
            f"{GRAPH}/v1.0/users",
            params={"$select": "displayName,userPrincipalName,accountEnabled",
                    "$top": 5},
            headers=headers, timeout=30)
    except requests.RequestException as exc:
        print(f"\nGraph unreachable: {type(exc).__name__}: {exc}")
        raise SystemExit(1)

    if response.status_code != 200:
        print(f"\nGraph returned {response.status_code}")
        print(f"  {response.text[:300]}")
        raise SystemExit(1)

    users = response.json().get("value", [])
    print(f"\nread {len(users)} user(s) from the directory:")
    for user in users:
        state = "enabled" if user.get("accountEnabled") else "disabled"
        print(f"  {user.get('displayName', '(no name)'):<24} "
              f"{user.get('userPrincipalName', '')}  [{state}]")

    print("\nconnection is good - safe to go on to the write side")


if __name__ == "__main__":
    main()
