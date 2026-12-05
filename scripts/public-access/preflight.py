"""启动前只读核对源版本，避免用旧部署检查点开放新源码。"""

import hashlib
import json

from managed import PRIVATE, ROOT, load
from deployment_sources import worker_sources


def main():
    frontend = load(PRIVATE / "frontend-deployment.json")
    worker = load(PRIVATE / "worker-deployment.json")
    config = load(PRIVATE / "cloud-config.json")
    if not frontend or not worker or frontend.get("state") != "READY":
        raise RuntimeError("VerifiedDeploymentRecordsMissing")
    for relative, expected in frontend["source_files"].items():
        path = (ROOT / relative).resolve()
        if not path.is_relative_to((ROOT / "frontend").resolve()) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError("FrontendSourceChangedRebuildBeforePublicStartup")
    files = worker_sources()
    fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    if fingerprint != worker["fingerprint"] or frontend["fingerprint"] != worker["frontend_fingerprint"]:
        raise RuntimeError("WorkerSourceChangedPublishBeforePublicStartup")
    if config["publicOrigin"] != "https://invoice.takagihub.online" or config["origin"] != "origin-invoice.takagihub.online":
        raise RuntimeError("UnexpectedProjectDomainBinding")
    challenge = load(PRIVATE / "turnstile-widget.json")
    if not config.get("turnstile_required") or not challenge or challenge.get("domains") != [config["public"]] or not challenge.get("secret"):
        raise RuntimeError("TurnstileConfigurationMissingOrWrongHost")
    print("Current frontend and Worker source fingerprints match verified deployments.")


if __name__ == "__main__":
    main()
