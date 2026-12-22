"""逐词坐标限额：每窗口最多 N 个词坐标、不占全局预算、剩下的文字整段给出、按阅读顺序输出。"""

from unittest.mock import MagicMock

import pytest

from windows_mcp.desktop.views import Size
from windows_mcp.tree import words
from windows_mcp.tree.budget import (
    DEFAULT_MAX_WORD_BOXES,
    TreeElementBudget,
    resolve_max_word_boxes,
)
from windows_mcp.tree.service import Tree
from windows_mcp.tree.views import BoundingBox, SemanticNode, _reverse_children_order
from windows_mcp.tree.words import WordBoxes, collect_word_boxes
from windows_mcp.uia import Control, DocumentControl, PatternId, Rect, TextPatternRangeEndpoint

START, END = TextPatternRangeEndpoint.Start, TextPatternRangeEndpoint.End


# ---------------------------------------------------------------- 假的文本控件
class FakeDoc:
    """按“词”编号的文档：word i 的文字和框。框为空表示这个词不在屏幕上。"""

    def __init__(self, entries):
        self.entries = entries  # [(text, [Rect, ...]), ...]
        self.calls = {"GetText": 0, "GetBoundingRectangles": 0}

    def __len__(self):
        return len(self.entries)


class FakeRange:
    """以词序号为端点的文本范围 [start, end)。"""

    def __init__(self, doc, start, end):
        self.doc, self.start, self.end = doc, start, end

    def Clone(self):
        return FakeRange(self.doc, self.start, self.end)

    def ExpandToEnclosingUnit(self, unit, waitTime=0):
        self.end = self.start + 1
        return True

    def CompareEndpoints(self, src, other, target):
        mine = self.start if src == START else self.end
        theirs = other.start if target == START else other.end
        return (mine > theirs) - (mine < theirs)

    def Move(self, unit, count, waitTime=0):
        target = min(self.start + count, len(self.doc) - 1)
        moved = target - self.start
        self.start, self.end = target, target + 1
        return moved

    def MoveEndpointByRange(self, src, other, target, waitTime=0):
        value = other.start if target == START else other.end
        if src == START:
            self.start = value
        else:
            self.end = value
        return True

    def GetBoundingRectangles(self):
        self.doc.calls["GetBoundingRectangles"] += 1
        return list(self.doc.entries[self.start][1])

    def GetText(self, max_length=-1):
        self.doc.calls["GetText"] += 1
        return " ".join(text for text, _ in self.doc.entries[self.start : self.end])

    def GetAttributeValue(self, attribute):
        return None  # 不提供字号：框保持原样


class FakeTextPattern:
    def __init__(self, doc, visible):
        self.doc = doc
        self.DocumentRange = FakeRange(doc, 0, len(doc))
        self.visible = visible

    def GetVisibleRanges(self):
        return [FakeRange(self.doc, start, end) for start, end in self.visible]


def make_node(entries, visible=None):
    doc = FakeDoc(entries)
    pattern = FakeTextPattern(doc, visible or [(0, len(doc))])
    node = MagicMock()
    node.GetPattern.side_effect = lambda pattern_id: (
        pattern if pattern_id == PatternId.TextPattern else None
    )
    node._shrink_rect_to_font_size = Control._shrink_rect_to_font_size
    return node, doc


def boxed_words(count, prefix="w"):
    return [(f"{prefix}{i}", [Rect(i * 10, 0, i * 10 + 8, 10)]) for i in range(count)]


