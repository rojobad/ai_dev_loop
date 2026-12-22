"""Codex app-server handshake at preflight and capacity-wait receipt detail."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from tests.conftest import FIXTURE_REPO
from tests.unit.scheduler.test_phase19_codex_capacity import (
    BOOTSTRAP_ID,
)
from tests.unit.scheduler.test_phase19_codex_capacity import (
    _run_until as _run_until_reviewer,
)
from tests.unit.scheduler.test_phase19_codex_capacity import (
    _tick_service as _reviewer_tick_service,
)
from tests.unit.scheduler.test_phase27_2_codex_implementer import (
    IMPLEMENTER_ID,
    REVIEWER_ID,
)
from tests.unit.scheduler.test_phase27_2_codex_implementer import (
    _tick as _implementer_tick,
)
from tests.unit.scheduler.test_phase27_2_implementer_capacity import _run_until as _run_until_impl
from tests.unit.scheduler.test_tick import FakeGitAdmissionPort

from ai_dev_loop.commands.scheduler import render_tick_output
from ai_dev_loop.scheduler.application.codex_capacity_probe import (
    CodexAppServerCapacityProbe,
    CodexCapacityObservation,
    CodexCapacityReason,
    CodexCapacityStatus,
    build_handshake_lines,
)
from ai_dev_loop.scheduler.application.contracts import TickReceipt
from ai_dev_loop.scheduler.application.fake_attempt_backend import (
    FakeAgentProcessBackend,
    FakeAttemptScenario,
)
from ai_dev_loop.scheduler.application.git_admission import BoundedGitAdmissionPort
from ai_dev_loop.scheduler.application.start import start_run
from ai_dev_loop.scheduler.application.submission import SubmitOptions, submit_run
from ai_dev_loop.scheduler.application.tick import TickService, default_tick_service
from ai_dev_loop.scheduler.domain.codex_contract import (
    BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
    BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
)
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore


@pytest.fixture(autouse=True)
def _codex_implementer_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "tracked.txt")


@pytest.fixture
def scheduler_paths(isolated_xdg: Path, fake_clis: dict[str, Path]) -> dict[str, Path]:
    fake_clis["codex_models_file"].write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "gpt-5.5",
                        "supported_reasoning_efforts": ["high", "xhigh"],
                    },
                    {
                        "id": "gpt-5.6-sol",
                        "supported_reasoning_efforts": ["high", "xhigh"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    state_root = isolated_xdg / "state" / "ai_dev_loop"
    return {
        "db_path": state_root / "engine.sqlite3",
        "artifact_root": state_root / "artifacts",
    }


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pgid_is_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _assert_pid_gone(pid: int) -> None:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and _pid_is_alive(pid):
        time.sleep(0.05)
    assert not _pid_is_alive(pid)


def _assert_owned_process_gone(pid: int) -> None:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and (_pid_is_alive(pid) or _pgid_is_alive(pid)):
        time.sleep(0.05)
    assert not _pid_is_alive(pid)
    assert not _pgid_is_alive(pid)


def _prompt() -> str:
    return (FIXTURE_REPO / "docs/plans/prompt_sample-plan.txt").read_text(encoding="utf-8")


def _enable_sdk_cursor(repo: Path) -> None:
    path = repo / "ai_dev_loop.yaml"
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload["version"] = 2
    payload["cursor"] = {
        "runtime": "sdk-local",
        "sdk_version": "1.0.37",
        "model": "grok-4.7",
        "parameters": {"context": "256k", "reasoning_effort": "high", "fast": False},
        "credential_ref": "cursor-default",
        "setting_sources": ["project"],
        "sandbox": "disabled",
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _write_passthrough_wrapper(
    path: Path,
    real_codex: Path,
    log_path: Path,
    *,
    refuse_stdio: bool,
) -> Path:
    _write_executable(
        path,
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import os
            import sys

            real = {str(real_codex)!r}
            log_path = {str(log_path)!r}
            args = sys.argv[1:]
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(repr(args) + "\\n")
            if {refuse_stdio!r} and args[:2] == ["app-server", "--stdio"]:
                print("stdio refused", file=sys.stderr)
                raise SystemExit(2)
            os.execv(real, [real, *args])
            """
        ),
    )
    return path


def _write_handshake_server(path: Path, body: str) -> Path:
    _write_executable(
        path,
        f"#!{sys.executable}\n" + textwrap.dedent(body),
    )
    return path


def _write_stdio_behavior_wrapper(
    path: Path,
    real_codex: Path,
    log_path: Path,
    stdio_body: str,
) -> Path:
    indented = textwrap.indent(textwrap.dedent(stdio_body).strip("\n"), "    ")
    _write_executable(
        path,
        (
            f"#!{sys.executable}\n"
            "import os\n"
            "import sys\n\n"
            f"real = {str(real_codex)!r}\n"
            f"log_path = {str(log_path)!r}\n"
            "args = sys.argv[1:]\n"
            "with open(log_path, 'a', encoding='utf-8') as handle:\n"
            "    handle.write(repr(args) + '\\n')\n"
            "if args[:2] == ['app-server', '--stdio']:\n"
            f"{indented}\n"
            "    raise SystemExit(0)\n"
            "os.execv(real, [real, *args])\n"
        ),
    )
    return path


def _real_preflight_tick(
    repo: Path,
    paths: dict[str, Path],
    *,
    backend: FakeAgentProcessBackend | None = None,
    capacity_probe: object | None = None,
) -> TickService:
    return TickService(
        SqliteSchedulerStore(paths["db_path"]),
        ProtectedArtifactStore(paths["artifact_root"]),
        FakeGitAdmissionPort(resolved_root=str(repo.resolve())),
        now_factory=lambda: datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
        tick_owner_factory=lambda: "tick-handshake",
        attempt_backend=backend or FakeAgentProcessBackend(),
        codex_capacity_probe=capacity_probe,  # type: ignore[arg-type]
    )


def _load_state(paths: dict[str, Path], run_id: str) -> object:
    store = SqliteSchedulerStore(paths["db_path"])
    with store.begin_read() as conn:
        state, _, _ = store.load_validated_snapshot(conn, run_id)
    return state


def _effect_kinds(paths: dict[str, Path], run_id: str) -> list[str]:
    store = SqliteSchedulerStore(paths["db_path"])
    with store.begin_read() as conn:
        return [
            str(row["effect_kind"])
            for row in conn.execute(
                "SELECT effect_kind FROM scheduler_effects WHERE run_id = ?",
                (run_id,),
            )
        ]


