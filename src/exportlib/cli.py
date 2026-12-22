# CLI entry: argument parsing, read-only DB access and run orchestration.
# Global flags: --filter, --sanitize (redact secrets), --stamp. Transcript toggles:
# --sub, --tool-output, --patch, --no-reasoning, --mark-compactions,
# --summary-diffs, --role.
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# Self-bootstrapping entry (like shrinklib/plan.py): running this file directly
# adds src/ to sys.path so the `exportlib` imports below resolve. The old
# src/export.py shim existed only for this; it has been removed.
MODULES_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if MODULES_DIR not in sys.path:
    sys.path.insert(0, MODULES_DIR)

from exportlib import TOOL_VERSION
from exportlib.chunking import chunk_markdown_file
from exportlib.config import (
    DatabasePathError,
    default_bkp_dir,
    default_db,
    default_db_with_origin,
    default_out,
    default_presets,
    readonly_db_uri,
)
from exportlib.db import (
    all_session_ids,
    backfill_session_tokens,
    count_messages,
    filter_subagent_policy,
    load_sessions,
    since_ms,
    walk_subagents,
)
from exportlib.corpus import corpus_export
from exportlib.faithful import faithful_export
from exportlib.memory import memory_export
from exportlib.presets import bundle_child_argv, resolve_profile, scope_meta
from exportlib.progress import Progress
from exportlib.render import Renderer
from exportlib.transcript import (
    append_transcript_inline,
    session_frontmatter,
    write_transcript,
)
from exportlib.util import (
    die,
    selection_label,
    selection_meta,
    selection_phrase,
    session_record,
    sha256_file,
    ts_iso,
)
from exportlib.writers import (
    _run_label_suffix,
    last_backup_info,
    make_outdir_final,
    product_artifact_path,
    product_artifact_files,
    session_file_stem,
    session_layouts,
    session_product_filename,
    session_product_path,
    write_index,
)
from exportlib.flags import FLAGS, effective_flags


def _pos_int(v: str) -> int:
    """argparse type for --last: a plain positive number, so 'abc' and '0'
    fail at the command line instead of silently selecting everything."""
    try:
        n = int(v.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"{v!r} is not a number")
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1 (got {n})")
    return n


def _iso_date(v: str) -> str:
    """argparse type for --since: YYYY-MM-DD, UTC. Same parser the engine
    queries with, so the CLI and the SELECT can never disagree."""
    s = v.strip()
    if since_ms(s) is None:
        raise argparse.ArgumentTypeError(f"{v!r} is not a date (YYYY-MM-DD, UTC)")
    return s


def _write_bundle_index(idx_dir, args, stamp: str, products, db_path) -> None:
    sel = selection_label(args)
    scope = scope_meta(args)
    lines = [
        "# opencode-db export bundle",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Preset | `{args.preset or '-'}` |",
        f"| Date | {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} |",
        f"| Source DB | `{db_path}` |",
        f"| Selection | {sel} |",
        *([f"| Scope | {selection_phrase({'selection': scope})} |"]
          if selection_meta(args) != scope else []),
        # Same provenance row the per-product index.md writes for a refreshed
        # run (exports update): the base run and the axis it used.
        *([f"| Updated from | `{args.update_from}` "
           f"({getattr(args, 'update_mode', None) or 'delta'}) |"]
          if getattr(args, "update_from", None) else []),
        f"| Products | {' + '.join(products)} |",
        "",
        "Product indexes and metadata:",
        "",
    ]
    lines += [
        f"- [{p}](index.{p}.md) · [metadata](metadata.{p}.json)"
        for p in sorted(products)
    ]
    lines += ["", f"Bundle: `opencode-db export {args.preset}` (stamp `{stamp}`)", ""]
    (idx_dir / "index.md").write_text("\n".join(lines), encoding="utf-8")


def _free_bundle_stamp(out_base, stamp: str) -> str:
    """Choose one unused run folder for the whole bundle."""
    cand = stamp
    n = 2
    while (out_base / cand).exists():
        cand = f"{stamp}@{n}"
        n += 1
    return cand


def run_bundle(args, run_label: str | None = None) -> None:
    """Run each bundle product into a shared run root and session folders."""
    db_path = Path(default_db())
    if not db_path.exists():
        die(f"Database not found: {db_path}")
    out_base = Path(args.out) if args.out else Path(default_out())
    if args.stamp:
        # Updates and callers that provide a stamp target an existing run name.
        base_stamp = args.stamp
    else:
        base_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base_stamp += _run_label_suffix(run_label or args.preset)
    products = list(args.bundle)
    stamp = _free_bundle_stamp(out_base, base_stamp)
    entry = Path(__file__).resolve()  # this same file IS the CLI entry (no shim)
    for product in products:
        argv = bundle_child_argv(args, product)
        cmd = [sys.executable, str(entry)] + argv + ["--stamp", stamp]
        res = subprocess.run(cmd)
        if res.returncode:
            sys.exit(res.returncode)
    idx_dir = out_base / stamp
    if idx_dir.is_dir():
        _write_bundle_index(idx_dir, args, stamp, products, db_path)


