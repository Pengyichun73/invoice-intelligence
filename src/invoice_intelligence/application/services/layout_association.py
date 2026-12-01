"""可解释的标签和值框关联评分；不使用固定像素阈值。"""

from collections.abc import Iterable
from dataclasses import dataclass
from math import hypot

from invoice_intelligence.domain.extraction import BoundingBox, RawOCRObservation


@dataclass(frozen=True, slots=True)
class LayoutAssociationMetrics:
    geometry_score: float
    text_match_score: float
    type_compatibility_score: float
    structure_score: float
    region_score: float
    competition_penalty: float
    cross_source_agreement_score: float = 0.0

    @property
    def layout_association_score(self) -> float:
        # 新评分只描述布局关系，字段语义评分和现有门禁仍由原策略负责。
        score = (
            self.geometry_score * 0.25
            + self.text_match_score * 0.20
            + self.type_compatibility_score * 0.15
            + self.structure_score * 0.20
            + self.region_score * 0.10
            + self.cross_source_agreement_score * 0.10
            - self.competition_penalty * 0.20
        )
        return max(0.0, min(1.0, score))


def _overlap(a: BoundingBox, b: BoundingBox) -> float:
    height = min(a[3] - a[1], b[3] - b[1])
    if height <= 0:
        return 0.0
    return max(0.0, min(a[3], b[3]) - max(a[1], b[1])) / height


def _page_extent(observations: Iterable[RawOCRObservation]) -> tuple[float, float, float, float]:
    boxes = tuple(item.bounding_box for item in observations if item.bounding_box is not None)
    if not boxes:
        return (0.0, 0.0, 1.0, 1.0)
    return (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )


def score_layout_association(
    label: RawOCRObservation,
    value: RawOCRObservation,
    observations: tuple[RawOCRObservation, ...],
    *,
    relation: str,
    structure_verified: bool,
    value_type_compatible: bool,
    text_matches: bool,
    region_verified: bool,
    competing_values: int = 0,
) -> LayoutAssociationMetrics:
    if label.bounding_box is None or value.bounding_box is None:
        return LayoutAssociationMetrics(
            0.0, float(text_matches), float(value_type_compatible), 0.0, 0.0, 1.0
        )
    lb, vb = label.bounding_box, value.bounding_box
    left, top, right, bottom = _page_extent(observations)
    page_diagonal = max(1.0, hypot(right - left, bottom - top))
    center_distance = (
        hypot(
            ((vb[0] + vb[2]) - (lb[0] + lb[2])) / 2,
            ((vb[1] + vb[3]) - (lb[1] + lb[3])) / 2,
        )
        / page_diagonal
    )
    direction = 1.0 if (vb[0] + vb[2]) / 2 >= (lb[0] + lb[2]) / 2 else 0.0
    geometry = max(
        0.0,
        min(
            1.0, direction * 0.45 + _overlap(lb, vb) * 0.35 + max(0.0, 1.0 - center_distance) * 0.20
        ),
    )
    structure = 1.0 if structure_verified else (0.65 if relation == "summary" else 0.0)
    region = 1.0 if region_verified else 0.0
    penalty = min(1.0, competing_values / max(1, competing_values + 1))
    return LayoutAssociationMetrics(
        geometry_score=geometry,
        text_match_score=1.0 if text_matches else 0.0,
        type_compatibility_score=1.0 if value_type_compatible else 0.0,
        structure_score=structure,
        region_score=region,
        competition_penalty=penalty,
    )
