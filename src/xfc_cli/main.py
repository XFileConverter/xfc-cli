"""XFileConverter command-line interface.

Entry point, declared in pyproject.toml under [tool.xfc.entrypoint]. It runs inside a root
(``XFC_ROOT``), started by the launcher or, in development, by ``./xfcdev.py run``.
"""

from __future__ import annotations

import argparse
import difflib
import os
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import xfc_core
from xfc_core import config as xconfig
from xfc_core.engine import ConversionReport, Engine, ProgressEvent
from xfc_core.errors import DetectionError, NoRouteError, UnknownFormatError, XfcError
from xfc_core.formats import Catalog
from xfc_core.root import Root
from xfc_core.secrets import is_reference

from . import __version__, term
from . import modules as mod_cmds

PROG = "xfc-cli"
MODULE_ID = "entry.cli"
DEFAULTS: dict[str, Any] = {"color": "auto", "ask_to_update": True}

EXAMPLES = f"""\
examples:
  {PROG} convert photo.png -t webp          photo.png → photo.webp (next to it)
  {PROG} convert *.png -t jpg -o out/       several files into a folder
  {PROG} convert scan.tiff -t jpg -O quality=80
  {PROG} routes png webp                    how it is done, and its -O options
  {PROG} formats                            what the installed modules know
  {PROG} modules search image               modules to install
  {PROG} modules update                     install updates

Run '{PROG} COMMAND -h' for the options of one command.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Convert files between formats.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-V", "--version", action="store_true", help="show the versions and the folder"
    )
    parser.add_argument(
        "--color",
        choices=term.MODES,
        help="colours: auto (on a terminal, the default), always or never",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser(
        "convert",
        help="convert files",
        description="Convert files to another format.",
        epilog=f"example: {PROG} convert photo.png scan.tiff -t webp -o converted/",
    )
    p.add_argument("inputs", nargs="+", metavar="INPUT", help="input files ('-' = stdin)")
    p.add_argument(
        "-t", "--to", required=True, metavar="FORMAT", help="target format: id, alias or extension"
    )
    p.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="output file, or directory for several inputs ('-' = stdout; default: next to input)",
    )
    p.add_argument(
        "-f", "--from", dest="source", metavar="FORMAT", help="input format (skip detection)"
    )
    p.add_argument(
        "-O",
        "--opt",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="conversion option, repeatable (see 'xfc-cli routes'); MODULE.KEY targets one module",
    )
    p.add_argument("--overwrite", action="store_true", help="replace existing output files")
    p.add_argument("--via", action="append", default=[], metavar="MODULE", help="use this module")
    p.add_argument(
        "--without", action="append", default=[], metavar="MODULE", help="don't use this module"
    )
    p.add_argument("-q", "--quiet", action="store_true", help="no progress or warnings")

    p = sub.add_parser("detect", help="show the detected format of files")
    p.add_argument("files", nargs="+", metavar="FILE")

    p = sub.add_parser("formats", help="list known formats")
    p.add_argument(
        "--check", action="store_true", help="show conflicts between module declarations"
    )
    p.add_argument("--all", action="store_true", help="include internal formats")

    p = sub.add_parser("routes", help="show how FROM is converted to TO, and its options")
    p.add_argument("source", metavar="FROM")
    p.add_argument("target", metavar="TO")

    mod_cmds.add_parser(sub)

    p = sub.add_parser("config", help="show or change module settings")
    csub = p.add_subparsers(dest="action", metavar="ACTION", required=True)
    c = csub.add_parser("list", help="settings of a module (or of all modules)")
    c.add_argument("module", nargs="?")
    c = csub.add_parser("get", help="one setting")
    c.add_argument("module")
    c.add_argument("key")
    c = csub.add_parser("set", help="change a setting")
    c.add_argument("module")
    c.add_argument("key")
    c.add_argument("value")
    c = csub.add_parser("reset", help="back to the default (one setting or all)")
    c.add_argument("module")
    c.add_argument("key", nargs="?")
    return parser


def settings(root: Root) -> dict[str, Any]:
    """The CLI's own settings (``config set entry.cli …``), read leniently: a bad file or value
    falls back to the default instead of stopping every command."""
    values = dict(DEFAULTS)
    try:
        stored, _ = xconfig.read_stored(root, MODULE_ID)
    except XfcError:
        return values
    if stored.get("color") in term.MODES:
        values["color"] = stored["color"]
    if isinstance(stored.get("ask_to_update"), bool):
        values["ask_to_update"] = stored["ask_to_update"]
    return values


def _lenient_output() -> None:
    """File names that aren't valid UTF-8 come in as surrogate escapes (and a Windows console or
    pipe may not encode every character): print them as backslash escapes instead of failing
    after the work is done."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):  # not a TextIOWrapper, or closed
            pass


