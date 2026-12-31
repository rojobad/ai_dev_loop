# Ejecutar runs con el scheduler

Phase 17.7 retiro los comandos legacy (`prepare`, `start`, `resume`, `recover`, `launch`, `extend`, `abort` de nivel superior, `pr-review`, etc.). El flujo soportado es exclusivamente el scheduler central.

## Comandos principales

```bash
ai_dev_loop scheduler submit [OPTIONS]
ai_dev_loop scheduler start <run-id>
ai_dev_loop scheduler tick
ai_dev_loop scheduler status <run-id>
ai_dev_loop scheduler list
ai_dev_loop scheduler history <run-id>
ai_dev_loop scheduler timeline <run-id>
ai_dev_loop scheduler abort <run-id>
ai_dev_loop scheduler cursor-retry <run-id> [--check | --force]
ai_dev_loop controller status --repo-path /path/al/repo --run-id <run-id>
```

## `scheduler submit`

Congela un run `queued` en el ledger central (`engine.sqlite3`) y artefactos protegidos bajo `$XDG_STATE_HOME/ai_dev_loop/artifacts/`. No crea `state.json` legacy, no lanza agentes y no muta el repositorio objetivo.

```bash
ai_dev_loop scheduler submit \
  --short-name "Mi plan" \
  --repo-path /path/al/repo \
  --plan-path docs/plans/mi-plan.md \
  --prompt-source-path docs/plans/prompt_mi-plan.txt \
  --codex-review-model "<review-model>" \
  --codex-review-reasoning-effort high \
  --output json < docs/plans/prompt_mi-plan.txt
```

Requisitos:

- lee el prompt exacto desde stdin;
- `--short-name`, `--codex-review-model` y
  `--codex-review-reasoning-effort` son obligatorios;
- `--controller-session-id` es opcional (proveniencia A para lookup/control);
- no admite `--codex-session-id` (reviewer B se crea en el primer review);
- congela inputs inmutables; la admision del worktree ocurre en el primer tick.
- siempre resuelve los comandos Codex seleccionados. Un implementer Codex con
  config v1 no resuelve ni requiere Cursor. Un provider efectivo Cursor con
  config v1 falla antes de publicar el run y debe migrar a config v2.

Config v2 usa el SDK local de Cursor instalado en el entorno del worker. Con implementer Cursor,
submit congela la selección completa y SQLite/layout en contexto v9; package,
credencial, initializer, bridge, auth y catálogo se verifican dentro del intento
aislado, no durante submit. Un
implementer Codex explícito sigue admitiéndose sin ningún runtime Cursor y mantiene
settings e identidad independientes del reviewer B. Las secuencias SDK requieren
manifest v4; una preparación nueva congela definición/entrada v4 y materializa
contexto v10. Las preparaciones históricas no cambian. El launcher SQLite abre el
store nativo con el root privado del owner mediante un initializer empaquetado
antes del entrypoint original; no usa el store por defecto ni un fallback.
Un manifest v3 nuevo sigue válido si todas sus hojas son Codex; si una definición
histórica contiene Cursor CLI, el precheck de secuencia la rechaza completa antes
de start, materialización o checkpoint. Replay y consultas no reescriben hashes.
La recuperación SDK conserva owner/key/agent y settings congelados. Antes de un
retry, el scheduler prueba la terminación del intento, reconcilia el run nativo
exacto y persiste el resultado. Una identidad de creación no comprobable o un
envío con cero/varios candidatos conserva la reserva y solo ofrece inspección o
abort; nunca causa un reenvío especulativo.

Para flujos controller A, añade `--controller-session-id "<exact-controller-session-id>"`
al submit. Los reenvios idempotentes sin A reutilizan runs historicos con la misma
identidad congelada.

## `scheduler start`

Autoriza un run `queued` para que el scheduler pueda ejecutar ticks:

```bash
ai_dev_loop scheduler start <run-id>
```

Un run queued histórico con Cursor CLI efectivo se rechaza sin cambiar su estado,
reserva ni artefactos. Los contextos históricos Codex-only conservan start y
recovery aunque su campo Cursor inerte siga en el payload.

## `scheduler tick`

Ejecuta un paso acotado del scheduler: preflight, Cursor, staging, review o correccion segun el checkpoint actual. Durante desarrollo puedes invocarlo manualmente; en produccion puede hacerlo un timer systemd empaquetado (habilitacion explicita y separada).

```bash
ai_dev_loop scheduler tick
```

