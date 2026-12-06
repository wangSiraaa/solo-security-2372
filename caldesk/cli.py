"""命令行入口：

* ``python -m caldesk.cli cost``                 —— 向用户公开的代价说明
* ``python -m caldesk.cli demo <输出目录>``      —— 跑通题面完整情节并落盘 ICS
* ``python -m caldesk.cli sample [输出目录]``    —— 匿名忙闲采样情节
  （许可台账/合规场馆/预算/终轮改约竞争），落盘仅含聚合的采样记录
"""

from __future__ import annotations

import sys
from pathlib import Path

from .policy import describe_costs


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv or argv[0] == "cost":
        print(describe_costs())
        return 0
    if argv[0] == "demo":
        out = Path(argv[1]) if len(argv) > 1 else Path("sample_calendars")
        # 延迟导入，避免纯查价时加载整套依赖
        from .scenario import run_scenario
        result = run_scenario(out)
        print(result)
        return 0
    if argv[0] in ("sample", "sampling"):
        out = argv[1] if len(argv) > 1 else "sampling_output"
        from .sampling_demo import main as sampling_main
        return sampling_main([out])
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