def build_argparser() -> argparse.ArgumentParser:
    """Build argparse.ArgumentParser from FLAGS registry (single source of truth)."""
    ap = argparse.ArgumentParser(
        prog="opencode-db export",
        description="Export opencode sessions (read-only).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("profile", nargs="?", default="transcript",
                    help="product or named preset: transcript | memory | corpus | digest | faithful | full | <preset from the presets file>")

    # Selection + output root come from FLAGS (single source of truth): exactly
    # ONE selection rule per run (--filter | --sessions | --last | --since, all in
    # one mutex group); --out/--last/--since are CLI-only (never preset keys).
    sel_group = ap.add_mutually_exclusive_group()
    for flag in FLAGS:
        if flag.name == "filter":
            sel_group.add_argument(f"--{flag.cli_name}", help=flag.cli_help)
        elif flag.name == "sessions":
            sel_group.add_argument(f"--{flag.cli_name}", action="append", metavar="SESSION_ID",
                                   help=flag.cli_help)
        elif flag.name in ("last", "since"):
            if flag.name == "last":
                sel_group.add_argument(f"--{flag.cli_name}", metavar="N", type=_pos_int,
                                       help=flag.cli_help)
            else:
                sel_group.add_argument(f"--{flag.cli_name}", metavar="DATE", type=_iso_date,
                                       help=flag.cli_help)
        elif flag.name == "out":
            ap.add_argument(f"--{flag.cli_name}", help=flag.cli_help)
        else:
            ap.add_argument(f"--{flag.cli_name}", **flag.argparse_args())

    # Hidden/internal args
    ap.add_argument("--stamp", help=argparse.SUPPRESS)
    ap.add_argument("--run-label", help="Label appended to the generated run folder")
    ap.add_argument("--title", help="Short human label for this export run")
    ap.add_argument("--notes", help="Optional freeform context for this export run")
    ap.add_argument("--source", choices=("direct", "update", "shrink-discard"),
                    default="direct",
                    help="Origin of this export run (direct, update, shrink-discard)")
    ap.add_argument("--notes-kind", choices=("auto-shrink-discard",),
                    help=argparse.SUPPRESS)
    ap.add_argument("--preset-name", help=argparse.SUPPRESS)
    ap.add_argument("--bundle-child", action="store_true", help=argparse.SUPPRESS)
    # `exports update` hand-off: the target set is materialized as --sessions, but
    # the run's provenance stays the base run's scope; the update itself is named
    # so the index/metadata can say where it came from. Never preset keys.
    ap.add_argument("--scope-json", help=argparse.SUPPRESS)
    ap.add_argument("--update-from", help=argparse.SUPPRESS)
    ap.add_argument("--update-mode", help=argparse.SUPPRESS)

    # CLI-only workflow controls (never preset keys, like --stamp). They do not
    # enter FLAGS: they act on the run itself, not on its content.
    ap.add_argument("--list-presets", action="store_true",
                    help="list the named presets in the presets file and exit (no DB)")
    ap.add_argument("--list-products", action="store_true",
                    help="list the products (document kinds) and exit (no DB)")
    ap.add_argument("--list-sessions", action="store_true",
                    help="list sessions (text or --json) and exit without exporting")
    ap.add_argument("--order", choices=("created-asc", "created-desc",
                                        "updated-asc", "updated-desc"),
                    default="updated-desc",
                    help="--list-sessions ordering (default: updated-desc)")
    ap.add_argument("--show", action="store_true",
                    help="print the resolved plan for <profile> and exit (static, no DB)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan + the sessions the selection would match; write nothing")
    ap.add_argument("--check", action="store_true",
                    help="check the database and report its session count; do not export")
    ap.add_argument("--json", dest="json_output", action="store_true",
                    help="emit JSON for --check, --list-sessions, --show, or --dry-run")
    ap.add_argument("--explain", action="store_true",
                    help="catalog every preset: what it produces and an example file tree (no DB)")
    ap.add_argument("--no-progress", action="store_true",
                    help="disable the live terminal progress bar")
    return ap


def _session_records(written: list, sessions: dict) -> list[dict]:
    """One record per session actually WRITTEN, in export order.

    Derived from `written` — the very list of `(root, subs, project, family)`
    tuples that created the folders — so the records cannot disagree with what is on
    disk, and a run that cascaded or dropped subagents records exactly the
    result. Requested explicit ids belong to `.selection.ids`; all other rules
    are represented by their `.selection.rule` and value.
    """
    out: list[dict] = []
    for root, subs, _project, _family in written:
        out.append(session_record(root, "root"))
        for sid in subs:
            out.append(session_record(sessions[sid], "subagent"))
    return out


def _scope_excluded(con, args, written_ids: set, db_ids: set):
    """metadata `.scope` + `.excluded`: what the run was DRAWN FROM versus what
    it actually WRITES. `.excluded` is the SELECTION gap
    `effective_scope - written` (the menu's marks / a narrower `--sessions`); a
    subagent removed by the run's own no_subagents/orphan policy is recorded by
    those flags + `subagents_hidden`, never here. `exports update` re-opens the
    gap. Recorded once at creation, because a run's scope cannot be re-derived
    later (a preset's file, and the DB, both move on)."""
    scope = scope_meta(args)
    rule = scope.get("rule")
    scope_sessions = load_sessions(
        con,
        scope.get("value") if rule == "filter" else None,
        scope.get("ids") if rule == "sessions" else None,
        scope.get("value") if rule == "last" else None,
        scope.get("value") if rule == "since" else None,
    )
    # `.excluded` is the SELECTION gap: the run's own subagent policy is applied
    # here too, so a `--no-subagents` drop is recorded by `no_subagents` /
    # `subagents_hidden` instead of masquerading as a hand-picked exclusion (and
    # `exports update` can never try to revive one). See docs/schemas.md.
    scope_sessions = filter_subagent_policy(
        scope_sessions, db_ids,
        getattr(args, "no_subagents", False),
        getattr(args, "no_orphan_subagents", False),
        getattr(args, "sub", None),
    )

    def _sub(v: dict) -> bool:
        p = v.get("parent_id") or ""
        return bool(p) and p in db_ids

    excluded = [
        session_record(v, "subagent" if _sub(v) else "root")
        for sid, v in scope_sessions.items()
        if sid not in written_ids
    ]
    return scope, excluded