# ---------------------------------------------------------------- 采集
class TestCollectWordBoxes:
    def test_control_without_text_pattern(self):
        node = MagicMock()
        node.GetPattern.return_value = None

        assert collect_word_boxes(node, 150) is None

    def test_under_the_limit_everything_gets_coordinates(self):
        node, _ = make_node(boxed_words(5))

        result = collect_word_boxes(node, 150)

        assert [text for text, _ in result.boxes] == ["w0", "w1", "w2", "w3", "w4"]
        assert result.truncated is False
        assert result.rest_words is None

    def test_words_without_boxes_are_skipped_before_reading_text(self):
        entries = [("on", [Rect(0, 0, 8, 10)]), ("off", []), ("screen", [Rect(20, 0, 30, 10)])]
        node, doc = make_node(entries)

        result = collect_word_boxes(node, 150)

        assert [text for text, _ in result.boxes] == ["on", "screen"]
        assert doc.calls["GetBoundingRectangles"] == 3
        assert doc.calls["GetText"] == 2  # 没有框的 "off" 不再读文字

    def test_limit_stops_iteration_and_returns_the_rest_as_text(self):
        node, doc = make_node(boxed_words(20))

        result = collect_word_boxes(node, 5)

        assert [text for text, _ in result.boxes] == ["w0", "w1", "w2", "w3", "w4"]
        assert result.truncated is True
        assert result.rest_text == " ".join(f"w{i}" for i in range(5, 20))
        assert result.rest_words == 15
        # 只取了前 5 个词的框，没有把 20 个词都走一遍
        assert doc.calls["GetBoundingRectangles"] == 5

    def test_zero_limit_gives_all_text_without_coordinates(self):
        node, _ = make_node(boxed_words(4))

        result = collect_word_boxes(node, 0)

        assert result.boxes == []
        assert result.rest_text == "w0 w1 w2 w3"
        # 额度为 0（Snapshot 默认不要逐词坐标）时只取文字，不再数词
        assert result.rest_words is None

    def test_wrapped_word_boxes_count_against_the_limit(self):
        entries = [("a", [Rect(0, 0, 5, 5)]), ("wrapped", [Rect(0, 0, 5, 5), Rect(0, 9, 5, 14)])]
        entries += boxed_words(3, prefix="z")
        node, _ = make_node(entries)

        result = collect_word_boxes(node, 2)

        assert [text for text, _ in result.boxes] == ["a", "wrapped"]
        assert result.rest_text == "z0 z1 z2"

    def test_only_visible_ranges_are_read(self):
        node, _ = make_node(boxed_words(30), visible=[(10, 14)])

        result = collect_word_boxes(node, 150)

        assert [text for text, _ in result.boxes] == ["w10", "w11", "w12", "w13"]

    def test_rest_includes_later_visible_ranges(self):
        node, _ = make_node(boxed_words(30), visible=[(0, 4), (20, 23)])

        result = collect_word_boxes(node, 2)

        assert [text for text, _ in result.boxes] == ["w0", "w1"]
        assert result.rest_text == "w2 w3 w20 w21 w22"
        assert result.rest_words == 5

    def test_very_long_rest_text_is_clipped(self, monkeypatch):
        monkeypatch.setattr(words, "MAX_REST_TEXT_CHARS", 10)
        node, _ = make_node(boxed_words(20))

        result = collect_word_boxes(node, 1)

        assert result.rest_text.startswith("w1 w2 w3 w")
        assert "more chars" in result.rest_text

    @pytest.mark.parametrize("remaining", [1, 2, 3, 7, 64, 65, 1000])
    def test_word_count_matches_a_full_walk(self, remaining):
        doc = FakeDoc(boxed_words(remaining + 5))
        visible = FakeRange(doc, 5, 5 + remaining)
        word = FakeRange(doc, 5, 6)

        assert words._count_words(word, visible) == remaining


# ---------------------------------------------------------------- 输出
@pytest.fixture
def tree():
    desktop = MagicMock()
    desktop.get_screen_size.return_value = Size(width=1920, height=1080)
    desktop.get_screen_box.return_value = BoundingBox(
        left=0, top=0, right=1920, bottom=1080, width=1920, height=1080
    )
    return Tree(desktop)


def make_document(name, value):
    node = MagicMock(spec=DocumentControl)
    node.CachedIsOffscreen = False
    node.CachedControlTypeName = "DocumentControl"
    node.CachedIsControlElement = True
    node.CachedBoundingRectangle = Rect(0, 0, 800, 600)
    node.CachedIsEnabled = True
    node.CachedIsKeyboardFocusable = True
    node.CachedHasKeyboardFocus = False
    node.CachedName = name
    node.CachedLocalizedControlType = "document"
    node.CachedAcceleratorKey = ""
    node.CachedHelpText = ""
    node.CachedIsPassword = False
    node.GetCachedPattern.return_value = None
    node.GetPattern.return_value = None
    node.GetCachedPropertyValue.side_effect = lambda prop: value
    return node


