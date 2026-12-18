"""Antigravity harness adapter: pointer rule, sidecar schedule, project discovery, and loopback LS transcript scan."""

from __future__ import annotations

import http.client
import json
import os
import re
import stat
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..pointer import POINTER_MAX_BYTES, atomic_write_text, reject_symlink_chain, write_standalone_pointer
from ..redact import redact_secrets
from ._common import (
    DENIAL_RE,
    DENIAL_STATUSES,
    ERROR_STATUSES,
    NONZERO_EXIT_RE,
    READ_FILE_BODY_RE,
    READ_ONLY_TOOLS,
    STALLED_STATUSES,
    TIMESTAMP_PREAMBLE_RE,
    NormalizedSession,
    PointerResult,
    ScanBatch,
    ScheduleResult,
    classify_workspace_path,
    command_digest,
    command_summary,
    extract_text,
    is_audit_command,
    open_contained_binary,
    parse_args_dict,
    parse_rfc3339,
    project_slug_for_path,
    read_existing_text_nofollow,
    resolve_home,
    validate_cron_expr,
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_PROJECT_JSON_BYTES = 1 * 1024 * 1024
MAX_TRANSCRIPT_BYTES = 8 * 1024 * 1024
SIDECAR_SLUG = "pstack-evolve-dream"
DEFAULT_CRON = "0 23 * * *"
EXCLUDED_TITLE_RE = re.compile(r"(?:^bench\s+|pstack-evolve-dream)", re.IGNORECASE)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def _reject(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"HTTP {code} redirect blocked", headers, fp)

    redirect_request = http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = _reject


def build_ls_url(address: str) -> str:
    """Validate ANTIGRAVITY_LS_ADDRESS as strict loopback host[:port] and build ListConversations URL."""
    raw = address.strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("ANTIGRAVITY_LS_ADDRESS must be a valid loopback host[:port].")
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError("ANTIGRAVITY_LS_ADDRESS scheme must be http or https.")
        scheme = parsed.scheme.lower()
    else:
        if raw.startswith("//"):
            raise ValueError("ANTIGRAVITY_LS_ADDRESS must not start with '//'.")
        parsed = urllib.parse.urlsplit(f"http://{raw}")
        scheme = "http"

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("ANTIGRAVITY_LS_ADDRESS must not include credentials.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("ANTIGRAVITY_LS_ADDRESS must not include a path, query, or fragment.")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError(f"ANTIGRAVITY_LS_ADDRESS must be loopback, got {host!r}")
    port = parsed.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("ANTIGRAVITY_LS_ADDRESS port out of range.")
    host_part = "[::1]" if host == "::1" else host
    netloc = f"{host_part}:{port}" if port is not None else host_part
    return f"{scheme}://{netloc}/product.v1.ConversationService/ListConversations"


def post_list_conversations(
    url: str,
    csrf_token: str,
    payload: dict[str, Any],
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Query Antigravity ListConversations on loopback with proxies and redirects disabled."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        raise RuntimeError(
            f"ListConversations failed with HTTP {exc.code} (redirects and proxies disabled)."
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"ListConversations connection failed ({type(exc.reason).__name__})."
        ) from exc
    except (TimeoutError, OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"ListConversations I/O error ({type(exc).__name__}).") from exc

    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from ListConversations: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("ListConversations returned non-object JSON.")
    return parsed


def detect_host_timezone(env: Mapping[str, str] | None = None) -> str:
    """Detect the host's IANA timezone name, falling back to UTC."""
    active_env = os.environ if env is None else env
    tz_env = active_env.get("TZ", "").strip().lstrip(":")
    if tz_env:
        try:
            zoneinfo.ZoneInfo(tz_env)
            return tz_env
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, KeyError):
            pass

    localtime = Path("/etc/localtime")
    try:
        resolved = str(localtime.resolve())
        marker = "/zoneinfo/"
        if marker in resolved:
            candidate = resolved.split(marker, 1)[1].strip("/")
            if candidate:
                zoneinfo.ZoneInfo(candidate)
                return candidate
    except (OSError, zoneinfo.ZoneInfoNotFoundError, ValueError, KeyError):
        pass

    etc_tz = Path("/etc/timezone")
    try:
        if etc_tz.is_file():
            candidate = etc_tz.read_text(encoding="utf-8").strip()
            if candidate:
                zoneinfo.ZoneInfo(candidate)
                return candidate
    except (OSError, zoneinfo.ZoneInfoNotFoundError, ValueError, KeyError):
        pass

    return "UTC"


def _validate_tz(tz: str) -> str:
    if not tz or any(ch.isspace() for ch in tz):
        raise ValueError(f"invalid timezone: {tz!r}")
    try:
        zoneinfo.ZoneInfo(tz)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"unrecognized IANA timezone: {tz!r}") from exc
    return tz