def _backup_aligned(db_path: Path) -> str:
    """'aligned' | 'out of sync' | 'no backups' — last manifest entry vs LIVE db
    (read-only): sessions count, message count and max(time_updated) must match
    (the same triple the menu's o_backup_aligned uses)."""
    manifest = Path(default_bkp_dir()) / "manifest.json"
    if not manifest.exists():
        return "no backups"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        backups = data.get("backups") or []
        last = backups[-1]
        msess, mmess, mu = last.get("sessions"), last.get("messages"), last.get("max_updated")
    except Exception:
        return "no backups"
    if msess is None or mmess is None or mu is None:
        return "no backups"
    try:
        con = sqlite3.connect(readonly_db_uri(db_path), uri=True)
        tsess = con.execute("SELECT count(*) FROM session").fetchone()[0]
        tmess = con.execute("SELECT count(*) FROM message").fetchone()[0]
        tu = con.execute("SELECT max(time_updated) FROM session").fetchone()[0] or 0
        con.close()
    except sqlite3.Error:
        return "no backups"
    if msess == tsess and mmess == tmess and mu == tu:
        return "aligned"
    return "out of sync"


def _print_presets() -> int:
    """`export --list-presets`: the named recipes of the presets file, one per
    line (name + derived verdict + its own `description`; a preset without one
    prints the name alone). No DB, no profile."""
    from exportlib.plan import (
        PRESET_DESCRIPTION_KEY,
        fidelity_parts,
        load_presets,
        preset_names,
        resolve,
    )
    presets = load_presets()
    names = preset_names(presets)
    if not names:
        print(
            f"No presets found at {default_presets()}.\n"
            "Create one (see the shipped presets.json for the contract) or set OCED_PRESETS.",
            file=sys.stderr,
        )
        return 1
    for n in names:
        plan = resolve(n, presets)
        verdict = fidelity_parts(
            plan["products"],
            plan["has_sanitize"],
            [item["config"] for item in plan["items"]],
        )[0]
        line = presets[n].get(PRESET_DESCRIPTION_KEY, "")
        print(f"{n:<16} {verdict:<9} {line}".rstrip())
    print()
    print(f"Details for one plan: opencode-db export <name> --show  (file: {default_presets()})")
    return 0


def _print_products() -> int:
    """`export --list-products`: the document kinds (the raw CLI nouns), their
    aliases and a pointer at the named plans. No DB, no profile."""
    from exportlib.plan import product_listing
    print("== Products (the document kinds; raw CLI) ==")
    print()
    print(product_listing())
    return 0


def _plan_block(profile: str) -> str:
    """The plan text for a profile."""
    from exportlib.plan import plan_text
    return plan_text(profile)


def _show_plan(profile: str) -> int:
    """`export <name> --show`: the resolved plan only, static (no DB read)."""
    try:
        plan = _plan_block(profile)
    except ValueError as exc:
        die(str(exc))
    print(f"== Export plan: {profile} ==")
    print()
    print(plan)
    print()
    print("(plan only: the database was not read and nothing was written)")
    return 0


def _json_result(result: dict) -> None:
    print(json.dumps(result, ensure_ascii=False))


def _check_database(json_output: bool) -> int:
    """Read-only preflight for automation and integrations."""
    db_path = None
    origin = "default"
    try:
        resolved_db, origin = default_db_with_origin()
        db_path = Path(resolved_db)
        if not db_path.is_file():
            raise FileNotFoundError(f"Database not found: {db_path}")
        with sqlite3.connect(readonly_db_uri(db_path), uri=True) as con:
            count = con.execute("SELECT count(*) FROM session").fetchone()[0]
    except (DatabasePathError, OSError, sqlite3.Error) as exc:
        if not os.environ.get("OPENCODE_DB") and (
            isinstance(exc, DatabasePathError)
            or (isinstance(exc, FileNotFoundError) and origin != "environment")
        ):
            if json_output:
                _json_result({
                    "schema_version": 1,
                    "status": "no_data",
                    "database": str(db_path) if db_path else None,
                    "session_count": 0,
                    "no_data_reason": "automatic_source_not_found",
                    "error": None,
                    "writes": False,
                })
            else:
                print("No automatically discovered OpenCode database was found.")
            return 3
        if json_output:
            _json_result({
                "schema_version": 1,
                "status": "error",
                "database": str(db_path) if db_path else None,
                "session_count": None,
                "no_data_reason": None,
                "error": str(exc),
                "writes": False,
            })
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    no_data_reason = "database_has_no_sessions" if count == 0 else None
    status = "no_data" if no_data_reason else "ready"
    if json_output:
        _json_result({
            "schema_version": 1,
            "status": status,
            "database": str(db_path),
            "session_count": count,
            "no_data_reason": no_data_reason,
            "error": None,
            "writes": False,
        })
    else:
        print(f"Database: {db_path}")
        print(f"Sessions: {count}")
        print(f"Status: {status}")
        if no_data_reason:
            print(f"No data reason: {no_data_reason}")
    return 3 if no_data_reason else 0


