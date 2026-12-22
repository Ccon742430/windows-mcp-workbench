"""回归测试：只在工具执行期间拦截物理输入，
操作间隙（15 秒租期内）的按键、点击、滚轮照常送达，并立即把控制交还用户。"""

import ctypes
from unittest.mock import Mock

from windows_mcp.desktop import control


def ready_controller() -> control.ControlCoordinator:
    owner = control.ControlCoordinator()
    with owner._lock:
        owner._set_locked("ready")
    return owner


def physical_key(owner, vk=0x41, message=0x100):
    data = control._KeyHookData()
    data.vkCode = vk
    return owner._physical_key(0, message, ctypes.addressof(data))


def test_key_is_still_swallowed_while_a_tool_runs(monkeypatch):
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    owner.begin_call("Type")
    assert owner._suppress
    assert physical_key(owner) == 1  # 执行中：吞掉，防止和 AI 的输入混在一起


def test_key_between_actions_is_delivered_and_returns_control(monkeypatch):
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    token = owner.begin_call("Type")
    owner.end_call(token)
    assert not owner._suppress
    assert physical_key(owner) == 7  # 间隙：照常送达
    owner._handle(owner._events.get_nowait())
    assert owner.status()["state"] == "user"  # 并立即交还控制


def test_click_or_wheel_between_actions_returns_control(monkeypatch):
    # 间隙输入在钩子收到按下时当场计数判断（不再靠 _handle 处理排队事件），所以经由钩子发送
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    for message in (0x201, 0x20A):  # 左键按下、滚轮
        owner = ready_controller()
        token = owner.begin_call("Click")
        owner.end_call(token)
        _mouse(owner, message, mouse_data=120 << 16 if message == 0x20A else 0)
        assert owner.status()["state"] == "user"


def test_small_mouse_move_between_actions_keeps_ai_lease():
    owner = ready_controller()
    token = owner.begin_call("Click")
    owner.end_call(token)
    owner._handle(("point", 10, 10, 0x200))
    owner._handle(("point", 40, 10, 0x200))  # 小于 120 像素的轻微晃动
    assert owner.status()["state"] in ("ai", "takeover_pending")


def test_new_call_within_lease_rearms_suppression():
    owner = ready_controller()
    owner.end_call(owner.begin_call("Click"))
    assert not owner._suppress
    owner.begin_call("Type")
    assert owner._suppress


def test_watchdog_does_not_renew_suppression_between_actions(monkeypatch):
    owner = ready_controller()
    owner.end_call(owner.begin_call("Click"))
    owner._thread = Mock()
    owner._thread.is_alive.return_value = True
    owner._thread_beat = control.time.monotonic()
    owner._stop.is_set = Mock(side_effect=[False, True])
    owner._release_requested.wait = Mock()
    monkeypatch.setattr(control, "_interactive_desktop", lambda: True)
    owner._watch()
    assert not owner._suppress


# ---------------------------------------------------------------- 间隙按键的竞态
def test_gap_key_counts_before_its_event_is_handled(monkeypatch):
    # 下一次调用可能抢在看门狗处理排队事件之前开始：按键时间由钩子当场记录，判断不依赖事件处理
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    token = owner.begin_call("Type")
    owner.end_call(token)
    physical_key(owner)
    assert not owner._events.empty()  # 事件还没被处理
    assert owner.status()["state"] == "user"
    import pytest

    with pytest.raises(control.ControlBlocked):
        owner.begin_call("Type")


def test_gap_mouse_move_alone_keeps_the_lease(monkeypatch):
    from windows_mcp.desktop.control_win32 import _MouseHookData

    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    token = owner.begin_call("Click")
    owner.end_call(token)
    data = _MouseHookData()
    owner._physical_mouse(0, 0x200, ctypes.addressof(data))  # 只是移动
    assert owner.status()["state"] == "ai"


def test_key_swallowed_during_a_call_does_not_count_after_it(monkeypatch):
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    token = owner.begin_call("Type")
    assert physical_key(owner) == 1  # 执行中按的键被吞掉
    owner.end_call(token)
    while not owner._events.empty():  # 执行中排队的事件在间隙里才被处理，也不能误判
        owner._handle(owner._events.get_nowait())
    assert owner.status()["state"] == "ai"


def _mouse(owner, message, mouse_data=0):
    from windows_mcp.desktop.control_win32 import _MouseHookData

    data = _MouseHookData()
    data.mouseData = mouse_data
    return owner._physical_mouse(0, message, ctypes.addressof(data))


def test_releases_in_the_gap_do_not_count(monkeypatch):
    # 执行中按下、间隙里松开：松开不算用户输入
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    token = owner.begin_call("Type")
    physical_key(owner, message=0x100)
    _mouse(owner, 0x201)  # 左键按下
    owner.end_call(token)
    physical_key(owner, message=0x101)  # 键松开
    _mouse(owner, 0x202)  # 左键松开
    while not owner._events.empty():
        owner._handle(owner._events.get_nowait())
    assert owner.status()["state"] == "ai"


