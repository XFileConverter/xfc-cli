"""CLI tests against a temporary root with a small stdlib-only converter module."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from xfc_core import tomlw

from xfc_cli.main import run

PLUGIN = """
from xfc_core.converter import Converter, Result


class Plugin(Converter):
    def convert(self, job, progress):
        text = job.input.read_text()
        prefix = self.ctx.config["prefix"]
        if job.options["shout"]:
            text = text.upper()
        job.output.write_text(prefix + text)
        return Result(warnings=["demo warning"] if "warn" in text else [])
"""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "root"
    mod = root / "modules" / "conv" / "demo" / "1.0.0"
    (mod / "src" / "xfc_conv_demo").mkdir(parents=True)
    (mod / "src" / "xfc_conv_demo" / "__init__.py").write_text("")
    (mod / "src" / "xfc_conv_demo" / "plugin.py").write_text(PLUGIN)
    shout = {"type": "bool", "default": False, "label": "Upper case"}
    manifest = {
        "project": {
            "name": "xfc-conv-demo",
            "version": "1.0.0",
            "description": "demo",
            "requires-python": ">=3.13",
        },
        "tool": {
            "xfc": {
                "schema": 1,
                "id": "conv.demo",
                "kind": "converter",
                "platforms": ["linux", "macos", "windows"],
                "requires": {"xfc.core": ">=0"},
                "converter": {"entry": "xfc_conv_demo.plugin:Plugin"},
                "formats": [
                    {"id": "text/plain", "extensions": ["txt"], "label": "Text"},
                    {
                        "id": "text/x-out",
                        "extensions": ["out"],
                        "label": "Output text",
                        "magic": [{"offset": 0, "hex": "3e"}],
                    },
                ],
                "conversions": [
                    {"from": ["text/plain"], "to": ["text/x-out"], "options": {"shout": shout}}
                ],
                "config": {
                    "schema-version": 1,
                    "fields": {"prefix": {"type": "str", "default": ">", "label": "Prefix"}},
                },
            }
        },
    }
    (mod / "pyproject.toml").write_text(tomlw.dumps(manifest))
    state = {
        "schema": 1,
        "modules": {"conv.demo": {"active": {"version": "1.0.0", "source": "registry:test"}}},
    }
    (root / "state").mkdir()
    (root / "state" / "installed.json").write_text(json.dumps(state))
    monkeypatch.setenv("XFC_ROOT", str(root))
    monkeypatch.delenv("XFC_SNAPSHOT", raising=False)
    return root


@pytest.fixture
def txt(tmp_path: Path) -> Path:
    p = tmp_path / "note.txt"
    p.write_text("hello")
    return p


def test_convert(root: Path, txt: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["convert", str(txt), "-t", "out"]) == 0
    assert txt.with_suffix(".out").read_text() == ">hello"
    assert "note.txt →" in capsys.readouterr().out
    assert run(["convert", str(txt), "-t", "out"]) == 1  # exists
    assert "already exists" in capsys.readouterr().err
    assert run(["convert", str(txt), "-t", "text/x-out", "--overwrite", "-O", "shout=yes"]) == 0
    assert txt.with_suffix(".out").read_text() == ">HELLO"


def test_convert_errors(root: Path, txt: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["convert", str(txt), "-t", "out", "-O", "nope=1"]) == 1
    assert "no step" in capsys.readouterr().err
    assert run(["convert", str(txt), "-t", "out", "-O", "bad"]) == 1
    assert "KEY=VALUE" in capsys.readouterr().err
    assert run(["convert", str(txt), "-t", "image/png"]) == 1
    assert "unknown format" in capsys.readouterr().err


def test_stdin_stdout(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"piped warn")))
    assert run(["convert", "-", "-f", "txt", "-t", "out", "-o", "-"]) == 0
    captured = capsysbinary.readouterr()
    assert captured.out == b">piped warn"
    assert b"demo warning" in captured.err


def test_several_inputs(root: Path, tmp_path: Path) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("a")
    b.write_text("b")
    outdir = tmp_path / "outs"
    outdir.mkdir()
    assert run(["convert", str(a), str(b), "-t", "out", "-o", str(outdir), "-q"]) == 0
    assert sorted(p.name for p in outdir.iterdir()) == ["a.out", "b.out"]


def test_detect_formats_routes_modules(
    root: Path, txt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["detect", str(txt)]) == 0
    assert "text/plain – Text [by extension]" in capsys.readouterr().out
    assert run(["formats", "--check"]) == 0
    out = capsys.readouterr().out
    assert "text/x-out" in out and "no conflicts" in out
    assert run(["routes", "txt", "out"]) == 0
    out = capsys.readouterr().out
    assert "[conv.demo 1.0.0]" in out and "-O shout=" in out
    assert run(["modules"]) == 0
    assert "conv.demo" in capsys.readouterr().out


def test_config(root: Path, txt: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["config", "set", "conv.demo", "prefix", ">>"]) == 0
    assert run(["config", "get", "conv.demo", "prefix"]) == 0
    assert capsys.readouterr().out.strip() == ">>"
    assert run(["config", "list"]) == 0
    assert "(changed)" in capsys.readouterr().out
    assert run(["convert", str(txt), "-t", "out"]) == 0
    assert txt.with_suffix(".out").read_text() == ">>hello"
    assert run(["config", "reset", "conv.demo"]) == 0
    assert run(["config", "get", "conv.demo", "nope"]) == 1


def test_no_root(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("XFC_ROOT", raising=False)
    assert run(["formats"]) == 1
    assert "XFC_ROOT" in capsys.readouterr().err
