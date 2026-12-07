"""命令行入口：列表、导出与错误退出码。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from traceview.cli import main


def test_list_samples(capsys) -> None:
    assert main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "login-orders-session" in out
    assert "multi-agent-review" in out
    assert "轮次" in out


def test_list_includes_extra_events(tmp_path: Path, pi_sample: Path, capsys) -> None:
    copy = tmp_path / "another-session.events.jsonl"
    shutil.copyfile(pi_sample, copy)
    assert main(["--list", "--events", str(copy)]) == 0
    out = capsys.readouterr().out
    assert "another-session" in out
    assert "login-orders-session" in out


def test_list_reports_bad_extra_file(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "missing.events.jsonl"
    assert main(["--list", "--events", str(missing)]) == 0
    err = capsys.readouterr().err
    assert "跳过" in err


def test_export_generic_trace(tmp_path: Path) -> None:
    output = tmp_path / "out" / "trace.json"
    assert main(["--trace-id", "multi-agent-review", "--export", str(output)]) == 0
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["schema"] == "trace/v1"
    assert len(data["spans"]) == 15
    assert data["stats"]["rounds"] == 2


def test_export_unknown_trace(tmp_path: Path, capsys) -> None:
    output = tmp_path / "trace.json"
    assert main(["--trace-id", "nope", "--export", str(output)]) == 2
    assert "未找到轨迹" in capsys.readouterr().err
    assert not output.exists()


def test_export_first_extra_file(tmp_path: Path, pi_sample: Path) -> None:
    copy = tmp_path / "copied.events.jsonl"
    shutil.copyfile(pi_sample, copy)
    output = tmp_path / "copied.json"
    assert main(["--events", str(copy), "--export", str(output)]) == 0
    data = json.loads(output.read_text(encoding="utf-8"))
    # 没有 --trace-id 时导出第一个额外文件。
    assert data["trace_id"] == "copied"
    assert data["stats"]["llm_calls"] == 8