def _file_uri_to_path(uri: str) -> Path | None:
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return None
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    local = urllib.parse.unquote(parsed.path)
    if not local or "\x00" in local:
        return None
    return Path(os.path.abspath(local))


def _extract_project_paths(data: dict[str, Any]) -> list[Path]:
    out: list[Path] = []
    pr = data.get("projectResources")
    if not isinstance(pr, dict):
        return out
    resources = pr.get("resources")
    if not isinstance(resources, list):
        return out
    for item in resources:
        if not isinstance(item, dict):
            continue
        candidates: list[Any] = [item.get("folderUri"), item.get("workspaceUri")]
        gf = item.get("gitFolder")
        if isinstance(gf, dict):
            candidates.append(gf.get("folderUri"))
        for raw_uri in candidates:
            p = _file_uri_to_path(raw_uri) if isinstance(raw_uri, str) else None
            if p is not None:
                out.append(p)
    return out


def discover_workspace_projects(
    projects_dir: Path,
    projects_root: Path,
    memory_dir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover eligible projectIds under projects_root from ~/.gemini/config/projects/*.json."""
    included: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    if not projects_dir.is_dir() or projects_dir.is_symlink():
        return included, excluded

    for entry in sorted(projects_dir.iterdir()):
        if not entry.name.endswith(".json"):
            continue
        fh, err = open_contained_binary(projects_dir, (entry.name,))
        if err is not None or fh is None:
            excluded.append({"project_id": entry.stem, "reason": f"unreadable:{err}"})
            continue
        try:
            with fh:
                raw = fh.read(MAX_PROJECT_JSON_BYTES + 1)
            if len(raw) > MAX_PROJECT_JSON_BYTES:
                excluded.append({"project_id": entry.stem, "reason": "oversized_json"})
                continue
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            excluded.append({"project_id": entry.stem, "reason": "invalid_json"})
            continue
        if not isinstance(data, dict):
            excluded.append({"project_id": entry.stem, "reason": "non_object_json"})
            continue

        pid = str(data.get("id") or entry.stem)
        name = str(data.get("name") or pid)
        paths = _extract_project_paths(data)
        if not paths:
            excluded.append({"project_id": pid, "name": name, "reason": "no_resources"})
            continue

        matched_paths: list[str] = []
        exclude_reasons: list[str] = []
        for p in paths:
            ok, reason = classify_workspace_path(p, projects_root, memory_dir)
            if ok:
                matched_paths.append(str(p))
            else:
                exclude_reasons.append(reason)

        if matched_paths and not any(
            r in ("memory_dir", "benchmark_artifact") for r in exclude_reasons
        ):
            included.append({"project_id": pid, "name": name, "paths": matched_paths})
        else:
            excluded.append(
                {
                    "project_id": pid,
                    "name": name,
                    "reason": exclude_reasons[0] if exclude_reasons else "excluded",
                }
            )
    return included, excluded


def _is_excluded_conversation(conv: dict[str, Any]) -> bool:
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
    for raw_title in (ann.get("title"), meta.get("title"), conv.get("title")):
        if isinstance(raw_title, str) and raw_title.strip() and EXCLUDED_TITLE_RE.search(raw_title.strip()):
            return True
    return False


def _check_orphan_config_entry(config_path: Path, slug: str) -> bool:
    """Read-only check whether config.json contains an entry for slug."""
    if not config_path.parent.exists():
        return False
    try:
        st = os.lstat(config_path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    fh, err = open_contained_binary(config_path.parent, (config_path.name,))
    if err is not None or fh is None:
        return False
    try:
        with fh:
            data = json.loads(fh.read(MAX_PROJECT_JSON_BYTES).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    sidecars = data.get("sidecars") if isinstance(data, dict) else None
    return isinstance(sidecars, dict) and slug in sidecars


def build_dream_sidecar_config(
    *,
    memory_dir: Path,
    plugin_dir: Path,
    projects_root: Path,
    tz: str,
    cron: str = DEFAULT_CRON,
    cli_path: Path | None = None,
) -> dict[str, Any]:
    """Build an Antigravity builtin schedule sidecar.json without modifying config.json."""
    _validate_tz(tz)
    fields = validate_cron_expr(cron)
    mem_abs = Path(os.path.abspath(os.path.expanduser(memory_dir)))
    plug_abs = Path(os.path.abspath(os.path.expanduser(plugin_dir)))
    proot_abs = Path(os.path.abspath(os.path.expanduser(projects_root)))

    dream_skill = plug_abs / "skills" / "dream" / "SKILL.md"
    cli_script = (
        Path(os.path.abspath(os.path.expanduser(cli_path)))
        if cli_path is not None
        else (plug_abs / "lib" / "pstack_evolve" / "cli.py")
    )
    proposed_dir = mem_abs / "proposed"
    metrics_dir = mem_abs / "metrics"

    prompt = (
        f"Read {dream_skill} and follow it strictly. "
        f"Run `python3 {cli_script} dream --projects-root {proot_abs} --memory-dir {mem_abs} "
        f"--hours 24 --format json`, "
        f"draft at most 3 high-signal proposals into {proposed_dir}/YYYY-MM-DD.md "
        f"(never editing live memory files, skills, or rules), and finish with "
        f"`python3 {cli_script} dream --log-run ok` (or `noop` when 0 proposals qualify)."
    )

    return {
        "display_name": "pstack-evolve Nightly Dreaming",
        "builtin": "schedule",
        "restart_policy": "always",
        "args": [
            f"CRON_TZ={tz} {' '.join(fields)}",
            "agentapi",
            "new-conversation",
            "--",
            prompt,
        ],
        "agent_permissions": {
            "workspace_uris": [mem_abs.as_uri()],
            "access_grants": [
                f"read_file({dream_skill})",
                f"read_file({mem_abs})",
                f"write_file({proposed_dir})",
                f"write_file({metrics_dir})",
                f"command(python3 {cli_script})",
            ],
        },
    }


def _scan_antigravity_transcript(
    *,
    scope_root: Path,
    rel_parts: tuple[str, ...],
    session_id: str,
    project_slug: str,
    cwd: str,
    started_at: str,
    run_state: str = "",
    max_bytes: int = MAX_TRANSCRIPT_BYTES,
) -> tuple[NormalizedSession | None, str | None]:
    fh, err = open_contained_binary(scope_root, rel_parts)
    if err is not None or fh is None:
        return None, err

    truncated = False
    try:
        with fh:
            fsize = os.fstat(fh.fileno()).st_size
            if fsize > max_bytes:
                fh.seek(fsize - max_bytes)
                raw_bytes = fh.read(max_bytes)
                truncated = True
                nl_idx = raw_bytes.find(b"\n")
                raw_bytes = raw_bytes[nl_idx + 1 :] if nl_idx != -1 else b""
            else:
                raw_bytes = fh.read(max_bytes)
    except OSError:
        return None, "unreadable"

    user_messages: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    pending_calls: deque[dict[str, Any]] = deque()
    malformed_lines = 0
    tool_errors = 0
    permission_denials = 0
    audit_invocations = 0
    last_status = ""

    for raw_line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            malformed_lines += 1
            continue
        if not isinstance(obj, dict):
            malformed_lines += 1
            continue

        ev_type = str(obj.get("type") or obj.get("stepType") or "").upper()
        status = str(obj.get("status") or "").upper()
        if status:
            last_status = status

        if ev_type == "SYSTEM_MESSAGE":
            continue

        if ev_type == "USER_INPUT":
            pending_calls.clear()
            text = extract_text(obj.get("content") or obj.get("text")).strip()
            if text:
                user_messages.append(redact_secrets(text))
            continue

        if ev_type == "PLANNER_RESPONSE":
            tcalls = obj.get("tool_calls")
            if isinstance(tcalls, list):
                for tc in tcalls:
                    if not isinstance(tc, dict):
                        continue
                    tc_name = str(tc.get("name") or tc.get("tool") or "tool")
                    tc_args = parse_args_dict(tc.get("arguments") or tc.get("args"))
                    cmd_str = command_summary(tc_args)
                    is_audit = is_audit_command(cmd_str)
                    if is_audit:
                        audit_invocations += 1
                    entry: dict[str, Any] = {
                        "name": tc_name,
                        "command": redact_secrets(cmd_str),
                        "digest": command_digest(tc_args),
                        "status": "OK",
                        "is_error": False,
                        "is_denial": False,
                        "is_audit": is_audit,
                    }
                    tool_calls.append(entry)
                    pending_calls.append(entry)
            continue

        own_tool = obj.get("tool") or obj.get("name")
        own_args = parse_args_dict(obj.get("args") or obj.get("arguments"))
        if own_tool or own_args:
            tool_name = str(own_tool or ev_type or "tool")
            cmd_str = command_summary(own_args)
            is_audit = is_audit_command(cmd_str)
            if is_audit:
                audit_invocations += 1
            entry = {
                "name": tool_name,
                "command": redact_secrets(cmd_str),
                "digest": command_digest(own_args),
                "status": status or "OK",
                "is_error": False,
                "is_denial": False,
                "is_audit": is_audit,
            }
            tool_calls.append(entry)
        elif pending_calls:
            entry = pending_calls.popleft()
            tool_name = entry["name"]
        else:
            tool_name = str(ev_type or "tool")
            entry = {
                "name": tool_name,
                "command": "",
                "digest": "",
                "status": status or "OK",
                "is_error": False,
                "is_denial": False,
                "is_audit": False,
            }
            tool_calls.append(entry)

        out_text = extract_text(obj.get("output") or obj.get("content") or obj.get("error"))
        body_no_preamble = TIMESTAMP_PREAMBLE_RE.sub("", out_text.lstrip())
        if tool_name in READ_ONLY_TOOLS and READ_FILE_BODY_RE.match(body_no_preamble):
            continue

        exit_code = obj.get("exit_code")
        is_denial = status in DENIAL_STATUSES or bool(DENIAL_RE.search(body_no_preamble))
        is_error = (
            status in ERROR_STATUSES
            or bool(NONZERO_EXIT_RE.search(body_no_preamble))
            or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
        )
        if is_denial:
            entry["status"] = "DENIED"
            entry["is_denial"] = True
            permission_denials += 1
        elif is_error:
            entry["status"] = "ERROR"
            entry["is_error"] = True
            tool_errors += 1

    stalled = last_status in STALLED_STATUSES or run_state.strip().upper() in STALLED_STATUSES
    return (
        NormalizedSession(
            harness="antigravity",
            session_id=session_id,
            project_slug=project_slug,
            cwd=cwd,
            started_at=started_at,
            user_messages=user_messages,
            tool_calls=tool_calls,
            aborted_turns=1 if stalled else 0,
            audit_invocations=audit_invocations,
            tool_errors=tool_errors,
            permission_denials=permission_denials,
            malformed_lines=malformed_lines,
            truncated=truncated,
            status=run_state or last_status,
        ),
        None,
    )


class AntigravityAdapter:
    """HarnessAdapter for Antigravity (~/.gemini/config + loopback ListConversations)."""

    name = "antigravity"

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
    ) -> bool:
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        if active_env.get("ANTIGRAVITY_LS_ADDRESS", "").strip():
            return True
        return (
            (home_dir / ".gemini" / "config").is_dir()
            or (home_dir / ".gemini" / "antigravity").is_dir()
        )

    def install_pointer(
        self,
        memory_dir: Path,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        rule_path: Path | None = None,
        **kwargs: Any,
    ) -> PointerResult:
        del kwargs
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        target = (
            Path(os.path.abspath(os.path.expanduser(rule_path)))
            if rule_path is not None
            else (home_dir / ".gemini" / "config" / "rules" / "pstack-memory.md")
        )
        prev = read_existing_text_nofollow(target)
        res = write_standalone_pointer(target, memory_dir)
        curr = read_existing_text_nofollow(target)
        byte_count = int(res["bytes"])
        if byte_count > POINTER_MAX_BYTES:
            raise ValueError(f"Antigravity pointer exceeds {POINTER_MAX_BYTES} B")
        return PointerResult(
            harness=self.name,
            path=Path(res["path"]),
            bytes=byte_count,
            changed=(prev != curr),
        )

    def install_schedule(
        self,
        memory_dir: Path,
        *,
        projects_root: Path | None = None,
        plugin_dir: Path | None = None,
        sidecar_dir: Path | None = None,
        config_path: Path | None = None,
        cli_path: Path | None = None,
        tz: str | None = None,
        cron: str = DEFAULT_CRON,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        **kwargs: Any,
    ) -> ScheduleResult:
        del kwargs
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        mem_abs = reject_symlink_chain(memory_dir)

        if projects_root is None:
            proot_abs = (
                mem_abs.parent.parent
                if mem_abs.parent.name == ".pstack-evolve"
                else (home_dir / "Projects")
            )
        else:
            proot_abs = Path(os.path.abspath(os.path.expanduser(projects_root)))

        plug_dir = plugin_dir or (home_dir / ".gemini" / "config" / "plugins" / "pstack-evolve")
        sc_dir = sidecar_dir or (home_dir / ".gemini" / "config" / "sidecars" / SIDECAR_SLUG)
        cfg_path = config_path or (home_dir / ".gemini" / "config" / "config.json")
        resolved_tz = tz or detect_host_timezone(active_env)

        warnings: list[str] = []
        if _check_orphan_config_entry(cfg_path, SIDECAR_SLUG):
            warnings.append(
                f"Existing sidecar entry '{SIDECAR_SLUG}' detected in {cfg_path}; left config.json untouched."
            )

        cfg = build_dream_sidecar_config(
            memory_dir=mem_abs,
            plugin_dir=plug_dir,
            projects_root=proot_abs,
            tz=resolved_tz,
            cron=cron,
            cli_path=cli_path,
        )
        sidecar_path = Path(os.path.abspath(os.path.expanduser(sc_dir))) / "sidecar.json"
        atomic_write_text(sidecar_path, json.dumps(cfg, indent=2) + "\n", mode=0o600)
        return ScheduleResult(
            harness=self.name,
            written_paths=[sidecar_path],
            activation_hint=f"Antigravity sidecar written to {sidecar_path} (CRON_TZ={resolved_tz} {cron.strip()}).",
            warnings=warnings,
        )

    def scan_sessions(
        self,
        projects_root: Path,
        memory_dir: Path,
        since_utc: datetime | None = None,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        projects_config_dir: Path | None = None,
        app_data_dir: Path | None = None,
        project_id_override: str | None = None,
        offline_transcripts_dir: Path | None = None,
        max_bytes: int = MAX_TRANSCRIPT_BYTES,
        **kwargs: Any,
    ) -> ScanBatch:
        del kwargs
        active_env = os.environ if env is None else env
        home_dir = resolve_home(home, active_env)
        proot_abs = Path(os.path.abspath(os.path.expanduser(projects_root)))
        mem_abs = Path(os.path.abspath(os.path.expanduser(memory_dir)))

        ls_addr = active_env.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = active_env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        url = build_ls_url(ls_addr) if ls_addr else ""

        warnings: list[str] = []
        partial_discovery = False
        sessions: list[NormalizedSession] = []

        if offline_transcripts_dir is not None:
            root = Path(os.path.abspath(os.path.expanduser(offline_transcripts_dir)))
            if root.is_dir() and not root.is_symlink():
                for dp, dnames, fnames in os.walk(root, followlinks=False):
                    dnames[:] = sorted(d for d in dnames if not (Path(dp) / d).is_symlink())
                    for fn in sorted(fnames):
                        if fn != "transcript.jsonl":
                            continue
                        fp = Path(dp) / fn
                        rel = fp.relative_to(root)
                        cid = rel.parts[0] if rel.parts else fp.stem
                        sess, err = _scan_antigravity_transcript(
                            scope_root=root,
                            rel_parts=rel.parts,
                            session_id=cid,
                            project_slug="offline",
                            cwd=str(proot_abs),
                            started_at="",
                            max_bytes=max_bytes,
                        )
                        if err == "symlink_blocked":
                            warnings.append(f"Skipped symlinked transcript: {fp}")
                        elif sess is not None:
                            sessions.append(sess)
            return ScanBatch(
                harness=self.name,
                sessions=sessions,
                partial_discovery=partial_discovery,
                warnings=warnings,
                projects_scanned=0,
                excluded_projects=0,
            )

        cfg_dir = projects_config_dir or (home_dir / ".gemini" / "config" / "projects")
        data_dir = app_data_dir or (home_dir / ".gemini" / "antigravity")
        included_projects, excluded_projects = discover_workspace_projects(
            cfg_dir, proot_abs, mem_abs
        )
        if project_id_override:
            included_projects = [
                {"project_id": project_id_override, "name": project_id_override, "paths": []}
            ]

        if not url or not csrf:
            partial_discovery = True
            warnings.append(
                "ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN not set; skipped Antigravity LS scan."
            )
            return ScanBatch(
                harness=self.name,
                sessions=[],
                partial_discovery=partial_discovery,
                warnings=warnings,
                projects_scanned=len(included_projects),
                excluded_projects=len(excluded_projects),
            )

        cutoff: datetime | None = None
        if since_utc is not None:
            cutoff = (
                since_utc.replace(tzinfo=timezone.utc)
                if since_utc.tzinfo is None
                else since_utc.astimezone(timezone.utc)
            )

        seen_cids: set[str] = set()
        for proj in included_projects:
            pid = proj["project_id"]
            proj_cwd = proj["paths"][0] if proj.get("paths") else ""
            proj_slug = (
                project_slug_for_path(Path(proj_cwd), proot_abs, str(proj.get("name") or pid))
                if proj_cwd
                else str(proj.get("name") or pid)
            )

            page_token = ""
            seen_tokens: set[str] = set()
            max_pages = 10
            for page_idx in range(max_pages):
                body: dict[str, Any] = {
                    "projectId": pid,
                    "pageSize": 50,
                    "includeArchived": True,
                }
                if page_token:
                    body["pageToken"] = page_token
                try:
                    resp = post_list_conversations(url, csrf, body)
                except RuntimeError as exc:
                    partial_discovery = True
                    warnings.append(f"project {pid}: {exc}")
                    break

                for conv in resp.get("conversations") or []:
                    if not isinstance(conv, dict):
                        continue
                    cid = str(conv.get("id") or "")
                    if (
                        not cid
                        or cid in seen_cids
                        or "/" in cid
                        or "\\" in cid
                        or ".." in cid
                        or "\x00" in cid
                    ):
                        continue
                    if _is_excluded_conversation(conv):
                        continue
                    state_obj = conv.get("state") if isinstance(conv.get("state"), dict) else {}
                    meta_obj = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
                    ts_update = parse_rfc3339(state_obj.get("updateTime"))
                    ts_create = parse_rfc3339(meta_obj.get("createTime"))
                    ts = ts_update or ts_create
                    if cutoff is not None and ts is not None and ts < cutoff:
                        continue
                    seen_cids.add(cid)
                    rel_parts = ("brain", cid, ".system_generated", "logs", "transcript.jsonl")
                    started_iso = (ts_create or ts_update).strftime("%Y-%m-%dT%H:%M:%SZ") if (ts_create or ts_update) else ""
                    sess, err = _scan_antigravity_transcript(
                        scope_root=data_dir,
                        rel_parts=rel_parts,
                        session_id=cid,
                        project_slug=proj_slug,
                        cwd=proj_cwd,
                        started_at=started_iso,
                        run_state=str(state_obj.get("runState") or ""),
                        max_bytes=max_bytes,
                    )
                    if err == "symlink_blocked":
                        partial_discovery = True
                        warnings.append(f"Skipped symlinked Antigravity transcript for {cid}")
                    elif sess is not None:
                        sessions.append(sess)

                next_token = str(resp.get("nextPageToken") or "")
                if not next_token:
                    break
                if next_token in seen_tokens:
                    partial_discovery = True
                    warnings.append(f"project {pid}: repeated nextPageToken stopped pagination")
                    break
                seen_tokens.add(next_token)
                page_token = next_token
                if page_idx == max_pages - 1:
                    partial_discovery = True
                    warnings.append(f"project {pid}: ListConversations page cap ({max_pages}) reached")

        return ScanBatch(
            harness=self.name,
            sessions=sessions,
            partial_discovery=partial_discovery,
            warnings=warnings,
            projects_scanned=len(included_projects),
            excluded_projects=len(excluded_projects),
        )
