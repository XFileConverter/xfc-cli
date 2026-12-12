"""XFileConverter command-line interface.

Entry point, declared in pyproject.toml under [tool.xfc.entrypoint]. It runs inside a root
(``XFC_ROOT``), started by the launcher or, in development, by ``./xfcdev.py run``.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import threading
from collections.abc import Sequence
from pathlib import Path

from xfc_core import config as xconfig
from xfc_core.engine import ConversionReport, Engine, ProgressEvent
from xfc_core.errors import DetectionError, NoRouteError, UnknownFormatError, XfcError
from xfc_core.root import Root
from xfc_core.secrets import is_reference

from . import modules as mod_cmds

PROG = "xfc-cli"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description="Convert files between formats.")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser(
        "convert", help="convert files", description="Convert files to another format."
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
        help="conversion option, repeatable (see 'xfc routes'); MODULE.KEY targets one module",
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


def run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    notice = None
    try:
        root = Root.from_env()
        if args.command == "modules":
            return mod_cmds.cmd_modules(root, args)
        if not getattr(args, "quiet", False) and sys.stderr.isatty():
            notice = mod_cmds.UpdateNotice(root)
        if args.command == "config":
            return cmd_config(root, args)
        with Engine(root) as engine:
            return COMMANDS[args.command](engine, args)
    except (NoRouteError, UnknownFormatError) as e:  # from 'routes'
        print(f"{PROG}: error: {e}", file=sys.stderr)
        if isinstance(e, NoRouteError):
            hint = mod_cmds.install_hint(root, e.source, e.target)
        else:
            hint = mod_cmds.install_hint(
                root, getattr(args, "source", None), getattr(args, "target", None)
            )
        if hint:
            print(f"{PROG}: {hint}", file=sys.stderr)
        return 1
    except XfcError as e:
        print(f"{PROG}: error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"{PROG}: interrupted", file=sys.stderr)
        return 130
    finally:
        if notice is not None:
            notice.finish()


# ---- convert --------------------------------------------------------------------------------


class ProgressLine:
    """One updating status line on stderr (only on a terminal)."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled and sys.stderr.isatty()
        self.width = 0

    def __call__(self, e: ProgressEvent) -> None:
        if not self.enabled:
            return
        pct = f"{e.overall * 100:5.1f}%" if e.overall is not None else "  ...."
        text = f"{pct} step {e.step + 1}/{e.steps} [{e.module}] {e.message or ''}".rstrip()
        width = shutil.get_terminal_size().columns - 1
        text = text[:width]
        sys.stderr.write("\r" + text.ljust(self.width))
        sys.stderr.flush()
        self.width = len(text)

    def clear(self) -> None:
        if self.enabled and self.width:
            sys.stderr.write("\r" + " " * self.width + "\r")
            sys.stderr.flush()
            self.width = 0


def _parse_options(items: list[str]) -> dict[str, str]:
    out = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise XfcError(f"option {item!r} is not KEY=VALUE")
        out[key.strip()] = value
    return out


def cmd_convert(engine: Engine, args: argparse.Namespace) -> int:
    options = _parse_options(args.opt)
    to_stdout = args.output == "-"
    if len(args.inputs) > 1:
        if to_stdout:
            raise XfcError("several inputs can't all go to stdout")
        if args.output and not Path(args.output).is_dir():
            raise XfcError("with several inputs, --output must be an existing directory")
    progress = ProgressLine(not args.quiet)
    cancel = threading.Event()
    failures = 0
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
                    on_progress=progress,
                    cancel=cancel,
                )
            except XfcError as e:
                progress.clear()
                print(f"{PROG}: {name}: {e}", file=sys.stderr)
                hint = None
                if isinstance(e, NoRouteError):
                    hint = mod_cmds.install_hint(engine.root, e.source, e.target)
                elif isinstance(e, (DetectionError, UnknownFormatError)):
                    hint = mod_cmds.install_hint(engine.root, args.source or name, args.to)
                if hint:
                    print(f"{PROG}: {hint}", file=sys.stderr)
                failures += 1
                continue
            except KeyboardInterrupt:
                cancel.set()
                progress.clear()
                raise
            progress.clear()
            if to_stdout:
                for out in report.outputs:
                    with out.open("rb") as f:
                        shutil.copyfileobj(f, sys.stdout.buffer)
                sys.stdout.buffer.flush()
            elif not args.quiet:
                _print_report(name, report)
            if not args.quiet:
                for w in report.warnings:
                    print(f"{PROG}: {name}: warning: {w}", file=sys.stderr)
    return 1 if failures else 0


def _print_report(name: str, report: ConversionReport) -> None:
    outs = ", ".join(str(p) for p in report.outputs)
    print(f"{name} → {outs}  ({report.detection.format} → {report.target}, {report.seconds:.2f}s)")


# ---- inspection -----------------------------------------------------------------------------


def cmd_detect(engine: Engine, args: argparse.Namespace) -> int:
    failures = 0
    for name in args.files:
        try:
            d = engine.detect(Path(name))
        except XfcError as e:
            print(f"{name}: {e}", file=sys.stderr)
            failures += 1
            continue
        label = engine.catalog.get(d.format).label
        others = [c for c in d.candidates if c != d.format]
        extra = f"  (also possible: {', '.join(others)})" if others else ""
        print(f"{name}: {d.format}{f' – {label}' if label else ''} [by {d.method}]{extra}")
    return 1 if failures else 0


def _table(rows: list[tuple[str, ...]]) -> None:
    if not rows:
        return
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())


def cmd_formats(engine: Engine, args: argparse.Namespace) -> int:
    graph = engine.graph
    rows = [("FORMAT", "EXTENSIONS", "LABEL", "CONVERTS TO")]
    for f in engine.catalog:
        if f.internal and not args.all:
            continue
        targets = "" if f.internal else str(len(graph.reachable(f.id)))
        rows.append((f.id, " ".join(f.extensions), f.label, targets))
    _table(rows)
    if args.check:
        for w in engine.catalog.warnings:
            print(f"warning: {w}")
        if not engine.catalog.warnings:
            print("no conflicts")
    return 0


def cmd_routes(engine: Engine, args: argparse.Namespace) -> int:
    source = engine.catalog.find(args.source).id
    target = engine.catalog.find(args.target).id
    route = engine.plan(source, target)
    print(f"route: {route}  (cost {route.cost:g})")
    for i, step in enumerate(route.steps, 1):
        print(f"  {i}. {step.source} → {step.target}  [{step.module} {step.version}]")
        for f in step.options.describe():
            bits = [f["type"], f"default {f['default']!r}"]
            if "min" in f or "max" in f:
                bits.append(f"{f.get('min', '')}..{f.get('max', '')}")
            if "choices" in f:
                bits.append("|".join(f["choices"]))
            help_text = f.get("label", "") + (f" – {f['help']}" if f.get("help") else "")
            print(f"       -O {f['name']}=…  ({', '.join(bits)})  {help_text}")
    return 0


def cmd_config(root: Root, args: argparse.Namespace) -> int:
    from xfc_core.modules import ModuleSet
    from xfc_core.state import Snapshot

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
                mark = "" if values[key] == f.default else "  (changed)"
                print(f"{m.id} {key} = {shown[key]!r}{mark}  – {f.label}")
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
            print(
                f"{PROG}: warning: {args.key} is stored in plain text in "
                f"{root.config_file(m.id)}; store a reference instead, e.g.\n"
                f"  {PROG} modules secret set NAME   (then)   "
                f"{PROG} config set {m.id} {args.key} secret:NAME\n"
                "  or env:VARIABLE / file:PATH",
                file=sys.stderr,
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
