"""当前图片的有来源语义路径，不包含历史定位规则。"""

from dataclasses import dataclass

KINDS = frozenset({"region_title", "group_header", "column_header", "row_header",
                   "summary", "label", "qualifier"})


@dataclass(frozen=True, slots=True)
class SemanticComponent:
    reference_id: str
    text: str
    kind: str
    bounding_box: tuple[int, int, int, int]
    source_scope: str
    verified: bool = False
    parent_reference: str | None = None
    ocr_reference: str | None = None
    text_span: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if (self.kind not in KINDS or not self.reference_id or not self.source_scope
                or not self.text.strip() or len(self.text) > 512
                or type(self.verified) is not bool):
            raise ValueError("Invalid semantic component")
        if len(self.bounding_box) != 4 or any(type(n) is not int for n in self.bounding_box):
            raise ValueError("Semantic bounds require four integers")
        left, top, right, bottom = self.bounding_box
        if min(self.bounding_box) < 0 or right <= left or bottom <= top:
            raise ValueError("Invalid semantic component bounds")
        if self.text_span is not None and (
            not self.ocr_reference or len(self.text_span) != 2
            or any(type(n) is not int for n in self.text_span)
            or self.text_span[0] < 0 or self.text_span[1] <= self.text_span[0]
        ):
            raise ValueError("Invalid semantic OCR text span")


@dataclass(frozen=True, slots=True)
class SemanticContext:
    components: tuple[SemanticComponent, ...] = ()
    value_reference: str | None = None
    reason_codes: tuple[str, ...] = ()
    version: str = "semantic_context_v1"

    def __post_init__(self) -> None:
        refs = [c.reference_id for c in self.components]
        if (self.version != "semantic_context_v1" or len(refs) > 24
                or len(refs) != len(set(refs))
                or len({c.source_scope for c in self.components}) > 1
                or len(self.reason_codes) > 24
                or any(not r or len(r) > 128 for r in self.reason_codes)):
            raise ValueError("Invalid bounded semantic context")
        seen: set[str] = set()
        for component in self.components:
            if component.parent_reference is not None and component.parent_reference not in seen:
                raise ValueError("Semantic parent must precede child")
            if component.verified and component.parent_reference is not None and not next(
                c.verified for c in self.components if c.reference_id == component.parent_reference
            ):
                raise ValueError("Verified semantic child requires verified parent")
            seen.add(component.reference_id)

    @property
    def display_label(self) -> str:
        return "／".join(dict.fromkeys(c.text for c in self.components if c.verified))

    @property
    def verified_labels(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(c.text for c in self.components
                                   if c.verified and c.kind != "row_header"))
