"""Agent 对话轨迹可视化：解析、归一化与本地 Web 查看器。

只依赖 Python 标准库，不调用任何模型 API。
"""

from .model import Span, Trace, finalize_trace
from .loader import TraceRegistry, load_trace_file
from .pi import parse_pi_events
from .generic import parse_generic_trace

__all__ = [
    "Span",
    "Trace",
    "finalize_trace",
    "TraceRegistry",
    "load_trace_file",
    "parse_pi_events",
    "parse_generic_trace",
]

__version__ = "1.0.0"
