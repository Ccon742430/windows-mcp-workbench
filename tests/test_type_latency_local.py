"""离线核对 Type 的等待、焦点保护与用户接管，不接触桌面或剪贴板。"""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from windows_mcp.desktop import control, service

POINT = (40, 60)
FOCUS = 101


@pytest.fixture
def target(monkeypatch):
    desktop = service.Desktop.__new__(service.Desktop)
    state = SimpleNamespace(
        desktop=desktop,
        owner=Mock(),
        focus=FOCUS,
        clicks=[],
        sleeps=[],
        send=Mock(),
        paste=Mock(return_value=True),
    )

    def ready(loc):
        assert tuple(loc) == POINT
        return state.focus

    def click(x, y, waitTime=0.5):
        assert (x, y) == POINT
        state.clicks.append(waitTime)

    monkeypatch.setattr(service, "_type_target_ready", ready, raising=False)
    monkeypatch.setattr(service, "get_controller", lambda: state.owner)
    monkeypatch.setattr(service, "sleep", state.sleeps.append)
    monkeypatch.setattr(service.uia, "GetVirtualScreenRect", lambda: (0, 0, 800, 600))
    monkeypatch.setattr(service.uia, "Click", click)
    monkeypatch.setattr(service.uia, "SendKeys", state.send)
    monkeypatch.setattr(desktop, "_paste_text", state.paste)
    return state


@pytest.mark.parametrize("flags, expected", [(0, FOCUS), (1, FOCUS), (3, None), (4, None)])
def test_focused_input_accepts_blinking_caret_only(monkeypatch, flags, expected):
    def info(_, output):
        output.active = output.focus = FOCUS
        output.flags = flags
        return True

    monkeypatch.setattr(service, "ctypes", SimpleNamespace(
        sizeof=lambda _: 1, byref=lambda value: value,
        windll=SimpleNamespace(user32=SimpleNamespace(GetGUIThreadInfo=info)),
    ))
    monkeypatch.setattr(service.win32gui, "WindowFromPoint", lambda loc: FOCUS)
    monkeypatch.setattr(service.win32gui, "GetAncestor", lambda hit, kind: FOCUS)
    monkeypatch.setattr(service.win32gui, "GetForegroundWindow", lambda: FOCUS)
    monkeypatch.setattr(service.win32gui, "IsWindowEnabled", lambda hit: True)
    assert service._type_target_ready(POINT) == expected


def test_stable_focus_keeps_only_last_character_wait(target):
    target.desktop.type(POINT, "中文A", clear=True, press_enter=True)
    assert target.clicks == [0.08] and target.sleeps == []
    assert target.send.call_args_list == [
        call("{Ctrl}a", waitTime=0.05),
        call("{Back}", waitTime=0.05),
        call("中", interval=0.04, waitTime=0),
        call("文", interval=0.04, waitTime=0),
        call("A", interval=0.04, waitTime=0.05),
        call("{Enter}", waitTime=0.05),
    ]
    target.paste.assert_not_called()


def test_unknown_initial_focus_keeps_original_waits(target):
    target.focus = None
    target.desktop.type(POINT, "AB", clear=True)
    assert target.clicks == [0.5] and target.sleeps == [0.5]
    assert target.send.call_args_list == [
        call("{Ctrl}a", waitTime=0.05),
        call("{Back}", waitTime=0.05),
        call("A", interval=0.04, waitTime=0.05),
        call("B", interval=0.04, waitTime=0.05),
    ]


@pytest.mark.parametrize("other", [None, 202])
def test_lost_focus_after_click_never_clears_or_types(target, monkeypatch, other):
    def click(x, y, waitTime=0.5):
        target.focus = other

    monkeypatch.setattr(service.uia, "Click", click)
    with pytest.raises(RuntimeError):
        target.desktop.type(POINT, "测试", clear=True, press_enter=True)
    assert target.sleeps == pytest.approx([0.42])
    target.send.assert_not_called()
    target.paste.assert_not_called()


def test_transient_focus_recovers_before_first_key(target, monkeypatch):
    def click(x, y, waitTime=0.5):
        target.focus = None

    def settle(seconds):
        target.sleeps.append(seconds)
        target.send.assert_not_called()
        target.focus = FOCUS

    monkeypatch.setattr(service.uia, "Click", click)
    monkeypatch.setattr(service, "sleep", settle)
    target.desktop.type(POINT, "单")
    assert target.sleeps == pytest.approx([0.42])
    target.send.assert_called_once_with("单", interval=0.04, waitTime=0.05)


@pytest.mark.parametrize("size", [19, 20])
def test_paste_threshold_is_unchanged(target, size):
    text = "测" * size
    target.desktop.type(POINT, text)
    if size == 20:
        target.paste.assert_called_once()
        assert target.paste.call_args.args[0] == text
        target.send.assert_not_called()
    else:
        target.paste.assert_not_called()
        assert target.send.call_count == size


def test_paste_failure_keeps_full_text_and_one_final_wait(target):
    target.paste.return_value = False
    text = "甲乙丙丁" * 5
    target.desktop.type(POINT, text)
    target.paste.assert_called_once()
    assert target.paste.call_args.args[0] == text and callable(target.paste.call_args.args[1])
    assert target.send.call_args_list == [
        call(ch, interval=0.04, waitTime=0.05 if i == len(text) - 1 else 0)
        for i, ch in enumerate(text)
    ]


@pytest.mark.parametrize("clear", [True, False])
def test_focus_change_after_caret_move_blocks_clear_and_paste(target, clear):
    target.send.side_effect = lambda *a, **kw: setattr(target, "focus", 202)
    with pytest.raises(RuntimeError):
        target.desktop.type(POINT, "测" * 20, caret_position="start", clear=clear)
    target.send.assert_called_once_with("{Home}", waitTime=0.05)
    target.paste.assert_not_called()


def test_focus_change_after_typing_blocks_enter(target):
    target.send.side_effect = lambda *a, **kw: setattr(target, "focus", 202)
    with pytest.raises(RuntimeError):
        target.desktop.type(POINT, "单", press_enter=True)
    target.send.assert_called_once_with("单", interval=0.04, waitTime=0.05)


def test_fast_typing_stops_at_next_checkpoint(target):
    def checkpoint():
        if target.send.called:
            raise control.ControlBlocked("CONTROL_PREEMPTED", {"state": "user"})

    target.owner.checkpoint_current.side_effect = checkpoint
    with pytest.raises(control.ControlBlocked):
        target.desktop.type(POINT, "测试", press_enter=True)
    target.send.assert_called_once_with("测", interval=0.04, waitTime=0)


def test_paste_cannot_follow_a_focus_change_during_clipboard_backup(target, monkeypatch):
    def offer(text, send):
        target.focus = 202
        send()
        return True

    monkeypatch.setattr(service.clipboard_paste, "paste_text", offer)
    monkeypatch.delattr(target.desktop, "_paste_text")
    with pytest.raises(RuntimeError, match="焦点"):
        target.desktop.type(POINT, "甲乙" * 12, press_enter=True)
    target.send.assert_not_called()
