"""两张截图像不像：同一个页面连着截两次、手工框的边界差几个像素或多截了几列，也要认出来。

12-22 用真实截图试过：两张都缩到一样大直接比，边界偏几个像素分数就塌下去（近似图只有 0.33~0.86）。
同一台电脑截的图比例一样，所以两张按同一个倍数缩小，拿小的那张（四边各去掉一点）在大的那张里平移着找。
"""
from pathlib import Path

import numpy as np
from PIL import Image

SIDE = 200  # 两张里最宽的缩到这么多像素
MAX_HEIGHT = 500
EDGE = 0.08  # 四边各去掉这么多再去找：截图的边界每次都不一样
FLAT = 1.0  # 明暗差不到这么多：几乎一片空白，比不出来
SIZE_RATIO = 0.6  # 宽、高都至少有对方的这么多才比：差得多的在聊天里一眼就分得开


def _slide(area: np.ndarray, piece: np.ndarray) -> float:
    """piece 在 area 里平移着找，最像的那处的归一化相关（同 cv2 的 TM_CCOEFF_NORMED，后台没装 cv2）。"""
    h, w = piece.shape
    if area.shape[0] < h or area.shape[1] < w:
        return 0.0
    piece = piece - piece.mean()
    norm = float(np.sqrt((piece ** 2).sum()))
    area = area - area.mean()
    size = [n + m for n, m in zip(area.shape, piece.shape)]
    cross = np.fft.irfft2(np.fft.rfft2(area, size) * np.conj(np.fft.rfft2(piece, size)), size)
    cross = cross[:area.shape[0] - h + 1, :area.shape[1] - w + 1]

    def windows(values: np.ndarray) -> np.ndarray:
        total = np.pad(values.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
        return total[h:, w:] - total[:-h, w:] - total[h:, :-w] + total[:-h, :-w]

    spread = windows(area ** 2) - windows(area) ** 2 / (h * w)
    scores = np.where(spread > FLAT ** 2 * h * w, cross / (np.sqrt(np.maximum(spread, 1e-6)) * max(norm, 1e-6)), 0.0)
    return float(scores.max())


def alike(first: Path, second: Path) -> float:
    """0~1，越大越像。打不开、大小差得多的返回 0；两张都几乎一片空白的返回 1（分不出来）。"""
    try:
        with Image.open(first) as a, Image.open(second) as b:
            wide, high = max(a.width, b.width), max(a.height, b.height)
            if min(a.width, b.width) < wide * SIZE_RATIO or min(a.height, b.height) < high * SIZE_RATIO:
                return 0.0
            scale = min(1.0, SIDE / wide, MAX_HEIGHT / high)
            small = []
            for image in (a, b):
                size = max(8, round(image.width * scale)), max(8, round(image.height * scale))
                image.draft("L", (size[0] * 2, size[1] * 2))
                small.append(np.asarray(image.convert("L").resize(size, Image.Resampling.BOX, reducing_gap=2.0), dtype=float))
    except (OSError, ValueError, Image.DecompressionBombError):
        return 0.0
    blank = [image.std() < FLAT for image in small]
    if any(blank):
        return float(all(blank) and abs(small[0].mean() - small[1].mean()) < 5)

    def inner(image: np.ndarray) -> np.ndarray:
        dy, dx = max(1, round(image.shape[0] * EDGE)), max(1, round(image.shape[1] * EDGE))
        return image[dy:-dy, dx:-dx]

    return max(_slide(small[0], inner(small[1])), _slide(small[1], inner(small[0])))
