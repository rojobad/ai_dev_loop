# ai_dev_loop

Deterministic local orchestrator for Codex/Cursor development loops.

The main product documentation lives under `docs/` and is currently written in
Spanish. It is built with MkDocs:

```bash
uv sync --all-extras
uv run mkdocs build --strict
uv run mkdocs serve -o
```

The dev server speaks plain HTTP only. Open `http://127.0.0.1:8000/` (not `https://localhost:8000`).
Browsers such as Opera GX may upgrade bare `localhost:8000` to HTTPS and show `ERR_SSL_PROTOCOL_ERROR`.
Use `-o` to open the correct URL automatically, or type the `http://127.0.0.1:8000/` address explicitly.

Entry points:

- `docs/index.md`
- `mkdocs.yml`

## Quick Install

Development:

```bash
uv sync --all-extras
uv run ai_dev_loop --help
```

Dashboard frontend development uses Node.js 24 LTS for build and test only. The
Python runtime serves the committed output under
`src/ai_dev_loop/dashboard/web_dist` and does not require Node:

```bash
cd dashboard-web
npm ci
npm run typecheck
npm test -- --run
npm run build
```

The dependency versions are frozen in `dashboard-web/package-lock.json`; the
production build is same-origin and contains no CDN assets.

An installed wheel serves those assets without Node or a source checkout:

```bash
ai_dev_loop dashboard serve --port 8765
```

Open `http://127.0.0.1:8765/`. The read-only server binds loopback only; see the
[local dashboard runbook](docs/operacion/dashboard-local.md).

User-level tool install:

```bash
uv tool install '.[cursor-sdk]'
ai_dev_loop --help
```

Install an accepted wheel in WSL after validation and separate operator approval:

```bash
uv tool install --force \
  'ai-dev-loop[cursor-sdk] @ file:///absolute/path/dist/ai_dev_loop-0.1.0-py3-none-any.whl'
which ai_dev_loop
ai_dev_loop --version
```

## Basic Workflow

1. Install the matching Codex integration:
   - `wsl-cli` when Codex runs inside WSL.
   - `codex-desktop-wsl` when Codex Desktop runs on Windows and agents run in WSL.
2. Configure `ai_dev_loop.yaml` in the target repository.
3. From controller session A, submit a frozen run:

```bash
ai_dev_loop scheduler submit \
  --short-name "My change" \
  --repo-path /path/to/repo \
  --plan-path docs/plans/my-plan.md \
  --prompt-source-path docs/plans/prompt_my-plan.txt \
  --controller-session-id "<exact-controller-session-id>" \
  --codex-review-model "<model>" \
  --codex-review-reasoning-effort "<effort>" \
  --output json < /path/to/repo/docs/plans/prompt_my-plan.txt
```

4. Authorize the run:

```bash
ai_dev_loop scheduler start <run-id>
```

5. Run `ai_dev_loop scheduler tick` manually during development, or follow the
   [WSL scheduler-timer runbook](docs/operacion/timer-systemd-wsl.md) to install,
   enable, verify, and persist the packaged user-systemd timer.
6. Observe progress with `ai_dev_loop controller status`, `scheduler status`,
   `scheduler list`, and `scheduler history`.
7. Stop safely with `ai_dev_loop scheduler abort <run-id>` when needed.

Reviewer B is created once at the first review boundary and resumed exactly on
later corrections. Never use `--last` or pass a pre-existing reviewer session ID
at submit time.

## Docker tests for reviewer B on Beelink

CryptoSentinel uses a host-local Codex profile so reviewer B can run Docker
Compose tests on the first review and after a correction. The reviewer selects
tests from the staged changes and the project's instructions. The global Codex
configuration, implementer and Services-Core keep their existing settings.

**Use only on a trusted host and repository.** The scheduler still passes
`--sandbox workspace-write`, but this profile enables general network access.
The scheduler user already has access to the Docker socket. On Beelink, access
to the [Docker daemon grants root-level privileges](https://docs.docker.com/engine/install/linux-postinstall/).
The reviewer must leave the worktree and index unchanged.

1. Save the following profile as `~/.codex/ai-dev-loop-reviewer.config.toml`
   with mode `0600`.

   ```toml
   sandbox_mode = "workspace-write"

   [sandbox_workspace_write]
   network_access = true
   ```

2. Save this wrapper as `~/.local/bin/ai-dev-loop-reviewer` with mode `0700`.
   Point `codex` at the real CLI. Both review commands use the same output
   schema, so the wrapper inserts the profile before any `resume` subcommand
   and preserves the scheduler's exact session ID. Other calls pass through.

   ```sh
   #!/bin/sh
   set -eu
   codex="$HOME/.local/bin/codex"
   if [ "${1-}" = exec ]; then
       prev=
       for arg do
           if [ "$prev" = --output-schema ] && [ "${arg##*/}" = codex-review-result-v1.json ]; then
               shift
               exec "$codex" exec --profile ai-dev-loop-reviewer "$@"
           fi
           prev=$arg
       done
   fi
   exec "$codex" "$@"
   ```

3. Set `codex.command` to the wrapper's absolute path in the local Beelink
   template `~/.config/domotic-dev/ai-dev-loop-crypto-sentinel.yaml` and its
   worktree copy `.beelink/ai_dev_loop.yaml`. Keep the versioned YAML portable.
   To roll back, restore `codex.command` to `codex` in both local files. The
   [scheduler freezes the executable at submission](docs/referencia/configuracion.md#codex).
   Keep the wrapper and profile available until runs that reference them finish.

**Verified on Beelink with Codex CLI 0.179.0.** In a disposable repository,
the first review ran pytest in Docker and caught a seeded failure (one failed,
one passed). After Cursor corrected it, the same reviewer session resumed and
both tests passed. The staged diff stayed unchanged during each review.

### TODO for future phases

- [ ] Add an optional reviewer profile to the scheduler so operators can retire
      the wrapper. Freeze it at submission and apply it only to reviewer B.
- [ ] Cover initial review, exact-session resume and retries in regression
      tests. Verify that implementer commands and capacity probes stay unchanged.
- [ ] Automate the two-round Docker check as an opt-in integration test.
      Distinguish socket access failures (`blocked_environment`) from failing
      assertions (`failed`) and verify that each review preserves the staged diff.

## Validation Commands

```bash
uv run python -m ruff format --check .
uv run python -m ruff check .
uv run python -m mypy src
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run python -m pytest -q
uv run python -m build
uv run mkdocs build --strict
```

## License

MIT
