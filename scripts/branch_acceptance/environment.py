"""隔离资源生成；不加载开发环境配置和凭据。"""

import json
import re
import secrets
from pathlib import Path

IMAGES = {
    "postgres": "pgvector/pgvector:pg16",
    "postgres-checkpoint": "postgres:16-alpine",
    "postgres-auth": "postgres:16-alpine",
    "keycloak": "quay.io/keycloak/keycloak:26.4.7",
    "etcd": "quay.io/coreos/etcd:v3.5.25",
    "object-storage": "minio/minio:RELEASE.2025-04-22T22-12-26Z",
    "milvus": "milvusdb/milvus:v3.0.0",
}
WORKERS = {
    "extraction-worker": "extraction",
    "invoice-segmentation-worker": "invoice_segmentation",
    "memory-admission": "memory_admission",
    "conflict-reevaluation": "conflict_reevaluation",
    "transaction-analysis-worker": "transaction_analysis",
    "evaluation-worker": "evaluation",
    "storage-lifecycle-worker": "storage_lifecycle",
    "training-worker": "training",
}


def validate_project(project):
    if not re.fullmatch(r"branch-acceptance-[a-z0-9][a-z0-9-]{0,60}", project):
        raise ValueError("Only dedicated branch acceptance projects are allowed")
    return project


def validate_folder(folder, root):
    folder, root = Path(folder).resolve(), Path(root).resolve()
    if folder == root or not folder.is_relative_to(root):
        raise ValueError("Artifact folder must be inside the dedicated root")
    return folder


def new_restore_folder(folder):
    folder = Path(folder)
    if folder.exists():
        raise ValueError("Restore destination already exists")
    folder.mkdir(parents=True)
    return folder


def realm_config(project, ports, accounts):
    mappings = [
        {
            "name": name,
            "protocol": "openid-connect",
            "protocolMapper": "oidc-usermodel-attribute-mapper",
            "config": {
                "user.attribute": name,
                "claim.name": name,
                "jsonType.label": "String",
                "access.token.claim": "true",
                "id.token.claim": "true",
            },
        }
        for name in ("tenant_id", "reviewer_id")
    ]
    mappings.append(
        {
            "name": "api-audience",
            "protocol": "openid-connect",
            "protocolMapper": "oidc-audience-mapper",
            "config": {
                "included.custom.audience": "invoice-intelligence-api",
                "access.token.claim": "true",
            },
        }
    )
    roles = sorted({r for a in accounts.values() for r in a["roles"]})
    return {
        "realm": project,
        "enabled": True,
        "sslRequired": "none",
        "registrationAllowed": False,
        "roles": {"realm": [{"name": r} for r in roles]},
        "clients": [
            {
                "clientId": "branch-console",
                "publicClient": True,
                "directAccessGrantsEnabled": True,
                "standardFlowEnabled": True,
                "redirectUris": [f"http://127.0.0.1:{ports.get('frontend', ports['api'])}/"],
                "webOrigins": ["+"],
                "protocolMappers": mappings,
            }
        ],
        "users": [
            {
                "username": name,
                "enabled": True,
                "emailVerified": True,
                "firstName": "Synthetic",
                "lastName": "Acceptance",
                "email": name + "@example.invalid",
                "requiredActions": [],
                "attributes": {"tenant_id": [a["tenant"]], "reviewer_id": [name]},
                "credentials": [{"type": "password", "value": a["password"], "temporary": False}],
                "realmRoles": a["roles"],
            }
            for name, a in accounts.items()
        ],
    }


def create_secrets():
    return {
        name: secrets.token_urlsafe(32) for name in ("business", "checkpoint", "auth", "storage")
    }


