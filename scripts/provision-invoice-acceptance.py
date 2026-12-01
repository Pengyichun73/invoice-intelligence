"""新建专用本地验收身份，不重置或修改任何已有用户。"""

import json
import os
import secrets

import httpx
from invoice_acceptance_client import CREDENTIALS, ROOT, authenticated


def save_credentials(data):
    temporary = CREDENTIALS.with_suffix(".pending.txt")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, CREDENTIALS)


def main():
    original = json.loads((ROOT / "secrets/acceptance-users.txt").read_text(encoding="utf-8"))
    _, current = authenticated(original["reviewer"])
    tenant = current["tenant_id"]
    if CREDENTIALS.is_file():
        saved = json.loads(CREDENTIALS.read_text(encoding="utf-8"))
        if saved["tenant_id"] != tenant:
            raise RuntimeError("Existing acceptance account tenant mismatch")
        if all(saved.get(role, {}).get("ready") for role in ("collector", "reviewer")):
            for role in ("collector", "reviewer"):
                _, claims = authenticated(saved[role])
                if claims["tenant_id"] != tenant:
                    raise RuntimeError("Existing acceptance account tenant mismatch")
            print("Dedicated acceptance identities already available")
            return
    else:
        saved = {"tenant_id": tenant}
    password = (ROOT / "secrets/keycloak_admin_password.txt").read_text(encoding="utf-8").strip()
    with httpx.Client(timeout=30, trust_env=False) as client:
        token = client.post(
            "http://127.0.0.1:18080/realms/master/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": "admin",
                "password": password,
            },
        )
        token.raise_for_status()
        headers = {"Authorization": "Bearer " + token.json()["access_token"]}
        admin = "http://127.0.0.1:18080/admin/realms/invoice-acceptance"
        result = saved
        for kind, roles in {
            "collector": ["invoice-extractor", "invoice-reviewer", "evaluator"],
            "reviewer": ["invoice-reviewer", "memory-governor", "evaluator"],
        }.items():
            username = f"invoice-final-{kind}-20261127"
            existing = client.get(
                admin + "/users", params={"username": username, "exact": "true"}, headers=headers
            )
            existing.raise_for_status()
            account = result.get(kind)
            if existing.json() and (not account or not account.get("creation_intent")):
                raise RuntimeError(
                    "Account exists without owned creation record; manual recovery required"
                )
            if account is None:
                account = {"username": username, "password": secrets.token_urlsafe(32)}
                result[kind] = account
                save_credentials(result)
            role_rows = []
            for role in roles:
                response = client.get(admin + "/roles/" + role, headers=headers)
                if response.status_code == 404:
                    created = client.post(admin + "/roles", headers=headers, json={"name": role})
                    created.raise_for_status()
                    response = client.get(admin + "/roles/" + role, headers=headers)
                response.raise_for_status()
                role_rows.append(response.json())
            if existing.json():
                _, claims = authenticated(account)
                if claims["tenant_id"] != tenant:
                    raise RuntimeError("Owned account binding changed")
                user_id = existing.json()[0]["id"]
            else:
                account["creation_intent"] = True
                save_credentials(result)
                response = client.post(
                    admin + "/users",
                    headers=headers,
                    json={
                        "username": username,
                        "enabled": True,
                        "emailVerified": True,
                        "email": username + "@acceptance.invalid",
                        "firstName": "Acceptance",
                        "lastName": kind,
                        "attributes": {"tenant_id": [tenant], "reviewer_id": [username]},
                        "credentials": [
                            {"type": "password", "value": account["password"], "temporary": False}
                        ],
                    },
                )
                response.raise_for_status()
                user_id = response.headers["Location"].rsplit("/", 1)[-1]
            response = client.post(
                admin + f"/users/{user_id}/role-mappings/realm", headers=headers, json=role_rows
            )
            response.raise_for_status()
            account["ready"] = True
            save_credentials(result)
    print("Created two dedicated identities using existing roles; credentials stored locally")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(type(error).__name__) from None
