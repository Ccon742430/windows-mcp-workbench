"""逐词坐标（Word 节点）的采集：每个窗口单独限额，超出的文字不再逐词取框，只整段给出。

文本类控件（输入框、文档）的可见文字会被拆成一个个带坐标的 Word 节点，方便模型直接点某个词。
逐词取框很贵：每个词要 3~4 次跨进程调用（Electron 窗口约 1.6~2.6 ms/词），而且 Word 节点原来
和其他元素共用全局 500 的元素预算，一个长文档就能把预算吃光，任务栏等后面的窗口直接被跳过。

现在的规则：
- 每个窗口最多给 max_boxes 个词坐标（默认 150，见 budget.resolve_max_word_boxes），不占全局预算；
- 额度用完后，剩下的可见文字一次取出、整段输出，并注明还有多少个词没给坐标；
- 先取框再取字：不在屏幕上的词没有框，就不再读它的文字。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from windows_mcp.uia import (
    Control,
    PatternId,
    Rect,
    TextAttributeId,
    TextPatternRangeEndpoint,
    TextUnit,
)
from windows_mcp.uia.core import _get_system_dpi

# 剩余文字整段输出时的长度上限，防止个别控件把整篇文档都报成“可见”
MAX_REST_TEXT_CHARS = 4000
# 数剩余词数时最多数到这么多（倍增查找的上限），再多就不报具体数目
_COUNT_LIMIT = 1 << 16


@dataclass
class WordBoxes:
    """一个文本控件的逐词采集结果。"""

    boxes: list[tuple[str, Rect]] = field(default_factory=list)  # (词, 框)，换行的词有多个框
    rest_text: str = ""  # 额度用完后剩下、没给坐标的可见文字（已压成一行）
    rest_words: int | None = None  # 剩下大约多少个词；数不出来时为 None

    @property
    def truncated(self) -> bool:
        return bool(self.rest_text)


def collect_word_boxes(node: Control, max_boxes: int) -> WordBoxes | None:
    """逐词取可见文字的坐标，最多 max_boxes 个框。控件不支持 TextPattern 时返回 None。

    结果和原来的 GetAllWordBoundingBoxes 逐词展开后一致（同样按字号把框压到字形高度），
    只是到额度就停，并把剩下的文字整段带回来。
    """
    text_pattern = node.GetPattern(PatternId.TextPattern)
    if text_pattern is None:
        return None
    if max_boxes <= 0:
        # 不要逐词坐标（Snapshot 默认）：每个可见范围取一次文字，不取框、不数词
        result = WordBoxes()
        parts = [visible.GetText(-1) for visible in text_pattern.GetVisibleRanges()]
        result.rest_text = _cap_text(" ".join(" ".join(p.split()) for p in parts if p and p.strip()))
        return result
    dpi = _get_system_dpi() or 96
    # 字号通常整个控件统一，只在文档范围上查一次（每次 TextRange 调用都是跨进程的）
    doc_font_size = text_pattern.DocumentRange.GetAttributeValue(TextAttributeId.FontSizeAttribute)
    uniform_font_size = doc_font_size if isinstance(doc_font_size, (int, float)) else None

    result = WordBoxes()
    visible_ranges = text_pattern.GetVisibleRanges()
    for index, visible_range in enumerate(visible_ranges):
        word_range = visible_range.Clone()
        word_range.ExpandToEnclosingUnit(TextUnit.Word, waitTime=0)
        while (
            word_range.CompareEndpoints(
                TextPatternRangeEndpoint.Start, visible_range, TextPatternRangeEndpoint.End
            )
            < 0
        ):
            if len(result.boxes) >= max_boxes:
                _take_rest(result, word_range, visible_range, visible_ranges[index + 1 :])
                return result
            # 先取框：没有框的词（不在屏幕上）就不再读文字，省一次跨进程调用
            rects = word_range.GetBoundingRectangles()
            if rects:
                text = word_range.GetText(-1).strip()
                if text:
                    font_size = uniform_font_size
                    if font_size is None:
                        attr = word_range.GetAttributeValue(TextAttributeId.FontSizeAttribute)
                        font_size = attr if isinstance(attr, (int, float)) else None
                    if font_size is not None:
                        rects = [node._shrink_rect_to_font_size(r, font_size, dpi) for r in rects]
                    for rect in rects[: max_boxes - len(result.boxes)]:
                        result.boxes.append((text, rect))
            if word_range.Move(TextUnit.Word, 1, waitTime=0) == 0:
                break
    return result


def _cap_text(text: str) -> str:
    if len(text) > MAX_REST_TEXT_CHARS:
        return text[:MAX_REST_TEXT_CHARS] + f"… ({len(text) - MAX_REST_TEXT_CHARS} more chars)"
    return text


def _take_rest(result: WordBoxes, word_range, visible_range, later_ranges) -> None:
    """额度用完：把从当前词到可见范围末尾的文字一次取出，并数一下大约还有多少个词。"""
    rest = word_range.Clone()
    rest.MoveEndpointByRange(
        TextPatternRangeEndpoint.End, visible_range, TextPatternRangeEndpoint.End, waitTime=0
    )
    parts = [rest.GetText(-1)] + [later.GetText(-1) for later in later_ranges]
    text = _cap_text(" ".join(" ".join(part.split()) for part in parts if part and part.strip()))
    result.rest_text = text
    if not text:
        return
    counts = [_count_words(word_range, visible_range)]
    for later in later_ranges:
        start = later.Clone()
        start.ExpandToEnclosingUnit(TextUnit.Word, waitTime=0)
        counts.append(_count_words(start, later))
    result.rest_words = None if None in counts else sum(counts)


def _count_words(word_range, end_range) -> int | None:
    """从 word_range 所在的词（含）数到 end_range 终点前共有多少个词。

    倍增 + 二分：每次把副本向后移 k 个词，看是否越过终点，只要 O(log N) 次跨进程调用，
    不必逐词走一遍。数的是控件自己的“词”单位（含没有框的词）。失败返回 None。
    """

    def reaches_end(steps: int) -> bool:
        probe = word_range.Clone()
        moved = probe.Move(TextUnit.Word, steps, waitTime=0)
        if moved < steps:  # 到文档末尾了
            return True
        return (
            probe.CompareEndpoints(
                TextPatternRangeEndpoint.Start, end_range, TextPatternRangeEndpoint.End
            )
            >= 0
        )

    try:
        high = 1
        while not reaches_end(high):
            if high >= _COUNT_LIMIT:
                return None
            high *= 2
        low = high // 2  # reaches_end(low) 为假（low 为 0 时就是当前词本身）
        while high - low > 1:
            middle = (low + high) // 2
            if reaches_end(middle):
                high = middle
            else:
                low = middle
        return high
    except Exception:
        return None