def create_accounts():
    return {
        name: {"tenant": tenant, "roles": roles, "password": secrets.token_urlsafe(24)}
        for name, tenant, roles in (
            ("a-admin", "synthetic-a", ["invoice-admin"]),
            ("b-admin", "synthetic-b", ["invoice-admin"]),
            ("a-reader", "synthetic-a", ["invoice-reader"]),
            ("a-reviewer", "synthetic-a", ["invoice-reviewer", "invoice-extractor"]),
            ("a-reviewer2", "synthetic-a", ["invoice-reviewer"]),
            ("a-governor", "synthetic-a", ["memory-governor", "index-operator"]),
            ("a-evaluator", "synthetic-a", ["evaluator"]),
            ("a-adjudicator", "synthetic-a", ["evaluator"]),
            ("legacy-operator", "tenant-a", ["invoice-admin"]),
        )
    }


def compose_config(project, folder, image, ports, credentials):
    validate_project(project)
    folder = Path(folder).resolve().as_posix()
    env = {
        "INVOICE_INTELLIGENCE_ENVIRONMENT": "development",
        "INVOICE_INTELLIGENCE_AUTH_MODE": "oidc",
        "INVOICE_INTELLIGENCE_OIDC_ISSUER": f"http://127.0.0.1:{ports['auth']}/realms/{project}",
        "INVOICE_INTELLIGENCE_OIDC_JWKS_URL": f"http://keycloak:8080/realms/{project}/protocol/openid-connect/certs",
        "INVOICE_INTELLIGENCE_OIDC_AUDIENCE": "invoice-intelligence-api",
        "INVOICE_INTELLIGENCE_OIDC_CLIENT_ID": "branch-console",
        "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL": f"postgresql+psycopg://branch:{credentials['business']}@postgres:5432/branch_acceptance",
        "INVOICE_INTELLIGENCE_CHECKPOINT_BACKEND": "postgres",
        "INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN": f"postgresql://branch:{credentials['checkpoint']}@postgres-checkpoint:5432/branch_checkpoint",
        "INVOICE_INTELLIGENCE_FILE_STORAGE_BACKEND": "s3",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL": "http://object-storage:9000",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ACCESS_KEY": "branchonly",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_SECRET_KEY": credentials["storage"],
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_TENANT_HMAC_KEY": credentials["storage"],
        "INVOICE_INTELLIGENCE_EXAMPLE_RETRIEVAL_FEATURE_FINGERPRINT_SALT": credentials["storage"],
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_BINDING_ENABLED": "true",
        "INVOICE_INTELLIGENCE_MEMORY_GOLD_BUCKET": "branch-gold",
        "INVOICE_INTELLIGENCE_MILVUS_ENABLED": "true",
        "INVOICE_INTELLIGENCE_MILVUS_URI": "http://milvus:19530",
        "INVOICE_INTELLIGENCE_MILVUS_DENSE_DIMENSION": "1024",
        "INVOICE_INTELLIGENCE_MILVUS_COLLECTION_PREFIX": "branch_examples",
        "INVOICE_INTELLIGENCE_MILVUS_ALIAS": "branch_examples_current",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_ENABLED": "true",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_COLLECTION_PREFIX": "branch_fields",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_ALIAS": "branch_fields_current",
        "INVOICE_INTELLIGENCE_VISION_PROVIDER": "qwen",
        "INVOICE_INTELLIGENCE_QWEN_CHAT_PROTOCOL": "qwen",
        "INVOICE_INTELLIGENCE_QWEN_COMPATIBLE_BASE_URL": "https://stub:8071/v1",
        "INVOICE_INTELLIGENCE_QWEN_API_KEY": "synthetic-isolated-not-a-provider-key",
        "INVOICE_INTELLIGENCE_QWEN_VISION_MODEL": "synthetic-vision",
        "INVOICE_INTELLIGENCE_QWEN_MAX_RETRIES": "1",
        "INVOICE_INTELLIGENCE_QWEN_VISION_SCHEMA_MAX_RETRIES": "1",
        "INVOICE_INTELLIGENCE_QWEN_TIMEOUT_SECONDS": "2",
        "INVOICE_INTELLIGENCE_QWEN_ALLOW_UNREDACTED_VISION_IMAGES": "true",
        "INVOICE_INTELLIGENCE_OPENAI_API_KEY": "synthetic-isolated-not-a-provider-key",
        "INVOICE_INTELLIGENCE_OPENAI_MODEL": "synthetic-vision",
        "INVOICE_INTELLIGENCE_OPENAI_TIMEOUT_SECONDS": "3",
        "INVOICE_INTELLIGENCE_OPENAI_MAX_RETRIES": "1",
        "INVOICE_INTELLIGENCE_OPENAI_VISION_SCHEMA_MAX_RETRIES": "1",
        "OPENAI_BASE_URL": "http://stub:8070/v1",
        "INVOICE_INTELLIGENCE_EMBEDDING_PROVIDER": "local",
        "INVOICE_INTELLIGENCE_LOCAL_EMBEDDING_BASE_URL": "http://stub:8070",
        "INVOICE_INTELLIGENCE_RERANKING_PROVIDER": "local",
        "INVOICE_INTELLIGENCE_LOCAL_RERANK_BASE_URL": "http://stub:8070",
        "INVOICE_INTELLIGENCE_QUERY_REWRITE_PROVIDER": "disabled",
        "INVOICE_INTELLIGENCE_OCR_ENABLED": "true",
        "INVOICE_INTELLIGENCE_OCR_BASE_URL": "http://stub:8070",
        "INVOICE_INTELLIGENCE_EXTRACTION_ASYNC_ENABLED": "true",
        "INVOICE_INTELLIGENCE_MEMORY_PATTERN_MODE": "apply",
        "INVOICE_INTELLIGENCE_LOG_FILE_ENABLED": "false",
        "INVOICE_INTELLIGENCE_EVALUATION_WORKER_ID": "branch-evaluation",
        "INVOICE_INTELLIGENCE_TRAINING_PROVIDER": "mlflow_compatible",
        "INVOICE_INTELLIGENCE_TRAINING_REMOTE_BASE_URL": "https://stub:8071",
        "INVOICE_INTELLIGENCE_TRAINING_REMOTE_BEARER_TOKEN": "synthetic-isolated-training",
        "INVOICE_INTELLIGENCE_TRAINING_WORKER_POLL_INTERVAL_SECONDS": "1",
        "INVOICE_INTELLIGENCE_TRAINING_ARTIFACT_ALLOWED_HTTPS_HOSTS": '["stub"]',
        "SSL_CERT_FILE": "/acceptance/stub-ca.pem",
        "INVOICE_INTELLIGENCE_MEMORY_ADMISSION_WORKER_TENANT_IDS": '["synthetic-a","synthetic-b"]',
        "INVOICE_INTELLIGENCE_MEMORY_ADMISSION_WORKER_POLL_INTERVAL_SECONDS": "1",
    }
    volumes = {key: {} for key in ("business", "checkpoint", "auth", "objects", "etcd", "milvus")}
    services = {}
    for name, database in (
        ("postgres", "branch_acceptance"),
        ("postgres-checkpoint", "branch_checkpoint"),
        ("postgres-auth", "branch_auth"),
    ):
        secret_name = {
            "postgres": "business",
            "postgres-checkpoint": "checkpoint",
            "postgres-auth": "auth",
        }[name]
        services[name] = {
            "image": IMAGES[name],
            "environment": {
                "POSTGRES_USER": "branch",
                "POSTGRES_PASSWORD": credentials[secret_name],
                "POSTGRES_DB": database,
            },
            "volumes": [f"{secret_name}:/var/lib/postgresql/data"],
            "healthcheck": {
                "test": ["CMD-SHELL", f"pg_isready -U branch -d {database}"],
                "interval": "3s",
                "timeout": "3s",
                "retries": 40,
            },
            "mem_limit": "768m" if name == "postgres" else "256m",
        }
    services["keycloak"] = {
        "image": IMAGES["keycloak"],
        "command": ["start-dev", "--import-realm"],
        "environment": {
            "KC_DB": "postgres",
            "KC_DB_URL": "jdbc:postgresql://postgres-auth:5432/branch_auth",
            "KC_DB_USERNAME": "branch",
            "KC_DB_PASSWORD": credentials["auth"],
            "KC_HOSTNAME": f"http://127.0.0.1:{ports['auth']}",
            "KC_HTTP_ENABLED": "true",
            "KC_HEALTH_ENABLED": "true",
        },
        "volumes": [f"{folder}/realm.json:/opt/keycloak/data/import/realm.json:ro"],
        "ports": [f"127.0.0.1:{ports['auth']}:8080"],
        "mem_limit": "768m",
        "depends_on": {"postgres-auth": {"condition": "service_healthy"}},
    }
    services["etcd"] = {
        "image": IMAGES["etcd"],
        "command": [
            "etcd",
            "--advertise-client-urls=http://etcd:2379",
            "--listen-client-urls=http://0.0.0.0:2379",
            "--data-dir=/etcd",
        ],
        "volumes": ["etcd:/etcd"],
        "mem_limit": "256m",
    }
    services["object-storage"] = {
        "image": IMAGES["object-storage"],
        "command": ["minio", "server", "/data"],
        "environment": {
            "MINIO_ROOT_USER": "branchonly",
            "MINIO_ROOT_PASSWORD": credentials["storage"],
        },
        "volumes": ["objects:/data"],
        "mem_limit": "512m",
    }
    services["milvus"] = {
        "image": IMAGES["milvus"],
        "command": ["milvus", "run", "standalone"],
        "environment": {
            "ETCD_ENDPOINTS": "etcd:2379",
            "MINIO_ADDRESS": "object-storage:9000",
            "MINIO_ACCESS_KEY_ID": "branchonly",
            "MINIO_SECRET_ACCESS_KEY": credentials["storage"],
        },
        "volumes": ["milvus:/var/lib/milvus"],
        "mem_limit": "2g",
        "healthcheck": {
            "test": ["CMD", "curl", "-f", "http://127.0.0.1:9091/healthz"],
            "interval": "5s",
            "timeout": "3s",
            "retries": 50,
        },
    }
    common = {
        "image": image,
        "pull_policy": "never",
        "environment": env,
        "volumes": [f"{folder}/tools:/acceptance:ro", f"{folder}/evidence:/evidence"],
        "working_dir": "/app",
        "restart": "unless-stopped",
    }
    services["stub"] = {
        **common,
        "command": ["python", "/acceptance/stub.py"],
        "ports": [f"127.0.0.1:{ports['stub']}:8070"],
        "mem_limit": "256m",
    }
    services["migration"] = {
        **common,
        "command": ["alembic", "upgrade", "head"],
        "mem_limit": "512m",
    }
    services["api"] = {
        **common,
        "command": [
            "uvicorn",
            "invoice_intelligence.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
        ],
        "ports": [f"127.0.0.1:{ports['api']}:8000"],
        "mem_limit": "768m",
    }
    for name, module in WORKERS.items():
        services[name] = {
            **common,
            "command": ["python", "-m", f"invoice_intelligence.workers.{module}"],
            "mem_limit": "384m",
        }
    for name in ("api", "keycloak", "stub"):
        services[name].pop("ports", None)
    services["gateway"] = {
        **common,
        "command": ["python", "/acceptance/gateway.py"],
        "environment": {},
        "networks": ["default", "edge"],
        "ports": [
            f"127.0.0.1:{ports['api']}:8000",
            f"127.0.0.1:{ports['auth']}:8080",
            f"127.0.0.1:{ports['stub']}:8070",
        ],
        "mem_limit": "128m",
    }
    if "db" in ports:
        services["gateway"]["ports"].append(f"127.0.0.1:{ports['db']}:15432")
    return {
        "name": project,
        "services": services,
        "volumes": volumes,
        "networks": {"default": {"internal": True}, "edge": {}},
    }


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
