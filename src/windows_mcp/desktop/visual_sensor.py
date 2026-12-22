"""只在采样线程使用的局部取图和识别。原始像素不跨线程，也不写盘。"""

import ctypes
from contextlib import ExitStack, contextmanager
from ctypes import wintypes

import cv2
import numpy as np
import win32con
from fastmcp.exceptions import ToolError

from windows_mcp.desktop import flash_overlay as gdi

_dll = ctypes.WinDLL("gdi32", use_last_error=True)
_dll.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
_dll.BitBlt.restype = wintypes.BOOL
_dll.GdiFlush.argtypes = []
_dll.GdiFlush.restype = wintypes.BOOL


@contextmanager
def open_region(bounds):
    """整次运行复用一块从上到下排列的 32 位位图，在分配线程内释放所有句柄。"""
    left, top, right, bottom = bounds
    width, height = right - left, bottom - top
    with ExitStack() as cleanup:
        screen = gdi._user32.GetDC(None)
        if not screen:
            raise ToolError("No desktop device context.")
        cleanup.callback(gdi._user32.ReleaseDC, None, screen)
        memory = gdi._gdi32.CreateCompatibleDC(screen)
        if not memory:
            raise ToolError("Could not create a capture context.")
        cleanup.callback(gdi._gdi32.DeleteDC, memory)
        info = gdi._BITMAPINFO()
        header = info.bmiHeader
        header.biSize = ctypes.sizeof(header)
        header.biWidth, header.biHeight = width, -height
        header.biPlanes, header.biBitCount = 1, 32
        bits = ctypes.c_void_p()
        bitmap = gdi._gdi32.CreateDIBSection(
            screen, ctypes.byref(info), 0, ctypes.byref(bits), None, 0
        )
        if not bitmap:
            raise ToolError("Could not allocate the capture bitmap.")
        cleanup.callback(gdi._gdi32.DeleteObject, bitmap)
        previous = gdi._gdi32.SelectObject(memory, bitmap)
        if not previous or not bits.value:
            raise ToolError("Could not select the capture bitmap.")
        cleanup.callback(gdi._gdi32.SelectObject, memory, previous)
        buffer = (ctypes.c_ubyte * (width * height * 4)).from_address(bits.value)
        pixels = np.frombuffer(buffer, dtype=np.uint8).reshape(height, width, 4)

        def grab():
            # 直接读 DIB 前必须等 GDI 完成本次写入。失败时绝不沿用上一张图。
            if (
                not _dll.BitBlt(memory, 0, 0, width, height, screen, left, top, win32con.SRCCOPY)
                or not _dll.GdiFlush()
            ):
                raise ToolError("Screen capture failed. Discarded the frame.")
            return pixels

        yield grab


def _color(mask, minimum, unique):
    """找最大连通色块。空心图标的重心可能落在背景上，改选最近的实色像素。"""
    if cv2.countNonZero(mask) < minimum:
        return 0, None
    count, labels, stats, centers = cv2.connectedComponentsWithStats(mask, connectivity=8)
    areas = stats[1:count, cv2.CC_STAT_AREA]
    best = int(areas.argmax()) + 1
    size = int(areas[best - 1])
    if size < minimum or (unique and np.count_nonzero(areas >= minimum) != 1):
        return size, None
    x, y = (round(float(n)) for n in centers[best])
    if labels[y, x] != best:
        left, top, width, height = (int(n) for n in stats[best, :4])
        ys, xs = np.nonzero(labels[top : top + height, left : left + width] == best)
        x0, y0 = centers[best]
        nearest = ((xs + left - x0) ** 2 + (ys + top - y0) ** 2).argmin()
        x, y = int(xs[nearest]) + left, int(ys[nearest]) + top
    return size, (x, y)


class Detector:
    """一个检测器只保存自身的首帧基准，禁止保留指向临时位图的视图。"""

    def __init__(self, rule, bounds):
        self.rule = rule
        self.origin = bounds[:2]
        self.reference = None
        if rule.color:
            bgr = bytes.fromhex(rule.color[1:])[::-1]
            self.low = tuple(max(0, c - rule.tolerance) for c in bgr) + (0,)
            self.high = tuple(min(255, c + rule.tolerance) for c in bgr) + (255,)

    def _crop(self, pixels, rect):
        x, y = self.origin
        left, top, right, bottom = rect
        return pixels[top - y : bottom - y, left - x : right - x]

    def _match_icon(self, image, pixels):
        rule = self.rule
        if self.reference is None:
            source = self._crop(pixels, rule.template)
            self.reference = cv2.cvtColor(source, cv2.COLOR_BGRA2BGR)
            if max(cv2.meanStdDev(self.reference)[1].flat) < 3:
                raise ToolError("Template needs visible texture. Use a color rule for flat areas.")
        scores = cv2.matchTemplate(
            cv2.cvtColor(image, cv2.COLOR_BGRA2BGR), self.reference, cv2.TM_CCOEFF_NORMED
        )
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        w, h = self.reference.shape[1], self.reference.shape[0]
        if score < rule.min_score:
            return score, None
        if rule.action in ("click", "signal", "done"):
            # 相隔足够远的多个高分位置存在歧义，拒绝随意点击其中一个。
            scores[max(0, y - h // 2) : y + h // 2 + 1, max(0, x - w // 2) : x + w // 2 + 1] = -1
            if cv2.minMaxLoc(scores)[1] >= rule.min_score:
                return score, None
        return score, (x + w // 2, y + h // 2)

    def read(self, pixels):
        rule = self.rule
        image = self._crop(pixels, rule.region)
        height, width = image.shape[:2]
        center = image[height // 2, width // 2, :3]
        rgb = "#" + bytes(center[::-1]).hex().upper()
        if rule.color:
            mask = cv2.inRange(image, self.low, self.high)
            value, point = _color(mask, rule.min_pixels, rule.action in ("click", "signal", "done"))
        elif rule.change:
            if self.reference is None:
                self.reference = image.copy()
            diff = cv2.absdiff(image, self.reference)
            similar = cv2.inRange(diff, (0, 0, 0, 0), (rule.tolerance,) * 3 + (255,))
            value = width * height - cv2.countNonZero(similar)
            point = (width // 2, height // 2) if value >= rule.min_pixels else None
        else:
            value, point = self._match_icon(image, pixels)
        if point is not None:
            point = (rule.region[0] + point[0], rule.region[1] + point[1])
        threshold = rule.min_score if rule.template else rule.min_pixels
        ambiguous = point is None and value >= threshold
        return round(value, 4), point, rgb, ambiguous
