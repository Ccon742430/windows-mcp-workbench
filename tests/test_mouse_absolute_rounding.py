"""绝对坐标归一化必须让每个像素都精确命中。

Windows 把 MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK 的归一化坐标换回像素时截断取整：
像素 = 虚拟桌面左边界 + nx * 宽 // 65536。
旧公式 round(x * 65535 / (宽 - 1)) 让 (1,1)、(2,2)、(3,3) 落到了 (0,1)、(1,1)、(2,2)。
"""

import pytest

from windows_mcp.uia import core


def _windows_resolves(left: int, width: int, n: int) -> int:
    """Windows 的换算方式（截断）"""
    return left + n * width // 65536


@pytest.mark.parametrize(
    "rect",
    [
        (0, 0, 1920, 1080),          # 单屏 1920x1080
        (0, 0, 3840, 2160),          # 4K
        (-1920, -200, 5760, 1280),   # 主屏左上方还有一块副屏：负坐标
        (0, 0, 1, 1),                # 退化情形
    ],
)
def test_every_pixel_on_both_axes_round_trips(monkeypatch: pytest.MonkeyPatch, rect) -> None:
    left, top, width, height = rect
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(core, "GetVirtualScreenRect", lambda: rect)
    monkeypatch.setattr(core, "mouse_event", lambda flags, nx, ny, data, extra: sent.append((nx, ny)))

    # 横向扫一整行、纵向扫一整列，覆盖所有像素
    for x in range(left, left + width):
        core.AbsoluteMouseEvent(0, x, top)
    for y in range(top, top + height):
        core.AbsoluteMouseEvent(0, left, y)

    xs = [_windows_resolves(left, width, nx) for nx, _ in sent[:width]]
    ys = [_windows_resolves(top, height, ny) for _, ny in sent[width:]]
    assert xs == list(range(left, left + width))
    assert ys == list(range(top, top + height))
    assert all(0 <= nx <= 65535 and 0 <= ny <= 65535 for nx, ny in sent)
