"""批次创建端与提取执行端必须使用相同可信发布与向量配置。"""

from pathlib import Path

import pytest
import yaml


class ComposeLoader(yaml.SafeLoader):
    pass


ComposeLoader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node))
ROOT = Path(__file__).parents[1]
SERVICES = yaml.load(
    (ROOT / "compose.local-oidc.yml").read_text(encoding="utf-8"), Loader=ComposeLoader
)["services"]
BASE = yaml.load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"), Loader=ComposeLoader)[
    "services"
]


@pytest.mark.parametrize(
    "key",
    [
        "MEMORY_PATTERN_MODE",
        "MEMORY_PATTERN_VALIDATION_TENANTS",
        "MEMORY_PATTERN_RELEASE_OBJECTS",
        "MEMORY_PATTERN_ISOLATED_BINDINGS",
        "MEMORY_ACCURACY_VALIDATION_BINDINGS",
        "EMBEDDING_PROVIDER",
        "RERANKING_PROVIDER",
        "MILVUS_DENSE_DIMENSION",
        "MILVUS_URI",
        "OCR_BASE_URL",
        "MEMORY_GOLD_BUCKET",
    ],
)
def test_batch_creator_shares_publication_contract_with_extraction_and_api(key):
    name = "INVOICE_INTELLIGENCE_" + key
    values = [
        {**BASE[role].get("environment", {}), **SERVICES[role]["environment"]}[name]
        for role in (
            "api",
            "extraction-worker",
            "invoice-segmentation-worker",
        )
    ]
    assert values[0] == values[1] == values[2]


def test_batch_dispatch_dependencies_are_ready_before_startup():
    dependencies = SERVICES["invoice-segmentation-worker"]["depends_on"]
    for service in ("local-bge-embedding", "local-bge-rerank"):
        assert dependencies[service]["condition"] == "service_healthy"
