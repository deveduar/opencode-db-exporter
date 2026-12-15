# Faithful product: the complete session as native {info, messages:[{info, parts}]}
# JSON, one file per session. Unlike `transcript`, this is NOT filtered: every
# message and every part is kept verbatim (only --sanitize redacts), which is what
# makes a plan containing it lossless.
import json
from datetime import datetime, timezone

from exportlib import TOOL_VERSION
from exportlib.flags import effective_flags
from exportlib.db import load_faithful
from exportlib.sanitize import sanitize_json
from exportlib.util import (
    model_str,
    selection_label,
    selection_meta,
    selection_phrase,
    session_record,
    sha256_file,
    ts_iso,
)
from exportlib.writers import (
    last_backup_info,
    product_artifact_files,
    product_artifact_path,
    session_layouts,
    session_product_path,
)
from exportlib.progress import Progress


def session_faithful(con, s: dict, sanitize_on: bool) -> dict:
    """Native-shaped faithful archive: {"info": {...}, "messages": [{info, parts}]}."""
    data = {
        "info": {
            "id": s["id"],
            "title": s["title"] or s["slug"],
            "slug": s["slug"],
            "projectId": s["project_id"],
            "directory": s["directory"],
            "agent": s["agent"] or None,
            "model": model_str(s["model"]),
            "time": {"created": ts_iso(s["time_created"]) or None, "updated": ts_iso(s["time_updated"]) or None},
            "parentId": s["parent_id"] or None,
            "tokens": {
                "input": s["tokens_input"] or 0,
                "output": s["tokens_output"] or 0,
                "reasoning": s["tokens_reasoning"] or 0,
                "cache": {"read": s["tokens_cache_read"] or 0, "write": s["tokens_cache_write"] or 0},
                "backfilled": bool(s.get("tokens_backfilled")),
            },
            "cost": s["cost"] or 0,
            "compactions": s["compactions"],
        },
        "messages": [],
    }
    for mid, mdata, parts in load_faithful(con, s["id"]):
        data["messages"].append(
            {
                "info": {
                    "id": mid,
                    "role": mdata.get("role"),
                    "mode": mdata.get("mode") or None,
                    "agent": mdata.get("agent") or None,
                    "time": mdata.get("time"),
                },
                "parts": parts,
            }
        )
    if sanitize_on:
        data = sanitize_json(data)
    return data


def _write_session_json(con, s: dict, json_path, sanitize_on: bool) -> dict:
    """Write one faithful archive and return its loaded data (so the caller can
    count its messages without a second pass)."""
    data = session_faithful(con, s, sanitize_on)
    json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


