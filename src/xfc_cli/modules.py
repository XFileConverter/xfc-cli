"""``xfc modules …``: install, update and manage modules, through the manager (xfc.manager).

The update policy of the CLI (xfc-manager DESIGN.md, M10):
- ``xfc modules check`` lists updates; ``xfc modules update [ID…]`` stages them, activates
  converters, formats and libraries at once, and core, manager and the CLI itself only when no
  other XFileConverter instance runs (otherwise at the next start).
  ``check --exit-code`` (installers, scripts) exits 0 when up to date, 10 when updates exist
  and 1 when a registry can't be reached (offline, also with cached data).
- Every ``check_interval_hours`` (manager setting, default 24, 0 = never) other commands check in
  the background. When updates exist, an interactive command asks once per new version whether to
  install them now (CLI setting ``ask_to_update``, default true); otherwise, and when the answer
  is no, it prints one line. Nothing is ever installed without a yes.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, TextIO

from xfc_core.errors import XfcError
from xfc_core.root import Root, atomic_write

from . import term

PROG = "xfc-cli"
EXIT_UPDATES = 10  # "modules check --exit-code": updates exist


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "modules",
        help="install, update and manage modules",
        description="Install, update and manage XFileConverter modules.",
    )
    ms = p.add_subparsers(dest="action", metavar="ACTION")

    ms.add_parser("list", help="installed modules (the default)")
    a = ms.add_parser("search", help="modules in the registries")
    a.add_argument("text", nargs="?", default="")
    a = ms.add_parser("info", help="details of a module")
    a.add_argument("module")
    a = ms.add_parser("check", help="list available updates")
    a.add_argument("modules", nargs="*", metavar="MODULE")
    a.add_argument(
        "--exit-code",
        action="store_true",
        help=f"exit {EXIT_UPDATES} when updates exist, 1 when the registries can't be reached",
    )

    a = ms.add_parser("install", help="install modules (ID, ID@VERSION or 'ID>=1.2')")
    a.add_argument("specs", nargs="+", metavar="MODULE")
    a.add_argument("-y", "--yes", action="store_true", help="don't ask")
    a = ms.add_parser("update", help="update modules (all if none are named)")
    a.add_argument("modules", nargs="*", metavar="MODULE")
    a.add_argument("-y", "--yes", action="store_true", help="don't ask")
    a = ms.add_parser("uninstall", help="remove modules")
    a.add_argument("modules", nargs="+", metavar="MODULE")
    a.add_argument("--purge", action="store_true", help="also delete their settings and data")
    a.add_argument("--force", action="store_true", help="even if other modules need them")
    a.add_argument("-y", "--yes", action="store_true", help="don't ask")
    ms.add_parser("activate", help="activate staged versions now (if nothing else runs)")

    a = ms.add_parser("rollback", help="go back to the previous version (and pin it)")
    a.add_argument("module")
    a = ms.add_parser("pin", help="keep a module at its current (or the given) version")
    a.add_argument("module")
    a.add_argument("version", nargs="?")
    a = ms.add_parser("unpin", help="let a pinned module update again")
    a.add_argument("module")
    a = ms.add_parser("channel", help="update channel of one module")
    a.add_argument("module")
    a.add_argument("channel", choices=["stable", "beta", "default"])

    a = ms.add_parser("link", help="use a module checkout (development)")
    a.add_argument("path")
    a = ms.add_parser("unlink", help="stop using a linked checkout")
    a.add_argument("module")

    ms.add_parser("verify", help="check the installed files")
    ms.add_parser("repair", help="fix unfinished installs and missing environments")
    a = ms.add_parser("gc", help="delete versions and downloads nothing uses")
    a.add_argument("--keep-uv-cache", action="store_true")

    s = ms.add_parser("source", help="registries and single-repo module sources")
    ss = s.add_subparsers(dest="source_action", metavar="ACTION", required=True)
    ss.add_parser("list", help="configured sources")
    b = ss.add_parser("add-registry", help="add a registry index")
    b.add_argument("name")
    b.add_argument("index", metavar="URL")
    b.add_argument("--priority", type=int, default=10)
    b.add_argument("--token", metavar="REF", help="env:NAME, file:PATH, keyring:NAME, secret:NAME")
    b = ss.add_parser("add-module", help="take one module from a GitHub repo")
    b.add_argument("module")
    b.add_argument("repo", metavar="OWNER/NAME")
    b.add_argument("--channel", choices=["stable", "beta"])
    b.add_argument("--token", metavar="REF")
    b.add_argument(
        "--confirm-core-override",
        action="store_true",
        help="allow replacing xfc.core, xfc.manager or an entry point",
    )
    b = ss.add_parser("remove", help="remove a registry (by name) or module source (by id)")
    b.add_argument("name")

    s = ms.add_parser("secret", help="tokens for secret:NAME references (config/secrets.toml)")
    ss = s.add_subparsers(dest="secret_action", metavar="ACTION", required=True)
    b = ss.add_parser("set", help="store a token (read from the terminal or stdin)")
    b.add_argument("name")
    b = ss.add_parser("remove", help="delete a token")
    b.add_argument("name")


def _manager(root: Root):  # type: ignore[no-untyped-def]
    try:
        from xfc_manager.manager import Manager
    except ImportError:
        raise XfcError(
            "the module manager (xfc.manager) is not installed in this XFileConverter folder"
        ) from None
    return Manager(root)


def _table(rows: list[tuple[str, ...]]) -> None:
    term.table(rows)


def _confirm(args: argparse.Namespace, question: str) -> bool:
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        raise XfcError("not asking without a terminal: add --yes")
    return term.confirm(question, default=True)


def _busy(text: str) -> term.Status:
    """A spinner on stderr while the registries are asked (stop it before printing)."""
    status = term.Status()
    status.start(text + term.err.ellipsis)
    return status


STAGES = {
    "download": "downloading",
    "verify": "verifying",
    "extract": "unpacking",
    "venv": "installing packages",
    "probe": "checking",
}


class StageProgress:
    """The manager's ``(module, stage, fraction)`` reports as a progress line per module."""

    def __init__(self, total: int) -> None:
        self.status = term.Status()
        self.total = total
        self.count = 0
        self.current: str | None = None

    def __call__(self, mid: str, stage: str, fraction: float | None) -> None:
        if mid != self.current:
            self.current = mid
            self.count += 1
            label = f"[{self.count}/{self.total}] {mid}" if self.total > 1 else mid
            self.status.start(label)
        what = STAGES.get(stage, stage)
        if stage == "download" and fraction is not None:
            self.status.update(fraction, what)
        else:  # a new stage: the bar only means something while downloading
            self.status.fraction = None
            self.status.update(None, what)

    def stop(self) -> None:
        self.status.stop()


