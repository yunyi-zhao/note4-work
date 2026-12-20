"""各模块执行 AI 改动后的结果。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ApplyResult:
    changes: list[str] = field(default_factory=list)  # 给屏幕和网页看的简短描述
    skipped: list[str] = field(default_factory=list)
    created: dict[int, int] = field(default_factory=dict)  # 第几个改动 → 新建（或改了时间）的 id