def _list_sessions(args, json_output: bool = False) -> int:
    """Read-only session listing for launchers and automation.

    Uses the SAME selection rules as an export (`--filter`, `--sessions`,
    `--last`, `--since`) but writes nothing and never resolves a profile.
    The JSON contract is stable; `source` names the resolved DB and `origin`
    says how it was found (environment, OpenCode CLI, or default path).
    """
    db_path = None
    origin = None
    try:
        raw_path, origin = default_db_with_origin()
        db_path = Path(raw_path)
        if not db_path.is_file():
            raise FileNotFoundError(f"Database not found: {db_path}")
        con = sqlite3.connect(readonly_db_uri(db_path), uri=True)
        con.row_factory = sqlite3.Row
        try:
            sessions = load_sessions(
                con, args.filter, args.sessions,
                getattr(args, "last", None), getattr(args, "since", None),
            )
            db_ids = all_session_ids(con)
        finally:
            con.close()
    except (DatabasePathError, OSError, sqlite3.Error) as exc:
        if json_output:
            _json_result({
                "schema_version": 1,
                "tool": "opencode-db/exportlib",
                "version": TOOL_VERSION,
                "ok": False,
                "status": "error",
                "source": {
                    "resolved": str(db_path) if db_path else None,
                    "exists": bool(db_path and db_path.exists()),
                    "origin": origin,
                },
                "sessions_found": None,
                "no_data_reason": None,
                "error": str(exc),
                "writes": False,
                "sessions": [],
            })
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    axis, direction = getattr(args, "order", "updated-desc").split("-", 1)
    if axis == "created":
        def sort_key(item):
            sess = item[1]
            return (sess["time_created"], sess["time_created"], sess["id"])
    else:
        def sort_key(item):
            sess = item[1]
            return (sess["time_updated"], sess["time_created"], sess["id"])
    ordered = sorted(sessions.items(), key=sort_key, reverse=(direction == "desc"))

    records = []
    for sid, sess in ordered:
        parent_id = sess["parent_id"] or None
        records.append({
            "id": sid,
            "title": sess["title"] or sess["slug"],
            "created": ts_iso(sess["time_created"]),
            "updated": ts_iso(sess["time_updated"]),
            "created_at": ts_iso(sess["time_created"]),
            "updated_at": ts_iso(sess["time_updated"]),
            "revision": int(sess["time_updated"] or 0),
            "project_id": sess["project_id"] or None,
            "directory": sess["directory"] or None,
            "parent_id": parent_id,
            # An orphan (parent row gone) is a root for every hierarchy purpose.
            "kind": "subagent" if parent_id and parent_id in db_ids else "root",
            "source": "opencode",
            "source_file": str(db_path),
        })

    selected = bool(args.filter or args.sessions or getattr(args, "last", None)
                    or getattr(args, "since", None))
    no_data_reason = None
    if not records:
        no_data_reason = ("selection_matched_no_sessions" if selected
                          else "database_has_no_sessions")
    status = "no_data" if no_data_reason else "ready"

    if json_output:
        _json_result({
            "schema_version": 1,
            "tool": "opencode-db/exportlib",
            "version": TOOL_VERSION,
            "ok": status == "ready",
            "status": status,
            "source": {
                "resolved": str(db_path),
                "exists": True,
                "origin": origin,
            },
            "sessions_found": len(records),
            "no_data_reason": no_data_reason,
            "error": None,
            "writes": False,
            "sessions": records,
        })
        return 3 if no_data_reason else 0

    print(f"Sessions found: {len(records)}")
    for record in records:
        print(
            f"{record['updated'] or '-'}  {record['id']}  "
            f"{record['title'] or '(untitled)'}  [{record['directory'] or '-'}]"
        )
    return 3 if no_data_reason else 0


def _matched_sessions(con, args) -> dict:
    """The selection's matched set, AFTER subagent inclusion — the same set the
    real run writes, so a count taken here cannot disagree with the pipeline."""
    sessions = load_sessions(con, args.filter, args.sessions,
                             getattr(args, "last", None), getattr(args, "since", None))
    if not sessions:
        return {}
    return filter_subagent_policy(
        sessions, all_session_ids(con),
        getattr(args, "no_subagents", False),
        getattr(args, "no_orphan_subagents", False),
        getattr(args, "sub", None),
    )


def _counts(sessions: dict) -> str:
    """`N session(s) = R root(s) + S subagent(s)` for a matched set."""
    ids = set(sessions)
    roots = sum(1 for v in sessions.values() if v["parent_id"] not in ids)
    return f"{len(sessions)} session(s) = {roots} root(s) + {len(sessions) - roots} subagent(s)"