def _painter(file: TextIO | None) -> term.Painter:
    return term.err if file is sys.stderr else term.out


def _print_plan(plan, file: TextIO | None = None) -> None:  # type: ignore[no-untyped-def]
    """``  id: old → new (reason)``: the format installers show to their users as it is.
    ``file`` defaults to stdout."""
    p = _painter(file)
    rows = [
        (c.id, str(c.current) if c.current else None, str(c.version), c.reason)
        for c in plan.changes
    ]
    rows += [(rc.id, rc.current, rc.version, "runtime") for rc in plan.runtime]
    for mid, cur, new, why in rows:
        was = f"{cur} {p.arrow} " if cur else ""
        print(f"  {p(mid, 'bold')}: {was}{p(new, 'green')} {p(f'({why})', 'dim')}", file=file)
    for mid, why in plan.held_back.items():
        print(f"  {p(mid, 'bold')}: {p(f'held back ({why})', 'yellow')}", file=file)


def _apply(root: Root, m, plan, file: TextIO | None = None) -> int:  # type: ignore[no-untyped-def]
    """Stages and activates ``plan`` with a progress line; prints the outcome to ``file``
    (default stdout)."""
    progress = StageProgress(len(plan.changes) + len(plan.runtime))
    try:
        staged = m.stage(plan, progress)
    finally:
        progress.stop()
    done = [r.split("@")[0] for r in staged.staged]
    with _busy("activating"):
        activated = m.activate(done, live_ok=True)
    _remember_pending(root, plan, done)
    return _report(staged, activated, file)


