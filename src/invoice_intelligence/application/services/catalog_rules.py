"""目录规则身份不包含副本 ID；审批来源仍由合并记录独立保存。"""

import json

from invoice_intelligence.domain.field_semantics import FieldAlias


def alias_signature(alias: FieldAlias) -> str:
    return json.dumps(
        (
            alias.document_type,
            alias.canonical_field_path,
            alias.normalized_alias,
            alias.is_negative,
            sorted(
                [
                    (a.normalized_text, a.relation.value, a.max_distance, a.is_negative)
                    for a in alias.context_anchors
                ],
                key=repr,
            ),
        ),
        ensure_ascii=False,
        sort_keys=True,
    )
