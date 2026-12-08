"""A measurement rectangle stored independently of display size."""

from dataclasses import asdict, dataclass
import math
from typing import Optional


@dataclass(frozen=True)
class MeasurementRegion:
    x0: float
    y0: float
    x1: float
    y1: float

    def __post_init__(self) -> None:
        values = (self.x0, self.y0, self.x1, self.y1)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            raise ValueError("测温范围坐标无效")
        if not (0 <= self.x0 < self.x1 <= 1 and 0 <= self.y0 < self.y1 <= 1):
            raise ValueError("请在热图内选择有效的矩形区域")

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> Optional["MeasurementRegion"]:
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != {"x0", "y0", "x1", "y1"}:
            raise ValueError("测温范围必须包含矩形的四个坐标")
        region = cls(**raw)
        return None if region == cls(0, 0, 1, 1) else region

    def to_dict(self) -> dict:
        return asdict(self)

    def bounds(self, width: int, height: int) -> tuple[int, int, int, int]:
        # End coordinates are exclusive; tolerate floating point rounding at pixel edges.
        x0 = max(0, min(width - 1, math.floor(self.x0 * width + 1e-9)))
        y0 = max(0, min(height - 1, math.floor(self.y0 * height + 1e-9)))
        x1 = min(width, max(x0 + 1, math.ceil(self.x1 * width - 1e-9)))
        y1 = min(height, max(y0 + 1, math.ceil(self.y1 * height - 1e-9)))
        return x0, y0, x1, y1