def _remember_pending(root: Root, plan, done: list[str]) -> None:  # type: ignore[no-untyped-def]
    """After an update: the check record keeps what is still pending, i.e. the planned updates
    that failed to stage and the recorded ones this update didn't touch (``update ID`` updates
    only some); what was staged is gone from it."""
    installed = set(done)
    pending = [f for f in _plan_updates(plan) if f[0] not in installed]
    planned = {f[0] for f in pending} | installed
    pending += [f for f in _recorded(_read_check(root)) if f[0] not in planned]
    _remember_check(root, pending)


def _report(staged, activated, file: TextIO | None = None) -> int:  # type: ignore[no-untyped-def]
    p = _painter(file)
    for ref in activated.activated:
        mark = p(p.ok, "green", "bold") + " " if p.enabled else ""
        print(f"{mark}installed {p(ref, 'bold')}", file=file)
    for mid, why in activated.deferred.items():
        print(f"staged {p(mid, 'bold')}: it becomes active at the next start ({why})", file=file)
    for w in staged.warnings:
        term.warning(w)
    for mid, err in staged.failed.items():
        term.error(err, prefix=mid)
    return 1 if staged.failed else 0


def cmd_modules(root: Root, args: argparse.Namespace) -> int:
    action = args.action or "list"
    if action == "list":
        return _list(root)
    m = _manager(root)
    match action:
        case "search":
            rows = [("MODULE", "LATEST", "KIND", "DESCRIPTION")]
            state = m.state()
            with _busy("searching the registries"):
                found = m.search(args.text)
            for e in found:
                latest = str(e.releases[0].version) if e.releases else "-"
                mark = " (installed)" if e.id in state.active() else ""
                rows.append((e.id, latest, e.kind, e.description + mark))
            _table(rows)
            if not found:
                print(f"no module matches {args.text!r}" if args.text else "no modules found")
            _warn_catalog(m)
        case "info":
            return _info(m, args.module)
        case "check":
            with _busy("checking for updates"):
                plan = m.plan_update(args.modules or None)
            if not plan:
                print(term.out("everything is up to date", "green"))
            _print_plan(plan)
            if plan and not args.exit_code:
                print(term.out(f"install with: {PROG} modules update", "dim"))
            _remember_check(root, _plan_updates(plan))
            stale = _warn_catalog(m)
            if args.exit_code:
                # for installers and scripts: cached data could hide updates, so it counts as failed
                return 1 if stale else EXIT_UPDATES if plan else 0
        case "install" | "update":
            with _busy("resolving" if action == "install" else "checking for updates"):
                if action == "install":
                    plan = m.plan_install(args.specs)
                else:
                    plan = m.plan_update(args.modules or None)
            if not plan:
                print("nothing to do" if action == "install" else "everything is up to date")
                _print_plan(plan)
                return 0
            print(term.out("These changes will be made:", "bold"))
            _print_plan(plan)
            if not _confirm(args, "Continue?"):
                return 1
            return _apply(root, m, plan)
        case "uninstall":
            if not _confirm(args, f"Remove {', '.join(args.modules)}?"):
                return 1
            removed = m.uninstall(args.modules, purge=args.purge, force=args.force)
            print(f"removed {', '.join(removed)}")
            with _busy("cleaning up"):
                m.gc(prune_uv_cache=False)
        case "activate":
            result = m.activate(live_ok=True)
            for ref in result.activated:
                print(f"activated {ref}")
            for mid, why in result.deferred.items():
                print(f"still staged: {mid} ({why})")
        case "rollback":
            print(f"{args.module} is back at {m.rollback(args.module)} (pinned; 'unpin' to undo)")
        case "pin":
            print(f"{args.module} pinned at {m.pin(args.module, args.version)}")
        case "unpin":
            m.unpin(args.module)
        case "channel":
            m.set_channel(args.module, None if args.channel == "default" else args.channel)
        case "link":
            print(f"linked {m.link(Path(args.path))}")
        case "unlink":
            restored = m.unlink(args.module)
            print(f"{args.module}: back to {restored}" if restored else f"removed {args.module}")
        case "verify":
            with _busy("verifying"):
                problems = m.verify()
            for p in problems:
                print(term.out(p, "red"))
            if not problems:
                print(term.out("all installed modules are complete", "green"))
            return 1 if problems else 0
        case "repair":
            for line in m.repair() or ["nothing to repair"]:
                print(line)
        case "gc":
            with _busy("cleaning up"):
                removed = m.gc(prune_uv_cache=not args.keep_uv_cache)
            print(f"removed {len(removed)} unused items")
        case "source":
            return _source(root, m, args)
        case "secret":
            return _secret(root, args)
    return 0