def run(argv: Sequence[str] | None = None) -> int:
    _lenient_output()
    try:
        code = _run(argv)
        sys.stdout.flush()  # a closed pipe shows here, not at exit with a traceback
        return code
    except BrokenPipeError:
        # the reader went away ('formats | head -1'): Python's documented recipe, so that the
        # interpreter's final flush doesn't complain either. Exit status 1 on every platform
        # (the Python docs' choice; a shell reports a SIGPIPE death as 141 instead).
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError):  # stdout has no file descriptor (tests, embedding)
            pass
        return 1


def _run(argv: Sequence[str] | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    term.setup(args.color or "auto")
    if args.version:
        return cmd_version()
    if args.command is None:
        parser.print_help()
        return 0
    try:
        root = Root.from_env()
    except XfcError as e:
        term.error(str(e))
        return 1
    conf = settings(root)
    if args.color is None and conf["color"] != "auto":
        term.setup(conf["color"])
    notice = None
    ask = False
    if args.command != "modules" and not getattr(args, "quiet", False) and sys.stderr.isatty():
        notice = mod_cmds.UpdateNotice(root)
        ask = conf["ask_to_update"]
    # the notice only follows a normal end (an error the CLI reports counts): never before a
    # traceback or after Ctrl+C
    code = _command(root, args)
    if notice is not None:
        if args.command == "config":  # it may just have changed ask_to_update
            ask = settings(root)["ask_to_update"]
        notice.finish(ask=ask and code != 130)
    return code


def _command(root: Root, args: argparse.Namespace) -> int:
    engine: Engine | None = None
    try:
        if args.command == "modules":
            return mod_cmds.cmd_modules(root, args)
        if args.command == "config":
            return cmd_config(root, args)
        with Engine(root) as engine:
            return COMMANDS[args.command](engine, args)
    except (NoRouteError, UnknownFormatError) as e:  # from 'routes'
        term.error(str(e))
        if isinstance(e, NoRouteError):
            hint = mod_cmds.install_hint(root, e.source, e.target)
        else:
            source, target = getattr(args, "source", None), getattr(args, "target", None)
            hint = mod_cmds.install_hint(root, source, target)
            if not hint and engine is not None:
                hint = suggest(engine.catalog, source, target)
        if hint:
            term.hint(hint)
        return 1
    except XfcError as e:
        term.error(str(e))
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        term.note(term.err("interrupted", "yellow"))
        return 130


def cmd_version() -> int:
    print(f"{PROG} {__version__}")
    print(f"xfc.core {xfc_core.__version__}")
    try:
        root = Root.from_env()
    except XfcError:
        return 0
    print(f"folder   {root.path}")
    return 0


def suggest(catalog: Catalog, *texts: str | None) -> str | None:
    """'did you mean …' for a format name nothing knows."""
    known: set[str] = set(catalog.aliases)
    for f in catalog:
        if not f.internal:
            known.add(f.id)
            known.update(f.extensions)
    for text in texts:
        if not text or text in catalog or catalog.by_extension(text):
            continue
        close = difflib.get_close_matches(text.lower().lstrip("."), sorted(known), n=3, cutoff=0.6)
        if close:
            return f"{text!r}: did you mean {' or '.join(close)}? ('{PROG} formats' lists them)"
    return None


# ---- convert --------------------------------------------------------------------------------


def _parse_options(items: list[str]) -> dict[str, str]:
    out = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise XfcError(f"option {item!r} is not KEY=VALUE")
        out[key.strip()] = value
    return out


def _progress_detail(e: ProgressEvent) -> str:
    dot = term.err.dot
    parts = [f"step {e.step + 1}/{e.steps}"] if e.steps > 1 else []
    parts.append(e.module)
    if e.message:
        parts.append(e.message)
    return f" {dot} ".join(parts)


def _names_directory(path: str) -> bool:
    """``out/`` (or ``out\\`` on Windows): the user means a directory, existing or not."""
    return path.endswith(tuple(s for s in (os.sep, os.altsep) if s))


def _key(path: Path) -> str:
    """Compares output paths: absolute, symlinks resolved, case folded where the OS does."""
    return os.path.normcase(str(path.resolve()))


def cmd_convert(engine: Engine, args: argparse.Namespace) -> int:
    options = _parse_options(args.opt)
    to_stdout = args.output == "-"
    total = len(args.inputs)
    if args.output and not to_stdout and _names_directory(args.output):
        try:
            Path(args.output).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise XfcError(f"can't create the directory {args.output}: {e.strerror or e}") from e
    if total > 1:
        if to_stdout:
            raise XfcError("several inputs can't all go to stdout")
        if args.output and not Path(args.output).is_dir():
            raise XfcError("with several inputs, --output must be an existing directory")
    status = term.Status(not args.quiet)
    cancel = threading.Event()
    done = failures = 0
    started = time.monotonic()
    written: dict[str, str] = {}  # output path (_key) -> the input it came from, in this run

    def on_progress(e: ProgressEvent) -> None:
        status.update(e.overall, _progress_detail(e))

    try:
        with tempfile.TemporaryDirectory(prefix="xfc-cli-") as tmp_name:
            tmp = Path(tmp_name)
            for n, name in enumerate(args.inputs):
                src = Path(name)
                if name == "-":
                    src = tmp / f"stdin-{n}"
                    with src.open("wb") as f:
                        shutil.copyfileobj(sys.stdin.buffer, f)
                if to_stdout:
                    dest: Path | None = tmp / f"out-{n}"
                    dest.mkdir()
                elif args.output:
                    dest = Path(args.output)
                elif name == "-":
                    raise XfcError("input from stdin needs --output (a file, or '-' for stdout)")
                else:
                    dest = None
                label = f"[{n + 1}/{total}] {name}" if total > 1 else name
                try:
                    planned = _planned_output(engine, src, args.to, dest)
                except XfcError:  # an unknown target: convert reports it
                    planned = None
                if planned is not None and _key(planned) in written:
                    # even with --overwrite: it would silently replace this run's own result
                    term.error(
                        f"{_shown(planned)} is already the output of "
                        f"{written[_key(planned)]} (give the inputs different names, "
                        "or convert them one by one)",
                        prefix=name,
                    )
                    failures += 1
                    continue
                status.start(label, f"starting{term.err.ellipsis}")
                try:
                    report = engine.convert(
                        src,
                        args.to,
                        dest,
                        source=args.source,
                        options=options,
                        overwrite=args.overwrite,
                        exclude=args.without,
                        via=args.via,
                        on_progress=on_progress,
                        cancel=cancel,
                    )
                except XfcError as e:
                    status.stop()
                    _convert_failed(engine, args, name, e)
                    failures += 1
                    continue
                except KeyboardInterrupt:
                    cancel.set()
                    raise
                status.stop()
                done += 1
                if not to_stdout:
                    for out in report.outputs:
                        written[_key(out)] = name
                if to_stdout:
                    for out in report.outputs:
                        with out.open("rb") as f:
                            shutil.copyfileobj(f, sys.stdout.buffer)
                    sys.stdout.buffer.flush()
                elif not args.quiet:
                    _print_report(name, src, report)
                if not args.quiet:
                    for w in report.warnings:
                        term.warning(w, prefix=name)
    finally:
        status.stop()
    if total > 1 and not args.quiet:
        e = term.err
        parts = [e(f"{done} converted", "green" if done else "dim")]
        if failures:
            parts.append(e(f"{failures} failed", "red", "bold"))
        term.note(f"{', '.join(parts)} in {term.duration(time.monotonic() - started)}")
    return 1 if failures else 0


def _planned_output(engine: Engine, src: Path, target: str, dest: Path | None) -> Path | None:
    """Where the engine will put the (single) output: ``dest``, or ``<stem>.<ext>`` in the
    directory ``dest`` or next to ``src``."""
    if dest is not None and not dest.is_dir():
        return dest.absolute()
    fmt = engine.catalog.find(target)
    return engine.default_output(src.absolute(), fmt.id, dest.absolute() if dest else None)


def _convert_failed(engine: Engine, args: argparse.Namespace, name: str, e: XfcError) -> None:
    term.error(str(e), prefix=name)
    hint = None
    if isinstance(e, NoRouteError):
        hint = mod_cmds.install_hint(engine.root, e.source, e.target)
    elif isinstance(e, (DetectionError, UnknownFormatError)):
        hint = mod_cmds.install_hint(engine.root, args.source or name, args.to)
        if not hint and isinstance(e, UnknownFormatError):
            hint = suggest(engine.catalog, args.to, args.source)
    if hint:
        term.hint(hint)


def _size_of(paths: Sequence[Path]) -> int | None:
    try:
        return sum(p.stat().st_size for p in paths)
    except OSError:
        return None


def _shown(path: Path) -> str:
    """A path as the user would type it: relative when it is below the working directory."""
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def _print_report(name: str, src: Path, report: ConversionReport) -> None:
    p = term.out
    outs = ", ".join(_shown(x) for x in report.outputs)
    facts = [f"{report.detection.format} {p.arrow} {report.target}"]
    before, after = _size_of([src]), _size_of(report.outputs)
    if before is not None and after is not None:
        facts.append(f"{term.size(before)} {p.arrow} {term.size(after)}")
    facts.append(f"{report.seconds:.2f}s")
    mark = p(p.ok, "green", "bold") + " " if p.enabled else ""
    print(f"{mark}{name} {p.arrow} {p(outs, 'bold')}  {p('(' + ', '.join(facts) + ')', 'dim')}")


# ---- inspection -----------------------------------------------------------------------------


def cmd_detect(engine: Engine, args: argparse.Namespace) -> int:
    p = term.out
    failures = 0
    for name in args.files:
        try:
            d = engine.detect(Path(name))
        except XfcError as e:
            term.error(str(e), prefix=name)
            hint = mod_cmds.install_hint(engine.root, name, None)
            if hint:
                term.hint(hint)
            failures += 1
            continue
        label = engine.catalog.get(d.format).label
        others = [c for c in d.candidates if c != d.format]
        extra = p(f"  (also possible: {', '.join(others)})", "dim") if others else ""
        print(
            f"{name}: {p(d.format, 'bold', 'cyan')}{f' – {label}' if label else ''} "
            f"{p(f'[by {d.method}]', 'dim')}{extra}"
        )
    return 1 if failures else 0


def cmd_formats(engine: Engine, args: argparse.Namespace) -> int:
    graph = engine.graph
    rows = [("FORMAT", "EXTENSIONS", "LABEL", "CONVERTS TO")]
    for f in engine.catalog:
        if f.internal and not args.all:
            continue
        targets = "" if f.internal else str(len(graph.reachable(f.id)))
        rows.append((f.id, " ".join(f.extensions), f.label, targets))
    term.table(rows)
    if args.check:
        for w in engine.catalog.warnings:
            print(f"{term.out('warning:', 'yellow', 'bold')} {w}")
        if not engine.catalog.warnings:
            print(term.out("no conflicts", "green"))
    return 0


def cmd_routes(engine: Engine, args: argparse.Namespace) -> int:
    p = term.out
    source = engine.catalog.find(args.source).id
    target = engine.catalog.find(args.target).id
    route = engine.plan(source, target)
    print(f"route: {p(str(route), 'bold')}  {p(f'(cost {route.cost:g})', 'dim')}")
    for i, step in enumerate(route.steps, 1):
        module = p(f"[{step.module} {step.version}]", "cyan")
        print(f"  {i}. {step.source} {p.arrow} {step.target}  {module}")
        for f in step.options.describe():
            bits = [f["type"], f"default {f['default']!r}"]
            if "min" in f or "max" in f:
                bits.append(f"{f.get('min', '')}..{f.get('max', '')}")
            if "choices" in f:
                bits.append("|".join(f["choices"]))
            help_text = f.get("label", "") + (f" – {f['help']}" if f.get("help") else "")
            opt = p(f"-O {f['name']}=…", "bold")
            print(f"       {opt}  {p('(' + ', '.join(bits) + ')', 'dim')}  {help_text}")
    return 0


def cmd_config(root: Root, args: argparse.Namespace) -> int:
    from xfc_core.modules import ModuleSet
    from xfc_core.state import Snapshot

    p = term.out
    modules = ModuleSet.load(Snapshot.from_env(root))
    if args.action == "list":
        targets = [modules.get(args.module)] if args.module else sorted(modules, key=lambda m: m.id)
        for m in targets:
            if m.manifest.config is None:
                if args.module:
                    print(f"{m.id} has no settings")
                continue
            # settings stored by an older version: the module migrates them with its own hook
            xconfig.migrate_in_module(root, m.manifest)
            values = xconfig.load_config(root, m.manifest)
            schema = m.manifest.config.fields
            shown = schema.redact(values)
            for key, f in schema.fields.items():
                mark = p("  (changed)", "yellow") if values[key] != f.default else ""
                print(f"{m.id} {p(key, 'bold')} = {shown[key]!r}{mark}  {p('– ' + f.label, 'dim')}")
        return 0
    m = modules.get(args.module)
    if m.manifest.config is None:
        raise XfcError(f"{m.id} has no settings")
    schema = m.manifest.config.fields
    xconfig.migrate_in_module(root, m.manifest)
    if args.action == "get":
        if args.key not in schema:
            raise XfcError(f"{m.id} has no setting {args.key!r}")
        print(schema.redact(xconfig.load_config(root, m.manifest))[args.key])
    elif args.action == "set":
        value = xconfig.set_value(root, m.manifest, args.key, args.value)
        field = schema.fields[args.key]
        if field.secret and value and not is_reference(value):
            term.warning(
                f"{args.key} is stored in plain text in "
                f"{root.config_file(m.id)}; store a reference instead, e.g.\n"
                f"  {PROG} modules secret set NAME   (then)   "
                f"{PROG} config set {m.id} {args.key} secret:NAME\n"
                "  or env:VARIABLE / file:PATH"
            )
    elif args.action == "reset":
        xconfig.reset_value(root, m.manifest, args.key)
    return 0


COMMANDS = {
    "convert": cmd_convert,
    "detect": cmd_detect,
    "formats": cmd_formats,
    "routes": cmd_routes,
}