## Observabilidad y control

```bash
ai_dev_loop scheduler status <run-id>
ai_dev_loop scheduler list
ai_dev_loop scheduler history <run-id>
ai_dev_loop scheduler timeline <run-id>
ai_dev_loop controller status \
  --repo-path /path/al/repo \
  --run-id <run-id>
```

`controller status` tambien admite descubrimiento legacy por `--controller-session-id`
cuando el run registro proveniencia A en submit.

## `scheduler abort`

Cancela un run activo de forma no destructiva: preserva artefactos, prompts, patches y cambios staged del repositorio.

```bash
ai_dev_loop scheduler abort <run-id>
```

El run abortado queda terminal e inmutable. Repetir el mismo `scheduler submit`
sin `--resubmission-id` reutiliza ese run y devuelve su estado real (`aborted`)
sin accion de `start`. No crea un run nuevo ni recupera la reserva liberada.

## Reenvio fresco tras un run terminal

Para iniciar trabajo nuevo con los mismos inputs congelados tras un abort (u otro
estado terminal), el operador elige un UUID explicito y lo conserva solo el
tiempo necesario para repetir un submit incierto sin duplicar filas:

```bash
RESUBMISSION_ID="$(uuidgen)"

ai_dev_loop scheduler submit \
  --short-name "Reenvío de mi plan" \
  --repo-path /path/al/repo \
  --plan-path docs/plans/mi-plan.md \
  --prompt-source-path docs/plans/prompt_mi-plan.txt \
  --codex-review-model "<review-model>" \
  --codex-review-reasoning-effort high \
  --resubmission-id "$RESUBMISSION_ID" \
  --output json < docs/plans/prompt_mi-plan.txt
```

Reglas:

- `--resubmission-id` es opcional y solo para un envio intencionalmente distinto;
- reutiliza el mismo UUID para replay idempotente de ese envio fresco;
- el identificador no se persiste ni aparece en status, history, logs o JSON;
- mientras otro run no terminal retenga la reserva del worktree, un segundo
  `--resubmission-id` distinto falla con conflicto activo.

Tras un envio fresco `queued`, autoriza con `scheduler start` como de costumbre.

## Timer systemd (habilitacion explicita)

Instalar, validar o deshabilitar el timer no ocurre automaticamente con `submit` o `tick`:

```bash
ai_dev_loop scheduler timer validate
ai_dev_loop scheduler timer install          # escribe unidades; no habilita
ai_dev_loop scheduler timer install --enable # habilitacion explicita
ai_dev_loop scheduler timer status
ai_dev_loop scheduler timer disable
```

Solo habilita el timer en produccion tras aceptacion manual independiente. Para
los requisitos de WSL/systemd, `linger`, persistencia tras reiniciar la
distribucion, observabilidad, actualizaciones y desinstalacion, sigue
[Timer del scheduler en WSL](timer-systemd-wsl.md).

Para cambiar una instalación estable desde Cursor CLI histórico a SDK, no
hot-instales este checkout. Sigue el [procedimiento de cutover Cursor
SDK](cutover-cursor-sdk.md) después de la aceptación completa y con autorización
operativa separada.

La unidad de servicio fija un `PATH` acotado con `%h/.local/bin` para localizar el
CLI instalado con `uv tool` desde un entorno systemd minimo, sin shell ni perfiles
interactivos. `scheduler status` y `scheduler list` muestran un prefijo redactado
del reviewer B una vez autenticado y enlazado; antes del binding el prefijo es
`null` y eso es esperado en runs fresh-B.

## Cutover de estado legacy (destructivo)

Elimina unicamente `$XDG_STATE_HOME/ai_dev_loop/runs/` y `pr-review-v2/` tras confirmacion explicita. No toca `engine.sqlite3`, `artifacts/` ni otros datos del scheduler.

```bash
ai_dev_loop scheduler cutover cleanup --dry-run --confirm delete-legacy-state
ai_dev_loop scheduler cutover cleanup --confirm delete-legacy-state
```

Requiere aceptacion humana independiente antes de ejecutarlo contra un state root real.

## Runs historicos

Los runs legacy bajo `runs/` y los motores `pr-review-v2` ya no tienen comandos de ejecucion. La accion segura es un `scheduler submit` fresco con modelo y reasoning de review explicitos. Consulta [Desinstalacion y limpieza](desinstalacion-limpieza.md) para retirar estado legacy de forma controlada.
