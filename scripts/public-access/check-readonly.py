"""单次既有账号PKCE及必要业务读取；不上传、不写业务，不替代本人Access验证码。"""

import base64
import hashlib
import secrets
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit, urlunsplit

from frontend import network_client
from managed import PRIVATE, ROOT, load, save


class Form(HTMLParser):
    action = None

    def handle_starttag(self, tag, attributes):
        values = dict(attributes)
        if tag == "form" and values.get("id") == "kc-form-login":
            self.action = values.get("action")


def main():
    config = load(PRIVATE / "cloud-config.json")
    service = load(PRIVATE / "service-token.json")
    headers = {"CF-Access-Client-Id": service["client_id"], "CF-Access-Client-Secret": service["client_secret"],
               "X-Invoice-Origin-Key": (PRIVATE / "origin-key.txt").read_text(encoding="utf-8").strip()}
    source = "https://" + config["origin"]
    public = config["publicOrigin"]
    realm = "/realms/invoice-acceptance"
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    result = {"scope": "trusted-service-source-single-business-login", "access_email_otp_verified": False}
    with network_client(headers=headers) as client:
        page = client.get(source + realm + "/protocol/openid-connect/auth", params={
            "client_id": "invoice-intelligence-console", "redirect_uri": public + "/", "response_type": "code",
            "scope": "openid profile", "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        parser = Form()
        parser.feed(page.text)
        if page.status_code != 200 or not parser.action:
            raise RuntimeError("LoginFormMissingOrHumanChallengeRequired")
        action = urlsplit(parser.action)
        if action.hostname != config["public"] or not action.path.startswith(realm + "/login-actions/"):
            raise RuntimeError("LoginActionOutsideFixedRealm")
        destination = source + action.path + ("?" + action.query if action.query else "")
        response = client.post(destination, data={"username": "admin", "password": (ROOT / "secrets/acceptance_admin_password.txt").read_text(encoding="utf-8").strip()})
        if response.status_code != 302:
            raise RuntimeError("BusinessLoginNeedsHumanActionNoAutomaticRetry")
        location = urlsplit(response.headers.get("location", ""))
        if location.scheme + "://" + location.netloc != public or location.path != "/":
            raise RuntimeError("UnexpectedBusinessLoginRedirect")
        query = parse_qs(location.query)
        if query.get("state") != [state] or not query.get("code"):
            raise RuntimeError("PkceStateMismatch")
        response = client.post(source + realm + "/protocol/openid-connect/token", data={
            "grant_type": "authorization_code", "client_id": "invoice-intelligence-console", "redirect_uri": public + "/",
            "code": query["code"][0], "code_verifier": verifier,
        })
        if response.status_code != 200:
            raise RuntimeError("BusinessTokenExchangeRejected")
        client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
        result["business_pkce_login"] = True
        ready = client.get(source + "/api/v1/ready")
        result["ready_status"] = ready.status_code
        runs = client.get(source + "/api/v1/runs")
        result["runs_status"] = runs.status_code
        if ready.status_code != 200 or runs.status_code != 200:
            raise RuntimeError("BusinessReadonlyNotReady")
        items = runs.json()
        if items:
            identity = items[0]["document_id"]
            with client.stream("GET", source + "/api/v1/documents/" + identity + "/preview") as preview:
                result["preview_status"] = preview.status_code
                result["preview_type"] = preview.headers.get("content-type", "").split(";", 1)[0]
            link = client.get(source + "/api/v1/documents/" + identity + "/download-url")
            uri = urlsplit(link.json()["url"]) if link.status_code == 200 else None
            result["download_relative"] = bool(uri is not None and not uri.netloc and uri.path.startswith("/api/v1/documents/"))
    save(PRIVATE / "business-readonly.json", result)
    print({key: value for key, value in result.items() if key != "preview_type"})


if __name__ == "__main__":
    main()