def _list(root: Root) -> int:
    from xfc_core.modules import ModuleSet
    from xfc_core.state import Snapshot

    modules = ModuleSet.load(Snapshot.from_env(root))
    try:
        state = _manager(root).state().modules
    except XfcError:
        state = {}
    rows = [("MODULE", "VERSION", "KIND", "SOURCE", "NOTE")]
    for mod in sorted(modules, key=lambda m: m.id):
        notes = []
        st = state.get(mod.id)
        if st is not None:
            if st.staged:
                notes.append(f"{st.staged.version} staged")
            if st.pinned:
                notes.append("pinned")
            if st.channel:
                notes.append(st.channel)
            if not st.requested:
                notes.append("dependency")
        rows.append((mod.id, mod.version, mod.manifest.kind, mod.record.source, ", ".join(notes)))
    _table(rows)
    for module_id, problem in modules.problems.items():
        term.error(problem, prefix=f"broken module {module_id}")
    return 0


def _info(m, module_id: str) -> int:  # type: ignore[no-untyped-def]
    with _busy("looking up " + module_id):
        info = m.info(module_id)
    print(term.out(module_id, "bold"))
    if info.entry is not None:
        e = info.entry
        print(f"  kind:        {e.kind}")
        print(f"  description: {e.description}")
        print(f"  repository:  https://github.com/{e.repo}")
        print(f"  source:      {e.source}")
        if e.deprecated:
            print(f"  deprecated:  {e.deprecated}")
        versions = ", ".join(
            f"{r.version}{' (pre-release)' if r.prerelease else ''}" for r in e.releases[:6]
        )
        print(f"  versions:    {versions or '-'}")
    st = info.state
    if st is not None and st.active is not None:
        print(f"  installed:   {st.active.version} ({st.active.source})")
        if st.staged:
            print(f"  staged:      {st.staged.version}")
        if st.previous:
            print(f"  previous:    {st.previous.version} (rollback target)")
        if st.pinned:
            print(f"  pinned:      {st.pinned}")
    else:
        print("  installed:   no")
    if info.manifest is not None:
        reqs = ", ".join(f"{k} {v}" for k, v in sorted(info.manifest.requires.items()))
        print(f"  requires:    {reqs or '-'}")
        convs = [
            f"{', '.join(c.sources)} → {', '.join(c.targets)}" for c in info.manifest.conversions
        ]
        if convs:
            print("  converts:")
            for line in convs:
                print(f"    {line}")
    return 0


def _warn_catalog(m) -> bool:  # type: ignore[no-untyped-def]
    """Prints the catalog's warnings; True when some source was served from the offline cache."""
    cat = m.catalog()
    for w in cat.warnings:
        term.warning(w)
    if cat.stale:
        term.note(term.err(f"offline: using cached data for {', '.join(cat.stale)}", "yellow"))
    return bool(cat.stale)


def _source(root: Root, m, args: argparse.Namespace) -> int:  # type: ignore[no-untyped-def]
    from xfc_manager.sources import ModuleSource, RegistrySource

    s = m.sources
    match args.source_action:
        case "list":
            rows = [("NAME", "KIND", "PRIORITY", "WHERE", "TOKEN")]
            for r in s.registries:
                rows.append((r.name, "registry", str(r.priority), r.index, r.token or ""))
            for mod in s.modules:
                rows.append((mod.id, "module", "-", mod.repo, mod.token or ""))
            _table(rows)
            return 0
        case "add-registry":
            s.add_registry(RegistrySource(args.name, args.index, args.priority, args.token))
        case "add-module":
            s.add_module(
                ModuleSource(
                    args.module, args.repo, args.channel, args.token, args.confirm_core_override
                )
            )
        case "remove":
            s.remove(args.name)
    s.save(root)
    return 0


