import json
from datetime import datetime, timezone

from exportlib import TOOL_VERSION
from exportlib.flags import effective_flags
from exportlib.db import digests_for, load_messages, load_todos, touched_files, walk_subagents
from exportlib.sanitize import sanitize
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
)
from exportlib.progress import Progress


def memory_session_entry(con, s: dict, cap: int = 0, files: bool = False, sanitize_on: bool = False) -> dict:
    msgs = load_messages(con, s["id"])
    first_user = ""
    last_assistant = ""
    digests = digests_for(con, s["id"])
    tools = 0
    for mdata, parts in msgs:
        texts = [(p.get("text") or "").strip() for p in parts if p.get("type") == "text"]
        t = "\n".join(x for x in texts if x).strip()
        tools += sum(1 for p in parts if p.get("type") == "tool")
        if mdata.get("role") == "user" and t and not first_user:
            first_user = t
        if mdata.get("role") == "assistant" and t:
            last_assistant = t

    def cap_text(x: str) -> str:
        if cap and cap > 0 and len(x) > cap:
            return x[:cap]
        return x

    dig = [{"created": ts_iso(d["created"]) or None, "text": cap_text(d["text"])} for d in digests]
    if sanitize_on:
        first_user = sanitize(cap_text(first_user))
        last_assistant = sanitize(cap_text(last_assistant))
        for d_ in dig:
            d_["text"] = sanitize(d_["text"])
        first_user_raw = first_user
        last_assistant_raw = last_assistant
    else:
        first_user_raw = cap_text(first_user)
        last_assistant_raw = cap_text(last_assistant)

    e = {
        "schema_version": 1,
        "id": s["id"],
        "title": s["title"] or s["slug"],
        "slug": s["slug"],
        "directory": s["directory"],
        "agent": s["agent"] or None,
        "model": model_str(s["model"]),
        "created": ts_iso(s["time_created"]) or None,
        "updated": ts_iso(s["time_updated"]) or None,
        "cost": s["cost"] or 0,
        "tokens": {
            "input": s["tokens_input"] or 0,
            "output": s["tokens_output"] or 0,
            "reasoning": s["tokens_reasoning"] or 0,
            "cache": {
                "read": s["tokens_cache_read"] or 0,
                "write": s["tokens_cache_write"] or 0,
            },
            "backfilled": bool(s.get("tokens_backfilled")),
        },
        "parent_id": s["parent_id"] or None,
        "messages": len(msgs),
        "tools": tools,
        "compactions": s["compactions"],
        "first_user": first_user_raw,
        "last_assistant": last_assistant_raw,
        "compaction_digests": dig,
        "todos": load_todos(con, s["id"]),
    }
    if files:
        e["files"] = touched_files(con, s["id"])
    return e


def memory_subagent_ref(sessions, sid: str, children_of: dict) -> dict:
    s = sessions[sid]
    return {
        "id": sid,
        "title": s["title"] or s["slug"],
        "agent": s["agent"] or None,
        "directory": s["directory"],
        "created": ts_iso(s["time_created"]) or None,
        "subagents": [
            memory_subagent_ref(sessions, child, children_of)
            for child in children_of.get(sid, [])
        ],
    }


def memory_export(con, sessions, roots, children_of, out_dir, args, db_path, hidden: int = 0,
                  scope: dict | None = None, excluded: list | None = None) -> None:
    # Stream the corpus line by line: one root + its subagents = one JSON line,
    # written to disk immediately. The corpus is never accumulated in memory (it
    # can be larger than the DB itself when --cap is off), which keeps the peak
    # RAM bounded to a single root session at a time.
    n_root = 0
    n_subs = 0
    total_msgs = 0
    total_comp = 0
    total_digest = 0
    total_backfilled = 0
    records: list = []
    progress = Progress(
        "Exporting memory",
        len(sessions),
        disabled=args.no_progress,
    )
    progress.start()
    with (out_dir / "memory.jsonl").open("w", encoding="utf-8") as corpus:
        for rid in roots:
            root = sessions[rid]
            subs = [sid for sid, _depth in walk_subagents(rid, children_of)]
            e = memory_session_entry(con, root, cap=args.cap or 0, files=args.files, sanitize_on=args.sanitize)
            e["subagents"] = [
                memory_subagent_ref(sessions, child, children_of)
                for child in children_of.get(rid, [])
            ]
            corpus.write(json.dumps(e, ensure_ascii=False) + "\n")
            corpus.flush()
            n_root += 1
            n_subs += len(subs)
            total_msgs += e["messages"]
            total_comp += e["compactions"]
            # A marker (part.data.type='compaction') and a digest (the summary
            # text opencode wrote for it) are two different things: count both
            # so the metadata contract is the same for every product.
            total_digest += len(e.get("compaction_digests") or [])
            records.append(session_record(root, "root"))
            # `subs` holds session IDS (memory_subagent_ref looks them up), so
            # the record has to resolve them the same way.
            for s_id in subs:
                records.append(session_record(sessions[s_id], "subagent"))
            if e["tokens"]["backfilled"]:
                total_backfilled += 1
            progress.advance(1 + len(subs))
    progress.finish()

    idx_rows = [
        "# opencode memory corpus",
        "",
        "| Field | Value |",
        "|---|---|",
        "| Product | `memory` |",
        "| Date | {0} |".format(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
        f"| Source DB | `{db_path}` |",
    ]
    # The plan that produced this corpus, when a preset was named (the machine
    # copy is metadata.json `.preset`); a plain product keyword has no preset.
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
        f"| Subagents (summarized inline) | {n_subs} |",
        f"| Subagents excluded | {hidden} |",
        f"| Messages (roots) | {total_msgs} |",
        f"| Compaction markers | {total_comp} |",
        f"| Compaction digests | {total_digest} |",
        f"| Tuning | `--cap {'0 (unlimited)' if not args.cap else args.cap}` · `--files {'on' if args.files else 'off'}` |",
        f"| Sanitize | `{'on' if args.sanitize else 'off'}` |",
        f"| Tokens backfilled from step-finish | {total_backfilled} session(s) |",
        "| Memory | [`memory.jsonl`](memory.jsonl) - one JSON object per root session |",
        "",
    ]
    product_artifact_path(out_dir, "index.md", args).write_text(
        "\n".join(idx_rows), encoding="utf-8"
    )

    corpus_bytes = (out_dir / "memory.jsonl").stat().st_size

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
        "profile": "memory",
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

    print(f"[OK] Exported ({'preset ' + args.preset + ' → ' if args.preset else ''}memory) to: {out_dir}")
    print(f"   Root sessions : {n_root}")
    print(f"   Memory lines  : {n_root} (memory.jsonl)")
    print(f"   Subagents     : {n_subs} (summarized inline)")
    if hidden:
        flag = "--no-subagents" if args.no_subagents else "--no-orphan-subagents"
        print(f"   Excluded      : {hidden} subagent(s) ({flag})")
    print(f"   Last backup   : {lb['file'] if lb else 'none'}")
    if not args.cap and corpus_bytes > 50 * 1024 * 1024:
        print(
            f"   [!] memory.jsonl is {corpus_bytes / 1e6:.1f} MB with unlimited text:"
            " bound it with --cap N before feeding it to a strict model."
        )
