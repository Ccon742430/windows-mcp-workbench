"""Shared pixel conversion for the control indicator and capture flash."""

from PIL import Image, ImageChops


def premultiplied_bgra(rgba_image: Image.Image, intensity: float) -> bytes:
    """Convert a PIL RGBA image to scaled, premultiplied BGRA bytes.

    Args:
        rgba_image: Source RGBA bitmap.
        intensity: Opacity multiplier for the layered window.

    Returns:
        Premultiplied BGRA pixels in row-major order.
    """
    # 逐像素运算交给 Pillow 的 C 实现：原来的纯 Python 循环处理一帧全屏（1920x1080）
    # 要 0.5~0.8 秒且一直占着 GIL，截图闪光框每换一档亮度就算一帧，截图后几秒内
    # 会拖慢同进程的 UIA 遍历和提示框线程。整数算法与原来逐字节一致：
    #   alpha' = alpha * int(intensity * 255) // 255（intensity >= 1 时不缩放）
    #   color' = color * alpha' // 255（alpha' 为 0 时颜色自然为 0，透明像素 RGB 也归零）
    # ImageChops.multiply 算的正是 a * b // 255，alpha 缩放用 point 查表。
    red, green, blue, alpha = rgba_image.split()
    if intensity < 1.0:
        scale = int(intensity * 255)
        alpha = alpha.point([(value * scale) // 255 for value in range(256)])
    red, green, blue = (ImageChops.multiply(band, alpha) for band in (red, green, blue))
    # 按 B、G、R、A 的顺序合成后原样输出字节，得到的就是 BGRA 排列
    return Image.merge("RGBA", (blue, green, red, alpha)).tobytes()