def _dry_run(args, profile: str, json_output: bool = False) -> int:
    """`export <name> --dry-run`: the plan plus the sessions the current
    selection would match (read-only), and nothing is written."""
    selection = selection_label(args)
    db_path = None
    try:
        text = _plan_block(profile)
    except ValueError as exc:
        if json_output:
            _json_result({
                "schema_version": 1,
                "status": "error",
                "profile": profile,
                "selection": selection,
                "selected_session_count": None,
                "no_data_reason": None,
                "error": str(exc),
                "database_read": False,
                "writes": False,
            })
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        db_path = Path(default_db())
        if not db_path.is_file():
            raise FileNotFoundError(f"Database not found: {db_path}")
        con = sqlite3.connect(readonly_db_uri(db_path), uri=True)
        con.row_factory = sqlite3.Row
        try:
            sessions = _matched_sessions(con, args)
        finally:
            con.close()
    except (DatabasePathError, OSError, sqlite3.Error) as exc:
        if json_output:
            _json_result({
                "schema_version": 1,
                "status": "error",
                "profile": profile,
                "database": str(db_path) if db_path else None,
                "selection": selection,
                "selected_session_count": None,
                "root_count": None,
                "subagent_count": None,
                "no_data_reason": None,
                "error": str(exc),
                "plan": text,
                "database_read": False,
                "writes": False,
            })
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    ids = set(sessions)
    roots = sum(1 for session in sessions.values() if session["parent_id"] not in ids)
    subagents = len(sessions) - roots
    no_data_reason = "selection_matched_no_exportable_sessions" if not sessions else None
    status = "no_data" if no_data_reason else "ready"
    if json_output:
        _json_result({
            "schema_version": 1,
            "status": status,
            "profile": profile,
            "database": str(db_path),
            "selection": selection,
            "selected_session_count": len(sessions),
            "root_count": roots,
            "subagent_count": subagents,
            "no_data_reason": no_data_reason,
            "error": None,
            "plan": text,
            "database_read": True,
            "writes": False,
        })
        return 3 if no_data_reason else 0

    print(f"== Export plan: {profile} ==")
    print()
    print(text)
    print()
    print(f"Selection: {selection}")
    if not sessions:
        print(f"Matched: 0 sessions — nothing would be exported ({selection}).")
        print("(dry run: nothing was written)")
        return 3
    print(f"Matched: {_counts(sessions)}")
    print("(dry run: nothing was written)")
    return 0


def _show_plan_json(profile: str) -> int:
    try:
        plan = _plan_block(profile)
    except (OSError, ValueError, SystemExit) as exc:
        _json_result({
            "schema_version": 1,
            "status": "error",
            "profile": profile,
            "plan": None,
            "database_read": False,
            "writes": False,
            "error": str(exc),
        })
        return int(exc.code) if isinstance(exc, SystemExit) and isinstance(exc.code, int) else 1
    _json_result({
        "schema_version": 1,
        "status": "ready",
        "profile": profile,
        "plan": plan,
        "database_read": False,
        "writes": False,
        "error": None,
    })
    return 0


def _explain() -> int:
    """`export --explain`: a static catalog of every preset — its description,
    the flags it sets and an example of the files it writes. Never reads the DB:
    the plan shown before a preset runs already accounts for any selection, so
    the catalog stays about the recipes themselves."""
    from exportlib.plan import explain_text, load_presets, preset_names
    presets = load_presets()
    if not preset_names(presets):
        print(
            f"No presets found at {default_presets()}.\n"
            "Create one (see the shipped presets.json for the contract) or set OCED_PRESETS.",
            file=sys.stderr,
        )
        return 1
    print(explain_text(presets).rstrip("\n"))
    return 0


def _normalize_session_ids(args) -> None:
    if not args.sessions:
        return
    flat = []
    for item in args.sessions:
        if isinstance(item, str):
            flat.extend(part.strip() for part in item.split(","))
        else:
            flat.extend(str(part) for part in item)
    args.sessions = [session_id for session_id in flat if session_id]
    if not args.sessions:
        die("--sessions received no ids")


def _launcher_option_args(items: list[str], env: dict[str, str]) -> list[str]:
    flags = {flag.name: flag for flag in FLAGS}
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        key, separator, value = item.partition("=")
        key = key.strip().lower().replace("-", "_")
        value = value.strip()
        if not separator or not key or key in seen:
            raise ValueError(f"invalid or duplicate launcher option {item!r}")
        seen.add(key)
        if key == "presets":
            env["OCED_PRESETS"] = value
            continue
        if key == "backup_dir":
            env["OCED_BACKUP_DIR"] = value
            continue
        flag = flags.get(key)
        if flag is None or key == "out":
            raise ValueError(f"unsupported launcher option {key!r}")
        if flag.flag_type == "bool":
            if value.lower() not in {"true", "false"}:
                raise ValueError(f"launcher option {key!r} must be true or false")
            if value.lower() == "true":
                result.append(f"--{flag.cli_name}")
            continue
        if not value:
            raise ValueError(f"launcher option {key!r} must not be empty")
        result.append(f"--{flag.cli_name}={value}")
    return result


