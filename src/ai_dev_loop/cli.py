"""Typer CLI entry point for ai_dev_loop."""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from ai_dev_loop import __version__
from ai_dev_loop.commands.config_cmd import run_validate_config
from ai_dev_loop.commands.controller import controller_status, render_controller_status
from ai_dev_loop.commands.dashboard import dashboard_app
from ai_dev_loop.commands.doctor import render_doctor
from ai_dev_loop.commands.integration import integration_app
from ai_dev_loop.commands.integrations import (
    CodexIntegrationTarget,
    collect_bridge_status,
    install_desktop_bridge,
    install_integrations,
    list_desktop_sessions,
    remove_desktop_bridge,
    render_bridge_status,
    render_install_output,
    render_integrations_status,
    render_session_list,
    render_uninstall_output,
    uninstall_integrations,
)
from ai_dev_loop.commands.scheduler import (
    SequencePrepareOptions,
    SubmitOptions,
    prepare_sequence,
    render_cutover_cleanup_output,
    render_list_output,
    render_review_budget_extend_output,
    render_review_retry_output,
    render_scheduler_abort_output,
    render_scheduler_history_output,
    render_sequence_prepare_output,
    render_sequence_status_output,
    render_status_output,
    render_submit_output,
    render_tick_output,
    render_timer_disable_output,
    render_timer_install_output,
    render_timer_status_output,
    render_timer_validate_output,
    run_scheduler_tick,
    scheduler_abort_run,
    scheduler_extend_review_budget,
    scheduler_history,
    scheduler_list,
    scheduler_review_retry,
    scheduler_sequence_status,
    scheduler_status,
    scheduler_timeline,
    submit_run,
)
from ai_dev_loop.commands.scheduler import (
    render_start_output as render_scheduler_start_output,
)
from ai_dev_loop.commands.scheduler import (
    start_run as start_scheduler_run,
)
from ai_dev_loop.errors import AiDevLoopError, ValidationError
from ai_dev_loop.paths import runs_dir
from ai_dev_loop.scheduler.application.cursor_sdk_retention import (
    CleanupPreview,
    apply_cursor_sdk_cleanup,
    load_cursor_sdk_retention_policy,
    preview_cursor_sdk_cleanup,
    render_cleanup_apply,
    render_cleanup_preview,
    render_retention_policy,
    set_cursor_sdk_retention_enabled,
)
from ai_dev_loop.scheduler.application.cutover_cleanup import (
    CUTOVER_CONFIRMATION_TOKEN,
    cutover_target_paths,
    run_cutover_cleanup,
)
from ai_dev_loop.scheduler.application.presentation_metadata import (
    set_run_short_name,
    set_sequence_short_name,
)
from ai_dev_loop.scheduler.application.timer_ops import (
    disable_scheduler_timer,
    install_scheduler_timer,
    scheduler_timer_status,
)
from ai_dev_loop.scheduler.application.token_usage_query import (
    render_usage_report,
    scheduler_sequence_usage,
    scheduler_usage,
)
from ai_dev_loop.scheduler.application.usage_backfill import (
    parse_usage_backfill_request,
    render_backfill_report,
    run_usage_backfill,
)
from ai_dev_loop.scheduler.application.usage_recalculate import (
    parse_usage_recalculate_request,
    render_recalculate_report,
    run_usage_recalculate,
)
from ai_dev_loop.scheduler.domain.cursor_sdk_retention import (
    CURSOR_STORE_CLEANUP_CONFIRMATION,
)
from ai_dev_loop.scheduler.domain.presentation import ShortNameUpdateResult
from ai_dev_loop.scheduler.infrastructure.paths import default_engine_db_path
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore
from ai_dev_loop.state import utc_now

app = typer.Typer(
    name="ai_dev_loop",
    help="Deterministic local orchestrator for Codex/Cursor development loops.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Configuration commands.")
controller_app = typer.Typer(help="Controller-session status and control helpers.")
scheduler_app = typer.Typer(
    help=(
        "Central tick scheduler for local A/B runs. "
        "submit freezes a queued run; start authorizes it; tick reconciles one bounded pass."
    ),
)
cutover_app = typer.Typer(
    help="Explicit destructive cleanup of retired legacy XDG state roots.",
)
cursor_store_app = typer.Typer(
    help=(
        "Preview or delete one app-owned Cursor SDK conversation root. "
        "Automatic seven-day retention uses the same disposal path during scheduler ticks."
    ),
)
timer_app = typer.Typer(help="Packaged systemd timer asset helpers (no auto-enable).")
sequence_app = typer.Typer(
    help=(
        "Prepare, start, abort, and inspect immutable scheduler sequence definitions. "
        "Sequence start materializes phase 1; later phases materialize after accepted reviews."
    ),
)
run_app = typer.Typer(help="Inspect or edit scheduler run metadata.")
integrations_app = typer.Typer(help="Global Codex integration commands.")
sessions_app = typer.Typer(help="Desktop session rollout bridge commands.")
integrations_app.add_typer(sessions_app, name="sessions")
scheduler_app.add_typer(cutover_app, name="cutover")
scheduler_app.add_typer(cursor_store_app, name="cursor-store")
scheduler_app.add_typer(timer_app, name="timer")
scheduler_app.add_typer(sequence_app, name="sequence")
scheduler_app.add_typer(run_app, name="run")
review_app = typer.Typer(help="Codex review retry and blocked-run recovery.")
scheduler_app.add_typer(review_app, name="review")
app.add_typer(config_app, name="config")
app.add_typer(controller_app, name="controller")
app.add_typer(dashboard_app, name="dashboard")
app.add_typer(scheduler_app, name="scheduler")
app.add_typer(integrations_app, name="integrations")
app.add_typer(integration_app, name="integration")