def _tick_until_preflight_or_block(tick: TickService, run_id: str, *, limit: int = 8) -> object:
    for _ in range(limit):
        tick.run_once()
        state = _load_state({"db_path": tick.store.db_path}, run_id)
        if state.kind in {"blocked", "preflight_complete"}:
            return state
    raise AssertionError("run did not finish preflight")


def _submit_codex(
    repo: Path,
    paths: dict[str, Path],
    *,
    implementer_command: str,
    reviewer_command: str,
) -> str:
    options = SubmitOptions(
        short_name="Handshake run",
        repo_path=repo,
        plan_path=Path("docs/plans/sample-plan.md"),
        prompt_source_path=Path("docs/plans/prompt_sample-plan.txt"),
        implementer_provider="codex",
        implementer_command=implementer_command,
        implementer_model="gpt-5.5",
        implementer_reasoning_effort="xhigh",
        codex_command=reviewer_command,
        codex_review_model="gpt-5.6-sol",
        codex_review_reasoning_effort="high",
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
    )
    with patch("sys.stdin", StringIO(_prompt())):
        return submit_run(options).run_id


def _submit_sdk(repo: Path, paths: dict[str, Path], *, reviewer_command: str) -> str:
    options = SubmitOptions(
        short_name="SDK handshake",
        repo_path=repo,
        plan_path=Path("docs/plans/sample-plan.md"),
        prompt_source_path=Path("docs/plans/prompt_sample-plan.txt"),
        codex_command=reviewer_command,
        codex_review_model="gpt-5.6-sol",
        codex_review_reasoning_effort="high",
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
    )
    with patch("sys.stdin", StringIO(_prompt())):
        return submit_run(options).run_id


def _stdio_invocations(log_path: Path) -> int:
    if not log_path.exists():
        return 0
    count = 0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if "app-server" in line and "--stdio" in line:
            count += 1
    return count


def _receipt_for(tick_receipt: TickReceipt, action: str) -> object:
    matches = [item for item in tick_receipt.run_receipts if item.action == action]
    assert matches, f"missing receipt action {action}: {tick_receipt.run_receipts}"
    return matches[0]


class _StaticCapacityProbe:
    def __init__(
        self,
        status: CodexCapacityStatus,
        *,
        reason: CodexCapacityReason | None = None,
    ) -> None:
        self.status = status
        self.reason = reason
        self.calls: list[str] = []

    def probe(self, codex_command: str) -> CodexCapacityObservation:
        self.calls.append(codex_command)
        return CodexCapacityObservation(status=self.status, reason=self.reason)