def run_launcher_command(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="opencode-db-export.py launcher")
    parser.add_argument("command", choices=("manifest", "check", "export", "sessions", "source-probe"))
    parser.add_argument("--source")
    parser.add_argument("--action")
    parser.add_argument("--output-dir")
    parser.add_argument("--run-label")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--option", action="append", default=[])
    parser.add_argument("--json", action="store_true", required=True)
    args = parser.parse_args(argv)

    if args.command == "manifest":
        print((Path(__file__).resolve().parents[2] / "launcher-exporter.json").read_text(encoding="utf-8"))
        return 0

    child_env = os.environ.copy()
    if args.source:
        child_env["OPENCODE_DB"] = args.source
    native_args = _launcher_option_args(args.option, child_env)
    entrypoint = Path(__file__).resolve().parents[2] / "opencode-db-export.py"
    repo_root = entrypoint.parent

    if args.command in {"check", "sessions", "source-probe"}:
        native_args.extend(["--check", "--json"] if args.command == "check"
                           else ["--list-sessions", "--json"])
        result = subprocess.run(
            [sys.executable, str(entrypoint), *native_args],
            cwd=repo_root,
            env=child_env,
            capture_output=True,
            text=True,
        )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, dict):
            message = (result.stderr or result.stdout or "OpenCode exporter returned invalid JSON").strip()
            _json_result({"status": "error", "error": message})
            return 1
        if result.returncode == 3 or payload.get("status") == "no_data":
            payload["status"] = "no_data"
            _json_result(payload)
            return 2
        if result.returncode != 0 or payload.get("status") == "error":
            payload["status"] = "error"
            payload["error"] = payload.get("error") or result.stderr.strip() or "OpenCode check failed"
            _json_result(payload)
            return 1
        payload["status"] = "ready"
        _json_result(payload)
        return 0

    action = args.action or "transcript"
    if not args.output_dir:
        _json_result({"status": "error", "error": "export requires --output-dir"})
        return 1
    output_root = Path(args.output_dir)
    child_env["OCED_OUT"] = str(output_root)
    before = {path.resolve() for path in output_root.iterdir() if path.is_dir()} if output_root.is_dir() else set()
    native_args = [action, *native_args, "--out", str(output_root), "--run-label", args.run_label or action]
    if args.dry_run:
        native_args.extend(["--dry-run", "--json"])
    result = subprocess.run(
        [sys.executable, str(entrypoint), *native_args],
        cwd=repo_root,
        env=child_env,
        capture_output=True,
        text=True,
    )
    if args.dry_run:
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            if result.returncode == 3 or payload.get("status") == "no_data":
                payload["status"] = "no_data"
                _json_result(payload)
                return 2
            if result.returncode == 0 and payload.get("status") == "ready":
                payload["status"] = "ok"
                payload["dry_run"] = True
                _json_result(payload)
                return 0
    if result.returncode == 3:
        _json_result({"status": "no_data", "no_data_reason": (result.stderr or "No sessions matched").strip(), "sessions_found": 0})
        return 2
    if result.returncode != 0:
        _json_result({"status": "error", "error": (result.stderr or result.stdout or "OpenCode export failed").strip()})
        return 1
    created = [
        path for path in output_root.iterdir()
        if path.is_dir() and path.resolve() not in before
    ] if output_root.is_dir() else []
    if not created:
        _json_result({"status": "no_data", "no_data_reason": "no OpenCode run was created", "sessions_found": 0})
        return 2
    run_dir = max(created, key=lambda path: path.stat().st_mtime_ns)
    artifacts = sorted(
        path.relative_to(run_dir).as_posix()
        for path in run_dir.rglob("*") if path.is_file()
    )
    metadata_paths = [run_dir / "metadata.json", *sorted(run_dir.glob("metadata.*.json"))]
    records = []
    for metadata_path in metadata_paths:
        if not metadata_path.is_file():
            continue
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        candidate_records = metadata.get("session_records", [])
        if isinstance(candidate_records, list):
            records = candidate_records
            if records:
                break
    _json_result({
        "status": "ok",
        "run_dir": str(run_dir),
        "sessions_found": len(records) if isinstance(records, list) else None,
        "artifacts": artifacts,
    })
    return 0


def main() -> None:
    if sys.argv[1:2] == ["launcher"]:
        raise SystemExit(run_launcher_command(sys.argv[2:]))
    try:
        _main()
    except DatabasePathError as exc:
        die(str(exc))


