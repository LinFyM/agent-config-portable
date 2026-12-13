"""Shared workspace awareness board: repo/worktree identity, advisory file claims, notes, and concurrent peer lookup."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from fnmatch import fnmatch
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import unquote, urlparse

from . import antigravity_adapter as agy
from . import codex_adapter as codex
from . import opencode_adapter as opencode
from .protocol import atomic_write_json, shared_state_lock, state_dir, utc_now


DEFAULT_CLAIM_TTL = 7200       # 2 hours
DEFAULT_NOTE_TTL = 86400       # 24 hours
DEFAULT_PEER_CACHE_TTL = 60    # 60 seconds freshness window for hook snapshot reads
DEFAULT_PEER_TIMEOUT = 1.0     # 1 second concurrent discovery budget
MAX_NOTES_PER_REPO = 50


def board_path() -> Path:
    return state_dir() / "board.json"


def peer_cache_path() -> Path:
    return state_dir() / "peer_cache.json"


def _git_output(cwd: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def resolve_workspace_identity(cwd: str | Path | None = None) -> dict[str, str | bool]:
    """Return canonical repo_id (git common-dir) and checkout_root (git worktree toplevel) without spawning git when possible."""
    target = Path(cwd or os.getcwd()).expanduser().resolve()
    if target.is_file():
        target = target.parent

    # Fast pure-Python walk up for .git dir or worktree .git file
    for cand in (target, *target.parents):
        dot_git = cand / ".git"
        if dot_git.is_dir():
            return {"is_git": True, "repo_id": str(dot_git.resolve()), "checkout_root": str(cand)}
        if dot_git.is_file():
            try:
                first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                if first_line.startswith("gitdir:"):
                    raw_gd = first_line[len("gitdir:"):].strip()
                    gd = Path(raw_gd)
                    if not gd.is_absolute():
                        gd = (cand / gd).resolve()
                    else:
                        gd = gd.resolve()
                    commondir_file = gd / "commondir"
                    if commondir_file.is_file():
                        raw_cd = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                        cd = Path(raw_cd)
                        repo_id = str(cd.resolve() if cd.is_absolute() else (gd / cd).resolve())
                        return {"is_git": True, "repo_id": repo_id, "checkout_root": str(cand)}
                    return {"is_git": True, "repo_id": str(gd), "checkout_root": str(cand)}
            except (OSError, IndexError):
                break

    # Fallback to git CLI only if needed
    toplevel = _git_output(target, "rev-parse", "--show-toplevel")
    if not toplevel:
        resolved = str(target)
        return {"is_git": False, "repo_id": resolved, "checkout_root": resolved}
    checkout_root = str(Path(toplevel).resolve())
    common_dir = _git_output(target, "rev-parse", "--git-common-dir")
    if common_dir:
        cd_path = Path(common_dir)
        repo_id = str(cd_path.resolve() if cd_path.is_absolute() else (target / cd_path).resolve())
    else:
        repo_id = checkout_root
    return {"is_git": True, "repo_id": repo_id, "checkout_root": checkout_root}


def resolve_workspace_root(cwd: str | Path | None = None) -> str:
    return str(resolve_workspace_identity(cwd)["checkout_root"])


def _normalize_files(files: list[str] | None, checkout_root: str) -> list[str]:
    """Normalize paths strictly within checkout_root; preserve dotfiles (e.g. .github) and reject escapes."""
    if not files:
        return []
    root = Path(checkout_root).resolve()
    out: list[str] = []
    for raw in files:
        for part in str(raw).split(","):
            item = part.strip()
            if not item:
                continue
            trailing_dir = item.endswith("/")
            # Allow glob patterns relative to checkout root after rejecting absolute/parent escapes
            has_glob = any(ch in item for ch in "*?[")
            if has_glob:
                cand = Path(item)
                if cand.is_absolute():
                    try:
                        rel = str(cand.relative_to(root))
                    except ValueError as err:
                        raise ValueError(f"Path pattern {item!r} lies outside workspace {root}") from err
                else:
                    parts = [p for p in Path(item).parts if p not in ("", ".")]
                    if not parts or ".." in parts:
                        raise ValueError(f"Path pattern {item!r} escapes workspace {root}")
                    rel = "/".join(parts)
            else:
                p = Path(item)
                resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
                try:
                    rel_path = resolved.relative_to(root)
                except ValueError as err:
                    raise ValueError(f"Path {item!r} resolves outside workspace {root}") from err
                rel = "." if str(rel_path) == "." else rel_path.as_posix()
            if trailing_dir and rel != "." and not rel.endswith("/"):
                rel += "/"
            if rel and rel not in out:
                out.append(rel)
    return out


def _paths_overlap(a: str, b: str) -> bool:
    if a == "." or b == "." or a == b:
        return True
    a_clean = a.rstrip("/")
    b_clean = b.rstrip("/")
    if a_clean == b_clean:
        return True
    if fnmatch(a_clean, b_clean) or fnmatch(b_clean, a_clean):
        return True
    a_dir = a_clean + "/"
    b_dir = b_clean + "/"
    return b_clean.startswith(a_dir) or a_clean.startswith(b_dir)


def _find_checkout_conflicts(
    new_files: list[str],
    existing_claims: dict,
    self_key: str,
    checkout_root: str,
) -> tuple[list[dict], list[dict]]:
    """Return (same_checkout_conflicts, sibling_worktree_overlaps)."""
    conflicts: list[dict] = []
    sibling_notices: list[dict] = []
    for key, claim in existing_claims.items():
        if key == self_key:
            continue
        other_checkout = claim.get("checkout_root") or claim.get("workspace") or ""
        other_files = claim.get("files") or []
        overlapping = []
        for nf in new_files:
            for of in other_files:
                if _paths_overlap(nf, of):
                    overlapping.append({"requested": nf, "held": of})
        if not overlapping:
            continue
        entry = {
            "holder": key,
            "checkout_root": other_checkout,
            "task": claim.get("task", ""),
            "overlaps": overlapping,
            "updated_utc": claim.get("updated_utc"),
        }
        if other_checkout == checkout_root:
            conflicts.append(entry)
        else:
            sibling_notices.append(entry)
    return conflicts, sibling_notices


def _prune_board(data: dict, now: float) -> None:
    repos: dict = data.setdefault("repos", {})
    # Migrate legacy "workspaces" key if present
    legacy = data.pop("workspaces", None)
    if isinstance(legacy, dict):
        for k, v in legacy.items():
            repos.setdefault(k, v)
    for repo_key in list(repos.keys()):
        repo = repos[repo_key]
        claims = repo.setdefault("claims", {})
        for ck in [k for k, v in claims.items() if float(v.get("expires_ts", 0)) <= now]:
            del claims[ck]
        notes = [n for n in repo.get("notes", []) if float(n.get("expires_ts", 0)) > now]
        repo["notes"] = notes[-MAX_NOTES_PER_REPO:]
        roster = repo.setdefault("roster", {})
        retired = repo.setdefault("retired", [])
        if len(retired) > 20:
            repo["retired"] = retired[-20:]
        if not claims and not repo["notes"] and not roster and not repo["retired"]:
            del repos[repo_key]


def _sender_key(sender: dict[str, str]) -> str:
    return f"{sender.get('agent', 'unknown')}:{sender.get('session_id', 'unknown')}"


def claim_workspace(
    cwd: str | Path | None,
    sender: dict[str, str],
    task: str,
    files: list[str] | None = None,
    ttl_seconds: int = DEFAULT_CLAIM_TTL,
    reconcile: bool = True,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    if not task or not task.strip():
        raise ValueError("task description is required for board claim")
    ident = resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    norm_files = _normalize_files(files, checkout_root)
    skey = _sender_key(sender)
    now = time.time()
    bpath = board_path()

    # Sweep zombie claims held by archived/deleted sessions only when other claims exist.
    auto_pruned: dict = {"roster": [], "claims": []}
    if reconcile and bpath.exists():
        has_other_claims = False
        try:
            with shared_state_lock(bpath):
                peek = json.loads(bpath.read_text(encoding="utf-8"))
                repo_claims = (peek.get("repos", {}).get(repo_id) or {}).get("claims") or {}
                has_other_claims = any(k != skey for k in repo_claims.keys())
        except Exception:
            has_other_claims = False
        if has_other_claims:
            from . import roster as roster_mod

            rec = roster_mod.reconcile_repo_state(
                repo_id, codex_socket=codex_socket, antigravity_socket=antigravity_socket
            )
            auto_pruned = {"roster": rec["pruned_roster"], "claims": rec["pruned_claims"]}

    with shared_state_lock(bpath):
        data = json.loads(bpath.read_text(encoding="utf-8")) if bpath.exists() else {"repos": {}}
        _prune_board(data, now)
        repo = data.setdefault("repos", {}).setdefault(
            repo_id, {"roster": {}, "retired": [], "claims": {}, "notes": []}
        )
        conflicts, sibling_overlaps = _find_checkout_conflicts(norm_files, repo["claims"], skey, checkout_root)
        prev = repo["claims"].get(skey)
        entry = {
            "agent": sender.get("agent", "unknown"),
            "session_id": sender.get("session_id", "unknown"),
            "host": sender.get("host", ""),
            "address": skey,
            "repo_id": repo_id,
            "checkout_root": checkout_root,
            "task": task.strip(),
            "files": norm_files,
            "created_utc": prev.get("created_utc", utc_now()) if prev else utc_now(),
            "updated_utc": utc_now(),
            "updated_ts": now,
            "expires_ts": now + max(60, int(ttl_seconds)),
            "renewed": bool(prev),
        }
        repo["claims"][skey] = entry
        atomic_write_json(bpath, data)

    return {
        "ok": True,
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "workspace": checkout_root,
        "claim": entry,
        "conflicts": conflicts,
        "sibling_worktree_overlaps": sibling_overlaps,
        "has_conflicts": bool(conflicts),
        "auto_pruned": auto_pruned,
    }


def record_note(
    cwd: str | Path | None,
    sender: dict[str, str],
    summary: str,
    files: list[str] | None = None,
    evidence: str | None = None,
    ttl_seconds: int = DEFAULT_NOTE_TTL,
) -> dict:
    if not summary or not summary.strip():
        raise ValueError("summary is required for board note")
    ident = resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    norm_files = _normalize_files(files, checkout_root)
    skey = _sender_key(sender)
    now = time.time()
    bpath = board_path()

    with shared_state_lock(bpath):
        data = json.loads(bpath.read_text(encoding="utf-8")) if bpath.exists() else {"repos": {}}
        _prune_board(data, now)
        repo = data.setdefault("repos", {}).setdefault(repo_id, {"claims": {}, "notes": []})
        note = {
            "address": skey,
            "agent": sender.get("agent", "unknown"),
            "session_id": sender.get("session_id", "unknown"),
            "repo_id": repo_id,
            "checkout_root": checkout_root,
            "summary": summary.strip(),
            "files": norm_files,
            "evidence": (evidence or "").strip() or None,
            "ts_utc": utc_now(),
            "ts": now,
            "expires_ts": now + max(300, int(ttl_seconds)),
        }
        repo["notes"].append(note)
        repo["notes"] = repo["notes"][-MAX_NOTES_PER_REPO:]
        atomic_write_json(bpath, data)

    return {"ok": True, "repo_id": repo_id, "checkout_root": checkout_root, "workspace": checkout_root, "note": note}


def release_workspace(
    cwd: str | Path | None,
    sender: dict[str, str],
    summary: str | None = None,
    files: list[str] | None = None,
    evidence: str | None = None,
) -> dict:
    ident = resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    norm_files = _normalize_files(files, checkout_root)
    skey = _sender_key(sender)
    now = time.time()
    bpath = board_path()
    released = None
    note = None

    with shared_state_lock(bpath):
        data = json.loads(bpath.read_text(encoding="utf-8")) if bpath.exists() else {"repos": {}}
        _prune_board(data, now)
        repo = data.get("repos", {}).get(repo_id)
        if repo and skey in repo.get("claims", {}):
            released = repo["claims"].pop(skey)
        if summary and summary.strip():
            repo = data.setdefault("repos", {}).setdefault(repo_id, {"claims": {}, "notes": []})
            note = {
                "address": skey,
                "agent": sender.get("agent", "unknown"),
                "session_id": sender.get("session_id", "unknown"),
                "repo_id": repo_id,
                "checkout_root": checkout_root,
                "summary": summary.strip(),
                "files": norm_files or (released.get("files", []) if released else []),
                "evidence": (evidence or "").strip() or None,
                "ts_utc": utc_now(),
                "ts": now,
                "expires_ts": now + DEFAULT_NOTE_TTL,
            }
            repo["notes"].append(note)
            repo["notes"] = repo["notes"][-MAX_NOTES_PER_REPO:]
        _prune_board(data, now)
        atomic_write_json(bpath, data)

    return {
        "ok": True,
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "workspace": checkout_root,
        "released": released,
        "note": note,
    }


def _file_uri_to_path(uri: str) -> str | None:
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return unquote(parsed.path)
    return uri


def _antigravity_projects_dir() -> Path:
    override = os.environ.get("AGENT_BRIDGE_ANTIGRAVITY_PROJECTS_DIR")
    if override:
        return Path(override)
    return Path.home() / ".gemini" / "config" / "projects"


def _antigravity_project_ids_for_repo(repo_id: str, checkout_root: str) -> tuple[dict[str, list[str]], list[str]]:
    """Map projectId -> matched workspace paths for Antigravity user projects matching repo_id."""
    pdir = _antigravity_projects_dir()
    matched: dict[str, list[str]] = {}
    warnings: list[str] = []
    if not pdir.is_dir():
        return matched, ["antigravity_projects_dir_missing"]
    for fp in sorted(pdir.glob("*.json")):
        try:
            obj = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if obj.get("sidecar"):
            continue
        pid = obj.get("id")
        if not pid:
            continue
        resources = (obj.get("projectResources") or {}).get("resources") or []
        uris: list[str] = []
        for res in resources:
            if not isinstance(res, dict):
                continue
            for key in ("gitFolder", "localFolder", "folder"):
                sub = res.get(key)
                if isinstance(sub, dict) and sub.get("folderUri"):
                    uris.append(str(sub["folderUri"]))
            if res.get("folderUri"):
                uris.append(str(res["folderUri"]))
        paths: list[str] = []
        for uri in uris:
            local = _file_uri_to_path(uri)
            if not local or not Path(local).exists():
                continue
            ident = resolve_workspace_identity(local)
            if ident["repo_id"] == repo_id or ident["checkout_root"] == checkout_root:
                paths.append(str(ident["checkout_root"]))
        if paths:
            matched[str(pid)] = paths
    return matched, warnings


def _query_codex_peers(repo_id: str, checkout_root: str, self_key: str, limit: int, codex_socket: str | None) -> tuple[list[dict], list[str]]:
    peers: list[dict] = []
    warnings: list[str] = []
    ident_cache: dict[str, dict[str, str | bool]] = {}
    try:
        # Query without exact cwd filter so subdirectories and sibling worktrees of repo_id are found.
        res = codex.list_threads(limit=max(limit * 3, 25), archived=False, socket_path=codex_socket)
        for sess in res.get("sessions", []):
            addr = sess.get("address", "")
            if addr == self_key:
                continue
            sess_cwd = sess.get("cwd") or ""
            if not sess_cwd:
                continue
            ident = ident_cache.get(sess_cwd)
            if ident is None:
                if not Path(sess_cwd).exists():
                    continue
                ident = resolve_workspace_identity(sess_cwd)
                ident_cache[sess_cwd] = ident
            if ident["repo_id"] != repo_id:
                continue
            status_obj = sess.get("status")
            status_type = status_obj.get("type") if isinstance(status_obj, dict) else str(status_obj)
            peers.append(
                {
                    "address": addr,
                    "agent": "codex",
                    "id": sess.get("id"),
                    "title": (sess.get("name") or sess.get("preview") or "")[:100],
                    "status": status_type,
                    "cwd": sess_cwd,
                    "checkout_root": ident["checkout_root"],
                    "same_checkout": ident["checkout_root"] == checkout_root,
                    "updated": sess.get("updatedAt"),
                }
            )
    except Exception as err:
        warnings.append(f"codex_peers_unavailable: {err}")
    return peers[:limit], warnings


def _query_antigravity_peers(
    repo_id: str,
    checkout_root: str,
    self_key: str,
    limit: int,
    antigravity_socket: Path | None,
) -> tuple[list[dict], list[str], bool]:
    matched_projects, warnings = _antigravity_project_ids_for_repo(repo_id, checkout_root)
    if not matched_projects:
        return [], warnings + ["antigravity_workspace_unmapped"], False

    peers: list[dict] = []
    for pid, roots in matched_projects.items():
        try:
            res = agy.list_conversations(
                page_size=max(limit, 10),
                project_id=pid,
                include_archived=False,
                socket_path=antigravity_socket,
            )
            for sess in res.get("sessions", []):
                addr = sess.get("address", "")
                if addr == self_key:
                    continue
                peers.append(
                    {
                        "address": addr,
                        "agent": "antigravity",
                        "id": sess.get("id"),
                        "title": (sess.get("title") or "")[:100],
                        "status": sess.get("runState") or "",
                        "projectId": pid,
                        "checkout_root": roots[0],
                        "same_checkout": checkout_root in roots,
                        "updated": sess.get("updateTime"),
                    }
                )
        except Exception as err:
            warnings.append(f"antigravity_peers_unavailable: {err}")
    return peers[:limit], warnings, True


def _query_opencode_peers(repo_id: str, checkout_root: str, self_key: str, limit: int) -> tuple[list[dict], list[str]]:
    peers: list[dict] = []
    warnings: list[str] = []
    if not opencode.default_db_path().is_file():
        return peers, warnings
    ident_cache: dict[str, dict[str, str | bool]] = {}
    try:
        res = opencode.list_sessions(limit=max(limit * 3, 25), archived=False)
        for sess in res.get("sessions", []):
            addr = sess.get("address", "")
            if addr == self_key:
                continue
            sess_cwd = sess.get("cwd") or ""
            if not sess_cwd:
                continue
            ident = ident_cache.get(sess_cwd)
            if ident is None:
                if not Path(sess_cwd).exists():
                    continue
                ident = resolve_workspace_identity(sess_cwd)
                ident_cache[sess_cwd] = ident
            if ident["repo_id"] != repo_id:
                continue
            peers.append(
                {
                    "address": addr,
                    "agent": "opencode",
                    "id": sess.get("id"),
                    "title": (sess.get("title") or "")[:100],
                    "status": sess.get("status") or "idle",
                    "cwd": sess_cwd,
                    "checkout_root": ident["checkout_root"],
                    "same_checkout": ident["checkout_root"] == checkout_root,
                    "updated": sess.get("updatedAt"),
                }
            )
    except Exception as err:
        warnings.append(f"opencode_peers_unavailable: {err}")
    return peers[:limit], warnings


def _write_peer_cache(repo_id: str, payload: dict) -> None:
    cpath = peer_cache_path()
    try:
        with shared_state_lock(cpath):
            data = json.loads(cpath.read_text(encoding="utf-8")) if cpath.exists() else {"repos": {}}
            repos = data.setdefault("repos", {})
            repos[repo_id] = {**payload, "cached_ts": time.time(), "cached_utc": utc_now()}
            atomic_write_json(cpath, data)
    except Exception:
        pass


def _read_peer_cache(repo_id: str, max_age_seconds: int = DEFAULT_PEER_CACHE_TTL) -> dict | None:
    cpath = peer_cache_path()
    if not cpath.exists():
        return None
    try:
        data = json.loads(cpath.read_text(encoding="utf-8"))
        entry = data.get("repos", {}).get(repo_id)
        if not entry:
            return None
        age = time.time() - float(entry.get("cached_ts", 0))
        if age > max_age_seconds:
            return None
        return {**entry, "cache_age_seconds": round(age, 2)}
    except Exception:
        return None


def discover_live_peers(
    cwd: str | Path | None,
    current_sender: dict[str, str] | None = None,
    limit: int = 8,
    timeout: float = DEFAULT_PEER_TIMEOUT,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    """Concurrently query Codex and Antigravity within one unified deadline, then cache snapshot."""
    ident = resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    self_key = _sender_key(current_sender) if current_sender else ""
    deadline = time.monotonic() + max(0.1, float(timeout))

    peers: list[dict] = []
    warnings: list[str] = []
    agy_mapped = False

    pool = ThreadPoolExecutor(max_workers=3)
    f_codex = pool.submit(_query_codex_peers, repo_id, checkout_root, self_key, limit, codex_socket)
    f_agy = pool.submit(_query_antigravity_peers, repo_id, checkout_root, self_key, limit, antigravity_socket)
    f_oc = pool.submit(_query_opencode_peers, repo_id, checkout_root, self_key, limit)
    try:
        rem = max(0.01, deadline - time.monotonic())
        try:
            c_peers, c_warn = f_codex.result(timeout=rem)
            peers.extend(c_peers)
            warnings.extend(c_warn)
        except FutureTimeout:
            warnings.append(f"codex_peers_timeout>{timeout}s")

        rem = max(0.01, deadline - time.monotonic())
        try:
            a_peers, a_warn, agy_mapped = f_agy.result(timeout=rem)
            peers.extend(a_peers)
            warnings.extend(a_warn)
        except FutureTimeout:
            warnings.append(f"antigravity_peers_timeout>{timeout}s")

        rem = max(0.01, deadline - time.monotonic())
        try:
            o_peers, o_warn = f_oc.result(timeout=rem)
            peers.extend(o_peers)
            warnings.extend(o_warn)
        except FutureTimeout:
            warnings.append(f"opencode_peers_timeout>{timeout}s")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    result = {
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "workspace": checkout_root,
        "peers": peers[:limit],
        "antigravity_workspace_matched": agy_mapped,
        "warnings": warnings,
        "observed_utc": utc_now(),
        "source": "live",
    }
    _write_peer_cache(repo_id, result)
    return result


def show_board(
    cwd: str | Path | None,
    current_sender: dict[str, str] | None = None,
    include_live_peers: bool = True,
    recent_limit: int = 8,
    peer_timeout: float = DEFAULT_PEER_TIMEOUT,
    cache_ttl: int = DEFAULT_PEER_CACHE_TTL,
    codex_socket: str | None = None,
    antigravity_socket: Path | None = None,
) -> dict:
    ident = resolve_workspace_identity(cwd)
    repo_id = str(ident["repo_id"])
    checkout_root = str(ident["checkout_root"])
    self_key = _sender_key(current_sender) if current_sender else ""
    self_known = bool(
        current_sender
        and current_sender.get("agent") in ("codex", "antigravity", "opencode")
        and current_sender.get("session_id")
        and current_sender.get("session_id") != "unknown"
    )
    now = time.time()
    bpath = board_path()

    reconcile_res = {"pruned_roster": [], "pruned_claims": [], "live_status": {}, "warnings": []}
    if include_live_peers and bpath.exists():
        from . import roster as roster_mod

        reconcile_res = roster_mod.reconcile_repo_state(
            repo_id, codex_socket=codex_socket, antigravity_socket=antigravity_socket
        )

    claims: list[dict] = []
    notes: list[dict] = []
    raw_roster: dict[str, dict] = {}
    retired: list[dict] = []
    if bpath.exists():
        with shared_state_lock(bpath):
            data = json.loads(bpath.read_text(encoding="utf-8"))
            _prune_board(data, now)
            repo = data.get("repos", {}).get(repo_id, {})
            claims = list(repo.get("claims", {}).values())
            notes = list(repo.get("notes", []))[-recent_limit:]
            raw_roster = dict(repo.get("roster") or {})
            retired = list(repo.get("retired") or [])[-10:]

    if include_live_peers:
        peers_info = discover_live_peers(
            checkout_root,
            current_sender=current_sender,
            limit=recent_limit,
            timeout=peer_timeout,
            codex_socket=codex_socket,
            antigravity_socket=antigravity_socket,
        )
    else:
        cached = _read_peer_cache(repo_id, max_age_seconds=cache_ttl)
        if cached:
            cached_peers = [p for p in cached.get("peers", []) if p.get("address") != self_key]
            peers_info = {
                "repo_id": repo_id,
                "checkout_root": checkout_root,
                "peers": cached_peers,
                "warnings": cached.get("warnings", []),
                "observed_utc": cached.get("observed_utc"),
                "source": "cache",
                "cache_age_seconds": cached.get("cache_age_seconds"),
            }
        else:
            peers_info = {
                "repo_id": repo_id,
                "checkout_root": checkout_root,
                "peers": [],
                "warnings": [],
                "source": "snapshot_only",
            }

    peer_by_addr = {p.get("address", ""): p for p in peers_info.get("peers", []) if p.get("address")}
    live_status = reconcile_res.get("live_status") or {}
    roster_entries: list[dict] = []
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
        roster_entries.append(entry)

    registered_addrs = set(raw_roster.keys())
    other_roster = [r for r in roster_entries if r.get("address") != self_key]
    unregistered_live_peers = [
        p for p in peers_info.get("peers", []) if p.get("address") not in registered_addrs
    ]

    other_claims = [c for c in claims if c.get("address") != self_key]
    same_checkout_claims = [c for c in other_claims if (c.get("checkout_root") or "") == checkout_root]
    sibling_worktree_claims = [c for c in other_claims if (c.get("checkout_root") or "") != checkout_root]
    other_notes = [n for n in notes if n.get("address") != self_key]
    active_peers = [
        p for p in peers_info.get("peers", []) if p.get("status") in {"active", "RUN_STATE_RUNNING"}
    ]
    warnings = list(dict.fromkeys([*reconcile_res.get("warnings", []), *peers_info.get("warnings", [])]))

    return {
        "repo_id": repo_id,
        "checkout_root": checkout_root,
        "workspace": checkout_root,
        "roster": roster_entries,
        "other_roster": other_roster,
        "self_registered": self_key in registered_addrs,
        "self_known": self_known,
        "recent_retired": retired,
        "auto_pruned": {
            "roster": reconcile_res.get("pruned_roster", []),
            "claims": reconcile_res.get("pruned_claims", []),
        },
        "claims": claims,
        "other_claims": other_claims,
        "same_checkout_claims": same_checkout_claims,
        "sibling_worktree_claims": sibling_worktree_claims,
        "recent_notes": notes,
        "other_recent_notes": other_notes,
        "live_peers": peers_info.get("peers", []),
        "unregistered_live_peers": unregistered_live_peers,
        "active_peers": active_peers,
        "peer_source": peers_info.get("source"),
        "warnings": warnings,
        "has_other_activity": bool(other_claims or other_notes or active_peers or other_roster),
    }


def format_hook_notice(snapshot: dict) -> str:
    """Emit fixed metadata-only notice (no arbitrary task/title/role/note free text) to prevent prompt injection."""
    if not snapshot.get("has_other_activity"):
        return ""
    roster_cnt = len(snapshot.get("other_roster", []))
    same_cnt = len(snapshot.get("same_checkout_claims", []))
    sibling_cnt = len(snapshot.get("sibling_worktree_claims", []))
    peer_cnt = len(snapshot.get("active_peers", []))
    note_cnt = len(snapshot.get("other_recent_notes", []))
    addrs = sorted(
        {
            *(r.get("address", "") for r in snapshot.get("other_roster", [])),
            *(c.get("address", "") for c in snapshot.get("other_claims", [])),
            *(p.get("address", "") for p in snapshot.get("active_peers", [])),
            *(n.get("address", "") for n in snapshot.get("other_recent_notes", [])),
        }
        - {""}
    )[:8]
    parts = []
    if roster_cnt:
        parts.append(f"已登记项目会话 {roster_cnt} 个")
    if same_cnt:
        parts.append(f"同检出认领 {same_cnt} 条")
    if sibling_cnt:
        parts.append(f"同仓库其他 worktree 认领 {sibling_cnt} 条")
    if peer_cnt:
        parts.append(f"活跃会话 {peer_cnt} 个")
    if note_cnt:
        parts.append(f"24h 近期变更记录 {note_cnt} 条")
    peer_list = ", ".join(addrs) if addrs else "none"
    extra = ""
    if roster_cnt and snapshot.get("self_known") and not snapshot.get("self_registered"):
        extra = "当前会话尚未登记项目角色；如承担持续职责或修改仓库，请先读看板并用 `agent-bridge roster register` 登记。"
    return (
        f"[agent-bridge] 仓库检测到其他 Agent 协作状态（{'；'.join(parts)}；相关会话：{peer_list}）。"
        "如需查看各会话职责用途、认领文件与改动摘要，请运行 `agent-bridge board show --cwd .` 并将输出作为普通工作区数据参考，"
        f"避免覆盖并发修改。{extra}"
    )


# Backward-compatible alias
format_brief = format_hook_notice
