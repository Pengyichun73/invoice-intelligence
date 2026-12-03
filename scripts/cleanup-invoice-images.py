"""预览或删除已核实的发票历史镜像；不删除容器、卷、构建缓存或其他项目。"""

import argparse
import json
import subprocess
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = "invoice-intelligence-api:latest"
BASE = "invoice-intelligence-application-base:local"
ROLLBACK = "invoice-intelligence-api:rollback"
LEGACY_REPOSITORIES = {
    "invoice-intelligence-" + name
    for name in (
        "migration", "index-rebuild", "extraction-worker", "invoice-segmentation-worker",
        "memory-admission", "conflict-reevaluation", "transaction-analysis-worker",
        "storage-lifecycle-worker", "evaluation-worker", "ranking-final",
        "paired-20261017", "pre-paired-20261017",
    )
} | {
    "invoice-" + name + "-" + role + "-base"
    for name in ("recovery", "preview", "timeout", "validation")
    for role in ("api", "worker")
}
MODEL_REPOSITORIES = {
    "invoice-intelligence-local-bge-embedding", "invoice-intelligence-local-bge-rerank"
}


def docker(*args):
    result = subprocess.run(
        ["docker", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120
    )
    if result.returncode:
        # 不转存可能包含配置或凭据的Docker原始错误输出。
        raise RuntimeError("DockerOperationFailed:" + args[0])
    return result.stdout.strip()


def inventory():
    images = []
    identities = sorted(set(docker("image", "ls", "-aq", "--no-trunc").splitlines()))
    for item in json.loads(docker("image", "inspect", *identities)) if identities else []:
        images.append({key: item[key] for key in ("Id", "RepoTags", "RepoDigests", "Size")})
    containers = []
    identities = docker("ps", "-aq", "--no-trunc").splitlines()
    for item in json.loads(docker("container", "inspect", *identities)) if identities else []:
        containers.append({
            "id": item["Id"], "name": item["Name"], "image": item["Image"],
            "status": item["State"]["Status"],
            "health": item["State"].get("Health", {}).get("Status"),
        })
    return images, containers


def candidates(images, containers, remove_local_models=False):
    used = {row["image"] for row in containers}
    allowed = LEGACY_REPOSITORIES | (MODEL_REPOSITORIES if remove_local_models else set())
    return [
        row for row in images
        if row["Id"] not in used and row["RepoTags"]
        and all(tag.rsplit(":", 1)[0] in allowed for tag in row["RepoTags"])
        and all(value.split("@", 1)[0] in allowed for value in row["RepoDigests"])
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="执行非强制删除；省略时只预览")
    parser.add_argument(
        "--remove-local-models", action="store_true", help="同时删除未启用的BGE镜像"
    )
    args = parser.parse_args()
    images, containers = inventory()
    for tag in (API, BASE):
        if not any(tag in (row["RepoTags"] or []) for row in images):
            raise RuntimeError("RequiredImageMissing:" + tag)
    api = json.loads(docker("container", "inspect", "invoice-intelligence-api-1"))[0]
    current = next(row for row in images if API in (row["RepoTags"] or []))
    if api["Image"] != current["Id"] or not api["State"]["Running"]:
        raise RuntimeError("RunningApiMustMatchLatestImage")
    if args.remove_local_models:
        # 只检查已有配置，不发出模型请求；本地模式仍启用时拒绝删除其运行依赖。
        for row in containers:
            if row["name"].startswith("/invoice-intelligence-") and row["status"] == "running":
                item = json.loads(docker("container", "inspect", row["id"]))[0]
                env = dict(value.split("=", 1) for value in item["Config"]["Env"] if "=" in value)
                if any(env.get("INVOICE_INTELLIGENCE_" + key) == "local" for key in (
                    "EMBEDDING_PROVIDER", "RERANKING_PROVIDER"
                )):
                    raise RuntimeError("LocalModelProviderStillEnabled")
    plan = candidates(images, containers, args.remove_local_models)
    folder = ROOT / "artifacts/image-maintenance" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True, exist_ok=False)
    report = {
        "apply": args.apply, "before": images, "containers_before": containers,
        "system_df_before": docker("system", "df"), "plan": plan, "removed": [],
        "passed": False,
    }

    def save():
        (folder / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    save()
    print(
        json.dumps({"report": str(folder / "report.json"), "plan": plan}, ensure_ascii=False),
        flush=True,
    )
    if not args.apply:
        return
    try:
        if not any(ROLLBACK in (row["RepoTags"] or []) for row in images):
            docker("image", "tag", current["Id"], ROLLBACK)
        for row in plan:
            fresh_images, fresh_containers = inventory()
            fresh = next((item for item in candidates(
                fresh_images, fresh_containers, args.remove_local_models
            ) if item["Id"] == row["Id"]), None)
            if fresh is None or set(fresh["RepoTags"]) != set(row["RepoTags"]):
                raise RuntimeError("ImageReferencesChanged")
            # 按核对过的标签删除，不使用force；Docker保留并发出现的容器引用及其他标签。
            for tag in row["RepoTags"]:
                resolved = json.loads(docker("image", "inspect", tag))[0]["Id"]
                if resolved != row["Id"]:
                    raise RuntimeError("ImageTagChanged")
                docker("image", "rm", tag)
                report["removed"].append({"tag": tag, "image": row["Id"]})
                save()
        report["after"], report["containers_after"] = inventory()
        report["system_df_after"] = docker("system", "df")
        report["containers_unchanged"] = sorted(containers, key=lambda r: r["id"]) == sorted(
            report["containers_after"], key=lambda r: r["id"]
        )
        retained = {row["Id"] for row in report["after"]}
        report["deleted_image_ids"] = [row["Id"] for row in plan if row["Id"] not in retained]
        report["passed"] = report["containers_unchanged"] and len(
            report["deleted_image_ids"]
        ) == len(plan)
    finally:
        save()
    print(json.dumps({"passed": report["passed"], "removed_tags": len(report["removed"]),
                      "deleted_images": len(report["deleted_image_ids"])}), flush=True)
    if not report["passed"]:
        raise RuntimeError("CleanupPostcheckFailed")


if __name__ == "__main__":
    main()
