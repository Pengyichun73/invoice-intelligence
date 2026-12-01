"""当前 OCR 的局部结构证据，不使用历史坐标或业务值推断角色。"""

import math
import re
import unicodedata
from dataclasses import dataclass
from hashlib import sha256

from invoice_intelligence.application.services.field_association_contract import ocr_source_scope
from invoice_intelligence.application.services.label_fragments import classify_label_suffix
from invoice_intelligence.domain.amounts import parse_amount
from invoice_intelligence.domain.extraction import BoundingBox, RawOCRObservation
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.semantic_context import SemanticComponent, SemanticContext


@dataclass(frozen=True, slots=True)
class LocalLayoutPolicy:
    version: str = "local-layout-v4-bounded-columns"
    minimum_rows: int = 2
    alignment_height_ratio: float = 0.5
    peer_height_ratio: float = 6.0
    maximum_observations: int = 512


LOCAL_LAYOUT_POLICY = LocalLayoutPolicy()


def scope(item: RawOCRObservation) -> str:
    return ocr_source_scope(
        page_number=item.page_number, provider_name=item.provider_name,
        provider_version=item.provider_version, model_version=item.model_version,
        source_id=item.source_id, source_reference=item.source_reference,
    )


def reference(item: RawOCRObservation) -> str:
    return sha256(
        f"{scope(item)}:{item.bounding_box}:{item.normalized_text}".encode(),
    ).hexdigest()


def same_row(left: BoundingBox, right: BoundingBox) -> bool:
    height = min(left[3] - left[1], right[3] - right[1])
    return height > 0 and min(left[3], right[3]) - max(left[1], right[1]) >= height * 0.5


def label(item: RawOCRObservation) -> str:
    return compact_field_label(re.split(r"[:：=]", item.observed_text, maxsplit=1)[0])


def structured_label(item: RawOCRObservation) -> str:
    """局部结构标签保留括号限定词，只兼容宽度与排版空白。"""
    text = unicodedata.normalize("NFKC", item.observed_text).casefold()
    return re.sub(r"\s+", "", re.split(r"[:=]", text, maxsplit=1)[0])


def role_title(item: RawOCRObservation) -> str | None:
    text = structured_label(item)
    if re.fullmatch(r"(?:购方|购买方|买方)(?:信息|\(客户\))?", text):
        return "buyer_name"
    if re.fullmatch(r"(?:销货方|销售方|销方|卖方)(?:信息|\(供应商\))?", text):
        return "seller_name"
    return None


def explicit_party_label(item: RawOCRObservation) -> str | None:
    text = structured_label(item)
    if not re.fullmatch(r".+(?:名称|名)", text):
        return None
    head = re.sub(r"(?:名称|名)$", "", text)
    for role, pattern in (
        ("buyer_name", r"(?:购方|购买方|买方|受票方)"),
        ("seller_name", r"(?:销货方|销售方|销方|卖方|开票方)"),
    ):
        if re.fullmatch(pattern, head):
            return role
    return None


def header_kind(item: RawOCRObservation) -> str | None:
    if re.search(r"[:：=]\s*\S", item.observed_text):
        return None
    text = structured_label(item)
    for kind, pattern in (
        ("quantity", r"数量"), ("price", r"单价(?:\(.*\))?"),
        ("amount", r"金额(?:\(.*\))?"), ("tax", r"税额(?:\(.*\))?"),
        ("total", r"价税合计(?:\(.*\))?"),
        ("product", r"(?:商品名称|货物或应税劳务.*|服务名称)"),
        ("specification", r"规格型号"), ("unit", r"单位"), ("sequence", r"序号"),
        ("rate", r"税率"),
    ):
        if re.fullmatch(pattern, text):
            return kind
    return None


@dataclass(frozen=True, slots=True)
class LocalRegion:
    box: BoundingBox
    anchors: tuple[str, ...]
    kind: str
    source_scope: str


@dataclass(frozen=True, slots=True)
class AmountColumn:
    region: LocalRegion
    candidates: tuple[RawOCRObservation, ...]
    summary_rows: int


@dataclass(frozen=True, slots=True)
class TableColumn:
    region: LocalRegion
    candidates: tuple[RawOCRObservation, ...]


@dataclass(frozen=True, slots=True)
class KeyValueRow:
    region: LocalRegion
    candidates: tuple[RawOCRObservation, ...]
    value_header_reference: str | None = None