def traverse(tree, monkeypatch, node, word_boxes):
    """遍历一个文档控件；逐词采集换成给定结果。返回翻回阅读顺序后的窗口语义节点。"""
    calls = []

    def fake_collect(control, max_boxes):
        calls.append(max_boxes)
        return word_boxes

    monkeypatch.setattr("windows_mcp.tree.service.collect_word_boxes", fake_collect)
    monkeypatch.setattr(
        "windows_mcp.tree.service.CachedControlHelper.get_cached_children",
        lambda node, cache_request: [],
    )
    window = SemanticNode(control_type="Window", element_type="window", name="W", window_name="W")
    interactive = []
    tree.tree_traversal(
        node,
        Rect(0, 0, 800, 600),
        "W",
        False,
        interactive,
        [],
        [],
        [],
        current_semantic_node=window,
    )
    _reverse_children_order(window)  # get_nodes 最后会这样翻回阅读顺序
    return window, interactive, calls


def word_boxes(texts, rest_text="", rest_words=None):
    boxes = [(text, Rect(10 * i, 10, 10 * i + 8, 20)) for i, text in enumerate(texts)]
    return WordBoxes(boxes=boxes, rest_text=rest_text, rest_words=rest_words)


class TestWordOutput:
    def test_words_follow_their_control_in_reading_order(self, tree, monkeypatch):
        window, _, _ = traverse(
            tree, monkeypatch, make_document("Notes", "x"), word_boxes(["The", "quick", "fox"])
        )

        assert [(c.control_type, c.name) for c in window.children] == [
            ("Document", "Notes"),
            ("Word", "The"),
            ("Word", "quick"),
            ("Word", "fox"),
        ]

    def test_unnamed_control_still_lists_its_words_in_order(self, tree, monkeypatch):
        window, _, _ = traverse(tree, monkeypatch, make_document("", ""), word_boxes(["a", "b"]))

        assert [c.name for c in window.children] == ["a", "b"]

    def test_truncation_note_carries_the_remaining_text(self, tree, monkeypatch):
        boxes = word_boxes(["one", "two"], rest_text="three four five", rest_words=3)
        window, _, _ = traverse(tree, monkeypatch, make_document("", ""), boxes)

        note = window.children[-1]
        assert note.element_type == "text"
        assert "~3 more words without coordinates" in note.name
        assert note.name.endswith("three four five")
        assert [c.name for c in window.children[:-1]] == ["one", "two"]

    def test_note_does_not_repeat_text_already_in_the_value(self, tree, monkeypatch):
        boxes = word_boxes(["one"], rest_text="two three", rest_words=2)
        window, _, _ = traverse(tree, monkeypatch, make_document("Editor", "one two three"), boxes)

        note = window.children[-1]
        assert "full text is in the value above" in note.name
        assert "two three" not in note.name

    def test_words_do_not_consume_the_global_element_budget(self, tree, monkeypatch):
        tree.element_budget = TreeElementBudget(limit=3)
        many = word_boxes([f"w{i}" for i in range(50)])

        _, interactive, _ = traverse(tree, monkeypatch, make_document("Notes", "x"), many)

        assert len(interactive) == 51  # 文档本身 + 50 个词
        assert tree.element_budget.count == 1  # 只有文档本身占预算
        assert tree.element_budget.truncated is False

    def test_quota_is_shared_by_text_controls_in_one_window(self, tree, monkeypatch):
        tree.word_quota = 150
        _, _, calls = traverse(
            tree, monkeypatch, make_document("A", "x"), word_boxes([f"w{i}" for i in range(40)])
        )
        assert calls == [150]
        assert tree.word_quota == 110


class TestWordLimitSetting:
    def test_default(self):
        assert resolve_max_word_boxes({}) == DEFAULT_MAX_WORD_BOXES == 150

    def test_override_and_zero(self):
        assert resolve_max_word_boxes({"WINDOWS_MCP_MAX_WORD_BOXES": " 40 "}) == 40
        assert resolve_max_word_boxes({"WINDOWS_MCP_MAX_WORD_BOXES": "0"}) == 0

    @pytest.mark.parametrize("raw", ["abc", "-5"])
    def test_invalid_values_fall_back_to_default(self, raw):
        assert resolve_max_word_boxes({"WINDOWS_MCP_MAX_WORD_BOXES": raw}) == 150
