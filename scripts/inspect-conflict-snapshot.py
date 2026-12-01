"""只读比较列表与提交核验快照；只输出校验差异路径。"""

import asyncio
import json
from dataclasses import asdict

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.admission import MemoryConflictStatus


def differences(left, right, path=""):
    if type(left) is not type(right):
        return [path]
    if isinstance(left, dict):
        return [
            item
            for key in left.keys() | right.keys()
            for item in differences(left.get(key), right.get(key), f"{path}/{key}")
        ]
    if isinstance(left, (tuple, list)):
        if len(left) != len(right):
            return [path]
        return [
            item
            for index, (a, b) in enumerate(zip(left, right))
            for item in differences(a, b, f"{path}/{index}")
        ]
    return [] if left == right else [path]


async def main():
    container = build_container(get_settings())
    service = container.memory_governance_service
    tenant = "demo-tenant"
    conflict_id = "311b6964cbc8ae480bf88b42b10026c0d8c058ad18596c20c781d940548c392e"
    try:
        rows = await service._conflicts.list_for_governance(
            tenant,
            (MemoryConflictStatus.OPEN,),
            alias_conflicts_only=True,
            limit=20,
            after_conflict_id=None,
        )
        listed = next(row for row in rows if row.conflict_id == conflict_id)
        first = (await service._conflict_evidence_summaries(tenant, (listed,)))[0]
        loaded = await service._conflicts.get(tenant, conflict_id)
        second = (await service._conflict_evidence_summaries(tenant, (loaded,)))[0]
        third = (await service._conflict_evidence_summaries(tenant, (loaded,)))[0]
        print(
            json.dumps(
                {
                    "conflict_differences": differences(asdict(listed), asdict(loaded)),
                    "summary_differences": differences(asdict(first), asdict(second)),
                    "repeated_summary_differences": differences(asdict(second), asdict(third)),
                    "checksums": [
                        first.snapshot_checksum,
                        second.snapshot_checksum,
                        third.snapshot_checksum,
                    ],
                }
            )
        )
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    asyncio.run(main())