def _main() -> None:
    ap = build_argparser()
    args = ap.parse_args()

    # Discovery short-circuits before any profile resolution or DB access.
    if args.list_presets:
        sys.exit(_print_presets())
    if args.list_products:
        sys.exit(_print_products())
    if args.explain:
        sys.exit(_explain())
    if args.json_output and not (args.check or args.show or args.dry_run
                                 or args.list_sessions):
        ap.error("--json requires --check, --list-sessions, --show, or --dry-run")
    if args.check:
        sys.exit(_check_database(args.json_output))
    if args.list_sessions:
        _normalize_session_ids(args)
        sys.exit(_list_sessions(args, args.json_output))

    if args.chunk_mb < 0:
        ap.error("--chunk-mb must be non-negative (0 disables chunking)")

    profile_arg = args.profile
    run_label = (args.run_label or "").strip() or profile_arg
    resolve_profile(args, ap)

    if args.profile == "full":
        args.profile = "transcript"  # alias
        profile_arg = args.profile

    _normalize_session_ids(args)

    # Preview short-circuits before the write pipeline (`--show` never reads the DB).
    if args.show:
        sys.exit(_show_plan_json(profile_arg) if args.json_output else _show_plan(profile_arg))

    if args.dry_run:
        sys.exit(_dry_run(args, profile_arg, args.json_output))

    if args.bundle:
        run_bundle(args, run_label)
        return

    if args.preset_name:
        args.preset = args.preset_name

    db_path = Path(default_db())
    if not db_path.exists():
        die(f"Database not found: {db_path}")
    out_base = Path(args.out) if args.out else Path(default_out())

    if args.snapshot == "fresh" and not os.environ.get("OCED_FROM_BACKUP"):
        align = _backup_aligned(db_path)
        if align == "no backups":
            print(
                "warning: --snapshot fresh but no backup exists yet\n"
                "         (run: opencode-db backup, or the Backups menu, first)",
                file=sys.stderr,
            )
        elif align == "out of sync":
            print(
                "warning: --snapshot fresh but the last backup is out of sync with the live DB\n"
                "         (the export reads the live DB; run opencode-db backup to align\n"
                "         the reference archive before a snapshot export)",
                file=sys.stderr,
            )

    try:
        con = sqlite3.connect(readonly_db_uri(db_path), uri=True)
        con.row_factory = sqlite3.Row
    except sqlite3.Error as e:
        die(f"Could not open the DB read-only: {e}")

    sessions = load_sessions(con, args.filter, args.sessions,
                             getattr(args, "last", None), getattr(args, "since", None))
    if not sessions:
        print(f"No sessions to export ({selection_label(args)} matched nothing).",
              file=sys.stderr)
        sys.exit(3)

    # ------- subagent inclusion (BEFORE the hierarchy) -------
    # `load_sessions` returns exactly what the selection matched, so a subagent is
    # in the set only when it was selected (or matched a --filter) itself. A
    # session is a REAL subagent when its parent_id is non-empty AND the parent
    # row still exists; a session whose parent row is gone is an orphan, i.e. a
    # root for every purpose here (its parent can never be exported, so there is
    # nothing to hide it behind). Filtering here — not after the hierarchy — keeps
    # the index, the metadata and the printed counts describing the SAME set.
    db_ids = all_session_ids(con)

    # Closed set: a selected subagent survives only while its parent survives, so
    # a nested chain collapses one level per pass (fixpoint). See the helper for
    # the one definition of a real subagent (an orphan is a root).
    before = len(sessions)
    sessions = filter_subagent_policy(
        sessions, db_ids, args.no_subagents, args.no_orphan_subagents)
    n_hidden = before - len(sessions)
    sessions = filter_subagent_policy(sessions, db_ids, sub=args.sub)
    if not sessions:
        if args.no_subagents:
            print("--no-subagents: every matched session is a subagent — nothing left to export.",
                  file=sys.stderr)
            sys.exit(3)
        if args.no_orphan_subagents:
            print(
                "--no-orphan-subagents: every matched session is a subagent whose "
                "parent is not exported — nothing left to export.",
                file=sys.stderr,
            )
            sys.exit(3)
    if not sessions:
        print(f"No sessions to export ({selection_label(args)} matched nothing).",
              file=sys.stderr)
        sys.exit(3)

    out_dir = make_outdir_final(
        out_base,
        args.stamp,
        run_label,
        bundle_child=args.bundle_child,
    )

    # The shrink-discard note is generated from the original export selection.
    # On refresh, replace that creation-time count with the actual selected set
    # this product will write (including sessions restored by an accumulative run).
    if (getattr(args, "notes_kind", None) == "auto-shrink-discard"
            and getattr(args, "update_from", None)):
        args.notes = f"Updated from shrink-discard export; current sessions: {len(sessions)}"

    n_backfilled = backfill_session_tokens(con, sessions)
    renderer = Renderer(args)

    # ------- resolve hierarchy -------
    ids = set(sessions)
    parent_in = {k: v for k, v in sessions.items() if v["parent_id"] in ids}
    roots = []
    for k, v in sessions.items():
        if v["parent_id"] not in ids:  # root or orphan
            roots.append(k)
    roots.sort(key=lambda k: sessions[k]["time_created"])
    children_of = {}
    for k, v in parent_in.items():
        children_of.setdefault(v["parent_id"], []).append(k)
    for c in children_of.values():
        c.sort(key=lambda k: sessions[k]["time_created"])

    # The written set is predictable here (the same roots + recursive descendants every
    # product writes), so `.scope`/`.excluded` can be computed ONCE, before the
    # product branches, and handed to a product that writes its own metadata.
    written_ids = set(roots)
    for rid in roots:
        written_ids.update(sid for sid, _depth in walk_subagents(rid, children_of))
    scope, excluded = _scope_excluded(con, args, written_ids, db_ids)
    layouts = session_layouts(sessions, roots, children_of)

    if args.profile == "memory":
        memory_export(con, sessions, roots, children_of, out_dir, args, db_path,
                      hidden=n_hidden, scope=scope, excluded=excluded)
        return

    if args.profile == "corpus":
        corpus_export(con, sessions, roots, children_of, out_dir, args, db_path,
                      hidden=n_hidden, scope=scope, excluded=excluded)
        return

    if args.profile == "faithful":
        faithful_export(con, sessions, roots, children_of, out_dir, args, db_path,
                        hidden=n_hidden, scope=scope, excluded=excluded)
        return

    # ------- write sessions -------
    written = []
    total_comp = 0
    total_digest = 0
    total_msgs = 0
    progress = Progress(
        f"Exporting {args.profile}",
        len(sessions),
        disabled=args.no_progress,
    )
    progress.start()
    for root_id in roots:
        root = sessions[root_id]
        project, family, subs = layouts[root_id]
        sub_depth = {sid: depth for sid, depth in walk_subagents(root_id, children_of)}
        pdir = out_dir / project
        pdir.mkdir(parents=True, exist_ok=True)

        stem = session_file_stem(root)
        rfile = pdir / session_product_filename(stem, args.profile, ".md", args)
        message_sizes = []
        n_msgs, n_comp = write_transcript(
            con, renderer, root, rfile, chunk=args.sub != "inline",
            message_sizes=message_sizes)
        total_msgs += n_msgs
        total_comp += n_comp
        total_digest += root.get("digests") or 0

        if args.sub == "separate":
            if family:
                (pdir / family).mkdir(parents=True, exist_ok=True)
            for sid_ in subs:
                sub = sessions[sid_]
                sfile = session_product_path(
                    out_dir, sub, args.profile, ".md", args,
                    project=project, family=family, subagent=True,
                )
                sn, sc = write_transcript(con, renderer, sub, sfile)
                total_msgs += sn
                total_comp += sc
                total_digest += sub.get("digests") or 0
        elif args.sub == "inline":
            for sid_ in subs:
                sub = sessions[sid_]
                heading_level = min(2 + sub_depth[sid_], 6)
                block_head = (
                    f"{'#' * heading_level} Subagent: "
                    f"{sub['title'] or sub['slug']}  (`{sid_[:8]}`)\n\n"
                )
                m, c = append_transcript_inline(
                    con, renderer, sub, rfile, block_head=block_head,
                    message_sizes=message_sizes)
                total_msgs += m
                total_comp += c
                total_digest += sub.get("digests") or 0
            if renderer.profile == "transcript" and args.chunk_mb > 0:
                chunk_markdown_file(
                    rfile, args.chunk_mb, stem, root_id, message_sizes,
                    session_frontmatter(
                        root,
                        renderer.profile,
                        count_messages(con, root_id, renderer.profile, renderer.role),
                        root["compactions"], root.get("digests") or 0, stem, con,
                    ),
                )

        written.append((root, subs, project, family))
        progress.advance(1 + len(subs))
    progress.finish()

    # ------- index -------
    index_path = product_artifact_path(out_dir, "index.md", args)
    write_index(index_path, out_dir, args, db_path, sessions, written, total_msgs, total_comp,
                total_digest, n_backfilled, scope=scope, children_of=children_of)

    # ------- metadata -------
    meta_sha = sha256_file(db_path)
    last_bkp = last_backup_info()
    usage_totals = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_cost": 0.0}
    sessions_with_usage = 0
    for s in sessions.values():
        has = any((s.get(k) or 0) for k in ("tokens_input", "tokens_output", "tokens_reasoning", "tokens_cache_read", "tokens_cache_write", "cost"))
        if has:
            sessions_with_usage += 1
        usage_totals["input_tokens"] += int(s.get("tokens_input") or 0)
        usage_totals["output_tokens"] += int(s.get("tokens_output") or 0)
        usage_totals["reasoning_tokens"] += int(s.get("tokens_reasoning") or 0)
        usage_totals["cache_read_tokens"] += int(s.get("tokens_cache_read") or 0)
        usage_totals["cache_write_tokens"] += int(s.get("tokens_cache_write") or 0)
        usage_totals["total_cost"] += float(s.get("cost") or 0.0)
    usage_totals["total_tokens"] = usage_totals["input_tokens"] + usage_totals["output_tokens"]
    meta = {
        "tool": "opencode-db/exportlib",
        "version": TOOL_VERSION,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "id": (args.stamp or Path(out_dir).name),
        "stamp": (args.stamp or Path(out_dir).name),
        "title": getattr(args, "title", None) or None,
        "notes": getattr(args, "notes", None) or None,
        **({"notes_kind": args.notes_kind} if getattr(args, "notes_kind", None) else {}),
        "source": getattr(args, "source", None) or "direct",
        "db": str(db_path),
        "db_sha256": meta_sha,
        "session_records": _session_records(written, sessions),
        "selection": selection_meta(args),
        "scope": scope,
        "excluded": excluded,
        "flags": effective_flags(args),
        **({"updated_from": args.update_from, "update_mode": args.update_mode or "delta"}
           if getattr(args, "update_from", None) else {}),
        "profile": args.profile,
        "preset": args.preset,
        "subagents_hidden": n_hidden,
        "tokens_backfilled": n_backfilled,
        "usage_summary": {
            "source": "opencode-session-tokens",
            "sessions_with_usage": sessions_with_usage,
            "sessions_without_usage": max(0, len(sessions) - sessions_with_usage),
            "totals": usage_totals,
        },
        # Two different things, never interchangeable: `compactions` counts the
        # markers opencode wrote (part.data.type='compaction'), `digests` the
        # summary texts it produced for them (message.data.mode='compaction').
        "compactions": total_comp,
        "digests": total_digest,
        "messages": total_msgs,
        "last_backup": last_bkp,
        "artifacts": product_artifact_files(out_dir, args),
    }
    product_artifact_path(out_dir, "metadata.json", args).write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    print(f"[OK] Exported ({'preset ' + args.preset + ' → ' if args.preset else ''}{args.profile}) to: {out_dir}")
    print(f"   Root sessions : {len(written)}")
    print(f"   Subagents     : {sum(len(s[1]) for s in written)}")
    if n_hidden:
        flag = "--no-subagents" if args.no_subagents else "--no-orphan-subagents"
        print(f"   Excluded      : {n_hidden} subagent(s) ({flag})")
    print(f"   Compaction markers: {total_comp} · digests: {total_digest}")
    if n_backfilled:
        print(f"   Tokens        : {n_backfilled} session(s) backfilled from step-finish")
    print(f"   Last backup   : {last_bkp['file'] if last_bkp else 'none'}")


if __name__ == "__main__":
    main()