def test_c01_strict_wrapper_blocks_codex_roles_before_dispatch(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    real = fake_clis["bin_dir"] / "codex"
    wrapper = _write_passthrough_wrapper(
        tmp_path / "codex-strict",
        real,
        tmp_path / "strict.log",
        refuse_stdio=True,
    )
    run_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=str(wrapper),
        reviewer_command=str(wrapper),
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    tick = _real_preflight_tick(git_repo, scheduler_paths, backend=backend)
    state = _tick_until_preflight_or_block(tick, run_id)
    assert state.kind == "blocked"
    assert state.block_reason_kind == "preflight_validation_failed"
    summary = state.block_reason_summary
    assert "implementer and reviewer" in summary
    assert "app-server --stdio" in summary
    assert "premature_eof" in summary
    assert backend.launch_calls == []
    kinds = _effect_kinds(scheduler_paths, run_id)
    assert BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND not in kinds
    assert BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND not in kinds
    log_text = (tmp_path / "strict.log").read_text(encoding="utf-8")
    assert "login" in log_text
    assert "--version" in log_text
    assert "debug" in log_text
    assert _stdio_invocations(tmp_path / "strict.log") == 1


def test_c01_strict_wrapper_blocks_sdk_reviewer_before_dispatch(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    _enable_sdk_cursor(git_repo)
    wrapper = _write_passthrough_wrapper(
        tmp_path / "codex-sdk-strict",
        fake_clis["bin_dir"] / "codex",
        tmp_path / "sdk-strict.log",
        refuse_stdio=True,
    )
    run_id = _submit_sdk(git_repo, scheduler_paths, reviewer_command=str(wrapper))
    start_run(run_id, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    state = _tick_until_preflight_or_block(
        _real_preflight_tick(git_repo, scheduler_paths, backend=backend),
        run_id,
    )
    assert state.kind == "blocked"
    assert "reviewer" in state.block_reason_summary
    assert "implementer" not in state.block_reason_summary
    assert "app-server --stdio" in state.block_reason_summary
    assert backend.launch_calls == []
    assert _stdio_invocations(tmp_path / "sdk-strict.log") == 1


def test_c01_identical_and_distinct_commands_handshake_once_each(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    real = fake_clis["bin_dir"] / "codex"
    shared = _write_passthrough_wrapper(
        tmp_path / "codex-shared",
        real,
        tmp_path / "shared.log",
        refuse_stdio=False,
    )
    run_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=str(shared),
        reviewer_command=str(shared),
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    state = _tick_until_preflight_or_block(
        _real_preflight_tick(git_repo, scheduler_paths),
        run_id,
    )
    assert state.kind == "preflight_complete"
    assert _stdio_invocations(tmp_path / "shared.log") == 1

    implementer = _write_passthrough_wrapper(
        tmp_path / "codex-impl",
        real,
        tmp_path / "impl.log",
        refuse_stdio=False,
    )
    reviewer = _write_passthrough_wrapper(
        tmp_path / "codex-review",
        real,
        tmp_path / "review.log",
        refuse_stdio=False,
    )
    other_repo = tmp_path / "repo-distinct"
    other_repo.mkdir()
    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        source = git_repo / relative
        destination = other_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    subprocess.run(["git", "init"], cwd=other_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=other_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=other_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=other_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture"],
        cwd=other_repo,
        check=True,
        capture_output=True,
    )
    distinct_id = _submit_codex(
        other_repo,
        scheduler_paths,
        implementer_command=str(implementer),
        reviewer_command=str(reviewer),
    )
    start_run(distinct_id, db_path=scheduler_paths["db_path"])
    distinct_state = _tick_until_preflight_or_block(
        _real_preflight_tick(other_repo, scheduler_paths),
        distinct_id,
    )
    assert distinct_state.kind == "preflight_complete"
    assert _stdio_invocations(tmp_path / "impl.log") == 1
    assert _stdio_invocations(tmp_path / "review.log") == 1


def test_c01_distinct_reviewer_stdio_refusal_names_reviewer(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    real = fake_clis["bin_dir"] / "codex"
    implementer = _write_passthrough_wrapper(
        tmp_path / "codex-impl-ok",
        real,
        tmp_path / "impl-ok.log",
        refuse_stdio=False,
    )
    reviewer = _write_passthrough_wrapper(
        tmp_path / "codex-review-strict",
        real,
        tmp_path / "review-strict.log",
        refuse_stdio=True,
    )
    run_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=str(implementer),
        reviewer_command=str(reviewer),
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    state = _tick_until_preflight_or_block(
        _real_preflight_tick(git_repo, scheduler_paths, backend=backend),
        run_id,
    )
    assert state.kind == "blocked"
    assert "reviewer" in state.block_reason_summary
    assert "implementer" not in state.block_reason_summary
    assert backend.launch_calls == []
    assert _stdio_invocations(tmp_path / "impl-ok.log") == 1
    assert _stdio_invocations(tmp_path / "review-strict.log") == 1


def test_c02_handshake_sends_initialize_and_initialized_only(tmp_path: Path) -> None:
    log_path = tmp_path / "methods.log"
    server = _write_handshake_server(
        tmp_path / "handshake-ok",
        f"""
        import json, sys
        log_path = {str(log_path)!r}
        methods = []
        for raw in sys.stdin:
            payload = json.loads(raw)
            method = payload.get("method")
            methods.append(method)
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(str(method) + "\\n")
            if method == "account/rateLimits/read":
                raise SystemExit(3)
            if method == "initialize":
                print(json.dumps({{"id": payload.get("id"), "result": {{"capabilities": {{}}}}}}), flush=True)
        if methods != ["initialize", "initialized"]:
            raise SystemExit(2)
        """,
    )
    result = CodexAppServerCapacityProbe(timeout_seconds=3).handshake(str(server))
    assert result.ok
    methods = log_path.read_text(encoding="utf-8").splitlines()
    assert methods == ["initialize", "initialized"]
    init_line, initialized_line = build_handshake_lines(init_id=1)
    assert b"account/rateLimits/read" not in init_line
    assert b"account/rateLimits/read" not in initialized_line


def test_c02_handshake_succeeds_when_limits_endpoint_would_fail(tmp_path: Path) -> None:
    server = _write_handshake_server(
        tmp_path / "handshake-limits-fail",
        """
        import json, sys
        for raw in sys.stdin:
            payload = json.loads(raw)
            method = payload.get("method")
            if method == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
            elif method == "account/rateLimits/read":
                print("limits failed", file=sys.stderr)
                raise SystemExit(2)
        """,
    )
    probe = CodexAppServerCapacityProbe(timeout_seconds=3)
    handshake = probe.handshake(str(server))
    assert handshake.ok
    observation = probe.probe(str(server))
    assert observation.status == CodexCapacityStatus.UNAVAILABLE


@pytest.mark.parametrize(
    ("name", "body", "reason"),
    [
        (
            "malformed",
            """
            import sys, time
            sys.stdout.write("not-json\\n")
            sys.stdout.flush()
            time.sleep(30)
            """,
            CodexCapacityReason.PROTOCOL_ERROR,
        ),
        (
            "error",
            """
            import json, sys, time
            sys.stdout.write(json.dumps({"id": 1, "error": {"code": -1}}) + "\\n")
            sys.stdout.flush()
            time.sleep(30)
            """,
            CodexCapacityReason.PROTOCOL_ERROR,
        ),
        (
            "wrong-id",
            """
            import json, sys, time
            sys.stdout.write(json.dumps({"id": 99, "result": {"capabilities": {}}}) + "\\n")
            sys.stdout.flush()
            time.sleep(30)
            """,
            CodexCapacityReason.PROTOCOL_ERROR,
        ),
        (
            "early-exit",
            """
            raise SystemExit(0)
            """,
            CodexCapacityReason.PREMATURE_EOF,
        ),
    ],
)
def test_c02_handshake_rejects_invalid_replies_and_early_exit(
    tmp_path: Path,
    name: str,
    body: str,
    reason: CodexCapacityReason,
) -> None:
    server = _write_handshake_server(tmp_path / f"handshake-{name}", body)
    result = CodexAppServerCapacityProbe(timeout_seconds=2).handshake(str(server))
    assert not result.ok
    assert result.reason == reason


def test_c02_handshake_timeout_cleans_up_without_orphans(tmp_path: Path) -> None:
    pid_path = tmp_path / "hang.pid"
    server = _write_handshake_server(
        tmp_path / "handshake-hang",
        f"""
        import os, time
        with open({str(pid_path)!r}, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        time.sleep(30)
        """,
    )
    result = CodexAppServerCapacityProbe(timeout_seconds=0.3).handshake(str(server))
    assert not result.ok
    assert result.reason == CodexCapacityReason.TIMEOUT
    _assert_owned_process_gone(int(pid_path.read_text(encoding="utf-8")))


def test_c02_handshake_bounded_output_cleans_up(tmp_path: Path) -> None:
    pid_path = tmp_path / "flood.pid"
    server = _write_handshake_server(
        tmp_path / "handshake-flood",
        f"""
        import os, sys, time
        with open({str(pid_path)!r}, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        sys.stdout.write("x" * (300 * 1024))
        sys.stdout.flush()
        time.sleep(30)
        """,
    )
    result = CodexAppServerCapacityProbe(
        timeout_seconds=2,
        max_stdout_bytes=64 * 1024,
    ).handshake(str(server))
    assert not result.ok
    assert result.reason == CodexCapacityReason.OUTPUT_LIMIT
    _assert_owned_process_gone(int(pid_path.read_text(encoding="utf-8")))


def test_c02_full_probe_still_reads_limits(fake_clis: dict[str, Path]) -> None:
    observation = CodexAppServerCapacityProbe().probe(str(fake_clis["bin_dir"] / "codex"))
    assert observation.status == CodexCapacityStatus.AVAILABLE
    assert observation.reason == CodexCapacityReason.RESPONSE_RECEIVED


def test_f01_handshake_kills_sigterm_ignoring_persistent_server(tmp_path: Path) -> None:
    pid_path = tmp_path / "persist.pid"
    child_path = tmp_path / "persist.child.pid"
    server = _write_handshake_server(
        tmp_path / "handshake-persist-term",
        f"""
        import json, os, signal, sys, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = os.fork()
        if child == 0:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            with open({str(child_path)!r}, "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            time.sleep(30)
            raise SystemExit(0)
        with open({str(pid_path)!r}, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({{"id": payload.get("id"), "result": {{"capabilities": {{}}}}}}), flush=True)
        time.sleep(30)
        """,
    )
    started = time.monotonic()
    result = CodexAppServerCapacityProbe(timeout_seconds=3).handshake(str(server))
    elapsed = time.monotonic() - started
    assert result.ok
    assert elapsed < 3.0
    _assert_owned_process_gone(int(pid_path.read_text(encoding="utf-8")))
    _assert_pid_gone(int(child_path.read_text(encoding="utf-8")))


def test_f01_early_protocol_failure_kills_sigterm_ignoring_group(tmp_path: Path) -> None:
    pid_path = tmp_path / "early.pid"
    server = _write_handshake_server(
        tmp_path / "handshake-early-term",
        f"""
        import os, signal, sys, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with open({str(pid_path)!r}, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        sys.stdout.write("not-json\\n")
        sys.stdout.flush()
        time.sleep(30)
        """,
    )
    result = CodexAppServerCapacityProbe(timeout_seconds=2).handshake(str(server))
    assert not result.ok
    assert result.reason == CodexCapacityReason.PROTOCOL_ERROR
    _assert_owned_process_gone(int(pid_path.read_text(encoding="utf-8")))


def test_f02_handshake_rejects_trailing_unterminated_and_error_output(tmp_path: Path) -> None:
    trailing = _write_handshake_server(
        tmp_path / "handshake-trailing",
        """
        import json, sys, time
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
                sys.stdout.write('{"id":1,"error":{"code":-1}')
                sys.stdout.flush()
        time.sleep(30)
        """,
    )
    trailing_result = CodexAppServerCapacityProbe(timeout_seconds=2).handshake(str(trailing))
    assert not trailing_result.ok
    assert trailing_result.reason == CodexCapacityReason.PROTOCOL_ERROR

    terminal = _write_handshake_server(
        tmp_path / "handshake-terminal-error",
        """
        import json, sys, time
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
                print(json.dumps({"id": 1, "error": {"code": -1, "message": "nope"}}), flush=True)
        time.sleep(30)
        """,
    )
    terminal_result = CodexAppServerCapacityProbe(timeout_seconds=2).handshake(str(terminal))
    assert not terminal_result.ok
    assert terminal_result.reason == CodexCapacityReason.PROTOCOL_ERROR

    rejected = _write_handshake_server(
        tmp_path / "handshake-reject-initialized",
        """
        import json, sys
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
            elif payload.get("method") == "initialized":
                raise SystemExit(2)
        raise SystemExit(2)
        """,
    )
    rejected_result = CodexAppServerCapacityProbe(timeout_seconds=2).handshake(str(rejected))
    assert not rejected_result.ok
    assert rejected_result.reason == CodexCapacityReason.PROCESS_FAILURE


def test_f02_shared_fake_cli_accepts_handshake_only(fake_clis: dict[str, Path]) -> None:
    command = str(fake_clis["bin_dir"] / "codex")
    handshake = CodexAppServerCapacityProbe().handshake(command)
    assert handshake.ok
    observation = CodexAppServerCapacityProbe().probe(command)
    assert observation.status == CodexCapacityStatus.AVAILABLE


def test_f02_real_preflight_rejects_trailing_error_and_wrapper_exit(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    _enable_sdk_cursor(git_repo)
    real = fake_clis["bin_dir"] / "codex"
    trailing = _write_stdio_behavior_wrapper(
        tmp_path / "codex-trailing",
        real,
        tmp_path / "trailing.log",
        """
        import json, sys, time
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
                sys.stdout.write("not-json")
                sys.stdout.flush()
        time.sleep(30)
        """,
    )
    run_id = _submit_sdk(git_repo, scheduler_paths, reviewer_command=str(trailing))
    start_run(run_id, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    tick = _real_preflight_tick(git_repo, scheduler_paths, backend=backend)
    state = _tick_until_preflight_or_block(tick, run_id)
    assert state.kind == "blocked"
    assert state.block_reason_kind == "preflight_validation_failed"
    assert "protocol_error" in state.block_reason_summary
    assert backend.launch_calls == []

    terminal = _write_stdio_behavior_wrapper(
        tmp_path / "codex-terminal",
        real,
        tmp_path / "terminal.log",
        """
        import json, sys, time
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
                print(json.dumps({"id": 1, "error": {"code": -1}}), flush=True)
        time.sleep(30)
        """,
    )
    other_repo = tmp_path / "repo-terminal"
    other_repo.mkdir()
    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        source = git_repo / relative
        destination = other_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    subprocess.run(["git", "init"], cwd=other_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=other_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=other_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=other_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture"], cwd=other_repo, check=True, capture_output=True
    )
    _enable_sdk_cursor(other_repo)
    terminal_id = _submit_sdk(other_repo, scheduler_paths, reviewer_command=str(terminal))
    start_run(terminal_id, db_path=scheduler_paths["db_path"])
    terminal_backend = FakeAgentProcessBackend()
    terminal_state = _tick_until_preflight_or_block(
        _real_preflight_tick(other_repo, scheduler_paths, backend=terminal_backend),
        terminal_id,
    )
    assert terminal_state.kind == "blocked"
    assert "protocol_error" in terminal_state.block_reason_summary
    assert terminal_backend.launch_calls == []

    rejected = _write_stdio_behavior_wrapper(
        tmp_path / "codex-reject-initd",
        real,
        tmp_path / "reject-initd.log",
        """
        import json, sys
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
            elif payload.get("method") == "initialized":
                raise SystemExit(2)
        raise SystemExit(2)
        """,
    )
    reject_repo = tmp_path / "repo-reject"
    reject_repo.mkdir()
    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        source = git_repo / relative
        destination = reject_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    subprocess.run(["git", "init"], cwd=reject_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=reject_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=reject_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=reject_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture"], cwd=reject_repo, check=True, capture_output=True
    )
    _enable_sdk_cursor(reject_repo)
    reject_id = _submit_sdk(reject_repo, scheduler_paths, reviewer_command=str(rejected))
    start_run(reject_id, db_path=scheduler_paths["db_path"])
    reject_backend = FakeAgentProcessBackend()
    reject_tick = _real_preflight_tick(reject_repo, scheduler_paths, backend=reject_backend)
    receipt = None
    for _ in range(8):
        receipt = reject_tick.run_once()
        reject_state = _load_state(scheduler_paths, reject_id)
        if reject_state.kind in {"blocked", "preflight_complete"}:
            break
    else:
        raise AssertionError("rejecting wrapper did not finish preflight")
    assert reject_state.kind == "blocked"
    assert "process_failure" in reject_state.block_reason_summary
    assert reject_backend.launch_calls == []
    blocked = [item for item in receipt.run_receipts if item.action == "blocked"]
    assert blocked
    assert blocked[0].detail == "preflight_validation_failed"


def test_f02_real_preflight_cleans_persistent_handshake_server(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    _enable_sdk_cursor(git_repo)
    pid_path = tmp_path / "persist-preflight.pid"
    wrapper = _write_stdio_behavior_wrapper(
        tmp_path / "codex-persist",
        fake_clis["bin_dir"] / "codex",
        tmp_path / "persist.log",
        f"""
        import json, os, signal, sys, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with open({str(pid_path)!r}, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({{"id": payload.get("id"), "result": {{"capabilities": {{}}}}}}), flush=True)
        time.sleep(30)
        """,
    )
    run_id = _submit_sdk(git_repo, scheduler_paths, reviewer_command=str(wrapper))
    start_run(run_id, db_path=scheduler_paths["db_path"])
    state = _tick_until_preflight_or_block(
        _real_preflight_tick(git_repo, scheduler_paths),
        run_id,
    )
    assert state.kind == "preflight_complete"
    _assert_owned_process_gone(int(pid_path.read_text(encoding="utf-8")))
    log_text = (tmp_path / "persist.log").read_text(encoding="utf-8")
    assert "account/rateLimits/read" not in log_text
    assert _stdio_invocations(tmp_path / "persist.log") == 1


def test_f03_slow_implementer_and_stalled_reviewer_block_within_lease(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    real = fake_clis["bin_dir"] / "codex"
    implementer = _write_stdio_behavior_wrapper(
        tmp_path / "codex-slow-impl",
        real,
        tmp_path / "slow-impl.log",
        """
        import json, sys, time
        time.sleep(12)
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
        """,
    )
    reviewer = _write_stdio_behavior_wrapper(
        tmp_path / "codex-stall-review",
        real,
        tmp_path / "stall-review.log",
        """
        import time
        time.sleep(30)
        """,
    )
    run_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=str(implementer),
        reviewer_command=str(reviewer),
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    tick = TickService(
        SqliteSchedulerStore(scheduler_paths["db_path"]),
        ProtectedArtifactStore(scheduler_paths["artifact_root"]),
        FakeGitAdmissionPort(resolved_root=str(git_repo.resolve())),
        now_factory=lambda: datetime.now(UTC),
        tick_owner_factory=lambda: "tick-handshake-lease",
        attempt_backend=backend,
        lease_ttl_seconds=30,
    )
    started = time.monotonic()
    receipt = None
    state = None
    for _ in range(8):
        receipt = tick.run_once()
        state = _load_state(scheduler_paths, run_id)
        if state.kind in {"blocked", "preflight_complete"}:
            break
        if any(item.action == "preflight_stale" for item in receipt.run_receipts):
            break
    elapsed = time.monotonic() - started
    assert receipt is not None
    assert state is not None
    assert elapsed < 29
    assert state.kind == "blocked"
    assert state.block_reason_kind == "preflight_validation_failed"
    assert "reviewer" in state.block_reason_summary
    assert "timeout" in state.block_reason_summary
    assert backend.launch_calls == []
    kinds = _effect_kinds(scheduler_paths, run_id)
    assert BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND not in kinds
    assert BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND not in kinds
    assert all(item.action != "preflight_stale" for item in receipt.run_receipts)
    blocked = [item for item in receipt.run_receipts if item.action == "blocked"]
    assert blocked
    assert blocked[0].detail == "preflight_validation_failed"


def _write_timed_role_wrapper(
    path: Path,
    real_codex: Path,
    log_path: Path,
    *,
    login_delay: float,
    stdio_body: str,
) -> Path:
    indented = textwrap.indent(textwrap.dedent(stdio_body).strip("\n"), "    ")
    _write_executable(
        path,
        (
            f"#!{sys.executable}\n"
            "import os\n"
            "import sys\n"
            "import time\n\n"
            f"real = {str(real_codex)!r}\n"
            f"log_path = {str(log_path)!r}\n"
            f"login_delay = {login_delay!r}\n"
            "args = sys.argv[1:]\n"
            "with open(log_path, 'a', encoding='utf-8') as handle:\n"
            "    handle.write(repr(args) + '\\n')\n"
            "if args[:2] == ['login', 'status'] and login_delay:\n"
            "    time.sleep(login_delay)\n"
            "if args[:2] == ['app-server', '--stdio']:\n"
            f"{indented}\n"
            "    raise SystemExit(0)\n"
            "os.execv(real, [real, *args])\n"
        ),
    )
    return path


def test_f03_slow_login_checks_still_block_stalled_reviewer_within_lease(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    real = fake_clis["bin_dir"] / "codex"
    implementer = _write_timed_role_wrapper(
        tmp_path / "codex-login-impl",
        real,
        tmp_path / "login-impl.log",
        login_delay=7.0,
        stdio_body="""
        import json, sys, time
        time.sleep(4)
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
        """,
    )
    reviewer = _write_timed_role_wrapper(
        tmp_path / "codex-login-review",
        real,
        tmp_path / "login-review.log",
        login_delay=7.0,
        stdio_body="""
        import time
        time.sleep(30)
        """,
    )
    run_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=str(implementer),
        reviewer_command=str(reviewer),
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    tick = TickService(
        SqliteSchedulerStore(scheduler_paths["db_path"]),
        ProtectedArtifactStore(scheduler_paths["artifact_root"]),
        FakeGitAdmissionPort(resolved_root=str(git_repo.resolve())),
        now_factory=lambda: datetime.now(UTC),
        tick_owner_factory=lambda: "tick-handshake-login-lease",
        attempt_backend=backend,
        lease_ttl_seconds=30,
    )
    started = time.monotonic()
    receipt = None
    state = None
    seen_actions: list[str] = []
    for _ in range(8):
        receipt = tick.run_once()
        seen_actions.extend(item.action for item in receipt.run_receipts)
        state = _load_state(scheduler_paths, run_id)
        if state.kind in {"blocked", "preflight_complete"}:
            break
        if any(action in {"preflight_stale", "effect_stale"} for action in seen_actions):
            break
    elapsed = time.monotonic() - started
    assert receipt is not None
    assert state is not None
    assert elapsed < 29
    assert state.kind == "blocked"
    assert state.block_reason_kind == "preflight_validation_failed"
    assert "reviewer" in state.block_reason_summary
    assert "timeout" in state.block_reason_summary
    assert backend.launch_calls == []
    kinds = _effect_kinds(scheduler_paths, run_id)
    assert BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND not in kinds
    assert BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND not in kinds
    assert "preflight_stale" not in seen_actions
    assert "effect_stale" not in seen_actions
    blocked = [item for item in receipt.run_receipts if item.action == "blocked"]
    assert blocked
    assert blocked[0].detail == "preflight_validation_failed"
    assert "login" in (tmp_path / "login-impl.log").read_text(encoding="utf-8")
    assert "login" in (tmp_path / "login-review.log").read_text(encoding="utf-8")


def test_f06_notifying_persistent_implementer_admits_without_quota_read(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    real = fake_clis["bin_dir"] / "codex"
    pid_path = tmp_path / "notify.pid"
    implementer = _write_stdio_behavior_wrapper(
        tmp_path / "codex-notify-impl",
        real,
        tmp_path / "notify-impl.log",
        f"""
        import json, os, sys, threading, time
        with open({str(pid_path)!r}, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        stop = threading.Event()
        def notify():
            while not stop.wait(0.15):
                print(json.dumps({{"method": "turn/started", "params": {{"turn": {{"id": "n"}}}}}}), flush=True)
        worker = None
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({{"id": payload.get("id"), "result": {{"capabilities": {{}}}}}}), flush=True)
                worker = threading.Thread(target=notify, daemon=True)
                worker.start()
        time.sleep(30)
        """,
    )
    reviewer = _write_passthrough_wrapper(
        tmp_path / "codex-quiet-review",
        real,
        tmp_path / "quiet-review.log",
        refuse_stdio=False,
    )
    run_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=str(implementer),
        reviewer_command=str(reviewer),
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    started = time.monotonic()
    state = _tick_until_preflight_or_block(
        _real_preflight_tick(git_repo, scheduler_paths),
        run_id,
    )
    elapsed = time.monotonic() - started
    assert state.kind == "preflight_complete"
    assert elapsed < 8
    _assert_owned_process_gone(int(pid_path.read_text(encoding="utf-8")))
    impl_log = (tmp_path / "notify-impl.log").read_text(encoding="utf-8")
    review_log = (tmp_path / "quiet-review.log").read_text(encoding="utf-8")
    assert "account/rateLimits/read" not in impl_log
    assert "account/rateLimits/read" not in review_log
    assert _stdio_invocations(tmp_path / "notify-impl.log") == 1
    assert _stdio_invocations(tmp_path / "quiet-review.log") == 1


def _distinct_role_wrappers(
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> tuple[str, str]:
    real = fake_clis["bin_dir"] / "codex"
    implementer = _write_passthrough_wrapper(
        tmp_path / "codex-role-implementer",
        real,
        tmp_path / "role-implementer.log",
        refuse_stdio=False,
    )
    reviewer = _write_passthrough_wrapper(
        tmp_path / "codex-role-reviewer",
        real,
        tmp_path / "role-reviewer.log",
        refuse_stdio=False,
    )
    assert str(implementer) != str(reviewer)
    return str(implementer), str(reviewer)


def _submit_reviewer_distinct(
    repo: Path,
    paths: dict[str, Path],
    *,
    implementer_command: str,
    reviewer_command: str,
) -> str:
    options = SubmitOptions(
        short_name="Reviewer capacity",
        repo_path=repo,
        plan_path=Path("docs/plans/sample-plan.md"),
        prompt_source_path=Path("docs/plans/prompt_sample-plan.txt"),
        implementer_provider="codex",
        implementer_command=implementer_command,
        implementer_model="gpt-5.6-sol",
        implementer_reasoning_effort="high",
        codex_command=reviewer_command,
        codex_review_model="gpt-5.6-sol",
        codex_review_reasoning_effort="high",
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
    )
    with patch("sys.stdin", StringIO(_prompt())):
        return submit_run(options).run_id


def test_c03_reviewer_unavailable_receipt_includes_role_and_unknown_reason(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    implementer_command, reviewer_command = _distinct_role_wrappers(fake_clis, tmp_path)
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "usage_limit")
    monkeypatch.setenv("FAKE_CODEX_CAPACITY", "exhausted")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    run_id = _submit_reviewer_distinct(
        git_repo,
        scheduler_paths,
        implementer_command=implementer_command,
        reviewer_command=reviewer_command,
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    tick = _reviewer_tick_service(
        git_repo,
        scheduler_paths,
        now=now,
        backend=FakeAgentProcessBackend(
            default_scenario=FakeAttemptScenario(active_ticks=0, exit_code=0)
        ),
    )
    _run_until_reviewer(tick, run_id, target_kind="waiting_codex_capacity", max_ticks=60)
    probe = _StaticCapacityProbe(CodexCapacityStatus.UNAVAILABLE)
    tick._codex_workflow._capacity_probe = probe
    receipt = tick.run_once()
    item = _receipt_for(receipt, "codex_capacity_probe_unavailable")
    assert item.detail == "role=reviewer reason=unknown"
    rendered = render_tick_output(receipt, output="text")
    assert "codex_capacity_probe_unavailable (role=reviewer reason=unknown)" in rendered
    assert probe.calls == [reviewer_command]
    assert implementer_command not in probe.calls
    with tick.store.begin_read() as conn:
        state, _, _ = tick.store.load_validated_snapshot(conn, run_id)
        assert state.kind == "waiting_codex_capacity"
        assert state.codex.reviewer_session_id == BOOTSTRAP_ID
        assert state.context.codex.command == reviewer_command
        assert state.context.implementer.command == implementer_command
        continuation = state.codex.capacity_continuation
        if continuation is not None:
            assert continuation.role == "reviewer"


def test_c03_reviewer_typed_unavailable_and_exhausted_keep_wait(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    implementer_command, reviewer_command = _distinct_role_wrappers(fake_clis, tmp_path)
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "usage_limit")
    monkeypatch.setenv("FAKE_CODEX_CAPACITY", "exhausted")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    run_id = _submit_reviewer_distinct(
        git_repo,
        scheduler_paths,
        implementer_command=implementer_command,
        reviewer_command=reviewer_command,
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    tick = _reviewer_tick_service(
        git_repo,
        scheduler_paths,
        now=now,
        backend=FakeAgentProcessBackend(
            default_scenario=FakeAttemptScenario(active_ticks=0, exit_code=0)
        ),
    )
    waiting_state = None
    _run_until_reviewer(tick, run_id, target_kind="waiting_codex_capacity", max_ticks=60)
    with tick.store.begin_read() as conn:
        waiting_state, _, _ = tick.store.load_validated_snapshot(conn, run_id)
        reviews_completed = waiting_state.codex.reviews_completed
        reviewer_id = waiting_state.codex.reviewer_session_id
        review_iteration = waiting_state.codex.review_iteration
    exhausted = _StaticCapacityProbe(CodexCapacityStatus.EXHAUSTED)
    tick._codex_workflow._capacity_probe = exhausted
    exhausted_receipt = tick.run_once()
    exhausted_item = _receipt_for(exhausted_receipt, "codex_capacity_exhausted")
    assert exhausted_item.detail is None
    assert exhausted.calls == [reviewer_command]
    assert implementer_command not in exhausted.calls
    with tick.store.begin_read() as conn:
        state, _, _ = tick.store.load_validated_snapshot(conn, run_id)
        assert state.kind == "waiting_codex_capacity"
        assert state.codex.reviewer_session_id == reviewer_id
        assert state.codex.reviews_completed == reviews_completed
        assert state.codex.review_iteration == review_iteration
    probe = _StaticCapacityProbe(
        CodexCapacityStatus.UNAVAILABLE,
        reason=CodexCapacityReason.TIMEOUT,
    )
    tick._codex_workflow._capacity_probe = probe
    unavailable = tick.run_once()
    item = _receipt_for(unavailable, "codex_capacity_probe_unavailable")
    assert item.detail == "role=reviewer reason=timeout"
    rendered = render_tick_output(unavailable, output="text")
    assert "codex_capacity_probe_unavailable (role=reviewer reason=timeout)" in rendered
    with tick.store.begin_read() as conn:
        state, _, _ = tick.store.load_validated_snapshot(conn, run_id)
        assert state.kind == "waiting_codex_capacity"
        assert state.codex.reviewer_session_id == reviewer_id
        assert state.codex.reviews_completed == reviews_completed
        assert state.context.codex.command == reviewer_command
    assert probe.calls == [reviewer_command]
    assert implementer_command not in probe.calls
    available = _StaticCapacityProbe(CodexCapacityStatus.AVAILABLE)
    tick._codex_workflow._capacity_probe = available
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    tick.run_once()
    _run_until_reviewer(tick, run_id, target_kind="completed", max_ticks=60)
    with tick.store.begin_read() as conn:
        state, _, _ = tick.store.load_validated_snapshot(conn, run_id)
        assert state.codex.reviewer_session_id == reviewer_id
        assert state.codex.reviews_completed == reviews_completed + 1
    assert available.calls == [reviewer_command]
    assert implementer_command not in available.calls


def test_c03_implementer_unavailable_receipt_and_available_resume(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    implementer_command, reviewer_command = _distinct_role_wrappers(fake_clis, tmp_path)
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_MODE", "usage_limit")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", IMPLEMENTER_ID)
    monkeypatch.setenv("FAKE_CODEX_REVIEWER_SESSION_ID", REVIEWER_ID)
    monkeypatch.setenv("FAKE_CODEX_CAPACITY", "exhausted")
    run_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=implementer_command,
        reviewer_command=reviewer_command,
    )
    start_run(run_id, db_path=scheduler_paths["db_path"])
    tick = _implementer_tick(git_repo, scheduler_paths)
    waiting = _run_until_impl(tick, run_id, "waiting_codex_capacity")
    assert waiting.codex.capacity_continuation.role == "implementer"
    assert waiting.codex.capacity_continuation.session_id == IMPLEMENTER_ID
    reviews_completed = waiting.codex.reviews_completed
    pending_turn = waiting.codex.capacity_continuation.turn
    implementer_session = waiting.codex.implementer_session_id
    review_iteration = waiting.codex.review_iteration
    assert waiting.context.implementer.command == implementer_command
    assert waiting.context.codex.command == reviewer_command
    unknown = _StaticCapacityProbe(CodexCapacityStatus.UNAVAILABLE)
    tick._codex_workflow._capacity_probe = unknown
    unknown_receipt = tick.run_once()
    unknown_item = _receipt_for(unknown_receipt, "codex_capacity_probe_unavailable")
    assert unknown_item.detail == "role=implementer reason=unknown"
    rendered_unknown = render_tick_output(unknown_receipt, output="text")
    assert "codex_capacity_probe_unavailable (role=implementer reason=unknown)" in rendered_unknown
    assert unknown.calls == [implementer_command]
    assert reviewer_command not in unknown.calls
    probe = _StaticCapacityProbe(
        CodexCapacityStatus.UNAVAILABLE,
        reason=CodexCapacityReason.PREMATURE_EOF,
    )
    tick._codex_workflow._capacity_probe = probe
    receipt = tick.run_once()
    item = _receipt_for(receipt, "codex_capacity_probe_unavailable")
    assert item.detail == "role=implementer reason=premature_eof"
    rendered = render_tick_output(receipt, output="json")
    payload = json.loads(rendered)
    details = [entry["detail"] for entry in payload["run_receipts"]]
    assert "role=implementer reason=premature_eof" in details
    waiting_after = _load_state(scheduler_paths, run_id)
    assert waiting_after.kind == "waiting_codex_capacity"
    assert waiting_after.codex.implementer_session_id == implementer_session
    assert waiting_after.codex.reviews_completed == reviews_completed
    assert waiting_after.codex.review_iteration == review_iteration
    assert waiting_after.codex.capacity_continuation.role == "implementer"
    assert waiting_after.codex.capacity_continuation.turn == pending_turn
    assert probe.calls == [implementer_command]
    assert reviewer_command not in probe.calls
    exhausted = _StaticCapacityProbe(CodexCapacityStatus.EXHAUSTED)
    tick._codex_workflow._capacity_probe = exhausted
    exhausted_receipt = tick.run_once()
    exhausted_item = _receipt_for(exhausted_receipt, "codex_capacity_exhausted")
    assert exhausted_item.detail is None
    exhausted_state = _load_state(scheduler_paths, run_id)
    assert exhausted_state.kind == "waiting_codex_capacity"
    assert exhausted_state.codex.implementer_session_id == implementer_session
    assert exhausted_state.codex.capacity_continuation.role == "implementer"
    assert exhausted.calls == [implementer_command]
    assert reviewer_command not in exhausted.calls
    available = _StaticCapacityProbe(CodexCapacityStatus.AVAILABLE)
    resume_tick = _implementer_tick(git_repo, scheduler_paths, capacity_probe=available)
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_MODE", "success")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "tracked.txt")
    monkeypatch.setenv("FAKE_CODEX_CAPACITY", "available")
    completed = _run_until_impl(resume_tick, run_id, "completed")
    assert completed.codex.implementer_session_id == IMPLEMENTER_ID
    assert completed.codex.implementer_session_id == implementer_session
    assert completed.codex.reviews_completed == reviews_completed + 1
    assert available.calls == [implementer_command]
    assert reviewer_command not in available.calls


def _init_handshake_repo(repo: Path, source_repo: Path) -> None:
    repo.mkdir()
    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        source = source_repo / relative
        destination = repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "fixture"], cwd=repo, check=True, capture_output=True)


def _pending_effect_kinds(paths: dict[str, Path], run_id: str) -> list[str]:
    store = SqliteSchedulerStore(paths["db_path"])
    with store.begin_read() as conn:
        return [
            str(row["effect_kind"])
            for row in conn.execute(
                """
                SELECT effect_kind FROM scheduler_effects
                WHERE run_id = ? AND status = 'pending'
                """,
                (run_id,),
            )
        ]


def _reservation_active(paths: dict[str, Path], run_id: str) -> bool:
    store = SqliteSchedulerStore(paths["db_path"])
    with store.begin_read() as conn:
        return store.get_reservation_for_run(conn, run_id) is not None


def test_f07_slow_first_run_defers_healthy_second_run_preflight(
    git_repo: Path,
    scheduler_paths: dict[str, Path],
    fake_clis: dict[str, Path],
    tmp_path: Path,
) -> None:
    real = fake_clis["bin_dir"] / "codex"
    slow_implementer = _write_stdio_behavior_wrapper(
        tmp_path / "codex-slow-first-impl",
        real,
        tmp_path / "slow-first-impl.log",
        """
        import json, sys, time
        time.sleep(12)
        for raw in sys.stdin:
            payload = json.loads(raw)
            if payload.get("method") == "account/rateLimits/read":
                raise SystemExit(3)
            if payload.get("method") == "initialize":
                print(json.dumps({"id": payload.get("id"), "result": {"capabilities": {}}}), flush=True)
        """,
    )
    stalled_reviewer = _write_stdio_behavior_wrapper(
        tmp_path / "codex-stall-first-review",
        real,
        tmp_path / "stall-first-review.log",
        """
        import time
        time.sleep(30)
        """,
    )
    healthy_implementer = _write_passthrough_wrapper(
        tmp_path / "codex-healthy-impl",
        real,
        tmp_path / "healthy-impl.log",
        refuse_stdio=False,
    )
    healthy_reviewer = _write_passthrough_wrapper(
        tmp_path / "codex-healthy-review",
        real,
        tmp_path / "healthy-review.log",
        refuse_stdio=False,
    )
    assert CodexAppServerCapacityProbe().handshake(str(healthy_implementer)).ok
    assert CodexAppServerCapacityProbe().handshake(str(healthy_reviewer)).ok
    healthy_impl_stdio = _stdio_invocations(tmp_path / "healthy-impl.log")
    healthy_review_stdio = _stdio_invocations(tmp_path / "healthy-review.log")
    assert healthy_impl_stdio == 1
    assert healthy_review_stdio == 1

    first_id = _submit_codex(
        git_repo,
        scheduler_paths,
        implementer_command=str(slow_implementer),
        reviewer_command=str(stalled_reviewer),
    )
    second_repo = tmp_path / "repo-healthy-second"
    _init_handshake_repo(second_repo, git_repo)
    second_id = _submit_codex(
        second_repo,
        scheduler_paths,
        implementer_command=str(healthy_implementer),
        reviewer_command=str(healthy_reviewer),
    )
    start_run(first_id, db_path=scheduler_paths["db_path"])
    start_run(second_id, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    tick = default_tick_service(
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
        git_admission=BoundedGitAdmissionPort(),
        attempt_backend=backend,
    )
    first_receipt = tick.run_once()
    first_state = _load_state(scheduler_paths, first_id)
    second_state = _load_state(scheduler_paths, second_id)
    assert first_state.kind == "blocked"
    assert first_state.block_reason_kind == "preflight_validation_failed"
    assert "timeout" in first_state.block_reason_summary
    assert second_state.kind == "admitted"
    assert backend.launch_calls == []
    assert all(item.action != "synthetic_effect_completed" for item in first_receipt.run_receipts)
    assert "cursor.preflight_and_probes" in _pending_effect_kinds(scheduler_paths, second_id)
    assert _reservation_active(scheduler_paths, second_id)
    assert _stdio_invocations(tmp_path / "healthy-impl.log") == healthy_impl_stdio
    assert _stdio_invocations(tmp_path / "healthy-review.log") == healthy_review_stdio
    assert BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND not in _effect_kinds(scheduler_paths, second_id)
    assert any(
        item.run_id == second_id and item.action == "preflight_deferred"
        for item in first_receipt.run_receipts
    )

    second_receipt = None
    for _ in range(6):
        second_receipt = tick.run_once()
        second_state = _load_state(scheduler_paths, second_id)
        if second_state.kind in {"blocked", "preflight_complete"}:
            break
    assert second_receipt is not None
    assert second_state.kind == "preflight_complete"
    assert _stdio_invocations(tmp_path / "healthy-impl.log") == healthy_impl_stdio + 1
    assert _stdio_invocations(tmp_path / "healthy-review.log") == healthy_review_stdio + 1
    assert backend.launch_calls == []
    assert all(
        item.action != "blocked" or item.run_id != second_id for item in second_receipt.run_receipts
    )


def test_f08_handshake_finalizes_after_initialized_within_deadline(tmp_path: Path) -> None:
    marker = tmp_path / "initialized.seen"
    server = _write_handshake_server(
        tmp_path / "handshake-late-init",
        f"""
        import json, sys, time
        from pathlib import Path
        time.sleep(0.45)
        for raw in sys.stdin:
            payload = json.loads(raw)
            method = payload.get("method")
            if method == "account/rateLimits/read":
                raise SystemExit(3)
            if method == "initialize":
                print(json.dumps({{"id": payload.get("id"), "result": {{"capabilities": {{}}}}}}), flush=True)
            elif method == "initialized":
                Path({str(marker)!r}).write_text("seen", encoding="utf-8")
        """,
    )
    result = CodexAppServerCapacityProbe(timeout_seconds=0.5).handshake(str(server))
    assert marker.is_file()
    assert result.ok

    incomplete = _write_handshake_server(
        tmp_path / "handshake-incomplete-write",
        """
        import os, time
        os.close(0)
        time.sleep(30)
        """,
    )
    incomplete_result = CodexAppServerCapacityProbe(timeout_seconds=1).handshake(str(incomplete))
    assert not incomplete_result.ok
    assert incomplete_result.reason in {
        CodexCapacityReason.PROCESS_FAILURE,
        CodexCapacityReason.PREMATURE_EOF,
        CodexCapacityReason.TIMEOUT,
    }

    stalled = _write_handshake_server(
        tmp_path / "handshake-init-timeout",
        """
        import time
        time.sleep(30)
        """,
    )
    timeout_result = CodexAppServerCapacityProbe(timeout_seconds=0.3).handshake(str(stalled))
    assert not timeout_result.ok
    assert timeout_result.reason == CodexCapacityReason.TIMEOUT