def test_wheel_in_the_gap_returns_control(monkeypatch):
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    token = owner.begin_call("Scroll")
    owner.end_call(token)
    _mouse(owner, 0x20A, mouse_data=120 << 16)  # 滚轮
    assert owner.status()["state"] == "user"


def test_press_straddling_end_call_is_counted_when_delivered(monkeypatch):
    # 钩子处理滚轮的中途调用结束、放开了拦截，滚轮于是被放行。
    # 只数放行的按下，所以它一定算作间隙输入
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    owner._visual_armed = True
    token = owner.begin_call("Scroll")
    queue_event = owner._queue

    def end_during_hook(event):
        queue_event(event)
        owner.end_call(token)

    monkeypatch.setattr(owner, "_queue", end_during_hook)
    assert _mouse(owner, 0x20A, mouse_data=120 << 16) == 7  # 放行了
    monkeypatch.setattr(owner, "_queue", queue_event)
    assert owner.status()["state"] == "user"


def test_press_delivered_while_begin_call_waits_blocks_the_call(monkeypatch):
    # 租期刚过期（预拦截被状态切换清掉），等输入台账锁时用户滚了滚轮
    clock = [100.0]
    monkeypatch.setattr(control.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    owner._visual_armed = True
    owner.end_call(owner.begin_call("Click"))
    clock[0] = owner._lease_until + 0.1  # 租期已过期
    enable = owner.input_ledger.enable

    def enable_with_wheel():
        enable()
        _mouse(owner, 0x20A, mouse_data=120 << 16)

    monkeypatch.setattr(owner.input_ledger, "enable", enable_with_wheel)
    import pytest

    with pytest.raises(control.ControlBlocked):
        owner.begin_call("Click")
    assert owner._active_calls == 0
    assert not owner._suppress


def test_press_counted_during_a_call_preempts_it(monkeypatch):
    # 钩子在间隙里决定放行、还没计数，新调用已开始；计数落在调用期间。
    # 调用期间被拦截的按下不计数，所以计数一变就是漏过了拦截：检查点判为接管
    owner = ready_controller()
    owner._visual_armed = True
    owner.end_call(owner.begin_call("Click"))
    token = owner.begin_call("Click")
    owner._press_seq += 1  # 钩子迟到的计数
    import pytest

    with pytest.raises(control.ControlBlocked):
        owner.checkpoint(token)
    assert owner.status()["state"] == "user"


def test_leaked_press_without_checkpoint_returns_control_at_end(monkeypatch):
    owner = ready_controller()
    owner._visual_armed = True
    token = owner.begin_call("Click")
    owner._press_seq += 1
    owner.end_call(token)
    assert owner.status()["state"] == "user"


def test_end_call_keeps_deadline_so_hooks_never_misread_a_dead_watchdog():
    # 钩子读到旧的 _suppress=True 后再读到清零的 deadline，会误触 fail_open
    owner = ready_controller()
    owner._visual_armed = True
    token = owner.begin_call("Click")
    assert owner._suppress and owner._deadline > 0
    owner.end_call(token)
    assert not owner._suppress
    assert owner._deadline > 0
    assert not owner._emergency


def test_begin_call_notifies_when_it_turns_to_user(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(control.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    owner._visual_armed = True
    seen = []
    owner.subscribe(lambda status: seen.append(status["state"]))
    owner.end_call(owner.begin_call("Click"))
    clock[0] = owner._lease_until + 0.1
    enable = owner.input_ledger.enable

    def enable_with_wheel():
        enable()
        _mouse(owner, 0x20A, mouse_data=120 << 16)

    monkeypatch.setattr(owner.input_ledger, "enable", enable_with_wheel)
    import pytest

    with pytest.raises(control.ControlBlocked):
        owner.begin_call("Click")
    assert seen and seen[-1] == "user"  # 提示框收到了“用户在用”的通知


def test_begin_call_in_the_gap_rearms_and_failed_begin_disarms(monkeypatch):
    monkeypatch.setattr(control._user32, "CallNextHookEx", lambda *args: 7)
    owner = ready_controller()
    owner._visual_armed = True  # 提示框已亮（生产里由 arm_visible 设置）
    token = owner.begin_call("Type")
    owner.end_call(token)
    assert not owner._suppress
    token = owner.begin_call("Type")  # 租期内的下一次调用：先拦后查
    assert owner._suppress
    owner.checkpoint(token)
    owner.end_call(token)
    owner._pressed.add(0x41)  # 有键按着：这次开始失败
    import pytest

    with pytest.raises(control.ControlBlocked):
        owner.begin_call("Type")
    assert not owner._suppress  # 没开始执行就不能把拦截留着
    assert owner._active_calls == 0