class OutputFormat(StrEnum):
    text = "text"
    json = "json"


OutputOption = Annotated[OutputFormat, typer.Option("--output", help="Output format.")]
DEFAULT_OUTPUT = OutputFormat.text


def _render_short_name_update(
    result: ShortNameUpdateResult,
    *,
    output: OutputFormat,
) -> str:
    payload = {
        "schema_version": 1,
        "owner_id": result.owner_id,
        "short_name": result.short_name,
        "previous_short_name": result.previous_short_name,
        "changed": result.changed,
    }
    if output is OutputFormat.json:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    status = "updated" if result.changed else "unchanged"
    return f"{result.owner_id}: short name {status} to {result.short_name!r}\n"


TargetOption = Annotated[
    CodexIntegrationTarget,
    typer.Option(
        "--target",
        help="Codex integration target: wsl-cli or codex-desktop-wsl.",
    ),
]
DEFAULT_TARGET = CodexIntegrationTarget.WSL_CLI

WindowsCodexHomeOption = Annotated[
    Path | None,
    typer.Option(
        "--windows-codex-home",
        help="Windows Codex home path (must end with .codex).",
    ),
]
WslDistroOption = Annotated[
    str | None,
    typer.Option("--wsl-distro", help="WSL distribution name for desktop hook commands."),
]
WslHookPythonOption = Annotated[
    str,
    typer.Option("--wsl-hook-python", help="Python executable used in desktop hook commands."),
]
WslHookScriptPathOption = Annotated[
    Path | None,
    typer.Option(
        "--wsl-hook-script-path",
        help="Override WSL hook script path for desktop hook commands.",
    ),
]


def _handle(fn: Callable[[], None]) -> None:
    try:
        fn()
    except AiDevLoopError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.exit_code) from exc


def version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def cli_root(
    version: Annotated[
        bool | None,
        typer.Option("--version", callback=version_callback, is_eager=True, help="Show version."),
    ] = None,
) -> None:
    """ai_dev_loop orchestrator CLI."""


