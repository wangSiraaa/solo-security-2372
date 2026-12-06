#!/usr/bin/env python3
"""匿名忙闲采样情节的仓库根入口（与 ``known_issues/rebook.py`` 同样可直接运行）。

用法::

    python3 sampling.py [输出目录]

它在同一采样服务入口上依次演示：D2/D3 修复回归、只变预约时间、
只改统计员可用场馆、最后一轮在途改约与迟到保密许可下的换房采样。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from caldesk.sampling_demo import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
