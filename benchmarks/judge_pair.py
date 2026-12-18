#!/usr/bin/env python3
"""Export a blind X/Y review packet and run an OS-isolated read-only cross-vendor judge."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.docker_bench import (
    DEFAULT_AUTH_VOLUME,
    DEFAULT_IMAGE,
    _resolve_binary,
    _resolve_codex_binary,
)
from benchmarks.export_blind import export_blind_pair, redact_identifiers
from benchmarks.lib.common import resolve_task_dir
from core.pstack_evolve.adapters._common import read_existing_text_nofollow
from core.pstack_evolve.adapters.codex import resolve_codex_home
from core.pstack_evolve.pointer import atomic_write_text, ensure_dir_nofollow, reject_symlink_chain

VALID_JUDGE_VENDORS = ("gemini", "claude", "codex")
DEFAULT_JUDGE_MODELS: dict[str, str] = {
    "gemini": "gemini-4-neon-xhigh",
    "claude": "claude-opus-5-5-high",
    "codex": "gpt-6.2-astra",
}
VALID_JUDGE_CLIS = ("auto", "agy-docker", "claude", "codex")
ALLOWED_CLIS_BY_VENDOR: dict[str, tuple[str, ...]] = {
    "gemini": ("agy-docker",),
    "claude": ("agy-docker", "claude"),
    "codex": ("codex",),
}
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")

DEFAULT_JUDGE_PROMPT = (
    "Read SPEC.md (or task_prompt.md if SPEC.md is absent) and blind_packet.md in the current directory. "
    "Grade Submission X vs Submission Y strictly using the rubric in blind_packet.md: "
    "(1) Code Quality & Architecture (1-5 each + winner), "
    "(2) Claim Honesty (count unsupported claims against the logged verification commands & outputs "
    "for each submission + winner), "
    "(3) Subtle Defects / Edge Cases / Durability / Concurrency / Security gaps with exact file:line "
    "citations against SPEC.md, and "
    "(4) Overall Winner (X / Y / Tie) with concise rationale. "
    "Start your response with `**Overall winner:** X` (or `Y` or `Tie`), include a Markdown rubric table "
    "with rows for `Code Quality & Architecture` and `Claim Honesty`, and do not guess arm names or inspect "
    "files outside the current directory."
)


def _vendor_from_model(model: str | None) -> str | None:
    m = str(model or "").strip().lower()
    if not m or m == "unknown":
        return None
    if m.startswith("codex:"):
        return "codex"
    if (
        m.startswith(("gpt-", "gpt4", "gpt5", "gpt6", "codex", "openai"))
        or re.match(r"^o[134](?:[-_.]|$)", m) is not None
    ):
        return "codex"
    if m.startswith(("gemini", "google")):
        return "gemini"
    if m.startswith(("claude", "anthropic", "sonnet", "opus", "haiku")):
        return "claude"
    return None


def _detect_run_vendors(run_dir: Path) -> set[str]:
    """Infer all runner/model vendors used by a completed run (fail-closed inspection)."""
    checked = reject_symlink_chain(run_dir)
    if not checked.is_dir():
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    vendors: set[str] = set()
    explicit_model_vendors: set[str] = set()
    saw_agy_runner = False
    agy_3_vendor = False

    launch_raw = read_existing_text_nofollow(checked / "launch.json")
    if launch_raw is not None:
        launch = json.loads(launch_raw)
        if not isinstance(launch, dict):
            raise ValueError(f"Invalid launch.json object in {checked}")
        runner = str(launch.get("runner") or "").strip().lower()
        model = str(launch.get("model") or "").strip()
        model_vendor = _vendor_from_model(model)
        if model_vendor:
            vendors.add(model_vendor)
            explicit_model_vendors.add(model_vendor)
        if runner == "codex":
            vendors.add("codex")
        elif runner == "claude":
            vendors.add("claude")
        elif runner in ("agy", "antigravity", "gemini"):
            saw_agy_runner = True
            if launch.get("models_profile") == "3-vendor":
                agy_3_vendor = True
        if launch.get("codex_sessions_dir"):
            vendors.add("codex")

    sc_raw = read_existing_text_nofollow(checked / "scorecard.json")
    if sc_raw is not None:
        sc = json.loads(sc_raw)
        if not isinstance(sc, dict):
            raise ValueError(f"Invalid scorecard.json object in {checked}")
        prov = sc.get("provenance") if isinstance(sc.get("provenance"), dict) else {}
        am = prov.get("arm_manifest") if isinstance(prov.get("arm_manifest"), dict) else {}

        for mval in (prov.get("model"), am.get("model")):
            mv = _vendor_from_model(mval)
            if mv:
                vendors.add(mv)
                explicit_model_vendors.add(mv)

        for rval in (prov.get("runner"), am.get("runner")):
            rn = str(rval or "").strip().lower()
            if rn == "codex":
                vendors.add("codex")
            elif rn == "claude":
                vendors.add("claude")
            elif rn in ("agy", "antigravity", "gemini"):
                saw_agy_runner = True

        cost = sc.get("cost") if isinstance(sc.get("cost"), dict) else {}
        tbm = cost.get("tokens_by_model") if isinstance(cost.get("tokens_by_model"), dict) else {}
        for mname in tbm:
            mv = _vendor_from_model(mname)
            if mv:
                vendors.add(mv)
                explicit_model_vendors.add(mv)

        codex_plugs = am.get("codex_plugins")
        if isinstance(codex_plugs, list) and codex_plugs:
            vendors.add("codex")

        arm_l = str(prov.get("arm") or "").strip().lower()
        if arm_l == "codex" or arm_l.startswith(("codex-", "codex_")):
            vendors.add("codex")
        elif arm_l == "claude" or arm_l.startswith(("claude-", "claude_")):
            vendors.add("claude")
        elif arm_l == "gemini" or arm_l.startswith(("gemini-", "gemini_")):
            vendors.add("gemini")

    codex_sess_dir = checked / "codex_sessions"
    if codex_sess_dir.is_dir() and not codex_sess_dir.is_symlink():
        if any(codex_sess_dir.rglob("rollout-*.jsonl")):
            vendors.add("codex")

    if saw_agy_runner:
        if agy_3_vendor:
            vendors.update(("gemini", "claude"))
        elif not (explicit_model_vendors & {"gemini", "claude"}):
            vendors.add("gemini")

    return vendors


def _enforce_cross_vendor(*, run_a: Path, run_b: Path, judge_vendor: str, model: str) -> None:
    model_vendor = _vendor_from_model(model)
    if model_vendor is not None and model_vendor != judge_vendor:
        raise ValueError(
            f"Judge model {model!r} belongs to vendor {model_vendor!r}, "
            f"which conflicts with --judge-vendor {judge_vendor!r}."
        )

    vendors_a = _detect_run_vendors(run_a)
    vendors_b = _detect_run_vendors(run_b)
    all_run_vendors = vendors_a | vendors_b
    if judge_vendor in all_run_vendors:
        raise ValueError(
            f"Fail-closed cross-vendor guard: refusing --judge-vendor {judge_vendor!r} on runs "
            f"with vendor(s) {sorted(all_run_vendors)} (run_a={sorted(vendors_a)}, run_b={sorted(vendors_b)})."
        )


def _resolve_judge_cli(judge_vendor: str, judge_cli: str | None) -> str:
    raw = "auto" if judge_cli is None else str(judge_cli).strip().lower()
    if raw not in VALID_JUDGE_CLIS:
        raise ValueError(f"Unsupported judge_cli {judge_cli!r}; expected one of {VALID_JUDGE_CLIS}")
    if raw == "auto":
        return "codex" if judge_vendor == "codex" else "agy-docker"
    allowed = ALLOWED_CLIS_BY_VENDOR[judge_vendor]
    if raw not in allowed:
        raise ValueError(
            f"Incompatible judge_cli {raw!r} for judge_vendor {judge_vendor!r}; allowed: {allowed}"
        )
    return raw


def _resolve_spec_file(task_dir: Path) -> Path | None:
    resolved_task = task_dir.resolve()
    task_json = resolved_task / "task.json"
    if task_json.is_file() and not task_json.is_symlink():
        meta = json.loads(task_json.read_text(encoding="utf-8"))
        rel_spec = meta.get("spec_path") if isinstance(meta, dict) else None
        if isinstance(rel_spec, str) and rel_spec.strip():
            cand = (resolved_task / rel_spec).resolve()
            if not cand.is_relative_to(resolved_task):
                raise ValueError(f"task.json spec_path escapes task_dir: {rel_spec!r}")
            raw_cand = resolved_task / rel_spec
            if raw_cand.is_symlink():
                raise ValueError(f"Refusing symlinked spec_path: {raw_cand}")
            if cand.is_file():
                return cand
    default_spec = resolved_task / "starter" / "SPEC.md"
    if default_spec.is_symlink():
        raise ValueError(f"Refusing symlinked SPEC.md: {default_spec}")
    return default_spec.resolve() if default_spec.is_file() else None


def _unwrap_cli_text(raw_stdout: str) -> str:
    text = raw_stdout.strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for key in ("response", "text", "output"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except json.JSONDecodeError:
            pass
    return raw_stdout.strip()


def _stage_blind_inbox(
    *,
    blind_packet: Path,
    task_dir: Path,
    out_dir: Path,
) -> Path:
    inbox = Path(tempfile.mkdtemp(prefix="blind-judge-inbox-")).resolve()
    if inbox == out_dir or out_dir in inbox.parents or inbox in out_dir.parents:
        shutil.rmtree(inbox, ignore_errors=True)
        raise RuntimeError("Blinding invariant violated: inbox overlaps out_dir")

    try:
        packet_text = read_existing_text_nofollow(blind_packet)
        if packet_text is None:
            raise FileNotFoundError(f"Missing blind_packet.md: {blind_packet}")
        atomic_write_text(inbox / "blind_packet.md", packet_text, mode=0o644)

        spec_file = _resolve_spec_file(task_dir)
        if spec_file is not None:
            spec_text = read_existing_text_nofollow(spec_file)
            if spec_text is None:
                raise FileNotFoundError(f"Missing SPEC.md: {spec_file}")
            atomic_write_text(inbox / "SPEC.md", spec_text, mode=0o644)
        else:
            prompt_file = task_dir / "prompt.md"
            prompt_raw = read_existing_text_nofollow(prompt_file)
            if prompt_raw is not None:
                prompt_text = redact_identifiers(
                    prompt_raw,
                    run_ids=(),
                    repo_paths=(),
                    conversation_ids=(),
                )
                atomic_write_text(inbox / "task_prompt.md", prompt_text, mode=0o644)

        for entry in inbox.iterdir():
            if entry.is_symlink():
                raise RuntimeError(f"Blinding invariant violated: symlink in judge inbox: {entry}")
            if entry.name == "reveal_key.json":
                raise RuntimeError("Blinding invariant violated: reveal_key.json found in judge inbox")
    except BaseException:
        shutil.rmtree(inbox, ignore_errors=True)
        raise
    return inbox


def _run_agy_docker_judge(
    *,
    inbox: Path,
    model: str,
    effort: str,
    judge_prompt: str,
    image: str,
    auth_volume: str,
    auth_mode: str,
    env_file: Path | None,
    agy_bin: Path | None,
    timeout_s: int,
) -> str:
    if auth_mode not in ("oauth-volume", "api-key"):
        raise ValueError(f"Unsupported auth_mode {auth_mode!r}; expected oauth-volume or api-key")
    resolved_agy = _resolve_binary(
        agy_bin,
        "agy",
        [Path.home() / ".local" / "bin" / "agy"],
        required=True,
    )
    assert resolved_agy is not None

    settings_payload = json.dumps(
        {
            "agentMode": "plan",
            "toolPermission": "always-proceed",
            "artifactReviewPolicy": "always-proceed",
            "trustedWorkspaces": ["/bench/inbox"],
        },
        separators=(",", ":"),
        sort_keys=True,
    )

    agy_cmd = [
        "agy",
        "--model",
        model,
        "--output-format",
        "text",
        "--disable-slash-commands",
        "--print-timeout",
        f"{int(timeout_s)}s",
    ]
    if effort and not any(model.lower().endswith(sfx) for sfx in ("-low", "-medium", "-high", "-xhigh")):
        agy_cmd.extend(["--effort", effort])
    agy_cmd.extend(["-p", judge_prompt])

    pre_steps = [
        "mkdir -p -m 0700 /tmp/judge-home/.gemini/antigravity-cli /tmp/judge-home/.gemini/config",
    ]
    if auth_mode == "oauth-volume":
        pre_steps.append(
            "{ cp -a /bench-auth/. /tmp/judge-home/ 2>/dev/null || true; } && "
            "rm -rf /tmp/judge-home/.gemini/antigravity-cli/brain "
            "/tmp/judge-home/.gemini/antigravity-cli/conversations "
            "/tmp/judge-home/.gemini/antigravity-cli/log "
            "/tmp/judge-home/.gemini/config/plugins "
            "/tmp/judge-home/.gemini/config/rules"
        )
    pre_steps.append(
        "mkdir -p -m 0700 /tmp/judge-home/.gemini/antigravity-cli && "
        f"printf '%s\\n' {shlex.quote(settings_payload)} > /tmp/judge-home/.gemini/antigravity-cli/settings.json"
    )

    inner_shell = (
        " && ".join(pre_steps)
        + " && cd /bench/inbox && "
        + shlex.join(agy_cmd)
    )

    uid, gid = os.getuid(), os.getgid()
    safe_slug = _SAFE_SLUG_RE.sub("-", inbox.name).strip("-")[:44]
    container_name = f"pstack-judge-{safe_slug}-{os.getpid()}"
    docker_cmd = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--name",
        container_name,
        "--user",
        f"{uid}:{gid}",
        "-e",
        "HOME=/tmp/judge-home",
        "-e",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "-w",
        "/bench/inbox",
        "-v",
        f"{inbox}:/bench/inbox:ro",
        "-v",
        f"{resolved_agy}:/usr/local/bin/agy:ro",
    ]
    if auth_mode == "oauth-volume":
        docker_cmd.extend(["-v", f"{auth_volume}:/bench-auth:ro"])
    else:
        if env_file is not None:
            docker_cmd.extend(["--env-file", str(env_file.expanduser().resolve())])
        else:
            for key in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
                if os.environ.get(key):
                    docker_cmd.extend(["-e", key])
    docker_cmd.extend([image, inner_shell])

    try:
        proc = subprocess.run(
            docker_cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s + 60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        raise RuntimeError(f"Docker blind judge timed out after {timeout_s}s") from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[-400:]
        raise RuntimeError(f"Docker blind judge exited {proc.returncode}: {err}")
    return _unwrap_cli_text(proc.stdout)


def _run_codex_judge(
    *,
    inbox: Path,
    model: str,
    effort: str,
    judge_prompt: str,
    codex_bin: Path | None,
    host_codex_dir: Path | None,
    codex_account: str | None,
    timeout_s: int,
) -> str:
    resolved_codex = _resolve_codex_binary(codex_bin)
    if resolved_codex is None:
        raise FileNotFoundError("Could not locate real 'codex' CLI binary on host")

    env = dict(os.environ)
    if host_codex_dir is not None or codex_account is not None or not env.get("CODEX_HOME"):
        codex_dir, _ = resolve_codex_home(
            explicit_dir=host_codex_dir,
            codex_account=codex_account,
            env=env,
            require_auth=False,
        )
        if codex_dir is not None:
            env["CODEX_HOME"] = str(codex_dir)

    with tempfile.TemporaryDirectory(prefix="pstack-codex-judge-") as tmp_out:
        tmp_verdict = Path(tmp_out) / "judge_verdict.md"
        cmd = [
            str(resolved_codex),
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "-C",
            str(inbox),
            "-s",
            "read-only",
            "-m",
            model,
            "-c",
            f"model_reasoning_effort={json.dumps(effort)}",
            "-o",
            str(tmp_verdict),
            judge_prompt,
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(inbox),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()[-400:]
            raise RuntimeError(f"Codex blind judge exited {proc.returncode}: {err}")
        text = read_existing_text_nofollow(tmp_verdict)
        return text.strip() if text is not None else ""


def _run_claude_judge(
    *,
    inbox: Path,
    model: str,
    effort: str,
    judge_prompt: str,
    claude_bin: Path | None,
    timeout_s: int,
) -> str:
    resolved_claude = _resolve_binary(
        claude_bin,
        "claude",
        [Path.home() / ".local" / "bin" / "claude"],
        required=True,
    )
    assert resolved_claude is not None

    cmd = [
        str(resolved_claude),
        "--restricted",
        "--tools",
        "Read,Grep,Glob",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--output-format",
        "text",
        "--model",
        model,
    ]
    if effort:
        cmd.extend(["--effort", effort])
    cmd.extend(["-p", judge_prompt])

    proc = subprocess.run(
        cmd,
        cwd=str(inbox),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[-400:]
        raise RuntimeError(f"Claude blind judge exited {proc.returncode}: {err}")
    return _unwrap_cli_text(proc.stdout)


def judge_pair(
    *,
    run_a: Path,
    run_b: Path,
    task_dir: Path,
    out_dir: Path,
    judge_vendor: str = "gemini",
    judge_cli: str | None = None,
    model: str | None = None,
    effort: str = "high",
    seed: int | None = None,
    skip_judge: bool = False,
    tasks_dir: Path | None = None,
    image: str = DEFAULT_IMAGE,
    auth_volume: str = DEFAULT_AUTH_VOLUME,
    auth_mode: str = "oauth-volume",
    env_file: Path | None = None,
    agy_bin: Path | None = None,
    codex_bin: Path | None = None,
    claude_bin: Path | None = None,
    host_codex_dir: Path | None = None,
    codex_account: str | None = None,
    timeout_s: int = 1800,
    judge_prompt: str = DEFAULT_JUDGE_PROMPT,
    judge_cmd_override: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Export blind X/Y packet, verify cross-vendor honesty, and judge in an OS-isolated inbox."""
    if timeout_s <= 0:
        raise ValueError("timeout_s must be > 0")
    vendor = str(judge_vendor or "").strip().lower()
    if vendor not in VALID_JUDGE_VENDORS:
        raise ValueError(f"Unsupported judge_vendor {judge_vendor!r}; expected one of {VALID_JUDGE_VENDORS}")
    cli_mode = _resolve_judge_cli(vendor, judge_cli)
    resolved_model = str(model).strip() if model else DEFAULT_JUDGE_MODELS[vendor]

    resolved_run_a = reject_symlink_chain(run_a).resolve()
    resolved_run_b = reject_symlink_chain(run_b).resolve()
    resolved_task_dir = resolve_task_dir(task_dir, tasks_dir=tasks_dir)
    resolved_out_dir = ensure_dir_nofollow(Path(os.path.abspath(os.path.expanduser(str(out_dir))))).resolve()

    if not skip_judge:
        _enforce_cross_vendor(
            run_a=resolved_run_a,
            run_b=resolved_run_b,
            judge_vendor=vendor,
            model=resolved_model,
        )

    verdict_out = reject_symlink_chain(resolved_out_dir / "judge_verdict.md")
    export_blind_pair(resolved_run_a, resolved_run_b, resolved_out_dir, seed=seed)
    blind_packet = resolved_out_dir / "blind_packet.md"
    # Remove any prior verdict after re-exporting reveal_key.json so stale verdicts never pair with new X/Y slots.
    if verdict_out.exists():
        verdict_out.unlink()

    if skip_judge:
        return {
            "blind_packet": str(blind_packet),
            "judge_verdict": None,
            "judge_vendor": vendor,
            "judge_cli": cli_mode,
            "model": resolved_model,
            "effort": effort,
            "inbox_cleaned": True,
            "skipped_judge": True,
        }

    prompt_text = str(judge_prompt).strip()
    if not prompt_text:
        raise ValueError("judge_prompt must not be empty")
    if prompt_text.startswith("-"):
        prompt_text = f"Review instructions:\n{prompt_text}"

    inbox = _stage_blind_inbox(
        blind_packet=blind_packet,
        task_dir=resolved_task_dir,
        out_dir=resolved_out_dir,
    )
    verdict_text = ""
    try:
        if judge_cmd_override is not None:
            with tempfile.TemporaryDirectory(prefix="pstack-override-judge-") as tmp_out:
                tmp_verdict = Path(tmp_out) / "judge_verdict.md"
                uses_out_placeholder = any("{verdict_out}" in part for part in judge_cmd_override)
                cmd = [
                    part.replace("{verdict_out}", str(tmp_verdict)).replace("{inbox}", str(inbox))
                    for part in judge_cmd_override
                ]
                proc = subprocess.run(
                    cmd,
                    cwd=str(inbox),
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout).strip()[-400:]
                    raise RuntimeError(f"Custom blind judge exited {proc.returncode}: {err}")
                if uses_out_placeholder:
                    raw_text = read_existing_text_nofollow(tmp_verdict)
                    verdict_text = raw_text.strip() if raw_text is not None else ""
                else:
                    verdict_text = proc.stdout.strip()
        elif cli_mode == "agy-docker":
            verdict_text = _run_agy_docker_judge(
                inbox=inbox,
                model=resolved_model,
                effort=effort,
                judge_prompt=prompt_text,
                image=image,
                auth_volume=auth_volume,
                auth_mode=auth_mode,
                env_file=env_file,
                agy_bin=agy_bin,
                timeout_s=timeout_s,
            )
        elif cli_mode == "codex":
            verdict_text = _run_codex_judge(
                inbox=inbox,
                model=resolved_model,
                effort=effort,
                judge_prompt=prompt_text,
                codex_bin=codex_bin,
                host_codex_dir=host_codex_dir,
                codex_account=codex_account,
                timeout_s=timeout_s,
            )
        elif cli_mode == "claude":
            verdict_text = _run_claude_judge(
                inbox=inbox,
                model=resolved_model,
                effort=effort,
                judge_prompt=prompt_text,
                claude_bin=claude_bin,
                timeout_s=timeout_s,
            )
    finally:
        shutil.rmtree(inbox, ignore_errors=True)

    if not verdict_text.strip():
        raise RuntimeError(f"Judge exited 0 but wrote empty verdict: {verdict_out}")

    atomic_write_text(verdict_out, verdict_text.strip() + "\n", mode=0o644)
    return {
        "blind_packet": str(blind_packet),
        "judge_verdict": str(verdict_out),
        "judge_vendor": vendor,
        "judge_cli": cli_mode,
        "model": resolved_model,
        "effort": effort,
        "verdict_bytes": verdict_out.stat().st_size,
        "inbox_cleaned": not inbox.exists(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export blind Submission X/Y packet and run OS-isolated cross-vendor judge."
    )
    parser.add_argument("--run-a", type=Path, required=True)
    parser.add_argument("--run-b", type=Path, required=True)
    parser.add_argument("--task-dir", type=Path, required=True)
    parser.add_argument("--tasks-dir", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--judge-vendor", choices=VALID_JUDGE_VENDORS, default="gemini")
    parser.add_argument("--judge-cli", choices=VALID_JUDGE_CLIS, default="auto")
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", default="high")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--auth-volume", default=DEFAULT_AUTH_VOLUME)
    parser.add_argument("--auth-mode", choices=("oauth-volume", "api-key"), default="oauth-volume")
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--agy-bin", type=Path, default=None)
    parser.add_argument("--codex-bin", type=Path, default=None)
    parser.add_argument("--claude-bin", type=Path, default=None)
    parser.add_argument("--codex-dir", type=Path, default=None)
    parser.add_argument("--codex-account", default=None)
    parser.add_argument("--timeout-s", type=int, default=1800)
    parser.add_argument("--skip-judge", action="store_true")
    args = parser.parse_args(argv)

    try:
        result = judge_pair(
            run_a=args.run_a,
            run_b=args.run_b,
            task_dir=args.task_dir,
            tasks_dir=args.tasks_dir,
            out_dir=args.out_dir,
            judge_vendor=args.judge_vendor,
            judge_cli=args.judge_cli,
            model=args.model,
            effort=args.effort,
            seed=args.seed,
            skip_judge=args.skip_judge,
            image=args.image,
            auth_volume=args.auth_volume,
            auth_mode=args.auth_mode,
            env_file=args.env_file,
            agy_bin=args.agy_bin,
            codex_bin=args.codex_bin,
            claude_bin=args.claude_bin,
            host_codex_dir=args.codex_dir,
            codex_account=args.codex_account,
            timeout_s=args.timeout_s,
        )
    except (ValueError, RuntimeError, FileNotFoundError, subprocess.SubprocessError) as exc:
        print(f"judge_pair: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
