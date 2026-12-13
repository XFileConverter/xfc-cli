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


def test_colors(root: Path, txt: Path, capsys: pytest.CaptureFixture[str], monkeypatch) -> None:  # type: ignore[no-untyped-def]
    assert run(["--color", "always", "convert", str(txt), "-t", "out"]) == 0
    assert "\033[" in capsys.readouterr().out
    assert run(["--color", "never", "convert", str(txt), "-t", "out", "--overwrite"]) == 0
    assert "\033[" not in capsys.readouterr().out
    # the CLI's own setting, overridden by --color
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "entry.cli.toml").write_text('schema-version = 1\ncolor = "always"\n')
    assert run(["formats"]) == 0
    assert "\033[" in capsys.readouterr().out
    assert run(["--color", "never", "formats"]) == 0
    assert "\033[" not in capsys.readouterr().out
    # a bad value falls back to the default instead of failing every command
    (root / "config" / "entry.cli.toml").write_text('schema-version = 1\ncolor = "pink"\n')
    monkeypatch.setenv("NO_COLOR", "1")
    assert run(["formats"]) == 0
    assert "\033[" not in capsys.readouterr().out


def test_report_and_summary(root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("a")
    b.write_text("b")
    (tmp_path / "b.out").write_text("in the way")
    assert run(["convert", str(a), str(b), "-t", "out"]) == 1
    c = capsys.readouterr()
    assert "a.txt → " in c.out and "1 B → 2 B" in c.out
    assert "b.txt: error: " in c.err and "already exists" in c.err
    assert "1 converted, 1 failed" in c.err


def test_did_you_mean(root: Path, txt: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["convert", str(txt), "-t", "outt"]) == 1
    assert "did you mean out?" in capsys.readouterr().err
    assert run(["routes", "txt", "text/x-ou"]) == 1
    assert "did you mean text/x-out?" in capsys.readouterr().err


def test_version(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import xfc_cli

    assert run(["--version"]) == 0
    text = capsys.readouterr().out
    assert f"xfc-cli {xfc_cli.__version__}" in text and "xfc.core" in text
    assert str(root) in text


def test_status_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from xfc_cli import term

    class Tty(io.StringIO):
        encoding = "utf-8"

        def isatty(self) -> bool:
            return True

    buf = Tty()
    monkeypatch.setattr(sys, "stderr", buf)
    monkeypatch.setattr(term, "_enable_windows_vt", lambda stream: True)  # no real console here
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    term.setup("auto")
    with term.Status() as status:
        status.start("photo.png", "starting")
        status.update(0.5, "step 1/2 · conv.pillow")
    text = buf.getvalue()
    assert "photo.png" in text and " 50%" in text and "conv.pillow" in text
    assert "━" * 12 in text
    assert text.endswith("\r\033[2K")  # the line is gone afterwards
    term.setup("never")
    buf.truncate(0)
    with term.Status() as status:
        status.start("x" * 300, "detail")
        status.update(0.25)
    line = buf.getvalue().split("\r")[1]
    assert "\033" not in line and len(line) < 300 and "…" in line


# ---- regressions ------------------------------------------------------------------------------


class Tty(io.StringIO):
    encoding = "utf-8"

    def isatty(self) -> bool:
        return True


class FakeNotice:
    """Stands in for the update notice: records how the command ended."""

    calls: list[bool] = []

    def __init__(self, root: object) -> None:
        pass

    def finish(self, ask: bool = False) -> None:
        FakeNotice.calls.append(ask)


@pytest.fixture
def notice(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    from xfc_cli import modules as mod_cmds

    FakeNotice.calls = []
    monkeypatch.setattr(mod_cmds, "UpdateNotice", FakeNotice)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)  # the notice needs a terminal
    return FakeNotice.calls


def test_ask_setting_applies_in_the_same_run(root: Path, notice: list[bool]) -> None:
    import tomllib

    # entry.cli itself, installed, with its real settings
    repo = Path(__file__).resolve().parent.parent
    manifest = tomllib.loads((repo / "pyproject.toml").read_text())
    manifest["tool"]["xfc"]["requires"] = {"xfc.core": ">=0"}
    version = manifest["project"]["version"]
    mod = root / "modules" / "entry" / "cli" / version
    (mod / "src" / "xfc_cli").mkdir(parents=True)
    (mod / "pyproject.toml").write_text(tomlw.dumps(manifest))
    state = json.loads((root / "state" / "installed.json").read_text())
    state["modules"]["entry.cli"] = {"active": {"version": version, "source": "registry:test"}}
    (root / "state" / "installed.json").write_text(json.dumps(state))

    assert run(["formats"]) == 0
    assert run(["config", "set", "entry.cli", "ask_to_update", "false"]) == 0
    assert notice == [True, False]  # not asked right after saying "don't ask"
    assert run(["config", "set", "entry.cli", "ask_to_update", "true"]) == 0
    assert notice[-1] is True


def test_no_question_before_a_traceback(
    root: Path, notice: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    from xfc_cli import main

    def boom(engine: object, args: object) -> int:
        raise RuntimeError("bug")

    monkeypatch.setitem(main.COMMANDS, "formats", boom)
    with pytest.raises(RuntimeError):
        run(["formats"])
    assert notice == []


def test_non_utf8_file_name(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from xfc_cli import main

    if sys.platform == "win32":
        pytest.skip("POSIX file names are bytes")
    name = os.fsdecode(str(tmp_path).encode() + b"/caf\xe9.txt")  # Latin-1, not UTF-8
    try:
        Path(name).write_text("hello")
    except (OSError, UnicodeEncodeError):
        pytest.skip("the file system wants valid names")
    assert run(["detect", name]) == 0
    text = capsys.readouterr().out
    assert "caf\\udce9.txt" in text and "text/plain" in text
    # the report after a conversion (a fake one: the name only matters for printing)
    out_name = Path(name).with_suffix(".out")
    out_name.write_text(">hello")

    class Report:
        detection = type("D", (), {"format": "text/plain"})()
        target, outputs, seconds = "text/x-out", [out_name], 0.1

    monkeypatch.setattr(main, "COMMANDS", {**main.COMMANDS, "detect": lambda e, a: 0})
    assert run(["detect", name]) == 0  # sets the streams up as a real run does
    main._print_report(name, Path(name), Report())  # type: ignore[arg-type]
    assert "caf\\udce9.out" in capsys.readouterr().out


def test_same_output_twice_in_one_run(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "x.txt").write_text("first")
    (tmp_path / "b" / "x.txt").write_text("second")
    outdir = tmp_path / "outs"
    outdir.mkdir()
    args = [str(tmp_path / "a" / "x.txt"), str(tmp_path / "b" / "x.txt"), "-o", str(outdir)]
    assert run(["convert", *args, "-t", "out", "--overwrite"]) == 1
    err = capsys.readouterr().err
    assert "is already the output of" in err and "1 converted, 1 failed" in err
    assert (outdir / "x.out").read_text() == ">first"  # not replaced by the second input
    # two inputs with one stem, next to each other
    (tmp_path / "y.txt").write_text("one")
    (tmp_path / "y.dat").write_text("two")
    both = [str(tmp_path / "y.txt"), str(tmp_path / "y.dat")]
    assert run(["convert", *both, "-f", "txt", "-t", "out"]) == 1
    assert (tmp_path / "y.out").read_text() == ">one"
    assert "is already the output of" in capsys.readouterr().err


def test_output_with_trailing_separator_is_a_directory(root: Path, txt: Path) -> None:
    import os

    newdir = txt.parent / "new" / "dir"
    assert run(["convert", str(txt), "-t", "out", "-o", str(newdir) + os.sep, "-q"]) == 0
    assert (newdir / "note.out").read_text() == ">hello"
    other = txt.parent / "several"
    b = txt.parent / "b.txt"
    b.write_text("b")
    assert run(["convert", str(txt), str(b), "-t", "out", "-o", f"{other}{os.sep}", "-q"]) == 0
    assert sorted(p.name for p in other.iterdir()) == ["b.out", "note.out"]


def test_broken_pipe(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Closed(io.StringIO):
        def write(self, s: str) -> int:
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(sys, "stdout", Closed())
    assert run(["formats"]) == 1  # no traceback


def test_confirm_asks_on_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    from xfc_cli import term

    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    term.setup("never")
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n\n"))
    assert term.confirm("Install now?", default=False) is True
    assert term.confirm("Install now?", default=True) is True  # empty answer: the default
    assert term.confirm("Install now?", default=True) is False  # end of input: no
    assert out.getvalue() == ""
    assert err.getvalue().count("Install now?") == 3


def test_interactive_needs_stdout_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    from xfc_cli import modules as mod_cmds

    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr(sys, "stderr", Tty())
    monkeypatch.setattr(sys, "stdout", Tty())
    assert mod_cmds._interactive()
    monkeypatch.setattr(sys, "stdout", io.StringIO())  # 'formats > list.txt', '-o - > out.webp'
    assert not mod_cmds._interactive()


def test_display_width(capsys: pytest.CaptureFixture[str]) -> None:
    from xfc_cli import term

    assert term.width("abc") == 3
    assert term.width("日本") == 4
    assert term.width("é") == 1  # e + combining acute
    assert term.width(term._cut("日本語のファイル名.png", 9, "…")) <= 9
    term.setup("never")
    term.table([("NAME", "X"), ("日本", "1"), ("abcdef", "2")])
    lines = capsys.readouterr().out.splitlines()
    assert [term.width(line.split(" ")[0]) for line in lines] == [4, 4, 6]
    # the second column starts in the same terminal column on every line
    assert {term.width(line[: line.rindex(" ") + 1]) for line in lines} == {8}