def _secret(root: Root, args: argparse.Namespace) -> int:
    from xfc_manager.sources import set_secret

    if args.secret_action == "remove":
        set_secret(root, args.name, None)
        return 0
    if sys.stdin.isatty():
        value = getpass.getpass(f"token for secret:{args.name}: ")
    else:
        value = sys.stdin.readline()
    value = value.strip()
    if not value:
        raise XfcError("no token given")
    set_secret(root, args.name, value)
    print(f'stored; use it as token = "secret:{args.name}"')
    return 0


# ---- background update notice (M10) -------------------------------------------------------


def _check_file(root: Root) -> Path:
    return root.path / "cache" / "xfc.manager" / "update-check.json"


Found = list[tuple[str, str | None, str]]  # (module id, current version, new version)


def _plan_updates(plan) -> Found:  # type: ignore[no-untyped-def]
    found: Found = [
        (c.id, str(c.current) if c.current else None, str(c.version)) for c in plan.changes
    ]
    found += [(r.id, r.current, r.version) for r in plan.runtime]
    return found


def _read_check(root: Root) -> dict[str, Any]:
    try:
        data = json.loads(_check_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _recorded(data: dict[str, Any]) -> Found:
    """The updates a check record lists."""
    versions = data.get("versions") or {}
    found: Found = []
    for mid in data.get("updates", []):
        cur, new = (versions.get(mid) or [None, "?"])[:2]
        found.append((mid, cur, new))
    return found


def _remember_check(root: Root, found: Found, asked: list[str] | None = None) -> None:
    """Records a check: ``updates`` (ids), their ``versions`` and the ``asked`` updates
    ("id@version" the user already answered; kept while they are still the available ones)."""
    old = _read_check(root)
    refs = {f"{mid}@{new}" for mid, _, new in found}
    keep = [a for a in (asked if asked is not None else old.get("asked", [])) if a in refs]
    data = {
        "checked_at": time.time() if asked is None else old.get("checked_at", time.time()),
        "updates": [mid for mid, _, _ in found],
        "versions": {mid: [cur, new] for mid, cur, new in found},
        "asked": keep,
    }
    try:
        atomic_write(_check_file(root), json.dumps(data))
    except OSError:
        pass


def _interactive() -> bool:
    """A person at a terminal: stdin, stderr and stdout. With stdout redirected or piped
    (``convert … -o - > out.webp``, ``formats | less``) the command doesn't ask."""
    return all(term._isatty(s) for s in (sys.stdin, sys.stderr, sys.stdout))


class UpdateNotice:
    """Starts a background check when the last one is older than the configured interval. At the
    end of the command, when the last known check found updates, it asks whether to install them
    (once per new version, on a terminal) or prints one line.

    A check still running when the command ends is not waited for longer than ``WAIT`` seconds;
    its result is then discarded (the next command checks again) and nothing is asked, so it never
    overwrites what ``finish`` recorded nor runs alongside an update."""

    WAIT = 2.0

    def __init__(self, root: Root) -> None:
        self.root = root
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._finished = False
        data = _read_check(root)
        self.found: Found = _recorded(data)
        try:
            m = _manager(root)
            hours = int(m.config.get("check_interval_hours", 24))
        except XfcError:
            return
        if hours <= 0:
            self.found = []
            return
        if time.time() - float(data.get("checked_at", 0)) < hours * 3600:
            return
        self.thread = threading.Thread(target=self._check, args=(m,), daemon=True)
        self.thread.start()

    @property
    def updates(self) -> list[str]:
        return [mid for mid, _, _ in self.found]

    def _check(self, m) -> None:  # type: ignore[no-untyped-def]
        try:
            found = [
                (u.id, str(u.current) if u.current else None, str(u.target))
                for u in m.check_updates()
            ]
        except Exception:  # noqa: BLE001 - a background check never disturbs the command
            return
        with self._lock:
            if self._finished:  # too late: the command has ended
                return
            self.found = found
            _remember_check(self.root, found)

    def finish(self, ask: bool = False) -> None:
        if self.thread is not None:
            self.thread.join(timeout=self.WAIT)
        with self._lock:
            self._finished = True
            found = self.found
        if self.thread is not None and self.thread.is_alive():
            ask = False  # still checking: don't update alongside it
        if not found:
            return
        refs = [f"{mid}@{new}" for mid, _, new in found]
        asked = _read_check(self.root).get("asked", [])
        if ask and _interactive() and set(refs) - set(asked):
            _remember_check(self.root, found, asked=refs)
            self._ask(found)
            return
        n = len(found)
        term.note(
            term.err(f"{n} update{'s' if n > 1 else ''} available", "cyan")
            + f": {PROG} modules update"
        )

    def _ask(self, found: Found) -> None:
        p = term.err
        n = len(found)
        print(file=sys.stderr)
        term.note(p(f"{n} update{'s' if n > 1 else ''} available:", "cyan", "bold"))
        for mid, cur, new in found:
            was = f"{cur} {p.arrow} " if cur else ""
            print(f"  {p(mid, 'bold')}  {was}{p(new, 'green')}", file=sys.stderr)
        try:
            yes = term.confirm("Install now?", default=False)
        except KeyboardInterrupt:
            print(file=sys.stderr)
            yes = False
        if not yes:
            term.note(
                p(
                    f"later: {PROG} modules update {p.dot} don't ask again: "
                    f"{PROG} config set entry.cli ask_to_update false",
                    "dim",
                )
            )
            return
        try:
            update_now(self.root, file=sys.stderr)  # stdout carries the command's own output
        except XfcError as e:
            term.error(str(e))
        except KeyboardInterrupt:
            print(file=sys.stderr)
            term.note(p(f"update interrupted; run it again with: {PROG} modules update", "yellow"))


def update_now(root: Root, file: TextIO | None = None) -> int:
    """``modules update`` without the question (the user just said yes); prints to ``file``
    (default stdout)."""
    m = _manager(root)
    with _busy("checking for updates"):
        plan = m.plan_update(None)
    if not plan:
        print("everything is up to date", file=file)
        return 0
    _print_plan(plan, file)
    return _apply(root, m, plan, file)


def registry_formats(catalog: Any, text: str | None) -> set[str]:
    """File formats of the registries that ``text`` names: a format id, an extension (with or
    without the dot) or a file name."""
    if not text:
        return set()
    t = text.lower().strip()
    if t in catalog.formats or any(
        t in c.get("from", []) or t in c.get("to", []) for c in catalog.conversions
    ):
        return {t}
    names = [t.lstrip(".")]
    parts = t.rsplit("/", 1)[-1].split(".")[1:]
    names += [".".join(parts[i:]) for i in range(len(parts))]  # a.tar.gz -> tar.gz, gz
    for name in names:
        found = {
            fid
            for fid, f in catalog.formats.items()
            if not f.get("internal") and name in (f.get("extensions") or [])
        }
        if found:
            return found
    return set()


def install_hint(root: Root, source: str | None, target: str | None) -> str | None:
    """'install conv.x' when registry modules that aren't installed would read ``source`` and
    write ``target``. Each may be a format id, an extension or a file name."""
    try:
        m = _manager(root)
        cat = m.catalog()
        installed = set(m.state().active())
    except Exception:  # noqa: BLE001 - only a hint
        return None
    src, tgt = registry_formats(cat, source), registry_formats(cat, target)
    if not src and not tgt:
        return None
    readers = {c["module"] for c in cat.conversions if src & set(c.get("from", []))}
    writers = {c["module"] for c in cat.conversions if tgt & set(c.get("to", []))}
    need_read = bool(src) and not readers & installed
    need_write = bool(tgt) and not writers & installed
    both = sorted((readers & writers) - installed) if need_read and need_write else []
    picks = both[:1]
    if not picks:
        if need_read and readers - installed:
            picks.append(min(readers - installed))
        if need_write and writers - installed and not (writers & set(picks)):
            picks.append(min(writers - installed))
    if not picks:
        return None
    what = " → ".join("/".join(sorted(ids)) for ids in (src, tgt) if ids)
    return f"install {' and '.join(picks)} for {what}: {PROG} modules install {' '.join(picks)}"