def amount_rendering_row(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> KeyValueRow | None:
    """同一金额的大小写表达行；限定词与数字独立引用，不作为下方表格列头。"""
    if (anchor.bounding_box is None
            or not re.fullmatch(r"价税合计\(大写\)", structured_label(anchor))
            or len(observations) > 512):
        return None
    row = tuple(o for o in observations if o.bounding_box and scope(o) == scope(anchor)
                and same_row(anchor.bounding_box, o.bounding_box))
    markers = tuple(o for o in row if o.bounding_box
                    and structured_label(o) in {"(小写)", "小写"}
                    and o.bounding_box[0] >= anchor.bounding_box[2])
    if not markers:
        return None
    values: tuple[RawOCRObservation, ...] = ()
    before: tuple[RawOCRObservation, ...] = ()
    if len(markers) == 1 and sum(
        bool(re.fullmatch(r"价税合计(?:\(.*\))?", structured_label(o))) for o in row
    ) == 1:
        marker = markers[0]
        assert marker.bounding_box is not None
        before = tuple(o for o in row if o.bounding_box
                       and anchor.bounding_box[2] <= o.bounding_box[0]
                       and o.bounding_box[2] <= marker.bounding_box[0]
                       and parse_amount(o.observed_text) is not None
                       and re.search(r"[元圆圓整壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]",
                                     o.observed_text))
        parts = re.split(r"[:：=]", anchor.observed_text, maxsplit=1)
        inline_amount = parse_amount(parts[1]) if len(parts) == 2 else None
        if ((len(before) == 1 and inline_amount is None)
                or (inline_amount is not None and not before)):
            values = tuple(o for o in row if o.bounding_box
                and o.bounding_box[0] >= marker.bounding_box[2]
                and parse_amount(o.observed_text) is not None
                and not re.search(r"[\u4e00-\u9fff]", o.observed_text))
            uppercase_amount = inline_amount if inline_amount is not None else parse_amount(
                before[0].observed_text,
            )
            if len(values) == 1 and parse_amount(values[0].observed_text) != uppercase_amount:
                values = ()
    members = (anchor, *markers, *values)
    boxes = tuple(o.bounding_box for o in members if o.bounding_box)
    return KeyValueRow(LocalRegion(
        (min(b[0] for b in boxes), min(b[1] for b in boxes),
         max(b[2] for b in boxes), max(b[3] for b in boxes)),
        tuple(reference(o) for o in (anchor, *before, *markers)),
        "amount_rendering_row", scope(anchor),
    ), values, reference(markers[0]) if len(markers) == 1 else None)


def label_value_table_row(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> KeyValueRow | None:
    """明确标签/值列与至少两行对齐支持纵向键值表，不猜测未知列角色。"""
    if anchor.bounding_box is None:
        return None
    current = tuple(o for o in observations if o.bounding_box and scope(o) == scope(anchor))
    if len(current) > 512:
        return None
    key_names = {"字段描述", "字段名称", "项目", "项目名称", "指标", "指标名称",
                 "参数", "参数名称", "属性", "属性名称"}
    value_names = {"值", "数值", "取值", "数据", "内容", "样例", "示例", "样例值", "示例值"}
    matches: list[KeyValueRow] = []
    for key in current:
        if structured_label(key) not in key_names or key.bounding_box is None:
            continue
        heads = tuple(sorted((o for o in current if o.bounding_box
            and same_row(key.bounding_box, o.bounding_box)),
            key=lambda o: o.bounding_box[0] if o.bounding_box else 0))
        values = tuple(o for o in heads if structured_label(o) in value_names)
        if len(values) != 1 or sum(structured_label(o) in key_names for o in heads) != 1:
            continue
        boxes = tuple(o.bounding_box for o in heads if o.bounding_box)
        if any(a[2] >= b[0] for a, b in zip(boxes, boxes[1:])):
            continue
        value_head = values[0]
        key_index, value_index = heads.index(key), heads.index(value_head)
        if value_index <= key_index:
            continue
        height = max(b[3] - b[1] for b in boxes)
        edges = tuple(b[0] - height * 0.5 for b in boxes) + (float("inf"),)
        top = max(b[3] for b in boxes)
        boundary = min((o.bounding_box[1] for o in current if o.bounding_box
            and o.bounding_box[1] > top and (role_title(o) or (
                structured_label(o) in key_names | value_names and any(
                    peer is not o and peer.bounding_box
                    and same_row(o.bounding_box, peer.bounding_box)
                    and structured_label(peer) in key_names | value_names for peer in current
                )))), default=float("inf"))

        def in_column(item: RawOCRObservation, index: int) -> bool:
            b = item.bounding_box
            return bool(b and top <= b[1] < boundary
                        and edges[index] <= b[0] and b[2] <= edges[index + 1])

        if not in_column(anchor, key_index):
            continue
        rows = tuple(o for o in current if in_column(o, key_index))
        value_rows = tuple(o for o in current if in_column(o, value_index))
        supported = tuple(o for o in rows if o.bounding_box and any(
            v.bounding_box and same_row(o.bounding_box, v.bounding_box) for v in value_rows
        ))
        if anchor not in supported or not any(o.bounding_box
            and not same_row(anchor.bounding_box, o.bounding_box) for o in supported):
            continue
        candidates = tuple(o for o in value_rows if o.bounding_box
                           and same_row(anchor.bounding_box, o.bounding_box))
        member_boxes = (anchor.bounding_box, *(o.bounding_box for o in candidates
                                              if o.bounding_box), *boxes)
        matches.append(KeyValueRow(LocalRegion(
            (min(b[0] for b in member_boxes), min(b[1] for b in member_boxes),
             max(b[2] for b in member_boxes), max(b[3] for b in member_boxes)),
            tuple(reference(o) for o in (*heads, anchor)), "label_value_table_row", scope(anchor),
        ), candidates, reference(value_head)))
    return matches[0] if len(matches) == 1 else None


def _unverified_label_value_table_row(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> KeyValueRow | None:
    """已识别列角色但结构不足时阻断最近框回退，不确认任何值。"""
    if anchor.bounding_box is None:
        return None
    current = tuple(o for o in observations if o.bounding_box and scope(o) == scope(anchor))
    if len(current) > 512:
        return None
    key_names = {"字段描述", "字段名称", "项目", "项目名称", "指标", "指标名称",
                 "参数", "参数名称", "属性", "属性名称"}
    value_names = {"值", "数值", "取值", "数据", "内容", "样例", "示例", "样例值", "示例值"}
    for key in current:
        if key.bounding_box is None or structured_label(key) not in key_names:
            continue
        heads = tuple(o for o in current if o.bounding_box
                      and same_row(key.bounding_box, o.bounding_box))
        if not any(structured_label(o) in value_names for o in heads):
            continue
        top = max(o.bounding_box[3] for o in heads if o.bounding_box)
        height = key.bounding_box[3] - key.bounding_box[1]
        right = min((o.bounding_box[0] - height * 0.5 for o in heads if o.bounding_box
                     and o.bounding_box[0] > key.bounding_box[0]), default=float("inf"))
        box = anchor.bounding_box
        if not (top <= box[1] and key.bounding_box[0] - height * 0.5 <= box[0]
                and box[2] <= right):
            continue
        if any(o.bounding_box and top < o.bounding_box[1] < box[1]
               and (role_title(o) or structured_label(o) in key_names | value_names)
               for o in current):
            continue
        return KeyValueRow(LocalRegion(
            (key.bounding_box[0], key.bounding_box[1], box[2], box[3]),
            tuple(reference(o) for o in (*heads, anchor)),
            "label_value_table_unverified", scope(anchor),
        ), ())
    return None


def right_value_boundary(label_box: BoundingBox, value_box: BoundingBox) -> bool:
    """仅容忍尺度相关的右侧框边缘噪声；结构与竞争仍由调用方验证。"""
    overlap = label_box[2] - value_box[0]
    return (
        (value_box[0] + value_box[2]) > (label_box[0] + label_box[2])
        and overlap <= min(
            0.25 * min(label_box[3] - label_box[1], value_box[3] - value_box[1]),
            0.10 * min(label_box[2] - label_box[0], value_box[2] - value_box[0]),
        )
    )


def section_title(item: RawOCRObservation) -> bool:
    """章节标题只用于截断布局，不参与字段归属判断。"""
    return role_title(item) is not None or bool(re.fullmatch(
        r"[\u4e00-\u9fff]{2,10}(?:信息|资料)",
        structured_label(item),
    ))


def _row_key(item: RawOCRObservation) -> bool:
    text = unicodedata.normalize("NFKC", item.observed_text).strip()
    text = re.sub(r"\s+", "", text)
    # 限定词属于标签，不因括号或中文排版空格丢失同行结构。
    text = re.sub(r"\([^()]+\)$", "", text)
    return bool(re.search(r"[:：=]\s*$", text) or re.fullmatch(
        r"[\u4e00-\u9fffA-Za-z/]{0,12}(?:名称|日期|时间|编码|代码|方式|类型|号码|单号|编号|号|单位|金额|总额|净额|税额|税金|币种|币别|批号|凭证号|账号|标识|凭证|备注|附言)",
        text,
    ))


def row_column_boundary(
    anchor: RawOCRObservation, current: tuple[RawOCRObservation, ...],
) -> float | None:
    """以多行重复标签列证明分栏，不以单行距离或业务值推断边界。"""
    if anchor.bounding_box is None:
        return None
    box = anchor.bounding_box
    height = max(1.0, box[3] - box[1])
    policy = LOCAL_LAYOUT_POLICY
    labels = tuple(o for o in current if o.bounding_box and scope(o) == scope(anchor)
                   and abs(o.bounding_box[1] - box[1]) <= height * policy.peer_height_ratio
                   and (o is anchor or _row_key(o) or re.fullmatch(
                       r"[\u4e00-\u9fff]{2,12}", o.observed_text.strip()))
                   and not section_title(o))
    own = tuple(o for o in labels if o.bounding_box
                and abs(o.bounding_box[0] - box[0]) <= height * policy.alignment_height_ratio)
    if len({o.bounding_box[1] for o in own if o.bounding_box}) < policy.minimum_rows:
        return None
    starts = []
    for item in labels:
        if item.bounding_box is None or item.bounding_box[0] <= box[2]:
            continue
        column = tuple(o for o in labels if o.bounding_box
                       and abs(o.bounding_box[0] - item.bounding_box[0])
                       <= height * policy.alignment_height_ratio)
        if (not any(_row_key(o) for o in column)
                and all(any(peer.bounding_box and o.bounding_box
                            and same_row(peer.bounding_box, o.bounding_box)
                            for peer in own) for o in column)
                and not any(value.bounding_box and value.bounding_box[0] >= box[2]
                            and value.bounding_box[2] <= item.bounding_box[0]
                            and any(peer.bounding_box and same_row(
                                peer.bounding_box, value.bounding_box) for peer in own)
                            and re.search(r"[\w\u4e00-\u9fff]", value.observed_text)
                            for value in current if value is not anchor)):
            continue
        if len({o.bounding_box[1] for o in column if o.bounding_box}) >= policy.minimum_rows:
            starts.append(min(o.bounding_box[0] for o in column if o.bounding_box))
    return min(starts) if starts else None


def _same_column_section(
    title: RawOCRObservation, left: float, right: float,
) -> bool:
    if title.bounding_box and not math.isfinite(right):
        return section_title(title) and title.bounding_box[0] <= left <= title.bounding_box[2]
    return bool(title.bounding_box and section_title(title)
                and (left <= title.bounding_box[0] < right
                     or title.bounding_box[0] <= left and title.bounding_box[2] >= right))


def _colonless_key_value_row(
    anchor: RawOCRObservation, current: tuple[RawOCRObservation, ...],
) -> KeyValueRow | None:
    if anchor.bounding_box is None or not _row_key(anchor) or section_title(anchor):
        return None
    box = anchor.bounding_box
    height = max(1.0, box[3] - box[1])
    # 表头带内不能把相邻列头当作值；未知布局继续待审。
    if sum(bool(o.bounding_box and same_row(box, o.bounding_box) and header_kind(o))
           for o in current) >= 3:
        return None
    keys = tuple(o for o in current if _row_key(o) and not section_title(o))
    boundary = row_column_boundary(anchor, current)

    def values(key: RawOCRObservation) -> tuple[RawOCRObservation, ...]:
        assert key.bounding_box is not None
        right = min((o.bounding_box[0] for o in keys if o is not key and o.bounding_box
                     and same_row(key.bounding_box, o.bounding_box)
                     and o.bounding_box[0] >= key.bounding_box[2]), default=float("inf"))
        return tuple(o for o in current if o is not key and o not in keys
                     and not section_title(o) and o.bounding_box
                     and o.observed_text.strip() and same_row(key.bounding_box, o.bounding_box)
                     and right_value_boundary(key.bounding_box, o.bounding_box)
                     and o.bounding_box[2] <= min(right, boundary or float("inf")))

    peers = tuple(o for o in keys if o is not anchor and o.bounding_box
                  and not same_row(box, o.bounding_box)
                  and abs(o.bounding_box[0] - box[0]) <= height * 0.5
                  and abs(o.bounding_box[1] - box[1]) <= height * 6
                  and not any(title.bounding_box and _same_column_section(
                                  title, box[0], boundary or float("inf"))
                              and min(box[1], o.bounding_box[1]) < title.bounding_box[1]
                              < max(box[1], o.bounding_box[1]) for title in current))
    column_right = min((key.bounding_box[0] for peer in peers for key in keys
                        if key.bounding_box and peer.bounding_box and key is not peer
                        and same_row(peer.bounding_box, key.bounding_box)
                        and key.bounding_box[0] > box[2]), default=float("inf"))
    candidates = tuple(o for o in values(anchor) if o.bounding_box
                       and o.bounding_box[2] <= column_right)
    witnesses = tuple(peer for peer in peers if any(
        value.bounding_box and candidate.bounding_box
        and abs(value.bounding_box[0] - candidate.bounding_box[0]) <= height * 0.5
        for candidate in candidates for value in values(peer)
    ))
    if not witnesses or not candidates:
        if boundary is not None and peers:
            return KeyValueRow(LocalRegion(
                (box[0], box[1], boundary, box[3]),
                tuple(reference(o) for o in (anchor, *peers))[:24],
                "key_value_rows_unverified", scope(anchor),
            ), ())
        return None
    # 保留整行所有有效框，不能仅以对齐最好的一个消除真实竞争。
    members = (anchor, *witnesses, *candidates)
    boxes = tuple(o.bounding_box for o in members if o.bounding_box)
    return KeyValueRow(LocalRegion(
        (min(b[0] for b in boxes), min(b[1] for b in boxes),
         max(b[2] for b in boxes), max(b[3] for b in boxes)),
        tuple(reference(o) for o in (anchor, *witnesses)),
        "key_value_rows", scope(anchor),
    ), candidates)


def _direct_key_value_row(
    anchor: RawOCRObservation, current: tuple[RawOCRObservation, ...],
) -> KeyValueRow | None:
    """识别有同行唯一值、且有同列键见证的无冒号键值行。"""
    if anchor.bounding_box is None or not _row_key(anchor) or section_title(anchor):
        return None
    if sum(bool(item.bounding_box and same_row(anchor.bounding_box, item.bounding_box)
               and header_kind(item)) for item in current) >= 3:
        return None
    box = anchor.bounding_box
    height = max(1.0, box[3] - box[1])
    keys = tuple(item for item in current if item is not anchor
                 and item.bounding_box is not None and _row_key(item)
                 and not section_title(item)
                 and abs(item.bounding_box[0] - box[0]) <= height)
    peers = tuple(item for item in keys if not same_row(box, item.bounding_box)
                  and abs(item.bounding_box[1] - box[1]) <= 6 * height)
    if not peers:
        return None
    if any(
        item.bounding_box is not None
        and _same_column_section(item, box[0], float("inf"))
        and min(box[1], peer.bounding_box[1]) < item.bounding_box[1]
        < max(box[1], peer.bounding_box[1])
        for item in current
        for peer in peers
        if peer.bounding_box is not None
    ):
        return None
    right_boundary = min(
        (item.bounding_box[0] for item in current
         if item is not anchor and item.bounding_box is not None
         and same_row(box, item.bounding_box)
         and item.bounding_box[0] >= box[2]
         and _row_key(item)),
        default=float("inf"),
    )
    candidates = tuple(item for item in current if item is not anchor
                       and item.bounding_box is not None
                       and same_row(box, item.bounding_box)
                       and item.bounding_box[0] >= box[2]
                       and item.bounding_box[2] <= right_boundary
                       and not _row_key(item)
                       and not section_title(item)
                       and not header_kind(item))
    if len(candidates) != 1:
        return None
    value = candidates[0]
    aligned_peer = any(
        peer.bounding_box is not None
        and any(
            other.bounding_box is not None
            and same_row(peer.bounding_box, other.bounding_box)
            and other.bounding_box[0] >= box[2]
            and not _row_key(other)
            for other in current
        )
        for peer in peers
    )
    if not aligned_peer:
        return None
    boxes = (box, value.bounding_box)
    return KeyValueRow(
        LocalRegion(
            (min(item[0] for item in boxes), min(item[1] for item in boxes),
             max(item[2] for item in boxes), max(item[3] for item in boxes)),
            tuple(reference(item) for item in (anchor, *peers)),
            "key_value_rows", scope(anchor),
        ),
        candidates,
    )


def key_value_row(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> KeyValueRow | None:
    """连续键值行与左右对齐值列共同验证行归属，不依据最近值。"""
    rendering = amount_rendering_row(anchor, observations)
    if rendering is not None:
        return rendering
    table_row = label_value_table_row(anchor, observations)
    if table_row is not None:
        return table_row
    unverified_row = _unverified_label_value_table_row(anchor, observations)
    if unverified_row is not None:
        return unverified_row
    if anchor.bounding_box is None:
        return None
    current = tuple(o for o in observations if o.bounding_box and scope(o) == scope(anchor))
    if len(current) > LOCAL_LAYOUT_POLICY.maximum_observations:
        return None
    direct_row = _direct_key_value_row(anchor, current)
    if direct_row is not None:
        return direct_row
    if (not _row_key(anchor) and re.fullmatch(r"[A-Za-z /.-]+", anchor.observed_text.strip())
            and classify_label_suffix(anchor.observed_text.split()[-1]).kind == "description"):
        box = anchor.bounding_box
        height = max(1.0, box[3] - box[1])
        parents = tuple(o for o in current if o is not anchor and o.bounding_box
                        and _row_key(o) and re.search(r"[\u4e00-\u9fff]", o.observed_text)
                        and abs(o.bounding_box[0] - box[0])
                        <= height * LOCAL_LAYOUT_POLICY.alignment_height_ratio
                        and 0 <= box[1] - o.bounding_box[3]
                        <= height * LOCAL_LAYOUT_POLICY.alignment_height_ratio)
        if len(parents) == 1:
            parent_row = _colonless_key_value_row(parents[0], current)
            if parent_row is not None and parent_row.candidates:
                pbox = parent_row.region.box
                return KeyValueRow(LocalRegion(
                    (min(box[0], pbox[0]), pbox[1], max(box[2], pbox[2]),
                     max(box[3], pbox[3])),
                    (*parent_row.region.anchors, reference(anchor)),
                    "bilingual_key_value_row", scope(anchor),
                ), parent_row.candidates)
    if not re.search(r"[:：=]\s*$", anchor.observed_text):
        return _colonless_key_value_row(anchor, current)
    keys = tuple(o for o in current if re.search(r"[:：=]\s*$", o.observed_text))
    boundary = row_column_boundary(anchor, current)

    def values(key: RawOCRObservation) -> tuple[RawOCRObservation, ...]:
        assert key.bounding_box is not None
        right = min((o.bounding_box[0] for o in keys if o is not key and o.bounding_box
                     and same_row(key.bounding_box, o.bounding_box)
                     and o.bounding_box[0] >= key.bounding_box[2]), default=float("inf"))
        return tuple(o for o in current if o is not key and o not in keys and o.bounding_box
                     and o.observed_text.strip() and same_row(key.bounding_box, o.bounding_box)
                     and right_value_boundary(key.bounding_box, o.bounding_box)
                     and o.bounding_box[2] <= min(right, boundary or float("inf")))

    height = max(1.0, anchor.bounding_box[3] - anchor.bounding_box[1])
    peers = tuple(o for o in keys if o is not anchor and o.bounding_box
                  and not same_row(anchor.bounding_box, o.bounding_box)
                  and abs(o.bounding_box[0] - anchor.bounding_box[0]) <= height
                  and abs(o.bounding_box[1] - anchor.bounding_box[1]) <= 6 * height
                  and not any(other.bounding_box and other is not o and other is not anchor
                              and min(anchor.bounding_box[1], o.bounding_box[1])
                              < other.bounding_box[1]
                              < max(anchor.bounding_box[1], o.bounding_box[1])
                              and (_same_column_section(
                                  other, anchor.bounding_box[0], boundary or float("inf"))
                                  or label(other) in {"合计", "总计"}
                                  and anchor.bounding_box[0] <= other.bounding_box[0]
                                  < (boundary or float("inf")))
                              for other in current))
    candidates = values(anchor)
    witnesses: list[RawOCRObservation] = []
    for candidate in candidates:
        assert candidate.bounding_box is not None
        matching = tuple(peer for peer in peers if any(
            value.bounding_box and (
                abs(value.bounding_box[0] - candidate.bounding_box[0]) <= height * 0.5
                or abs(value.bounding_box[2] - candidate.bounding_box[2]) <= height * 0.5
            ) for value in values(peer)
        ))
        if matching:
            witnesses.extend(matching)
    if not witnesses:
        if boundary is not None and peers:
            box = anchor.bounding_box
            return KeyValueRow(LocalRegion(
                (box[0], box[1], boundary, box[3]),
                tuple(reference(o) for o in (anchor, *peers))[:24],
                "key_value_rows_unverified", scope(anchor),
            ), ())
        return label_value_table_row(anchor, observations)
    # 对齐仅证明行结构，不能删除同栏内未对齐的真实竞争框。
    members = (anchor, *dict.fromkeys(witnesses), *candidates)
    boxes = tuple(o.bounding_box for o in members if o.bounding_box)
    return KeyValueRow(LocalRegion(
        (min(b[0] for b in boxes), min(b[1] for b in boxes),
         max(b[2] for b in boxes), max(b[3] for b in boxes)),
        tuple(reference(o) for o in (anchor, *dict.fromkeys(witnesses))),
        "key_value_rows", scope(anchor),
    ), candidates)


def _continuous_key_value_rows(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> bool:
    if anchor.bounding_box is None or not re.search(r"[:：=]\s*$", anchor.observed_text):
        return False

    def has_right_value(key: RawOCRObservation) -> bool:
        assert key.bounding_box is not None
        box = key.bounding_box
        height = box[3] - box[1]
        next_key = min((o.bounding_box[0] for o in observations if o.bounding_box
                       and o is not key and same_row(box, o.bounding_box)
                       and o.bounding_box[0] >= box[2]
                       and re.search(r"[:：=]\s*$", o.observed_text)), default=float("inf"))
        return any(o.bounding_box and o is not key
                   and same_row(box, o.bounding_box)
                   and right_value_boundary(box, o.bounding_box)
                   and o.bounding_box[2] <= next_key
                   and o.bounding_box[0] - box[2] <= 8 * height
                   and not re.search(r"[:：=]\s*$", o.observed_text)
                   for o in observations)

    box = anchor.bounding_box
    height = box[3] - box[1]
    return has_right_value(anchor) and any(
        o.bounding_box and re.search(r"[:：=]\s*$", o.observed_text)
        and box[3] <= o.bounding_box[1] <= box[3] + 6 * height
        and abs(o.bounding_box[0] - box[0]) <= height
        and has_right_value(o) for o in observations
    )


def table_column(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> TableColumn | None:
    """任意列头的结构候选；多行保持竞争，不凭距离选取第一行。"""
    if anchor.bounding_box is None:
        return None
    if amount_rendering_row(anchor, observations) is not None:
        return None
    current = tuple(o for o in observations if o.bounding_box and scope(o) == scope(anchor))
    if len(current) > 512:
        return None
    if (_continuous_key_value_rows(anchor, current)
            or _colonless_key_value_row(anchor, current) is not None):
        return None
    headers = tuple(sorted((o for o in current if o.bounding_box
        and same_row(anchor.bounding_box, o.bounding_box) and parse_amount(o.observed_text) is None
        and not re.search(r"[:：=]\s*\S", o.observed_text)),
        key=lambda o: o.bounding_box[0] if o.bounding_box else 0))
    if len(headers) < 2 or anchor not in headers:
        return None
    boxes = tuple(o.bounding_box for o in headers if o.bounding_box)
    if any(a[2] > b[0] for a, b in zip(boxes, boxes[1:])):
        return None
    centers = tuple((b[0] + b[2]) / 2 for b in boxes)
    edges = (max(0.0, centers[0] - (centers[1] - centers[0]) / 2),
             *((a + b) / 2 for a, b in zip(centers, centers[1:])),
             centers[-1] + (centers[-1] - centers[-2]) / 2)
    top = max(b[3] for b in boxes)
    height = max(b[3] - b[1] for b in boxes)
    boundary = min((o.bounding_box[1] for o in current if o.bounding_box
        and o.bounding_box[1] > top and (section_title(o)
            or label(o) == label(anchor) and any(
                peer is not o and peer.bounding_box and same_row(o.bounding_box, peer.bounding_box)
                and label(peer) in {label(h) for h in headers if h is not anchor}
                for peer in current))), default=float("inf"))
    rows = tuple(o for o in current if o.bounding_box
        and top <= o.bounding_box[1] < boundary
        and label(o) not in {"合计", "总计", "小计", "本页合计", "累计"}
        and edges[0] <= (o.bounding_box[0] + o.bounding_box[2]) / 2 < edges[-1])
    aligned = tuple(o for o in rows if o.bounding_box and len({
        i for i in range(len(centers)) if any(peer.bounding_box
            and same_row(o.bounding_box, peer.bounding_box)
            and edges[i] <= (peer.bounding_box[0] + peer.bounding_box[2]) / 2 < edges[i + 1]
            for peer in rows)
    }) >= 2)
    if not any(o.bounding_box and o.bounding_box[1] <= top + 6 * height for o in aligned):
        return None
    index = headers.index(anchor)
    candidates = tuple(o for o in aligned if o.bounding_box
        and edges[index] <= (o.bounding_box[0] + o.bounding_box[2]) / 2 < edges[index + 1])
    if not candidates:
        return None
    bottom = max(o.bounding_box[3] for o in aligned if o.bounding_box)
    return TableColumn(LocalRegion(
        (edges[index], anchor.bounding_box[1], edges[index + 1], bottom),
        tuple(reference(o) for o in headers), "table_column", scope(anchor),
    ), candidates)


def compose_semantic_context(
    anchor: RawOCRObservation, value: RawOCRObservation | None,
    observations: tuple[RawOCRObservation, ...], *,
    region: LocalRegion | None = None, region_verified: bool = False,
    parent_labels: tuple[str, ...] = (),
) -> SemanticContext:
    """组合已验证容器和列行关系；不将最近文字自动当作标题。"""
    if anchor.bounding_box is None:
        return SemanticContext(reason_codes=("semantic_context.label_box_missing",))
    current = tuple(o for o in observations if o.bounding_box is not None
                    and scope(o) == scope(anchor))
    if len(current) > 512:
        return SemanticContext(reason_codes=("semantic_context.observation_limit_exceeded",))
    components: list[SemanticComponent] = []
    reasons: set[str] = set()

    def add(item: RawOCRObservation, kind: str, verified: bool,
            parent: str | None = None, *, text: str | None = None,
            span: tuple[int, int] | None = None) -> None:
        assert item.bounding_box is not None
        ref = reference(item) + (f":{span[0]}:{span[1]}" if span else "")
        if ref not in {c.reference_id for c in components}:
            left, top, right, bottom = (max(0, round(n)) for n in item.bounding_box)
            components.append(SemanticComponent(
                ref, text if text is not None else re.split(
                    r"[:：=]", item.observed_text, maxsplit=1,
                )[0].strip(),
                kind, (left, top, max(left + 1, right), max(top + 1, bottom)),
                scope(item), verified, parent, reference(item) if span else None, span,
            ))

    def box(item: RawOCRObservation) -> BoundingBox:
        assert item.bounding_box is not None
        return item.bounding_box

    if region is not None:
        titles = tuple(o for o in current if reference(o) in region.anchors and role_title(o)
                       and (region.kind not in {"buyer_name", "seller_name"}
                            or role_title(o) == region.kind)
                       and region.box[1] <= box(o)[1] < region.box[3])
        for title in titles:
            add(title, "region_title", region_verified)
        if titles and not region_verified:
            reasons.add("semantic_context.region_unverified")
    for item in current:
        if reference(item) in parent_labels and item is not anchor:
            add(item, "label", True)

    if region is not None and region.kind == "label_value_table_row":
        row = label_value_table_row(anchor, current)
        verified = bool(region_verified and row and row.region == region
                        and value is not None and value in row.candidates)
        if row is not None:
            value_header_item = next((o for o in current
                         if reference(o) == row.value_header_reference), None)
            if value_header_item is not None:
                add(value_header_item, "column_header", verified)
                add(anchor, "row_header", verified, reference(value_header_item))
                return SemanticContext(
                    tuple(components), reference(value) if value is not None else None,
                    () if verified else ("semantic_context.row_column_relation_unverified",),
                )

    if region is not None and region.kind == "amount_rendering_row":
        row = amount_rendering_row(anchor, current)
        verified = bool(region_verified and row and row.region == region
                        and len(row.candidates) == 1 and value in row.candidates)
        match = re.fullmatch(r"(.+?)[（(]\s*大\s*写\s*[）)]", anchor.observed_text.strip())
        verified = verified and match is not None
        if match is not None:
            head = match.group(1).rstrip()
            start = anchor.observed_text.index(head)
            add(anchor, "label", verified, text=head, span=(start, start + len(head)))
        else:
            add(anchor, "label", False)
        marker = next((o for o in current
                       if row and reference(o) == row.value_header_reference), None)
        if marker is not None:
            add(marker, "qualifier", verified, components[-1].reference_id if verified else None)
        return SemanticContext(tuple(components), reference(value) if value else None,
            () if verified else ("semantic_context.amount_rendering_unverified",))

    # 不依赖字段词表：锚点所在行的纯标签形成候选列头，跨列数据行验证结构。
    headers = tuple(sorted((o for o in current if o.bounding_box is not None
        and same_row(anchor.bounding_box, o.bounding_box)
        and parse_amount(o.observed_text) is None
        and not re.search(r"[:：=]\s*\S", o.observed_text)
        and o.observed_text.strip()), key=lambda o: o.bounding_box[0] if o.bounding_box else 0))
    table = False
    selected_column = -1
    grid = table_column(anchor, current)
    if len(headers) >= 2 and anchor in headers and value is not None and value.bounding_box:
        centers = tuple((o.bounding_box[0] + o.bounding_box[2]) / 2
                        for o in headers if o.bounding_box)
        height = max(o.bounding_box[3] - o.bounding_box[1] for o in headers if o.bounding_box)
        top = max(o.bounding_box[3] for o in headers if o.bounding_box)
        if all(b > a for a, b in zip(centers, centers[1:])):
            edges = (centers[0] - (centers[1] - centers[0]) / 2,
                     *((a + b) / 2 for a, b in zip(centers, centers[1:])),
                     centers[-1] + (centers[-1] - centers[-2]) / 2)
            selected_column = headers.index(anchor)
            rows = tuple(o for o in current if o.bounding_box and top <= o.bounding_box[1]
                         and label(o) not in {"合计", "总计", "小计", "本页合计", "累计"}
                         and edges[0] <= (o.bounding_box[0] + o.bounding_box[2]) / 2 < edges[-1])
            witnessed = any(len({i for i in range(len(centers)) if any(
                other.bounding_box and same_row(row.bounding_box, other.bounding_box)
                and edges[i] <= (other.bounding_box[0] + other.bounding_box[2]) / 2 < edges[i + 1]
                for other in rows)}) >= 2 for row in rows
                if row.bounding_box and row.bounding_box[1] <= top + 6 * height)
            vc = (value.bounding_box[0] + value.bounding_box[2]) / 2
            table = bool(grid is not None and value in grid.candidates
                         and witnessed and value.bounding_box[1] >= top
                         and edges[selected_column] <= vc < edges[selected_column + 1])
            # 重复标签行构成新边界；不跨越未验证的重复表头。
            repeats = tuple(o for o in rows if o.bounding_box
                and top < o.bounding_box[1] < value.bounding_box[1]
                and label(o) == label(anchor) and parse_amount(o.observed_text) is None)
            if repeats:
                table = False
                reasons.add("semantic_context.repeated_header_boundary")
            if table:
                groups = tuple(o for o in current if o.bounding_box
                    and 0 <= anchor.bounding_box[1] - o.bounding_box[3] <= 3 * height
                    and o.bounding_box[0] <= anchor.bounding_box[0]
                    and o.bounding_box[2] >= anchor.bounding_box[2]
                    and sum(o.bounding_box[0] <= c <= o.bounding_box[2] for c in centers) >= 2
                    and parse_amount(o.observed_text) is None and not role_title(o)
                    and not re.search(r"[:：=]\s*\S", o.observed_text))
                # 重叠分组无法确定父子链；单一覆盖或严格嵌套才组合。
                ordered = sorted(groups, key=lambda o: -(box(o)[2] - box(o)[0]))
                chain_valid = all(box(a)[0] <= box(b)[0]
                    and box(b)[2] <= box(a)[2]
                    and box(a)[3] <= box(b)[1]
                    for a, b in zip(ordered, ordered[1:]))
                if not chain_valid:
                    reasons.add("semantic_context.group_header_competition")
                for group in ordered:
                    add(group, "group_header", chain_valid,
                        next((c.reference_id for c in reversed(components) if c.verified), None)
                        if chain_valid else None)

    parent = next((c.reference_id for c in reversed(components) if c.verified), None)
    raw_label = re.split(r"[:：=]", anchor.observed_text, maxsplit=1)[0].strip()
    qualifier = bool(re.fullmatch(r"(?:[（(][^（）()]+[）)]|小写|大写)", raw_label))
    label_verified = not qualifier or bool(parent_labels)
    if qualifier and not label_verified:
        reasons.add("semantic_context.qualifier_parent_unverified")
    fragment = re.fullmatch(r"(.+?)([（(][^（）()]+[）)])", raw_label)
    if fragment is None:
        bilingual = re.fullmatch(r"(.+?)(\s+[A-Za-z][A-Za-z .\-/]*)", raw_label)
        if bilingual and classify_label_suffix(bilingual.group(2)).kind == "description":
            fragment = bilingual
    if fragment and not qualifier:
        start = anchor.observed_text.index(raw_label)
        head, suffix = fragment.groups()
        split = start + len(head)
        add(anchor, "column_header" if table else "label", True, parent,
            text=head, span=(start, split))
        add(anchor, "qualifier", True, components[-1].reference_id,
            text=suffix, span=(split, start + len(raw_label)))
    else:
        add(anchor, "qualifier" if qualifier else "column_header" if table else "label",
            label_verified, parent if label_verified else None)
    label_ref = components[-1].reference_id
    if table and value is not None and value.bounding_box:
        markers = tuple(o for o in current if o.bounding_box
            and same_row(value.bounding_box, o.bounding_box)
            and o.bounding_box[2] <= value.bounding_box[0]
            and label(o) in {"合计", "总计", "小计", "本页合计", "累计"})
        if len(markers) == 1:
            add(markers[0], "summary", label_verified, label_ref)
        elif len(markers) > 1:
            reasons.add("semantic_context.summary_competition")
            for marker in markers:
                add(marker, "summary", False)
        else:
            row_heads = tuple(o for o in current if o.bounding_box
                and selected_column > 0 and same_row(value.bounding_box, o.bounding_box)
                and edges[0] <= (o.bounding_box[0] + o.bounding_box[2]) / 2 < edges[1]
                and parse_amount(o.observed_text) is None and o not in headers)
            if len(row_heads) == 1:
                add(row_heads[0], "row_header", label_verified, label_ref)
            elif len(row_heads) > 1:
                reasons.add("semantic_context.row_header_competition")
            reasons.add("semantic_context.detail_row")
    if value is None:
        reasons.add("semantic_context.value_reference_missing")
    elif scope(value) != scope(anchor):
        raise ValueError("Semantic value must share source scope")
    if len(components) > 24:
        return SemanticContext(reason_codes=("semantic_context.component_limit_exceeded",))
    return SemanticContext(tuple(components), reference(value) if value else None,
                           tuple(sorted(reasons)))


def amount_column(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> AmountColumn | None:
    """用相邻列头中线限定列宽，合计行限定纵向；重复表头不能跨表取值。"""
    if anchor.bounding_box is None or header_kind(anchor) not in {"amount", "tax", "total"}:
        return None
    if amount_rendering_row(anchor, observations) is not None:
        return None
    headers = tuple(sorted((
        item for item in observations if item.bounding_box is not None
        and scope(item) == scope(anchor) and header_kind(item) is not None
        and same_row(anchor.bounding_box, item.bounding_box)
    ), key=lambda item: item.bounding_box[0] if item.bounding_box else 0))
    if len({header_kind(item) for item in headers}) < 2:
        generic = table_column(anchor, observations)
        if generic is None:
            return None
        markers = tuple(o for o in observations if o.bounding_box and scope(o) == scope(anchor)
            and label(o) in {"合计", "总计"}
            and o.bounding_box[2] <= generic.region.box[0]
            and generic.region.box[1] < o.bounding_box[1] < generic.region.box[3])
        candidates = tuple(o for o in generic.candidates if o.bounding_box
            and parse_amount(o.observed_text) is not None
            and any(m.bounding_box and same_row(m.bounding_box, o.bounding_box) for m in markers))
        return AmountColumn(LocalRegion(generic.region.box,
            (*generic.region.anchors, *(reference(m) for m in markers)),
            "amount_column", generic.region.source_scope), candidates, len(markers))
    centers = tuple(
        (item.bounding_box[0] + item.bounding_box[2]) / 2
        for item in headers if item.bounding_box
    )
    if len(set(centers)) != len(centers):
        return None
    index = headers.index(anchor)
    center = centers[index]
    left = (centers[index - 1] + center) / 2 if index else max(
        0.0, center - (centers[1] - center) / 2,
    )
    right = (center + centers[index + 1]) / 2 if index + 1 < len(headers) else (
        center + (center - centers[index - 1]) / 2
    )
    top = max(item.bounding_box[3] for item in headers if item.bounding_box)
    # 单独的金额标签不是表格边界；重复列头还须有下方跨列数据支持。
    repeated_tops: list[float] = []
    for item in observations:
        box = item.bounding_box
        if (box is None or scope(item) != scope(anchor) or box[1] <= top
                or header_kind(item) not in {"amount", "tax", "total"}):
            continue
        peers = tuple(
            peer for peer in observations if peer.bounding_box is not None
            and scope(peer) == scope(anchor) and header_kind(peer) is not None
            and same_row(box, peer.bounding_box)
        )
        if len({header_kind(peer) for peer in peers}) < 2:
            continue
        bottom = max(peer.bounding_box[3] for peer in peers if peer.bounding_box)
        height = max(1.0, bottom - min(
            peer.bounding_box[1] for peer in peers if peer.bounding_box
        ))
        rows = tuple(
            value for value in observations if value.bounding_box is not None
            and scope(value) == scope(anchor) and parse_amount(value.observed_text) is not None
            and bottom <= value.bounding_box[1] <= bottom + 6 * height
        )
        witnessed_columns = any(
            len({
                header_kind(peer) for peer in peers if peer.bounding_box is not None
                and any(
                    value.bounding_box is not None
                    and same_row(row.bounding_box, value.bounding_box)
                    and peer.bounding_box[0] <= (
                        value.bounding_box[0] + value.bounding_box[2]
                    ) / 2 <= peer.bounding_box[2]
                    for value in rows
                )
            }) >= 2 for row in rows if row.bounding_box is not None
        )
        overlaps = any(
            peer.bounding_box is not None
            and peer.bounding_box[0] < right and peer.bounding_box[2] > left
            for peer in peers
        )
        if witnessed_columns and overlaps:
            repeated_tops.append(min(
                peer.bounding_box[1] for peer in peers if peer.bounding_box
            ))
    next_header = min(repeated_tops, default=float("inf"))
    markers = tuple(
        item for item in observations if item.bounding_box is not None
        and scope(item) == scope(anchor) and top < item.bounding_box[1] < next_header
        and label(item) in {"合计", "总计"}
        and item.bounding_box[2] <= left
    )
    values = tuple(
        item for item in observations if item.bounding_box is not None
        and scope(item) == scope(anchor) and top < item.bounding_box[1] < next_header
        and parse_amount(item.observed_text) is not None
    )
    # 多个表头必须有同一数据行的跨列支持，不凭表头文字推造网格。
    edges = (
        max(0.0, centers[0] - (centers[1] - centers[0]) / 2),
        *((first + second) / 2 for first, second in zip(centers, centers[1:])),
        centers[-1] + (centers[-1] - centers[-2]) / 2,
    )
    witnessed = any(
        len({
            idx for idx in range(len(centers))
            if any(
                other.bounding_box is not None
                and same_row(item.bounding_box, other.bounding_box)
                and edges[idx] <= (other.bounding_box[0] + other.bounding_box[2]) / 2
                < edges[idx + 1]
                for other in values
            )
        }) >= 2 for item in values if item.bounding_box is not None
    )
    if not witnessed:
        return None
    # 有些发票把“金额／税额／价税合计”直接作为独立汇总栏头，
    # 汇总行左侧没有“合计”文字。此时只有在当前表头下方存在唯一的
    # 跨列数值行，且该行覆盖至少两个金额栏时，才把它作为汇总行。
    summary_rows: list[tuple[RawOCRObservation, ...]] = []
    for item in values:
        if item.bounding_box is None:
            continue
        row = tuple(
            other for other in values
            if other.bounding_box is not None
            and same_row(item.bounding_box, other.bounding_box)
        )
        if len({
            idx for idx in range(len(centers))
            if any(
                edges[idx] <= (other.bounding_box[0] + other.bounding_box[2]) / 2
                < edges[idx + 1]
                for other in row if other.bounding_box is not None
            )
        }) >= 2 and row not in summary_rows:
            summary_rows.append(row)
    marker_candidates = tuple(
        item for item in values if item.bounding_box is not None
        and left <= (item.bounding_box[0] + item.bounding_box[2]) / 2 < right
        and any(
            marker.bounding_box is not None
            and same_row(marker.bounding_box, item.bounding_box) for marker in markers
        )
    )
    later_total_marker = any(
        item.bounding_box is not None
        and label(item) in {"合计", "总计", "小计", "本页合计", "累计"}
        and item.bounding_box[1] >= next_header
        for item in observations
    )
    out_of_scope_total = any(
        item.bounding_box is not None
        and scope(item) != scope(anchor)
        and label(item) in {"合计", "总计", "小计", "本页合计", "累计"}
        for item in observations
    )
    allow_unmarked_summary = (
        len({header_kind(item) for item in headers}) >= 3
        and {header_kind(item) for item in headers} <= {"amount", "tax", "total"}
        and not later_total_marker
        and not out_of_scope_total
    )
    if markers:
        candidates = marker_candidates
        summary_row_count = len(markers)
    elif allow_unmarked_summary and len(summary_rows) == 1:
        candidates = tuple(
            item for item in summary_rows[0]
            if item.bounding_box is not None
            and left <= (item.bounding_box[0] + item.bounding_box[2]) / 2 < right
        )
        summary_row_count = 1
    else:
        candidates = ()
        summary_row_count = len(markers)
    bottom = max((item.bounding_box[3] for item in candidates if item.bounding_box), default=top)
    refs = tuple(dict.fromkeys(reference(item) for item in (*headers, *markers)))
    return AmountColumn(
        LocalRegion((left, anchor.bounding_box[1], right, bottom), refs, "amount_column",
                    scope(anchor)), candidates, summary_row_count,
    )


def detail_regions(observations: tuple[RawOCRObservation, ...]) -> tuple[LocalRegion, ...]:
    regions: dict[tuple[str, tuple[str, ...]], LocalRegion] = {}
    for anchor in observations:
        if anchor.bounding_box is None or header_kind(anchor) is None:
            continue
        headers = tuple(
            item for item in observations
            if item.bounding_box is not None and scope(item) == scope(anchor)
            and header_kind(item) is not None
            and same_row(anchor.bounding_box, item.bounding_box)
        )
        if len({header_kind(item) for item in headers}) < 3:
            continue
        left = min(item.bounding_box[0] for item in headers if item.bounding_box)
        right = max(item.bounding_box[2] for item in headers if item.bounding_box)
        top = min(item.bounding_box[1] for item in headers if item.bounding_box)
        bottom = max(item.bounding_box[3] for item in headers if item.bounding_box)
        height = max(1.0, bottom - top)
        values = tuple(
            item for item in observations if item.bounding_box is not None
            and scope(item) == scope(anchor) and header_kind(item) is None
            and bottom <= item.bounding_box[1] <= bottom + 6 * height
            and item.bounding_box[0] < right and item.bounding_box[2] > left
            and label(item) not in {"合计", "总计", "价税合计", "金额", "税额"}
        )
        witnesses: tuple[RawOCRObservation, ...] = ()
        for value in values:
            assert value.bounding_box is not None
            row = tuple(
                item for item in values if item.bounding_box is not None
                and same_row(value.bounding_box, item.bounding_box)
            )
            columns = {
                header_kind(head) for head in headers if head.bounding_box is not None
                and any(
                    item.bounding_box is not None
                    and head.bounding_box[0] <= (
                        item.bounding_box[0] + item.bounding_box[2]
                    ) / 2 <= head.bounding_box[2]
                    for item in row
                )
            }
            if len(columns) >= 2:
                witnesses = row
                break
        if not witnesses:
            continue
        end = max(item.bounding_box[3] for item in witnesses if item.bounding_box)
        refs = tuple(sorted(reference(item) for item in (*headers, *witnesses)))
        regions[(scope(anchor), refs)] = LocalRegion(
            (left, top, right, end), refs, "detail", scope(anchor),
        )
    return tuple(regions.values())


def party_region(
    anchor: RawOCRObservation, observations: tuple[RawOCRObservation, ...],
) -> LocalRegion | None:
    box = anchor.bounding_box
    if box is None:
        return None
    titles = tuple(
        item for item in observations if item.bounding_box is not None
        and scope(item) == scope(anchor) and role_title(item) is not None
    )
    candidates: list[LocalRegion] = []
    for title in titles:
        title_box = title.bounding_box
        assert title_box is not None
        if title_box[3] > box[1]:
            continue
        height = max(1.0, box[3] - box[1])
        left = title_box[0] - height
        peers = tuple(
            item for item in titles if item is not title and item.bounding_box is not None
            and same_row(title_box, item.bounding_box)
        )
        # 并排标题可能因图标而缩进；先用标题中心带确定标签列，
        # 再以真实标签列限定区域，不以标题文字左边缘裁掉整列。
        if peers:
            center = (title_box[0] + title_box[2]) / 2
            anchor_center = (box[0] + box[2]) / 2
            centers = tuple((item.bounding_box[0] + item.bounding_box[2]) / 2
                            for item in peers if item.bounding_box)
            lower = max(((other + center) / 2 for other in centers if other < center),
                        default=float("-inf"))
            upper = min(((other + center) / 2 for other in centers if other > center),
                        default=float("inf"))
            if not lower < anchor_center < upper:
                continue
            left = min(title_box[0], box[0]) - height
        right = min(
            (item.bounding_box[0] for item in peers
             if item.bounding_box is not None and item.bounding_box[0] > title_box[2]),
            default=float("inf"),
        )
        if peers:
            right = min(right, min((item.bounding_box[0] for item in observations
                if item.bounding_box and scope(item) == scope(anchor)
                and same_row(box, item.bounding_box)
                and label(item) == label(anchor) and item.bounding_box[0] >= box[2]),
                default=float("inf")))
        boundaries = tuple(
            item for item in observations if item.bounding_box is not None
            and scope(item) == scope(anchor) and item.bounding_box[1] > title_box[3]
            and (left <= item.bounding_box[0] < right
                 or section_title(item) and item.bounding_box[0] <= box[0]
                 and box[2] <= item.bounding_box[2])
            and (role_title(item) is not None
                 or label(item) in {"发票信息", "其他信息"})
        )
        tables = tuple(
            region for region in detail_regions(observations)
            if region.box[1] > title_box[3]
            and region.box[0] < right and region.box[2] > left
            and region.source_scope == scope(anchor)
        )
        bottom = min(
            (*(item.bounding_box[1] for item in boundaries if item.bounding_box),
             *(region.box[1] for region in tables)), default=float("inf"),
        )
        if not (left <= box[0] and box[2] <= right and box[3] < bottom):
            continue
        rows = tuple(
            item for item in observations if item.bounding_box is not None
            and scope(item) == scope(anchor)
            and title_box[3] <= item.bounding_box[1] < bottom
            and abs(item.bounding_box[0] - box[0]) <= height
            and label(item) in {
                "名称", "购方名称", "销货方名称", "供应商编号", "纳税人识别号",
                "地址", "联系地址", "电话", "联系电话", "开户行及账号",
            }
        )
        if len({label(item) for item in rows}) < 2 or bottom == float("inf"):
            continue
        values = tuple(
            item for item in observations if item.bounding_box is not None
            and scope(item) == scope(anchor) and left <= item.bounding_box[0] < right
            and title_box[3] <= item.bounding_box[1] < bottom
        )
        region_right = min(
            right, max(item.bounding_box[2] for item in values if item.bounding_box),
        )
        refs = tuple(dict.fromkeys((
            reference(title), *(reference(item) for item in rows),
            *(reference(item) for item in boundaries
              if item.bounding_box is not None and item.bounding_box[1] == bottom),
            *(ref for region in tables if region.box[1] == bottom for ref in region.anchors),
        )))
        candidates.append(LocalRegion(
            (max(0.0, left), title_box[1], region_right, bottom), refs,
            role_title(title) or "", scope(anchor),
        ))
    return candidates[0] if len(candidates) == 1 else None
