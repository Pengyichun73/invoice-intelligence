"""启动前只读核对源版本，避免用旧部署检查点开放新源码。"""

import hashlib
import json
from pathlib import Path

from managed import PRIVATE, ROOT, load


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
    directory = Path(__file__).resolve().parent
    files = {name: (directory / name).read_text(encoding="utf-8") for name in ("worker.mjs", "access.mjs", "routes.mjs", "api-routes.mjs")}
    fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    if fingerprint != worker["fingerprint"] or frontend["fingerprint"] != worker["frontend_fingerprint"]:
        raise RuntimeError("WorkerSourceChangedPublishBeforePublicStartup")
    if config["publicOrigin"] != "https://invoice.takagihub.online" or config["origin"] != "origin-invoice.takagihub.online":
        raise RuntimeError("UnexpectedProjectDomainBinding")
    print("Current frontend and Worker source fingerprints match verified deployments.")


if __name__ == "__main__":
    main()
