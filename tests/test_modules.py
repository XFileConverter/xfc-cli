"""``xfc modules …`` against a temporary root and a small local registry."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import threading
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import xfc_core
from xfc_core import tomlw

from xfc_cli import modules as mod_cmds
from xfc_cli.main import run

CONVERTER = """
from xfc_core.converter import Converter, Result

class Plugin(Converter):
    def convert(self, job, progress):
        job.output.write_text(job.input.read_text()[::-1])
        return Result()
"""


def manifest(module_id: str, version: str, to: str = "text/x-rev") -> dict:
    name = module_id.split(".", 1)[1]
    return {
        "project": {
            "name": f"xfc-conv-{name}",
            "version": version,
            "description": f"reverses text ({version})",
            "requires-python": ">=3.13",
            "dependencies": [],
        },
        "tool": {
            "xfc": {
                "schema": 1,
                "id": module_id,
                "kind": "converter",
                "platforms": ["linux", "macos", "windows"],
                "requires": {"xfc.core": ">=0"},
                "converter": {"entry": f"xfc_conv_{name}.plugin:Plugin"},
                "formats": [
                    {"id": "text/plain", "extensions": ["txt"]},
                    {"id": "text/x-rev", "extensions": ["rev"]},
                ]
                + (
                    [{"id": to, "extensions": [to.rsplit("-", 1)[1]]}] if to != "text/x-rev" else []
                ),
                "conversions": [{"from": ["text/plain"], "to": [to]}],
            }
        },
    }


class Registry:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.modules: dict[str, dict] = {}
        files = self.files

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                body = files.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Length", str(len(body or b"")))
                if body is not None:  # lets the manager cache it (offline fallback)
                    self.send_header("ETag", f'"{hashlib.sha256(body).hexdigest()}"')
                self.end_headers()
                self.wfile.write(body or b"")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.publish_index()

    @property
    def index_url(self) -> str:
        return self.url + "/index.json"

    def publish(self, module_id: str, version: str, to: str = "text/x-rev") -> None:
        data = manifest(module_id, version, to)
        package = data["project"]["name"].replace("-", "_")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("pyproject.toml", tomlw.dumps(data))
            z.writestr(f"src/{package}/__init__.py", "")
            z.writestr(f"src/{package}/plugin.py", CONVERTER)
        zb = buf.getvalue()
        sha = hashlib.sha256(zb).hexdigest()
        path = f"/dl/{module_id}/{version}/module.zip"
        self.files[path] = zb
        p, x = data["project"], data["tool"]["xfc"]
        normalized = {
            "schema": 1,
            "id": module_id,
            "kind": "converter",
            "name": p["name"],
            "version": version,
            "description": p["description"],
            "requires_python": ">=3.13",
            "dependencies": [],
            "assets": {"module.zip": {"sha256": sha, "size": len(zb)}},
            "xfc": x,
        }
        entry = self.modules.setdefault(
            module_id,
            {
                "id": module_id,
                "kind": "converter",
                "repo": f"XFileConverter/{p['name']}",
                "description": "reverses text",
                "tags": ["text"],
                "default": False,
                "platforms": ["linux", "macos", "windows"],
                "releases": [],
            },
        )
        entry["releases"].insert(
            0,
            {
                "version": version,
                "tag": f"v{version}",
                "prerelease": False,
                "url": "",
                "assets": {
                    "module.zip": {"url": self.url + path, "size": len(zb), "sha256": sha},
                    "xfc-manifest.json": {"url": self.url + "/m", "sha256": "x"},
                },
                "manifest": normalized,
            },
        )
        self.publish_index()

    def publish_index(self) -> None:
        conversions = [
            {"module": mid, **c}
            for mid, e in self.modules.items()
            for c in e["releases"][0]["manifest"]["xfc"]["conversions"]
        ]
        formats = {
            f["id"]: {
                "internal": False,
                "extensions": f.get("extensions", []),
                "declared_by": [mid],
            }
            for mid, e in self.modules.items()
            for f in e["releases"][0]["manifest"]["xfc"]["formats"]
        }
        index = {
            "schema": 1,
            "modules": self.modules,
            "formats": formats,
            "conversions": conversions,
        }
        self.files["/index.json"] = json.dumps(index).encode()


@pytest.fixture
def registry() -> Iterator[Registry]:
    r = Registry()
    yield r
    r.httpd.shutdown()


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: Registry) -> Path:
    root = tmp_path / "root"
    core = tmp_path / "xfc-core"
    shutil.copytree(Path(xfc_core.__file__).parent, core / "src" / "xfc_core")
    core_manifest = {
        "project": {
            "name": "xfc-core",
            "version": xfc_core.__version__,
            "description": "core",
            "requires-python": ">=3.13",
        },
        "tool": {
            "xfc": {
                "schema": 1,
                "id": "xfc.core",
                "kind": "core",
                "platforms": ["linux", "macos", "windows"],
            }
        },
    }
    (core / "pyproject.toml").write_text(tomlw.dumps(core_manifest))
    (root / "state").mkdir(parents=True)
    state = {
        "schema": 1,
        "modules": {
            "xfc.core": {
                "active": {"version": xfc_core.__version__, "source": "path", "path": "../xfc-core"}
            }
        },
    }
    (root / "state" / "installed.json").write_text(json.dumps(state))
    (root / "config").mkdir()
    (root / "config" / "xfc.manager.toml").write_text(
        f'schema-version = 1\nofficial_index = "{registry.index_url}"\n'
    )
    monkeypatch.setenv("XFC_ROOT", str(root))
    monkeypatch.delenv("XFC_SNAPSHOT", raising=False)
    return root


def out(capsys: pytest.CaptureFixture[str]) -> str:
    c = capsys.readouterr()
    return c.out + c.err


def test_install_list_update_uninstall(
    root: Path, registry: Registry, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry.publish("conv.rev", "1.0.0")
    assert run(["modules", "search", "rev"]) == 0
    assert "conv.rev" in out(capsys)
    assert run(["modules", "install", "conv.rev"]) == 1  # no terminal and no --yes
    assert "--yes" in out(capsys)
    assert run(["modules", "install", "conv.rev", "-y"]) == 0
    assert "installed conv.rev@1.0.0" in out(capsys)
    assert run(["modules"]) == 0
    listing = out(capsys)
    assert "conv.rev" in listing and "registry:official" in listing

    src = tmp_path / "a.txt"
    src.write_text("abc")
    assert run(["convert", str(src), "-t", "rev", "-q"]) == 0
    assert (tmp_path / "a.rev").read_text() == "cba"

    assert run(["modules", "check"]) == 0
    assert "up to date" in out(capsys)
    assert run(["modules", "check", "--exit-code"]) == 0
    assert "up to date" in out(capsys)
    registry.publish("conv.rev", "1.1.0")
    assert run(["modules", "check"]) == 0
    assert "conv.rev: 1.0.0 → 1.1.0 (update)" in out(capsys)
    assert run(["modules", "check", "--exit-code"]) == mod_cmds.EXIT_UPDATES
    assert "conv.rev: 1.0.0 → 1.1.0 (update)" in out(capsys)
    assert run(["modules", "update", "-y"]) == 0
    assert "installed conv.rev@1.1.0" in out(capsys)
    assert run(["modules", "info", "conv.rev"]) == 0
    info = out(capsys)
    assert "installed:   1.1.0" in info and "previous:    1.0.0" in info
    assert run(["modules", "rollback", "conv.rev"]) == 0
    assert "back at 1.0.0" in out(capsys)
    assert run(["modules", "unpin", "conv.rev"]) == 0
    assert run(["modules", "verify"]) == 0
    assert run(["modules", "uninstall", "conv.rev", "-y"]) == 0
    assert "removed conv.rev" in out(capsys)
    assert not (root / "modules" / "conv").exists()


def test_no_route_hint(root: Path, registry: Registry, tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    registry.publish("conv.rev", "1.0.0")
    # conv.other knows the text/x-rev format but can't produce it
    registry.publish("conv.other", "1.0.0", to="text/x-other")
    assert run(["modules", "install", "conv.other", "-y"]) == 0
    capsys.readouterr()
    src = tmp_path / "a.txt"
    src.write_text("abc")
    assert run(["convert", str(src), "-t", "text/x-rev"]) == 1
    text = out(capsys)
    assert "no conversion route" in text
    assert "install conv.rev for text/plain → text/x-rev: xfc-cli modules install conv.rev" in text


def test_hint_with_no_converter_installed(
    root: Path, registry: Registry, tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    # nothing installed knows .txt or "rev": the registry is asked by extension
    registry.publish("conv.rev", "1.0.0")
    src = tmp_path / "a.txt"
    src.write_text("abc")
    assert run(["convert", str(src), "-t", "rev"]) == 1
    text = out(capsys)
    assert "no installed module recognizes it" in text
    assert "install conv.rev for text/plain → text/x-rev" in text
    assert run(["routes", "txt", "rev"]) == 1
    assert "xfc-cli modules install conv.rev" in out(capsys)
    assert run(["convert", str(src), "-t", "nothing-knows-this"]) == 1
    assert "install conv.rev for text/plain:" in out(capsys)


def test_sources_and_secrets(root: Path, capsys, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    assert run(["modules", "source", "add-registry", "company", "https://c/index.json"]) == 0
    assert (
        run(["modules", "source", "add-module", "conv.x", "me/xfc-conv-x", "--token", "secret:me"])
        == 0
    )
    assert run(["modules", "source", "add-module", "conv.y", "me/y", "--token", "plain"]) == 1
    assert "reference" in out(capsys)
    assert run(["modules", "source", "list"]) == 0
    listing = out(capsys)
    assert "company" in listing and "me/xfc-conv-x" in listing and "official" in listing
    monkeypatch.setattr("sys.stdin", io.StringIO("tok123\n"))
    assert run(["modules", "secret", "set", "me"]) == 0
    assert "tok123" in (root / "config" / "secrets.toml").read_text()
    assert run(["modules", "source", "remove", "company"]) == 0
    assert run(["modules", "source", "remove", "conv.x"]) == 0
    assert run(["modules", "secret", "remove", "me"]) == 0
    assert "tok123" not in (root / "config" / "secrets.toml").read_text()


def test_update_notice(root: Path, registry: Registry, capsys) -> None:  # type: ignore[no-untyped-def]
    registry.publish("conv.rev", "1.0.0")
    run(["modules", "install", "conv.rev", "-y"])
    registry.publish("conv.rev", "1.1.0")
    capsys.readouterr()
    (root / "cache" / "xfc.manager" / "update-check.json").unlink()  # install checked just now
    notice = mod_cmds.UpdateNotice(mod_cmds.Root(root))  # no check on record: runs now
    notice.finish()
    assert "1 update available" in out(capsys)
    again = mod_cmds.UpdateNotice(mod_cmds.Root(root))  # checked just now: no new check
    assert again.thread is None
    again.finish()
    assert "1 update available" in out(capsys)
    (root / "config" / "xfc.manager.toml").write_text(
        "schema-version = 1\ncheck_interval_hours = 0\n"
    )
    off = mod_cmds.UpdateNotice(mod_cmds.Root(root))
    off.finish()
    assert out(capsys) == ""


def test_check_exit_code_offline(root: Path, registry: Registry, capsys) -> None:  # type: ignore[no-untyped-def]
    registry.publish("conv.rev", "1.0.0")
    assert run(["modules", "install", "conv.rev", "-y"]) == 0
    assert run(["modules", "check", "--exit-code"]) == 0
    capsys.readouterr()
    registry.httpd.shutdown()
    registry.httpd.server_close()
    # the cached index still answers, but it may be old: not a reliable "up to date"
    assert run(["modules", "check"]) == 0
    assert "offline" in out(capsys)
    assert run(["modules", "check", "--exit-code"]) == 1


def test_update_prompt(root: Path, registry: Registry, capsys, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    registry.publish("conv.rev", "1.0.0")
    run(["modules", "install", "conv.rev", "-y"])
    registry.publish("conv.rev", "1.1.0")
    (root / "cache" / "xfc.manager" / "update-check.json").unlink()
    capsys.readouterr()
    monkeypatch.setattr(mod_cmds, "_interactive", lambda: True)
    answers = io.StringIO("n\ny\n")
    monkeypatch.setattr("sys.stdin", answers)
    notice = mod_cmds.UpdateNotice(mod_cmds.Root(root))
    notice.finish(ask=True)  # declined
    c = capsys.readouterr()
    assert answers.tell() == 2
    # the question and everything around it go to stderr: stdout is the command's output
    assert c.out == ""
    assert "Install now? [y/N]" in c.err
    assert "conv.rev  1.0.0 → 1.1.0" in c.err and "ask_to_update false" in c.err
    # the same version is not asked about again: one line instead
    mod_cmds.UpdateNotice(mod_cmds.Root(root)).finish(ask=True)
    assert answers.tell() == 2 and "1 update available" in out(capsys)
    # a newer version asks again; yes installs it, reporting on stderr
    registry.publish("conv.rev", "1.2.0")
    (root / "cache" / "xfc.manager" / "update-check.json").unlink()
    mod_cmds.UpdateNotice(mod_cmds.Root(root)).finish(ask=True)
    c = capsys.readouterr()
    assert answers.tell() == 4
    assert c.out == "" and "installed conv.rev@1.2.0" in c.err
    # nothing left to announce
    mod_cmds.UpdateNotice(mod_cmds.Root(root)).finish(ask=True)
    assert out(capsys) == ""


def test_update_prompt_off(root: Path, registry: Registry, capsys, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    registry.publish("conv.rev", "1.0.0")
    run(["modules", "install", "conv.rev", "-y"])
    registry.publish("conv.rev", "1.1.0")
    (root / "cache" / "xfc.manager" / "update-check.json").unlink()
    capsys.readouterr()
    monkeypatch.setattr(mod_cmds, "_interactive", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # reading it would answer "no"
    mod_cmds.UpdateNotice(mod_cmds.Root(root)).finish(ask=False)
    text = out(capsys)
    assert "1 update available: xfc-cli modules update" in text and "Install now?" not in text


def _record(root: Path) -> dict:
    return json.loads((root / "cache" / "xfc.manager" / "update-check.json").read_text())


def test_failed_update_stays_pending(root: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    from types import SimpleNamespace as NS

    r = mod_cmds.Root(root)
    found = [("conv.a", "1.0.0", "2.0.0"), ("conv.b", "1.0.0", "2.0.0"), ("conv.c", None, "3.0")]
    mod_cmds._remember_check(r, found)
    plan = NS(
        changes=[
            NS(id="conv.a", current="1.0.0", version="2.0.0"),
            NS(id="conv.b", current="1.0.0", version="2.0.0"),
        ],
        runtime=[],
        held_back={},
    )

    class Manager:
        def stage(self, plan, progress):  # type: ignore[no-untyped-def]
            return NS(staged=["conv.a@2.0.0"], failed={"conv.b": "download failed"}, warnings=[])

        def activate(self, ids, live_ok):  # type: ignore[no-untyped-def]
            return NS(activated=[f"{i}@2.0.0" for i in ids], deferred={})

    assert mod_cmds._apply(r, Manager(), plan) == 1
    assert "download failed" in out(capsys)
    # conv.b failed and conv.c wasn't part of this update: both still pending
    assert _record(root)["updates"] == ["conv.b", "conv.c"]
    assert mod_cmds.UpdateNotice(r).updates == ["conv.b", "conv.c"]


def test_late_background_check_is_discarded(root: Path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    release = threading.Event()
    calls: list[str] = []

    class Manager:
        config = {"check_interval_hours": 24}

        def check_updates(self):  # type: ignore[no-untyped-def]
            calls.append("check")
            release.wait(10)
            return [type("U", (), {"id": "conv.x", "current": None, "target": "9.0"})()]

    monkeypatch.setattr(mod_cmds, "_manager", lambda root: Manager())
    monkeypatch.setattr(mod_cmds, "_interactive", lambda: True)
    monkeypatch.setattr(mod_cmds, "update_now", lambda *a, **k: pytest.fail("updated"))
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    r = mod_cmds.Root(root)
    mod_cmds._remember_check(r, [("conv.a", "1.0.0", "2.0.0")])
    data = _record(root)
    data["checked_at"] = 0  # due
    (root / "cache" / "xfc.manager" / "update-check.json").write_text(json.dumps(data))
    notice = mod_cmds.UpdateNotice(r)
    monkeypatch.setattr(notice, "WAIT", 0.05)
    notice.finish(ask=True)  # the check is still running: no question, the old news only
    text = out(capsys)
    assert "Install now?" not in text and "1 update available" in text
    before = _record(root)
    release.set()
    assert notice.thread is not None
    notice.thread.join(5)
    assert calls == ["check"]
    assert _record(root) == before  # the late result didn't overwrite the record