@scheduler_app.command("submit")
def scheduler_submit_command(
    short_name: Annotated[
        str,
        typer.Option("--short-name", help="Editable scheduler display name (max 35 characters)."),
    ],
    config_path: Annotated[
        Path | None,
        typer.Option("--config-path", help="Path to ai_dev_loop.yaml."),
    ] = None,
    project_name: Annotated[
        str | None,
        typer.Option("--project-name", help="Override project.name."),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Target repository root."),
    ] = None,
    plan_path: Annotated[
        Path | None,
        typer.Option("--plan-path", help="Approved plan path inside the repository."),
    ] = None,
    prompt_source_path: Annotated[
        Path | None,
        typer.Option("--prompt-source-path", help="Prompt source path inside the repository."),
    ] = None,
    controller_session_id: Annotated[
        str | None,
        typer.Option(
            "--controller-session-id",
            help=(
                "Optional controller Codex session ID provenance. Requires "
                "--codex-review-model and --codex-review-reasoning-effort."
            ),
        ),
    ] = None,
    codex_command: Annotated[
        str | None,
        typer.Option("--codex-command", help="Override codex.command."),
    ] = None,
    codex_review_model: Annotated[
        str | None,
        typer.Option(
            "--codex-review-model",
            help=("Frozen Codex review model (required). No YAML or session fallback."),
        ),
    ] = None,
    codex_review_reasoning_effort: Annotated[
        str | None,
        typer.Option(
            "--codex-review-reasoning-effort",
            help=("Frozen Codex review reasoning effort (required). No YAML or session fallback."),
        ),
    ] = None,
    review_skill: Annotated[
        str | None,
        typer.Option("--review-skill", help="Override codex.review_skill."),
    ] = None,
    max_review_iterations: Annotated[
        int | None,
        typer.Option("--max-review-iterations", help="Override workflow.max_review_iterations."),
    ] = None,
    cursor_timeout_minutes: Annotated[
        int | None,
        typer.Option("--cursor-timeout-minutes", help="Override workflow.cursor_timeout_minutes."),
    ] = None,
    codex_timeout_minutes: Annotated[
        int | None,
        typer.Option("--codex-timeout-minutes", help="Override workflow.codex_timeout_minutes."),
    ] = None,
    implementer_provider: Annotated[
        str | None,
        typer.Option(
            "--implementer-provider",
            help="Frozen implementer provider: cursor (default) or codex. Codex capacity continuation is automatic; manual implementer recovery is deferred.",
        ),
    ] = None,
    implementer_command: Annotated[
        str | None,
        typer.Option(
            "--implementer-command",
            help="Codex implementer executable. Rejected when the provider is cursor.",
        ),
    ] = None,
    implementer_model: Annotated[
        str | None,
        typer.Option(
            "--implementer-model",
            help="Required explicit Codex implementer model. Independent from the reviewer model.",
        ),
    ] = None,
    implementer_reasoning_effort: Annotated[
        str | None,
        typer.Option(
            "--implementer-reasoning-effort",
            help="Required explicit Codex implementer reasoning effort. Independent from the reviewer.",
        ),
    ] = None,
    implementer_timeout_minutes: Annotated[
        int | None,
        typer.Option(
            "--implementer-timeout-minutes",
            help="Positive Codex implementer timeout in minutes (default 90).",
        ),
    ] = None,
    resubmission_id: Annotated[
        str | None,
        typer.Option(
            "--resubmission-id",
            help=(
                "Explicit UUID for an intentional fresh submission after a terminal run. "
                "Reuse the same value to replay that submission idempotently."
            ),
        ),
    ] = None,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Submit a frozen A/B scheduler run without launching agents or Git CLI probes."""

    def run() -> None:
        options = SubmitOptions(
            short_name=short_name,
            config_path=config_path,
            project_name=project_name,
            repo_path=repo_path,
            plan_path=plan_path,
            prompt_source_path=prompt_source_path,
            codex_session_id=None,
            controller_session_id=controller_session_id,
            codex_command=codex_command,
            codex_review_model=codex_review_model,
            codex_review_reasoning_effort=codex_review_reasoning_effort,
            review_skill=review_skill,
            max_review_iterations=max_review_iterations,
            cursor_timeout_minutes=cursor_timeout_minutes,
            codex_timeout_minutes=codex_timeout_minutes,
            implementer_provider=implementer_provider,
            implementer_command=implementer_command,
            implementer_model=implementer_model,
            implementer_reasoning_effort=implementer_reasoning_effort,
            implementer_timeout_minutes=implementer_timeout_minutes,
            resubmission_id=resubmission_id,
        )
        result = submit_run(options)
        typer.echo(render_submit_output(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("start")
def scheduler_start_command(
    run_id: Annotated[str, typer.Argument(help="Submitted scheduler run ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Authorize a submitted scheduler run for tick reconciliation."""

    def run() -> None:
        result = start_scheduler_run(run_id)
        typer.echo(render_scheduler_start_output(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("tick")
def scheduler_tick_command(
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Run one bounded scheduler tick without waiting for agents or sleeping."""

    def run() -> None:
        result = run_scheduler_tick()
        typer.echo(render_tick_output(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("status")
def scheduler_status_command(
    run_id: Annotated[str, typer.Argument(help="Scheduler run ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Show a redacted scheduler run status projection."""

    def run() -> None:
        result = scheduler_status(run_id)
        typer.echo(render_status_output(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("list")
def scheduler_list_command(
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """List submitted scheduler runs with redacted identity fields."""

    def run() -> None:
        summaries = scheduler_list()
        typer.echo(render_list_output(summaries, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("usage")
def scheduler_usage_command(
    run_id: Annotated[str, typer.Argument(help="Exact scheduler run ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Show read-only provider token usage for one run and its recovery lineage."""

    def run() -> None:
        result = scheduler_usage(run_id)
        typer.echo(render_usage_report(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("usage-backfill")
def scheduler_usage_backfill_command(
    all_runs: Annotated[
        bool,
        typer.Option("--all", help="Import every run in the existing ledger."),
    ] = False,
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Import one exact scheduler run."),
    ] = None,
    project_name: Annotated[
        str | None,
        typer.Option("--project-name", help="Import one project name."),
    ] = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Report readiness without writing or migrating."),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Import one bounded batch into SQLite."),
    ] = False,
    batch_size: Annotated[
        int,
        typer.Option("--batch-size", help="Maximum attempts visited in one batch."),
    ] = 32,
    max_attempts: Annotated[
        int,
        typer.Option("--max-attempts", help="Maximum attempts imported by this invocation."),
    ] = 100,
    resume: Annotated[
        str | None,
        typer.Option("--resume", help="Continue one existing backfill job."),
    ] = None,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Import historical token facts or report materialization readiness."""

    def run() -> None:
        request = parse_usage_backfill_request(
            all_runs=all_runs,
            run_id=run_id,
            project_name=project_name,
            check=check,
            apply=apply,
            batch_size=batch_size,
            max_attempts=max_attempts,
            resume_job_id=resume,
        )
        result = run_usage_backfill(request)
        typer.echo(render_backfill_report(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("usage-recalculate")
def scheduler_usage_recalculate_command(
    all_runs: Annotated[
        bool,
        typer.Option("--all", help="Select every run in the existing ledger."),
    ] = False,
    check: Annotated[
        bool,
        typer.Option("--check", help="Evaluate a proposal without writing or migrating."),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Publish one approved historical proposal."),
    ] = False,
    expected_digest: Annotated[
        str | None,
        typer.Option("--expected-digest", help="Approved proposal or active publication digest."),
    ] = None,
    resume: Annotated[
        str | None,
        typer.Option("--resume", help="Continue one existing recalculation job."),
    ] = None,
    revert: Annotated[
        str | None,
        typer.Option("--revert", help="Withdraw the named active publication revision."),
    ] = None,
    batch_size: Annotated[
        int,
        typer.Option("--batch-size", help="Maximum attempts shown or written in one batch."),
    ] = 32,
    offset: Annotated[
        int,
        typer.Option("--offset", help="Detail page offset in canonical attempt order."),
    ] = 0,
    max_attempts: Annotated[
        int,
        typer.Option("--max-attempts", help="Maximum attempts visited while inventorying."),
    ] = 100000,
    include_codex_rollouts: Annotated[
        bool,
        typer.Option(
            "--include-codex-rollouts",
            help="Recover demonstrable Codex increments from ledger-bound session rollouts.",
        ),
    ] = False,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Preview, publish, resume, or revert historical token recalculation."""

    def run() -> None:
        request = parse_usage_recalculate_request(
            all_runs=all_runs,
            check=check,
            apply=apply,
            resume_job_id=resume,
            revert=revert,
            expected_digest=expected_digest,
            batch_size=batch_size,
            offset=offset,
            max_attempts=max_attempts,
            include_codex_rollouts=include_codex_rollouts,
        )
        result = run_usage_recalculate(request)
        typer.echo(render_recalculate_report(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("extend")
def scheduler_extend_command(
    run_id: Annotated[str, typer.Argument(help="Scheduler run ID in max_iterations_reached.")],
    max_review_iterations: Annotated[
        int,
        typer.Option(
            "--max-review-iterations",
            help="Absolute higher Codex review ceiling for the same run.",
        ),
    ],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Authorize a higher review ceiling and schedule the exhausted-review correction."""

    def run() -> None:
        result = scheduler_extend_review_budget(
            run_id,
            target_total=max_review_iterations,
        )
        typer.echo(render_review_budget_extend_output(result, output=output.value), nl=False)

    _handle(run)


@review_app.command("retry")
def scheduler_review_retry_command(
    run_id: Annotated[str, typer.Argument(help="Scheduler run ID or blocked source run ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Authorize a Codex review retry or create a blocked-run recovery successor."""

    def run() -> None:
        result = scheduler_review_retry(run_id)
        typer.echo(render_review_retry_output(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("cursor-retry")
def scheduler_cursor_retry_command(
    run_id: Annotated[
        str,
        typer.Argument(
            help=(
                "Run for a Cursor timeout retry, a read-only failure check, "
                "or an eligible standalone or sequence initial or correction recovery."
            )
        ),
    ],
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Inspect authenticated Cursor failure evidence without mutating the run.",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "Publish one same-chat successor for an eligible failed standalone "
                "or current sequence-leaf Cursor implementation or correction turn."
            ),
        ),
    ] = False,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Retry a Cursor timeout, check failure evidence, or force a same-chat recovery."""

    def run() -> None:
        if check and force:
            typer.echo("cursor-retry --check and --force are mutually exclusive", err=True)
            raise typer.Exit(code=2)
        if check:
            from ai_dev_loop.scheduler.application.cursor_recovery_check import (
                render_cursor_recovery_check_output,
                scheduler_cursor_recovery_check,
            )

            receipt = scheduler_cursor_recovery_check(run_id)
            typer.echo(render_cursor_recovery_check_output(receipt, output=output.value), nl=False)
            return
        if force:
            from ai_dev_loop.scheduler.application.cursor_initial_recovery import (
                render_cursor_initial_recovery_output,
                scheduler_cursor_initial_recovery_force,
            )

            recovery = scheduler_cursor_initial_recovery_force(run_id)
            typer.echo(
                render_cursor_initial_recovery_output(recovery, output=output.value),
                nl=False,
            )
            return

        from ai_dev_loop.scheduler.application.cursor_timeout_retry import scheduler_cursor_retry

        result = scheduler_cursor_retry(run_id)
        if output.value == "json":
            typer.echo(result.model_dump_json(indent=2))
        else:
            typer.echo(f"Cursor retry: {result.run_id}; ready at {result.available_at}")

    _handle(run)


@scheduler_app.command("implementer-retry")
def scheduler_implementer_retry_command(
    run_id: Annotated[
        str,
        typer.Argument(help="Scheduler run ID with an eligible implementer failure."),
    ],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "Create/replay a Codex successor for an authenticated generic failure "
                "in a standalone run or the current sequence leaf."
            ),
        ),
    ] = False,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Continue a timeout, or force eligible Codex failure recovery."""

    def run() -> None:
        from ai_dev_loop.scheduler.application.implementer_timeout_retry import (
            scheduler_implementer_retry,
        )

        result = scheduler_implementer_retry(run_id, force=force)
        if output.value == "json":
            typer.echo(result.model_dump_json(indent=2))
        else:
            if force and result.provider == "cursor" and result.available_at and not result.changed:
                typer.echo(
                    "Cursor SDK no-progress continuation pending: "
                    f"source={result.run_id} due_at={result.available_at} "
                    "publication=pending agent_execution_ready=no"
                )
            elif force:
                typer.echo(
                    f"{result.provider.title()} implementer recovery successor: {result.run_id}; "
                    f"changed={str(result.changed).lower()}"
                )
            else:
                typer.echo(
                    f"{result.provider.title()} implementer retry: {result.run_id}; "
                    f"ready at {result.available_at}"
                )

    _handle(run)


@scheduler_app.command("abort")
def scheduler_abort_command(
    run_id: Annotated[str, typer.Argument(help="Scheduler run ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Persist scheduler abort first, then stop only the exact owned attempt unit."""

    def run() -> None:
        result = scheduler_abort_run(run_id)
        typer.echo(render_scheduler_abort_output(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("timeline")
def scheduler_timeline_command(
    run_id: Annotated[str, typer.Argument(help="Scheduler run ID.")],
    limit: Annotated[int, typer.Option(help="Maximum attempts to return.")] = 50,
    order: Annotated[
        str,
        typer.Option(help="Attempt order: oldest or newest."),
    ] = "oldest",
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Show bounded scheduler Cursor/Codex attempt timing for one run."""

    def run() -> None:
        from ai_dev_loop.commands.scheduler import render_scheduler_timeline_output

        result = scheduler_timeline(run_id, limit=limit, order=order)
        typer.echo(render_scheduler_timeline_output(result, output=output.value), nl=False)

    _handle(run)


@scheduler_app.command("history")
def scheduler_history_command(
    run_id: Annotated[str, typer.Argument(help="Scheduler run ID.")],
    limit: Annotated[int, typer.Option(help="Maximum events to return.")] = 50,
    order: Annotated[
        str,
        typer.Option(help="Event order: oldest or newest."),
    ] = "oldest",
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Show bounded redacted scheduler event history for one run."""

    def run() -> None:
        result = scheduler_history(run_id, limit=limit, order=order)
        typer.echo(render_scheduler_history_output(result, output=output.value), nl=False)

    _handle(run)


@sequence_app.command("prepare")
def scheduler_sequence_prepare_command(
    manifest: Annotated[
        Path,
        typer.Option("--manifest", help="Versioned YAML sequence manifest path."),
    ],
    config_path: Annotated[
        Path | None,
        typer.Option("--config-path", help="Path to ai_dev_loop.yaml."),
    ] = None,
    project_name: Annotated[
        str | None,
        typer.Option("--project-name", help="Override project.name for all phases."),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Target repository root."),
    ] = None,
    controller_session_id: Annotated[
        str | None,
        typer.Option(
            "--controller-session-id",
            help="Optional controller Codex session ID provenance.",
        ),
    ] = None,
    codex_command: Annotated[
        str | None,
        typer.Option("--codex-command", help="Default codex.command override."),
    ] = None,
    review_skill: Annotated[
        str | None,
        typer.Option("--review-skill", help="Default codex.review_skill override."),
    ] = None,
    max_review_iterations: Annotated[
        int | None,
        typer.Option("--max-review-iterations", help="Default workflow.max_review_iterations."),
    ] = None,
    cursor_timeout_minutes: Annotated[
        int | None,
        typer.Option("--cursor-timeout-minutes", help="Default workflow.cursor_timeout_minutes."),
    ] = None,
    codex_timeout_minutes: Annotated[
        int | None,
        typer.Option("--codex-timeout-minutes", help="Default workflow.codex_timeout_minutes."),
    ] = None,
    resubmission_id: Annotated[
        str | None,
        typer.Option(
            "--resubmission-id",
            help=(
                "Explicit UUID for an intentional fresh sequence after a prior definition. "
                "Reuse the same value to replay that preparation idempotently."
            ),
        ),
    ] = None,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Freeze an immutable multi-phase sequence definition without Git or agent side effects."""

    def run() -> None:
        options = SequencePrepareOptions(
            manifest_path=manifest,
            config_path=config_path,
            project_name=project_name,
            repo_path=repo_path,
            controller_session_id=controller_session_id,
            codex_command=codex_command,
            review_skill=review_skill,
            max_review_iterations=max_review_iterations,
            cursor_timeout_minutes=cursor_timeout_minutes,
            codex_timeout_minutes=codex_timeout_minutes,
            resubmission_id=resubmission_id,
        )
        result = prepare_sequence(options)
        typer.echo(render_sequence_prepare_output(result, output=output.value), nl=False)

    _handle(run)


@sequence_app.command("status")
def scheduler_sequence_status_command(
    sequence_id: Annotated[str, typer.Argument(help="Prepared scheduler sequence ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Show read-only status for one prepared sequence by exact ID."""

    def run() -> None:
        result = scheduler_sequence_status(sequence_id)
        typer.echo(render_sequence_status_output(result, output=output.value), nl=False)

    _handle(run)


@sequence_app.command("set-short-name")
def scheduler_sequence_set_short_name_command(
    sequence_id: Annotated[str, typer.Argument(help="Exact scheduler sequence ID.")],
    short_name: Annotated[
        str,
        typer.Option("--short-name", help="Editable display name (max 35 characters)."),
    ],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Change only a sequence's scheduler-owned presentation metadata."""

    def run() -> None:
        result = set_sequence_short_name(sequence_id, short_name)
        typer.echo(_render_short_name_update(result, output=output), nl=False)

    _handle(run)


@sequence_app.command("usage")
def scheduler_sequence_usage_command(
    sequence_id: Annotated[str, typer.Argument(help="Exact scheduler sequence ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Show read-only token usage over authenticated sequence run lineage."""

    def run() -> None:
        result = scheduler_sequence_usage(sequence_id)
        typer.echo(render_usage_report(result, output=output.value), nl=False)

    _handle(run)


@run_app.command("set-short-name")
def scheduler_run_set_short_name_command(
    run_id: Annotated[str, typer.Argument(help="Exact scheduler run ID.")],
    short_name: Annotated[
        str,
        typer.Option("--short-name", help="Editable display name (max 35 characters)."),
    ],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Change only a run's scheduler-owned presentation metadata."""

    def run() -> None:
        result = set_run_short_name(run_id, short_name)
        typer.echo(_render_short_name_update(result, output=output), nl=False)

    _handle(run)


@sequence_app.command("start")
def scheduler_sequence_start_command(
    sequence_id: Annotated[str, typer.Argument(help="Prepared scheduler sequence ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Authorize a prepared sequence and materialize its first scheduler run."""

    def run() -> None:
        from ai_dev_loop.commands.scheduler import render_sequence_start_output
        from ai_dev_loop.scheduler.application.sequence_start import start_sequence

        result = start_sequence(sequence_id)
        typer.echo(render_sequence_start_output(result, output=output.value), nl=False)

    _handle(run)


@sequence_app.command("abort")
def scheduler_sequence_abort_command(
    sequence_id: Annotated[str, typer.Argument(help="Prepared or active scheduler sequence ID.")],
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Abort a prepared or active sequence without destructive Git behavior."""

    def run() -> None:
        from ai_dev_loop.commands.scheduler import render_sequence_abort_output
        from ai_dev_loop.scheduler.application.sequence_abort import scheduler_sequence_abort

        result = scheduler_sequence_abort(sequence_id)
        typer.echo(render_sequence_abort_output(result, output=output.value), nl=False)

    _handle(run)


def _cursor_store_paths() -> tuple[Path, Path]:
    database = default_engine_db_path()
    return database, database.parent


def _cursor_store_reader() -> tuple[SqliteSchedulerStore | None, Path]:
    """Open an existing ledger without creating, migrating, or changing permissions."""

    database, state_root = _cursor_store_paths()
    if database.is_symlink() or not database.is_file():
        return None, state_root
    return SqliteSchedulerStore.open_readonly(database), state_root


def _cursor_store_writer() -> tuple[SqliteSchedulerStore, Path]:
    database, state_root = _cursor_store_paths()
    return SqliteSchedulerStore(database), state_root


@cursor_store_app.command("policy")
def scheduler_cursor_store_policy_command(
    automatic: Annotated[
        str | None,
        typer.Option(
            "--automatic",
            help="Set automatic seven-day cleanup to enabled or disabled.",
        ),
    ] = None,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Show or update the explicit Cursor SDK retention policy."""

    def run() -> None:
        if automatic is None:
            store, _state_root = _cursor_store_reader()
            policy = None if store is None else load_cursor_sdk_retention_policy(store)
        elif automatic not in {"enabled", "disabled"}:
            raise ValidationError("--automatic must be enabled or disabled")
        else:
            store, _state_root = _cursor_store_writer()
            policy = set_cursor_sdk_retention_enabled(
                store,
                enabled=automatic == "enabled",
                now=utc_now(),
            )
        typer.echo(render_retention_policy(policy, output=output.value), nl=False)

    _handle(run)


@cursor_store_app.command("cleanup")
def scheduler_cursor_store_cleanup_command(
    conversation_key: Annotated[
        str | None,
        typer.Option("--conversation-key", help="Authenticated conversation key to inspect."),
    ] = None,
    owner_run_id: Annotated[
        str | None,
        typer.Option("--owner-run-id", help="Conversation owner run id to inspect."),
    ] = None,
    confirm: Annotated[
        str | None,
        typer.Option(
            "--confirm",
            help=f"Apply one deletion only with {CURSOR_STORE_CLEANUP_CONFIRMATION}.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview eligibility without deleting."),
    ] = False,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Preview or delete one app-owned Cursor SDK conversation root."""

    def run() -> None:
        now = utc_now()
        if dry_run or confirm is None:
            store, state_root = _cursor_store_reader()
            if store is None:
                preview = CleanupPreview(policy=None, conversations=())
            else:
                preview = preview_cursor_sdk_cleanup(
                    store,
                    state_root=state_root,
                    now=now,
                    conversation_key=conversation_key,
                    conversation_owner_run_id=owner_run_id,
                )
            typer.echo(render_cleanup_preview(preview, output=output.value), nl=False)
            return
        if confirm != CURSOR_STORE_CLEANUP_CONFIRMATION:
            raise ValidationError(f"confirmation must be {CURSOR_STORE_CLEANUP_CONFIRMATION}")
        if conversation_key is None and owner_run_id is None:
            raise ValidationError("apply requires --conversation-key or --owner-run-id")
        store, state_root = _cursor_store_writer()
        result = apply_cursor_sdk_cleanup(
            store,
            state_root=state_root,
            now=now,
            mode="manual",
            conversation_key=conversation_key,
            conversation_owner_run_id=owner_run_id,
        )
        typer.echo(render_cleanup_apply(result, output=output.value), nl=False)
        if result.action not in {"deleted", "already_deleted", "already_absent"}:
            raise typer.Exit(code=1)

    _handle(run)


@cutover_app.command("cleanup")
def scheduler_cutover_cleanup_command(
    confirmation_token: Annotated[
        str,
        typer.Option(
            "--confirm",
            help=f"Required confirmation token: {CUTOVER_CONFIRMATION_TOKEN}",
        ),
    ],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Validate targets and print paths without deleting."),
    ] = False,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Delete only the retired legacy XDG roots runs/ and pr-review-v2/."""

    def run() -> None:
        resolved_root, targets = cutover_target_paths()
        announcement_to_stderr = output.value == OutputFormat.json
        typer.echo(
            "Legacy cutover cleanup will affect only these exact paths:",
            err=announcement_to_stderr,
        )
        for path in targets:
            typer.echo(f"  {path}", err=announcement_to_stderr)
        typer.echo(
            f"Preserved scheduler authority remains under: {resolved_root}",
            err=announcement_to_stderr,
        )
        typer.echo(
            f"Legacy runs helper path (may be absent): {runs_dir()}",
            err=announcement_to_stderr,
        )
        result = run_cutover_cleanup(confirmation_token=confirmation_token, dry_run=dry_run)
        typer.echo(render_cutover_cleanup_output(result, output=output.value), nl=False)

    _handle(run)


@timer_app.command("validate")
def scheduler_timer_validate_command(
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Validate packaged scheduler timer/service templates without enabling systemd."""

    def run() -> None:
        from ai_dev_loop.scheduler.infrastructure.systemd_assets import validate_packaged_assets

        errors = validate_packaged_assets()
        typer.echo(render_timer_validate_output(errors, output=output.value), nl=False)
        if errors:
            raise typer.Exit(code=1)

    _handle(run)


@timer_app.command("install")
def scheduler_timer_install_command(
    enable: Annotated[
        bool,
        typer.Option("--enable", help="Enable and start the timer after install."),
    ] = False,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Install packaged scheduler timer units under the user systemd directory."""

    def run() -> None:
        result = install_scheduler_timer(enable=enable)
        typer.echo(render_timer_install_output(result, output=output.value), nl=False)

    _handle(run)


@timer_app.command("status")
def scheduler_timer_status_command(
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Report installed scheduler timer units and systemd state."""

    def run() -> None:
        result = scheduler_timer_status()
        typer.echo(render_timer_status_output(result, output=output.value), nl=False)

    _handle(run)


@timer_app.command("disable")
def scheduler_timer_disable_command(
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Disable and stop the scheduler timer without deleting installed unit files."""

    def run() -> None:
        result = disable_scheduler_timer()
        typer.echo(render_timer_disable_output(result, output=output.value), nl=False)

    _handle(run)


@controller_app.command("status")
def controller_status_command(
    repo_path: Annotated[
        Path,
        typer.Option("--repo-path", help="Target repository root."),
    ],
    run_id: Annotated[
        str | None,
        typer.Option("--run-id", help="Exact scheduler run ID."),
    ] = None,
    controller_session_id: Annotated[
        str | None,
        typer.Option(
            "--controller-session-id",
            help="Legacy optional controller session ID for discovery.",
        ),
    ] = None,
    include_terminal: Annotated[
        bool,
        typer.Option(
            "--include-terminal",
            help="Include terminal runs when matching by controller session.",
        ),
    ] = False,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Read-only status lookup for runs owned by a controller session."""

    def run() -> None:
        result = controller_status(
            controller_session_id=controller_session_id,
            repo_path=repo_path,
            run_id=run_id,
            include_terminal=include_terminal,
        )
        typer.echo(render_controller_status(result, output=output.value), nl=False)

    _handle(run)


@app.command("doctor")
def doctor_command(
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo", help="Validate target repository configuration."),
    ] = None,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Check local runtime, paths, and optional repository configuration."""

    def run() -> None:
        typer.echo(render_doctor(repo_path=repo_path, output=output.value), nl=False)

    _handle(run)


@config_app.command("validate")
def config_validate_command(
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo", help="Target repository root."),
    ] = None,
    config_path: Annotated[
        Path | None,
        typer.Option("--config-path", help="Explicit ai_dev_loop.yaml path."),
    ] = None,
    output: OutputOption = DEFAULT_OUTPUT,
) -> None:
    """Validate repository ai_dev_loop.yaml configuration."""

    def run() -> None:
        typer.echo(
            run_validate_config(repo_path=repo_path, config_path=config_path, output=output.value),
            nl=False,
        )

    _handle(run)


@integrations_app.command("install")
def integrations_install_command(
    output: OutputOption = DEFAULT_OUTPUT,
    target: TargetOption = DEFAULT_TARGET,
    windows_codex_home: WindowsCodexHomeOption = None,
    wsl_distro: WslDistroOption = None,
    wsl_hook_python: WslHookPythonOption = "python3",
    wsl_hook_script_path: WslHookScriptPathOption = None,
    install_session_bridge: Annotated[
        bool,
        typer.Option(
            "--install-session-bridge",
            help="Also install the desktop session rollout bridge.",
        ),
    ] = False,
) -> None:
    """Install global Codex skill and SessionStart hook."""

    def run() -> None:
        result = install_integrations(
            target=target,
            windows_codex_home=windows_codex_home,
            wsl_distro=wsl_distro,
            wsl_hook_python=wsl_hook_python,
            wsl_hook_script_path=wsl_hook_script_path,
            install_session_bridge=install_session_bridge,
        )
        typer.echo(render_install_output(result, output=output.value), nl=False)

    _handle(run)


@integrations_app.command("uninstall")
def integrations_uninstall_command(
    output: OutputOption = DEFAULT_OUTPUT,
    target: TargetOption = DEFAULT_TARGET,
    windows_codex_home: WindowsCodexHomeOption = None,
    wsl_distro: WslDistroOption = None,
    wsl_hook_python: WslHookPythonOption = "python3",
    wsl_hook_script_path: WslHookScriptPathOption = None,
) -> None:
    """Remove ai_dev_loop global integration assets."""

    def run() -> None:
        result = uninstall_integrations(
            target=target,
            windows_codex_home=windows_codex_home,
            wsl_distro=wsl_distro,
            wsl_hook_python=wsl_hook_python,
            wsl_hook_script_path=wsl_hook_script_path,
        )
        typer.echo(render_uninstall_output(result, output=output.value), nl=False)

    _handle(run)


@integrations_app.command("status")
def integrations_status_command(
    output: OutputOption = DEFAULT_OUTPUT,
    target: TargetOption = DEFAULT_TARGET,
    windows_codex_home: WindowsCodexHomeOption = None,
    wsl_distro: WslDistroOption = None,
    wsl_hook_python: WslHookPythonOption = "python3",
    wsl_hook_script_path: WslHookScriptPathOption = None,
) -> None:
    """Report global integration installation status."""

    def run() -> None:
        typer.echo(
            render_integrations_status(
                output=output.value,
                target=target,
                windows_codex_home=windows_codex_home,
                wsl_distro=wsl_distro,
                wsl_hook_python=wsl_hook_python,
                wsl_hook_script_path=wsl_hook_script_path,
            ),
            nl=False,
        )

    _handle(run)


@sessions_app.command("install")
def integrations_sessions_install_command(
    output: OutputOption = DEFAULT_OUTPUT,
    windows_codex_home: WindowsCodexHomeOption = None,
    wsl_codex_home: Annotated[
        Path | None,
        typer.Option("--wsl-codex-home", help="Override WSL Codex home."),
    ] = None,
) -> None:
    """Install the desktop session rollout bridge symlink."""

    def run() -> None:
        status = install_desktop_bridge(
            wsl_codex_home=wsl_codex_home,
            windows_codex_home=windows_codex_home,
        )
        typer.echo(render_bridge_status(output=output.value, status=status), nl=False)

    _handle(run)


@sessions_app.command("status")
def integrations_sessions_status_command(
    output: OutputOption = DEFAULT_OUTPUT,
    windows_codex_home: WindowsCodexHomeOption = None,
    wsl_codex_home: Annotated[
        Path | None,
        typer.Option("--wsl-codex-home", help="Override WSL Codex home."),
    ] = None,
) -> None:
    """Report desktop session bridge status."""

    def run() -> None:
        status = collect_bridge_status(
            wsl_codex_home=wsl_codex_home,
            windows_codex_home=windows_codex_home,
        )
        typer.echo(render_bridge_status(output=output.value, status=status), nl=False)

    _handle(run)


@sessions_app.command("list")
def integrations_sessions_list_command(
    output: OutputOption = DEFAULT_OUTPUT,
    windows_codex_home: WindowsCodexHomeOption = None,
    wsl_codex_home: Annotated[
        Path | None,
        typer.Option("--wsl-codex-home", help="Override WSL Codex home."),
    ] = None,
    desktop_sessions_dir: Annotated[
        Path | None,
        typer.Option(
            "--desktop-sessions-dir",
            help="Override desktop sessions directory for listing.",
        ),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", help="Maximum sessions to list.")] = 20,
) -> None:
    """List recent desktop rollout session IDs."""

    def run() -> None:
        entries = list_desktop_sessions(
            wsl_codex_home=wsl_codex_home,
            windows_codex_home=windows_codex_home,
            desktop_sessions_dir=desktop_sessions_dir,
            limit=limit,
        )
        typer.echo(render_session_list(entries, output=output.value), nl=False)

    _handle(run)


@sessions_app.command("remove")
def integrations_sessions_remove_command(
    output: OutputOption = DEFAULT_OUTPUT,
    wsl_codex_home: Annotated[
        Path | None,
        typer.Option("--wsl-codex-home", help="Override WSL Codex home."),
    ] = None,
) -> None:
    """Remove the desktop session rollout bridge symlink."""

    def run() -> None:
        status = remove_desktop_bridge(wsl_codex_home=wsl_codex_home)
        typer.echo(render_bridge_status(output=output.value, status=status), nl=False)

    _handle(run)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