def faithful_export(con, sessions, roots, children_of, out_dir, args, db_path, hidden: int = 0,
                    scope: dict | None = None, excluded: list | None = None) -> None:
    """Write one `.json` per session. All descendants live in the family folder
    inside the project folder; each payload keeps its own parent id."""
    n_root = 0
    n_subs = 0
    total_msgs = 0
    total_comp = 0
    total_digest = 0
    total_backfilled = 0
    records: list = []
    progress = Progress(
        "Exporting faithful",
        len(sessions),
        disabled=args.no_progress,
    )
    progress.start()
    layouts = session_layouts(sessions, roots, children_of)
    for rid in roots:
        root = sessions[rid]
        project, family, subs = layouts[rid]
        pdir = out_dir / project
        pdir.mkdir(parents=True, exist_ok=True)
        root_path = session_product_path(
            out_dir, root, "faithful", ".json", args, project=project
        )
        data = _write_session_json(con, root, root_path, args.sanitize)
        total_msgs += len(data["messages"])
        total_comp += root.get("compactions") or 0
        total_digest += root.get("digests") or 0
        if root.get("tokens_backfilled"):
            total_backfilled += 1
        records.append(session_record(root, "root"))
        if subs:
            (pdir / family).mkdir(parents=True, exist_ok=True)
            for sid_ in subs:
                sub = sessions[sid_]
                sub_path = session_product_path(
                    out_dir, sub, "faithful", ".json", args,
                    project=project, family=family, subagent=True,
                )
                sdata = _write_session_json(con, sub, sub_path, args.sanitize)
                total_msgs += len(sdata["messages"])
                total_comp += sub.get("compactions") or 0
                total_digest += sub.get("digests") or 0
                if sub.get("tokens_backfilled"):
                    total_backfilled += 1
                records.append(session_record(sub, "subagent"))
                progress.advance()
        n_root += 1
        n_subs += len(subs)
        progress.advance()
    progress.finish()

    idx_rows = [
        "# opencode faithful JSON archive",
        "",
        "| Field | Value |",
        "|---|---|",
        "| Product | `faithful` |",
        "| Date | {0} |".format(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
        f"| Source DB | `{db_path}` |",
    ]
    if getattr(args, "preset", None):
        idx_rows.insert(5, f"| Preset | `{args.preset}` |")
    idx_rows.append(f"| Selection | {selection_label(args)} |")
    sel_meta = selection_meta(args)
    if sel_meta != scope:
        idx_rows.append(f"| Scope | {selection_phrase({'selection': scope})} |")
    if getattr(args, "update_from", None):
        idx_rows.append(
            f"| Updated from | `{args.update_from}` ({args.update_mode or 'delta'}) |"
        )
    idx_rows += [
        f"| Root sessions | {n_root} |",
        f"| Subagents | {n_subs} |",
        f"| Subagents excluded | {hidden} |",
        f"| Messages | {total_msgs} |",
        f"| Compaction markers | {total_comp} |",
        f"| Compaction digests | {total_digest} |",
        f"| Sanitize | `{'on' if args.sanitize else 'off'}` |",
        f"| Tokens backfilled from step-finish | {total_backfilled} session(s) |",
        "",
        "Each `.json` is the native opencode shape `{info, messages:[{info, parts}]}`,",
        "kept verbatim: no display filter applies (only `--sanitize` redacts). This is",
        "the lossless machine copy of the session; the Markdown `transcript` product is",
        "the filtered, human-readable counterpart.",
        "",
    ]
    idx_rows += ["## Sessions", ""]
    for rid in roots:
        root = sessions[rid]
        project, family, _subs = layouts[rid]
        root_path = session_product_path(
            out_dir, root, "faithful", ".json", args, project=project
        )
        idx_rows.append(
            f"- [{root['title'] or root['slug']}]"
            f"({root_path.relative_to(out_dir)})  `{rid}`"
        )

        def append_children(parent_id: str, depth: int) -> None:
            for child_id in children_of.get(parent_id, []):
                child = sessions[child_id]
                sub_path = session_product_path(
                    out_dir, child, "faithful", ".json", args,
                    project=project, family=family, subagent=True,
                )
                idx_rows.append(
                    f"{'  ' * (depth + 1)}- [{child['title'] or child['slug']}]"
                    f"({sub_path.relative_to(out_dir)})  `{child_id}`"
                )
                append_children(child_id, depth + 1)

        append_children(rid, 0)
    idx_rows.append("")
    product_artifact_path(out_dir, "index.md", args).write_text(
        "\n".join(idx_rows), encoding="utf-8"
    )

    lb = last_backup_info()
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
        "db": str(db_path),
        "db_sha256": sha256_file(db_path),
        "title": getattr(args, "title", None) or None,
        "notes": getattr(args, "notes", None) or None,
        **({"notes_kind": args.notes_kind} if getattr(args, "notes_kind", None) else {}),
        "source": getattr(args, "source", None) or "direct",
        "selection": selection_meta(args),
        "scope": scope,
        "excluded": excluded or [],
        "flags": effective_flags(args),
        **({"updated_from": args.update_from, "update_mode": args.update_mode or "delta"}
           if getattr(args, "update_from", None) else {}),
        "profile": "faithful",
        "preset": args.preset,
        "subagents_hidden": hidden,
        "tokens_backfilled": total_backfilled,
        "usage_summary": {
            "source": "opencode-session-tokens",
            "sessions_with_usage": sessions_with_usage,
            "sessions_without_usage": max(0, len(sessions) - sessions_with_usage),
            "totals": usage_totals,
        },
        "compactions": total_comp,
        "digests": total_digest,
        "session_records": records,
        "messages": total_msgs,
        "last_backup": lb,
        "artifacts": product_artifact_files(out_dir, args),
    }
    product_artifact_path(out_dir, "metadata.json", args).write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    print(f"[OK] Exported ({'preset ' + args.preset + ' → ' if args.preset else ''}faithful) to: {out_dir}")
    print(f"   Root sessions : {n_root}")
    print(f"   Subagents     : {n_subs}")
    if hidden:
        flag = "--no-subagents" if args.no_subagents else "--no-orphan-subagents"
        print(f"   Excluded      : {hidden} subagent(s) ({flag})")
    print(f"   Messages      : {total_msgs}")
    if total_backfilled:
        print(f"   Tokens        : {total_backfilled} session(s) backfilled from step-finish")
    print(f"   Last backup   : {lb['file'] if lb else 'none'}")
