"""Self-maintaining per-repository active session roster and archival reconciliation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

from . import antigravity_adapter as agy
from . import board
from . import codex_adapter as codex
from . import opencode_adapter as opencode
from .protocol import atomic_write_json, parse_address, shared_state_lock, utc_now


MAX_RETIRED_PER_REPO = 20


def _split_address(address: str) -> tuple[str, str] | None:
    if ":" not in address:
        return None
    agent, sid = address.split(":", 1)
    agent = agent.strip().lower()
    sid = sid.strip()
    if agent not in ("codex", "antigravity", "opencode") or not sid or sid == "unknown":
        return None
    return agent, sid


def _append_retired(repo: dict, record: dict) -> None:
    retired = repo.setdefault("retired", [])
    retired.append(record)
    repo["retired"] = retired[-MAX_RETIRED_PER_REPO:]


def reconcile_repo_state(
    repo_id: str,
    *,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    """Reconcile registered roster entries and workspace claims against live Codex/Antigravity state.

    Confirmed archived or deleted sessions are automatically removed from the active roster
    (recorded in `retired`) and have any stale file claims released. If a runtime endpoint is
    unreachable or returns an incomplete listing, fail open with a warning and keep its entries.
    """
    bpath = board.board_path()
    if not bpath.exists():
        return {"pruned_roster": [], "pruned_claims": [], "live_status": {}, "warnings": []}

    with shared_state_lock(bpath):
        data = json.loads(bpath.read_text(encoding="utf-8"))
        repo = data.get("repos", {}).get(repo_id) or {}
        roster_addrs = list((repo.get("roster") or {}).keys())
        claim_addrs = list((repo.get("claims") or {}).keys())

    all_addrs = sorted(set(roster_addrs) | set(claim_addrs))
    if not all_addrs:
        return {"pruned_roster": [], "pruned_claims": [], "live_status": {}, "warnings": []}

    codex_ids: list[str] = []
    agy_ids: list[str] = []
    oc_ids: list[str] = []
    for addr in all_addrs:
        parsed = _split_address(addr)
        if not parsed:
            continue
        agent, sid = parsed
        if agent == "codex":
            codex_ids.append(sid)
        elif agent == "antigravity":
            agy_ids.append(sid)
        elif agent == "opencode":
            oc_ids.append(sid)

    dead_reasons: dict[str, str] = {}
    live_status: dict[str, dict] = {}
    warnings: list[str] = []

    if codex_ids:
        try:
            active_info = codex.list_active_threads(socket_path=codex_socket)
            by_id = active_info.get("by_id") or {}
            complete = bool(active_info.get("complete", False))
            for sid in codex_ids:
                addr = f"codex:{sid}"
                sess = by_id.get(sid)
                if sess is not None:
                    st = sess.get("status")
                    st_type = st.get("type") if isinstance(st, dict) else str(st)
                    live_status[addr] = {
                        "alive": True,
                        "status": st_type,
                        "title": (sess.get("name") or sess.get("preview") or "")[:100],
                        "updated": sess.get("updatedAt"),
                        "cwd": sess.get("cwd") or "",
                    }
                elif complete:
                    dead_reasons[addr] = "archived_or_deleted"
            if not complete:
                warnings.append("codex_active_list_incomplete_skip_prune")
        except Exception as err:
            warnings.append(f"codex_reconcile_unavailable: {err}")

    if agy_ids:
        def _check_one(cid: str) -> tuple[str, dict]:
            return cid, agy.check_conversation_liveness(cid, socket_path=antigravity_socket)

        if len(agy_ids) == 1:
            results = [_check_one(agy_ids[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(agy_ids))) as pool:
                results = list(pool.map(_check_one, agy_ids))

        for cid, info in results:
            addr = f"antigravity:{cid}"
            alive = info.get("alive")
            if alive is False:
                dead_reasons[addr] = str(info.get("state") or "archived_or_deleted")
            elif alive is True:
                live_status[addr] = {
                    "alive": True,
                    "status": info.get("status") or "",
                    "title": info.get("title") or "",
                    "updated": info.get("updated") or "",
                }
            else:
                warnings.append(f"antigravity_reconcile_unavailable({addr}): {info.get('warning', 'unknown')}")

    if oc_ids:
        try:
            active_oc = opencode.list_active_sessions()
            by_id = active_oc.get("by_id") or {}
            for sid in oc_ids:
                addr = f"opencode:{sid}"
                sess = by_id.get(sid)
                if sess is not None:
                    live_status[addr] = {
                        "alive": True,
                        "status": sess.get("status") or "idle",
                        "title": (sess.get("title") or "")[:100],
                        "updated": sess.get("updatedAt"),
                        "cwd": sess.get("cwd") or "",
                    }
                else:
                    dead_reasons[addr] = "archived_or_deleted"
        except Exception as err:
            warnings.append(f"opencode_reconcile_unavailable: {err}")

    pruned_roster: list[dict] = []
    pruned_claims: list[dict] = []
    if dead_reasons:
        now = time.time()
        with shared_state_lock(bpath):
            if bpath.exists():
                data = json.loads(bpath.read_text(encoding="utf-8"))
                board._prune_board(data, now)
                repo = data.get("repos", {}).get(repo_id)
                if repo:
                    roster = repo.setdefault("roster", {})
                    claims = repo.setdefault("claims", {})
                    for addr, reason in dead_reasons.items():
                        if addr in roster:
                            old = roster.pop(addr)
                            retired_rec = {
                                "address": addr,
                                "role": old.get("role", ""),
                                "purpose": old.get("purpose", ""),
                                "reason": reason,
                                "retired_utc": utc_now(),
                            }
                            _append_retired(repo, retired_rec)
                            pruned_roster.append(retired_rec)
                        if addr in claims:
                            old_claim = claims.pop(addr)
                            pruned_claims.append(
                                {
                                    "address": addr,
                                    "task": old_claim.get("task", ""),
                                    "files": old_claim.get("files", []),
                                    "reason": reason,
                                }
                            )
                    board._prune_board(data, now)
                    atomic_write_json(bpath, data)

    return {
        "pruned_roster": pruned_roster,
        "pruned_claims": pruned_claims,
        "live_status": live_status,
        "warnings": warnings,
    }


def _normalize_aliases(aliases: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in aliases or []:
        for part in str(raw).split(","):
            item = part.strip()
            if item and item not in out:
                out.append(item)
    return out


def register_roster(
    cwd: str | Path | None,
    sender: dict[str, str],
    *,
    role: str,
    purpose: str,
    aliases: list[str] | None = None,
    scope: str | None = None,
    replaces: list[str] | None = None,
    address_override: str | None = None,
    reconcile: bool = True,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    if not role or not role.strip():
        raise ValueError("role is required for roster register")
    if not purpose or not purpose.strip():
        raise ValueError("purpose is required for roster register")

    if address_override:
        agent, sid = parse_address(address_override, allow_readonly=True)
    else:
        agent = str(sender.get("agent") or "").strip().lower()
        sid = str(sender.get("session_id") or "").strip()
        if agent not in ("codex", "antigravity", "opencode") or not sid or sid == "unknown":
            raise ValueError(
                "Cannot register unknown session identity; run inside Codex/Antigravity/OpenCode or pass --address <agent>:<id>"
            )
        agent, sid = parse_address(f"{agent}:{sid}", allow_readonly=True)

    addr = f"{agent}:{sid}"
    replace_addrs: list[str] = []
    for raw_rep in replaces or []:
        r_agent, r_sid = parse_address(raw_rep, allow_readonly=True)
        r_addr = f"{r_agent}:{r_sid}"
        if r_addr != addr and r_addr not in replace_addrs:
            replace_addrs.append(r_addr)

    ident = board.resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])

    reconcile_res = (
        reconcile_repo_state(repo_id, codex_socket=codex_socket, antigravity_socket=antigravity_socket)
        if reconcile
        else {"pruned_roster": [], "pruned_claims": [], "live_status": {}, "warnings": []}
    )

    now = time.time()
    bpath = board.board_path()
    norm_aliases = _normalize_aliases(aliases)
    replaced_entries: list[dict] = []
    same_role_peers: list[dict] = []

    with shared_state_lock(bpath):
        data = json.loads(bpath.read_text(encoding="utf-8")) if bpath.exists() else {"repos": {}}
        board._prune_board(data, now)
        repo = data.setdefault("repos", {}).setdefault(
            repo_id, {"roster": {}, "retired": [], "claims": {}, "notes": []}
        )
        roster = repo.setdefault("roster", {})
        claims = repo.setdefault("claims", {})

        for r_addr in replace_addrs:
            if r_addr in roster:
                old = roster.pop(r_addr)
                rec = {
                    "address": r_addr,
                    "role": old.get("role", ""),
                    "purpose": old.get("purpose", ""),
                    "reason": "replaced",
                    "replaced_by": addr,
                    "retired_utc": utc_now(),
                }
                _append_retired(repo, rec)
                replaced_entries.append(rec)
            if r_addr in claims:
                claims.pop(r_addr)

        prev = roster.get(addr)
        entry = {
            "address": addr,
            "agent": agent,
            "session_id": sid,
            "host": sender.get("host", ""),
            "repo_id": repo_id,
            "checkout_root": checkout_root,
            "role": role.strip(),
            "purpose": purpose.strip(),
            "aliases": norm_aliases,
            "scope": (scope or "").strip() or None,
            "registered_utc": prev.get("registered_utc", utc_now()) if prev else utc_now(),
            "updated_utc": utc_now(),
            "updated_ts": now,
            "updated": bool(prev),
        }
        roster[addr] = entry

        role_lc = entry["role"].lower()
        for other_addr, other in roster.items():
            if other_addr == addr:
                continue
            if str(other.get("role", "")).strip().lower() == role_lc:
                same_role_peers.append(
                    {
                        "address": other_addr,
                        "role": other.get("role", ""),
                        "purpose": other.get("purpose", ""),
                        "updated_utc": other.get("updated_utc"),
                    }
                )

        atomic_write_json(bpath, data)

    return {
        "ok": True,
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "entry": entry,
        "replaced": replaced_entries,
        "same_role_peers": same_role_peers,
        "auto_pruned": {
            "roster": reconcile_res["pruned_roster"],
            "claims": reconcile_res["pruned_claims"],
        },
        "warnings": reconcile_res["warnings"],
    }


def unregister_roster(
    cwd: str | Path | None,
    sender: dict[str, str],
    *,
    address_override: str | None = None,
    reason: str = "ended",
) -> dict:
    if address_override:
        agent, sid = parse_address(address_override, allow_readonly=True)
        addr = f"{agent}:{sid}"
    else:
        addr = board._sender_key(sender)

    ident = board.resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    now = time.time()
    bpath = board.board_path()
    removed = None

    with shared_state_lock(bpath):
        data = json.loads(bpath.read_text(encoding="utf-8")) if bpath.exists() else {"repos": {}}
        board._prune_board(data, now)
        repo = data.get("repos", {}).get(repo_id)
        if repo and addr in repo.get("roster", {}):
            old = repo["roster"].pop(addr)
            removed = {
                "address": addr,
                "role": old.get("role", ""),
                "purpose": old.get("purpose", ""),
                "reason": (reason or "ended").strip(),
                "retired_utc": utc_now(),
            }
            _append_retired(repo, removed)
            board._prune_board(data, now)
            atomic_write_json(bpath, data)

    return {
        "ok": True,
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "removed": removed,
    }


def prune_roster(
    cwd: str | Path | None,
    *,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    ident = board.resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    res = reconcile_repo_state(repo_id, codex_socket=codex_socket, antigravity_socket=antigravity_socket)
    bpath = board.board_path()
    remaining: list[dict] = []
    if bpath.exists():
        with shared_state_lock(bpath):
            data = json.loads(bpath.read_text(encoding="utf-8"))
            repo = data.get("repos", {}).get(repo_id) or {}
            remaining = list((repo.get("roster") or {}).values())
    return {
        "ok": True,
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "pruned_roster": res["pruned_roster"],
        "pruned_claims": res["pruned_claims"],
        "remaining_roster_count": len(remaining),
        "warnings": res["warnings"],
    }


def show_roster(
    cwd: str | Path | None,
    current_sender: dict[str, str] | None = None,
    *,
    include_live: bool = True,
    limit: int = 12,
    timeout: float = board.DEFAULT_PEER_TIMEOUT,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    ident = board.resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    self_key = board._sender_key(current_sender) if current_sender else ""

    reconcile_res = (
        reconcile_repo_state(repo_id, codex_socket=codex_socket, antigravity_socket=antigravity_socket)
        if include_live
        else {"pruned_roster": [], "pruned_claims": [], "live_status": {}, "warnings": []}
    )
    peers_info = (
        board.discover_live_peers(
            checkout_root,
            current_sender=None,
            limit=max(limit, 12),
            timeout=timeout,
            codex_socket=codex_socket,
            antigravity_socket=antigravity_socket,
        )
        if include_live
        else {"peers": [], "warnings": [], "source": "snapshot_only"}
    )

    now = time.time()
    bpath = board.board_path()
    raw_roster: dict[str, dict] = {}
    retired: list[dict] = []
    if bpath.exists():
        with shared_state_lock(bpath):
            data = json.loads(bpath.read_text(encoding="utf-8"))
            board._prune_board(data, now)
            repo = data.get("repos", {}).get(repo_id) or {}
            raw_roster = dict(repo.get("roster") or {})
            retired = list(repo.get("retired") or [])[-10:]

    peer_by_addr = {p.get("address", ""): p for p in peers_info.get("peers", []) if p.get("address")}
    live_status = reconcile_res.get("live_status") or {}

    enriched_roster: list[dict] = []
    for addr in sorted(raw_roster.keys()):
        entry = dict(raw_roster[addr])
        live = live_status.get(addr) or peer_by_addr.get(addr) or {}
        if live:
            entry["live_status"] = live.get("status") or ""
            if live.get("title"):
                entry["live_title"] = live.get("title")
            if live.get("updated") is not None:
                entry["live_updated"] = live.get("updated")
        entry["is_self"] = addr == self_key
        enriched_roster.append(entry)

    registered_addrs = set(raw_roster.keys())
    unregistered_live = [
        p
        for p in peers_info.get("peers", [])
        if p.get("address") not in registered_addrs and p.get("address") != self_key
    ]
    other_roster = [e for e in enriched_roster if e.get("address") != self_key]
    warnings = list(dict.fromkeys([*reconcile_res.get("warnings", []), *peers_info.get("warnings", [])]))

    return {
        "ok": True,
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "roster": enriched_roster,
        "other_roster": other_roster,
        "self_registered": self_key in registered_addrs,
        "unregistered_live_peers": unregistered_live,
        "recent_retired": retired,
        "auto_pruned": {
            "roster": reconcile_res.get("pruned_roster", []),
            "claims": reconcile_res.get("pruned_claims", []),
        },
        "warnings": warnings,
    }


def find_roster(
    cwd: str | Path | None,
    query: str,
    current_sender: dict[str, str] | None = None,
    *,
    include_live: bool = True,
    limit: int = 12,
    timeout: float = board.DEFAULT_PEER_TIMEOUT,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    needle = (query or "").strip().lower()
    if not needle:
        raise ValueError("query is required for roster find")
    snap = show_roster(
        cwd,
        current_sender=current_sender,
        include_live=include_live,
        limit=limit,
        timeout=timeout,
        codex_socket=codex_socket,
        antigravity_socket=antigravity_socket,
    )
    matches = []
    for entry in snap["roster"]:
        haystack = " ".join(
            [
                str(entry.get("address", "")),
                str(entry.get("role", "")),
                str(entry.get("purpose", "")),
                " ".join(entry.get("aliases") or []),
                str(entry.get("scope") or ""),
                str(entry.get("live_title") or ""),
            ]
        ).lower()
        if needle in haystack:
            matches.append(entry)

    unregistered_matches = []
    for peer in snap["unregistered_live_peers"]:
        haystack = " ".join([str(peer.get("address", "")), str(peer.get("title", ""))]).lower()
        if needle in haystack:
            unregistered_matches.append(peer)

    return {
        "ok": True,
        "repo_id": snap["repo_id"],
        "checkout_root": snap["checkout_root"],
        "query": query.strip(),
        "matches": matches,
        "unregistered_matches": unregistered_matches,
        "auto_pruned": snap["auto_pruned"],
        "warnings": snap["warnings"],
    }
