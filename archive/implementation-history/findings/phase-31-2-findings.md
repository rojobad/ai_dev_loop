# 31.2 · Consumo de fallos

23/12/2026 · Base `42768ef` en `codex/phase-31-1-astra-approved`.
[Plan de la fase](../plans/phase-31-2-failed-usage.md) y
[contrato común](../plans/phase-31-token-accounting.md).

## Prerrequisitos y autoridad

Se comprobó la base aceptada de [31.1](phase-31-1-findings.md), que contiene
`61223f8` y registra la aprobación del operador para las decisiones 1–3.
Sin OpenQuestions adicionales. Se contrastaron D-01–04 con los dos runners,
la captura SDK, la ingesta 30.1, las revisiones y las consultas antes del
cambio. La prueba de partida pasó 80 casos. Se mantienen esquema 23, API
1.13, `codex-delta-v1` y `provider-usage-v1`. Las extensiones opcionales
ausentes se omiten al serializar límites y registros antiguos.

Se revisaron `AGENTS.md`, las diez reglas compartidas de `.cursor/rules/`,
las skills `create-cursor-plan`, `ai-dev-loop-docs-acceptance-governance` y el
contrato de revisión independiente `review-staged-ai-dev-loop-execution`,
las referencias de CLI y Dashboard, estado, artefactos y respaldo.
Se trazaron `attempt_service.py`, `tick.py`, `abort.py`,
`cursor_sdk_reconciliation.py`, `cursor_sdk_no_progress.py` y las
recuperaciones de ambos roles en `src/ai_dev_loop/scheduler/application/`.
La decisión estadística conserva la política operativa y los límites Git.

## Evidencia por ID

Las rutas de código se expresan desde `src/ai_dev_loop/`. Las pruebas nuevas
están en `tests/unit/scheduler/test_phase31_2_evidence.py` y
`tests/integration/test_phase31_2_failures.py`.

| ID | Rutas | Comprobación |
| --- | --- | --- |
| F-01 | `scheduler/application/attempt_service.py`, `scheduler/application/codex_rollout.py`, `scheduler/codex_attempt_runner.py`, `scheduler/codex_implementer_attempt_runner.py`, `scheduler/application/token_usage_capture.py`, `scheduler/infrastructure/codex_usage.py` | `test_f01_f02_failure_and_successor` usa una CLI falsa, fallo de filtro y sucesor efectivo. Tres invocaciones y el mismo implementer. `test_f01_reviewer_quota` mantiene la espera y atribuye 33 al reviewer. `test_f01_f02_unverified` rechaza sesión, hilo, modelo o turno ajenos, tareas solapadas, horario incorrecto, truncamiento, prefijo sustituido, enlace externo, duplicado, JSON roto, cambio durante lectura y presupuesto vencido. |
| F-02 | `scheduler/application/codex_usage.py`, `scheduler/domain/codex_usage.py`, `schemas/scheduler-codex-usage-boundary-v1.json`, `scheduler/application/token_usage_query.py`, `scheduler/application/usage_backfill.py` | Acumulados 100, 140 y 210 → aportes 100, 40 y 70 en SQLite. La CLI devuelve 70 directo y 210 en linaje sin la fuente local. `test_f01_f02_extension_quota_repeat_and_zero`, `test_f02_stale_quota_snapshot_is_not_zero` y `test_f02_missing_task_boundary_only_uses_in_task_increments` verifican cero, repetición, señuelos, cierre ausente y 15 parciales tras un hueco. `test_f02_disagreement_retains_stdout_without_publishing_total` conserva los 100 originales y excluye la cifra discordante. |
| F-03 | `scheduler/cursor_attempt_runner.py`, `scheduler/application/cursor_usage.py`, `scheduler/application/cursor_sdk_journal.py`, `scheduler/application/token_usage_capture.py`, `scheduler/domain/cursor_usage.py`, `scheduler/domain/cursor_sdk_recovery.py`, `scheduler/domain/token_usage.py`, `schemas/scheduler-cursor-usage-checkpoint-v1.json`, `schemas/scheduler-cursor-sdk-reconciliation-record-v1.json` | `test_f03_checkpoint_schema` y los contratos 25.3 validan esquemas. `test_f03_f04_sdk_replay` verifica 12 + 8 con acumulado 20 y la promoción de 12 parciales a 20. Se conserva el prefijo, se selecciona un solo importe y hay un envío. `test_f03_no_counter` comprueba `resource_exhausted` y cancelación con actividad sin cifra como `unknown`, y preflight sin envío como `not_applicable`. |
| F-04 | `scheduler/application/attempt_service.py`, `scheduler/application/usage_ingestion.py`, `scheduler/application/cursor_usage.py`, `scheduler/application/codex_usage.py` y los runners indicados | `test_f04_stopped_worker_restart` comprueba dos timeouts, aborto o desaparición sin resultado. Se conservan 120 y 20 con dos lanzamientos y el estado operativo correspondiente. `test_f04_killed_sdk_stream` mata al worker en una barrera durante el stream o tras publicar el terminal. Tras reiniciar y repetir ticks, SQLite y CLI conservan 12 parciales, un envío, tres workers y bloqueo por fallo. `test_f03_f04_sdk_replay` interrumpe también la conciliación publicada y fuerza una escritura fallida de `update_fact`. Se recupera la deuda sin repetir el envío. |
| DUX-06/09 | `scheduler/application/token_usage_query.py`, `dashboard/adapters/token_usage_read.py`, `integration_api/dashboard_service.py`, `docs/referencia/dashboard.md` | Las pruebas D-04 de `tests/integration/test_phase31_1_usage.py` cubren CLI, integración y HTTP en memoria. Las lecturas modernas usan SQLite. Sin cambios visuales, de cohortes, límites, filtros ni formato IANA. |

`docs/referencia/cli.md` y `docs/operacion/estado-artefactos.md` describen
cobertura, límites de lectura y procedencia. El adaptador de Codex solo
considera la sesión exacta y una tarea inequívoca. Un bootstrap sin identidad
autenticada, un formato sin prueba o un envío sin contador pueden quedar
desconocidos. Un cierre de tarea por sí solo no acredita éxito ni cero.
La consulta pública conserva la diferencia entre desconocido y cero medido.

## Aislamiento y comandos

Desde la raíz, con caché local de dependencias, HOME y XDG temporales,
SQLite y repositorios de prueba. El entorno Bash equivale al siguiente.

```bash
d=$(mktemp -d)
cp -a ~/.cache/uv "$d/uv"
export HOME="$d"
export UV_CACHE_DIR=$HOME/uv XDG_CONFIG_HOME=$HOME/config XDG_STATE_HOME=$HOME/state XDG_DATA_HOME=$HOME/data XDG_CACHE_HOME=$HOME/cache UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT=$HOME/venv PYTHONPATH=$PWD/src TMPDIR=/tmp TMP=/tmp TEMP=/tmp
unset CODEX_HOME CURSOR_API_KEY OPENAI_API_KEY
uv sync --locked --extra dev --no-install-project
export UV_NO_SYNC=1
printf '%s\n' "$PWD/src" > "$UV_PROJECT_ENVIRONMENT/lib/python3.11/site-packages/test-source.pth"
uv run python -m ai_dev_loop.cli scheduler usage --help
```

El archivo de ruta se añadió solo al entorno efímero para que los procesos
de secuencias que sustituyen `PYTHONPATH` encuentren el checkout. Se usaron
procesos y SDK falsos, sin instalar el proyecto.

### Contratos del plan

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

1. Contratos 31.2 y regresión 31.1 aprobados en las pruebas locales. Pasaron
   71 casos en 219,73 s. La tanda anterior tenía 69 casos y pasó en 189,81 s.
2. Pasaron las 135 regresiones en 495,02 s. Se repitieron por separado las
   rutas de ingesta, almacenamiento, capacidad y recuperación afectadas por
   los últimos ajustes.
3. MkDocs en modo estricto terminó con código 0.

### Regresiones y verificaciones adicionales

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py
uv run --extra dev pytest -q tests/integration/test_phase25_3_sdk_recovery.py -k 'killed or failed_worker or abort_reconciliation or abort_active_sdk_send'
uv run --extra dev pytest -q tests/unit/scheduler/test_phase27_2_implementer_capacity.py tests/integration/test_phase25_3_sdk_recovery.py -k 'implementer_capacity or killed or failed_worker or abort_reconciliation or abort_active_sdk_send'
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase25_4_token_usage.py
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py tests/unit/integration_api/test_phase25_4_historical_usage.py
uv run python -m ruff check src tests
uv run python -m ruff format --check src tests
uv run python -m mypy src
git diff --check
git diff --cached --check
```

| Orden | Resultado |
| --- | --- |
| 1 | 74 correctas en 55,82 s. |
| 2 | 5 correctas, 12 descartadas por filtro en 21,40 s. |
| 3 | 41 correctas, 12 descartadas por filtro en 113,62 s. |
| 4 | 73 correctas en 193,52 s. |
| 5 | Pasaron los 14 casos en 51,00 s, con las últimas aserciones sobre agente, journal, publisher, digest y aborto tras incertidumbre. |
| 6 | 4 correctas en 52,82 s. Incluye pérdida de fuentes, restauración de una SQLite sintética sin raíces externas y compatibilidad de API. |
| 7–11 | Ruff sin errores en `src tests`, 449 archivos con formato correcto, mypy sin errores en 235 archivos y ambos controles de diferencias limpios. |

Las tandas se solapan. Los recuentos indican el resultado de cada comando.

### Pruebas intermedias y correcciones

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py tests/integration/test_phase30_1_usage_ingestion.py --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase25_4_token_usage.py -k 'f05 or f08 or real_cursor_sdk' --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'killed or no_counter' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'sdk' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k killed --tb=short
uv run --extra dev pytest -q -x tests/integration/test_phase25_8_sdk_no_progress.py --tb=short
uv run python -m ruff check .
uv run python -m ruff format --check .
```

- Base de 80 correctas y primera regresión Codex de 57 correctas.
- En 25.4 hubo 9 correctas, 3 fallidas y 21 omitidas por filtro. Las tres
  aserciones F-05 de `tests/integration/test_phase25_4_token_usage.py`
  esperaban cobertura parcial incluso tras confirmar el acumulado final.
  Ahora verifican la promoción a completa y mantienen las comprobaciones
  de interrupción, importe único y artefacto inicial.
- En las pruebas nuevas hubo 16 correctas y 8 fallidas por permisos de las
  carpetas sintéticas y orden de inicialización del rol falso. Tras corregir
  los fixtures pasaron 24. Las selecciones posteriores pasaron 4, 4 y 2.
- La primera tanda de regresión se interrumpió. En la siguiente pasaron
  127 y fallaron 8 por la ruta de importación en los subprocesos falsos de
  25.8. El diagnóstico con `-x` dio 5 correctas y 1 fallo. Tras añadir la
  ruta temporal pasaron las 43 de 25.8.
- Los dos chequeos Ruff sobre `.` detectaron incidencias previas en
  `dashboard-web/e2e/fixture_server.py` (I001) y
  `dashboard-web/e2e/token_fixture.py` (formato). Ambos archivos permanecen
  intactos y fuera de 31.2.

## Corrección de revisión R-01 a R-09

Se confirmaron los nueve defectos con datos artificiales. Se mantuvieron los
prerrequisitos y las decisiones del contrato común. Sin nuevas OpenQuestions.
Las rutas de producción de la tabla parten de `src/ai_dev_loop/scheduler/`.
Las pruebas sin ruta usan los dos archivos de 31.2 indicados arriba.

| ID | Producción | Regresión y resultado |
| --- | --- | --- |
| R-01 | `application/codex_rollout.py`, `application/codex_usage.py` | `test_r01_global_update_is_not_target_usage` y `test_r01_no_proof_after_global_update`. En bootstrap y resume, el salto global a 130 queda fuera. A 140 solo se acreditan los 10 parciales corroborados. Sin incremento comprobado queda `codex_rollout_global_gap`. |
| R-02 | `application/attempt_service.py`, `application/codex_rollout.py`, `application/codex_usage.py`, `application/usage_ingestion.py`, `domain/codex_usage.py`, `../schemas/scheduler-codex-usage-stopped-v1.json` | `test_r02_cutoff_schema` y `test_f04_stopped_worker_restart` (late y frozen). Se fija el corte al observar la terminación. La obligación guarda ruta y SHA-256 de la captura protegida vinculada al lanzamiento. Tras `insert_fact`, reinicio y ticks, una tarea añadida incluso con hora retroactiva deja 120 con segundo aporte desconocido o conserva 120 + 20. Dos lanzamientos. |
| R-03 | `application/usage_backfill.py` | `test_f04_stopped_worker_restart` (abort y lost). Se retiene la selección validada. Tras borrar el rollout artificial, check, apply por lotes, reanudación y repetición conservan todas las filas de límites y 140 tokens sin conflicto. |
| R-04 | `application/attempt_service.py`, `application/usage_backfill.py` | El caso stale del mismo test retiene la reserva sin liquidar durante la observación ajena, incluso con backfill. Tras acreditar propiedad y ausencia hay 20 adicionales, un evento de incertidumbre y dos lanzamientos. |
| R-05 | `application/usage_backfill.py` | Ambas variantes de `test_f04_killed_sdk_stream` conservan el journal y el publicador, 12 parciales y un envío tras backfill. Las regresiones de 30.2 conservan la detección de conflictos reales. |
| R-06 | `application/cursor_usage.py`, `application/usage_ingestion.py`, `application/usage_backfill.py` | `tests/integration/test_phase25_6_sdk_busy.py`, `test_resolved_pre_send_interruption_sends_one_initial_prompt` y `test_abort_after_pre_send_interruption_sends_nothing`. El journal v2 y la conciliación acreditan el no envío. SQLite y la consulta pública muestran `not_applicable` para la fuente y una o cero inferencias Cursor respectivamente, también tras repetir apply. |
| R-07 | `cursor_attempt_runner.py`, `application/cursor_usage.py`, `application/usage_backfill.py` | `test_r07_replay_interrupted_after_usage` mantiene el bloqueo por fallo del replay o deadline y 12 parciales autenticados. La lectura posterior del flujo de aborto acredita 20 en total. Un solo envío. |
| R-08 | `application/usage_backfill.py` | `test_f02_disagreement_retains_stdout_without_publishing_total` conserva 100 frente al rollout de 140. La consulta no publica total y backfill informa cero conocidos, dos desconocidos y `codex_rollout_conflict`. Se mantiene separada la materialización. |
| R-09 | `application/usage_ingestion.py`, `application/usage_backfill.py`, `domain/token_usage.py`, `infrastructure/sqlite_store.py` | `test_f03_f04_sdk_replay` comprueba 12 → 20 y 20 → 20, con y sin enriquecimiento opcional, fallo de escritura, replay y copia de SQLite sin artefactos. `tests/integration/test_phase25_4_token_usage.py::test_f05_deadline_usage_stays_bound_and_counted_once_after_reconciliation` verifica 110 → 110, los digests y el publicador. En `tests/integration/test_phase30_1_usage_ingestion.py` se comprueban ambas observaciones y una única contribución efectiva con origen de conciliación. |

### Comandos de la corrección

Se reutilizó el entorno efímero descrito arriba con HOME y XDG separados de
los datos del operador. Los comandos se listan por tanda y los resultados
se solapan. Las selecciones A, B e I se ejecutaron tras las últimas
correcciones de R-04 y R-09.

```bash
# A
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_6_sdk_busy.py
# D
uv run --extra dev pytest -q tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# E
uv run --extra dev pytest -q tests/integration/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py -k 'abort or killed or failed_worker or timeout or recovery'
# F
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# G
uv run --extra dev pytest -q tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase31_2_failures.py -k 'deadline_usage_stays or killed_sdk_stream or stopped_worker_restart' --tb=short
# H
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'stale or equal_optional' --tb=short
# I
uv run --extra dev pytest -q tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_8_sdk_no_progress.py -k 'deadline or replay or reconciliation or pre_send_interruption or f07'
```

| Tanda | Resultado |
| --- | --- |
| A | 84 correctas en 202,73 s. |
| B | 29 correctas en 131,91 s. |
| C | 50 correctas en 235,90 s. |
| D | 79 correctas en 363,70 s. |
| E | 55 correctas en 154,03 s. |
| F | 56 correctas en 5,13 s. |
| G | 9 correctas y 44 excluidas por filtro. |
| H | 2 correctas y 19 excluidas por filtro. |
| I | 16 correctas y 77 excluidas por filtro. |

### Reproducciones y resultados intermedios de la corrección

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_6_sdk_busy.py -k 'r01 or stopped_worker or killed_sdk or disagreement or pre_send_interruption or equal' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k r07 --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py -k 'r01 or stopped_worker or disagreement' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py -k 'deadline or no_progress or reconciliation_write_failure' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_2_usage_backfill.py --tb=short
```

- Antes de corregir, la primera selección dio 13 fallos y un caso correcto.
  R-07 se reprodujo aparte en dos variantes sin aporte. Tras ajustar la
  lectura del SDK artificial, la captura y los diagnósticos de backfill,
  pasaron ambas. La tanda A intermedia con 77 correctas y dos fallos de
  replay pasó después con 83, antes de añadir el caso de contador opcional.
- La tercera selección dio ocho correctas y un error de aserción de la prueba
  late, corregido en A. En la cuarta fallaron tres aserciones de fila única
  de 30.1. Ahora verifican historial inmutable y un único aporte seleccionado.
- La primera tanda B dio 28 correctas y un fallo al perderse las fuentes
  de una selección antigua. Tras corregir la cobertura efectiva pasaron
  los cuatro casos de backfill. La tanda H reprodujo dos fallos adicionales
  dentro de R-04 y R-09 antes de pasar. Las ejecuciones interrumpidas se
  repitieron y se excluyen de los recuentos finales.

### Esquemas, análisis estático y documentación

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check --fix src/ai_dev_loop/scheduler/application/codex_usage.py
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
git diff --cached --check
git diff HEAD --check
```

Pasaron 16 pruebas de esquema del scheduler. Los cuatro documentos pasaron Draft 2020-12 e igualdad con Pydantic.
Ruff detectó inicialmente I001 en `application/codex_usage.py`. Tras ordenar
sus imports pasaron Ruff, formato de 449 archivos y mypy de 235 archivos.
MkDocs estricto terminó con código 0. Los tres controles de diferencias
pasaron. El índice conserva el trabajo anterior. Las correcciones y el
esquema nuevo quedan para la incorporación automática del orquestador.
La comprobación del índice final y la suite completa siguen pendientes.

## Segunda corrección de revisión de 31.2

Se confirmaron los siete hallazgos de esta ronda en la base aceptada de
31.1 (`42768ef`) con el trabajo de 31.2 ya en el índice. Siguen vigentes las
decisiones 1–3 del plan común. No se abrieron nuevas OpenQuestions. Esta
sección actualiza las conclusiones de la primera ronda sobre R-01, R-02 y R-06.

Las rutas de producción parten de `src/ai_dev_loop/scheduler/`. Las pruebas
de 31.2 se encuentran en `tests/unit/scheduler/test_phase31_2_evidence.py`
y `tests/integration/test_phase31_2_failures.py`. Las pruebas de 25.6 están
en `tests/integration/test_phase25_6_sdk_busy.py`. El SDK sintético de
`tests/integration/test_phase25_2_sdk_workflow.py` permite distinguir la
lectura nativa, el comienzo del replay, su interrupción y el resultado final.

| ID | Estado y producción | Evidencia automatizada |
| --- | --- | --- |
| R-01 | Corregido en `application/codex_rollout.py`, `application/codex_usage.py`, `domain/codex_usage.py` y `../schemas/scheduler-codex-usage-stopped-v1.json` | `test_r01_stdout_gap` verifica los dos roles. Tras una tarea vacía se conservan 100 y un aporte desconocido. En bootstrap 130 → 140 con último uso 40 queda desconocido. `test_r01_contradiction_is_negative_evidence` cubre bootstrap y resume. Con último uso 10 se mantienen 10 parciales. `test_f02_missing_task_boundary_only_uses_in_task_increments` conserva los 15 medidos dentro de la tarea. |
| R-02 | Corregido en `application/codex_usage.py`, `application/usage_ingestion.py`, `application/attempt_service.py`, `application/abort_reconcile.py` e `infrastructure/sqlite_store.py` | `test_f04_stopped_worker_restart` verifica la barrera `before_commit` en desaparición, aborto directo y aborto que finaliza en tick. Se autentica el recibo con la fila pendiente antes del reinicio. Incluso tras añadir otra tarea con fecha retroactiva se conservan 120 + 20, el archivo idéntico y dos lanzamientos. El caso vacío conserva 120 y un aporte desconocido. Se repitieron también los escenarios `insert_fact`. |
| R-10 | Corregido en `cursor_attempt_runner.py` y `application/cursor_usage.py`, compartida por ingesta y backfill | `test_abort_after_pre_send_interruption_sends_nothing` introduce un candidato terminado de 20 tokens después de `creation_blocker_cancel_confirmed`. Se mantiene el manejo operativo del aborto, con cero envíos, cero inferencias y ningún total publicado. `test_network_loss_after_an_accepted_run_replays_without_another_send` conserva un envío intentado, una inferencia y 20 tokens al recuperar un candidato legítimo. |
| R-11 | Corregido en `application/usage_backfill.py`, `application/usage_ingestion.py` y los puntos de terminación de R-02 | Casos pending_abort y tick_abort_rollback de `test_f04_stopped_worker_restart`. Con identidad obsoleta, check, apply y una llamada estadística sin prueba dejan el intento pendiente con la reserva. La observación válida permite sumar 20 una vez, también tras repetir ticks y backfill. |
| R-06 | Corregido en `application/cursor_usage.py`, `application/usage_ingestion.py` y `application/usage_backfill.py` | `test_missing_creation_proof_or_unproven_busy_keeps_the_reservation` y `test_unknown_creation_status_holds_without_cancellation` verifican SQLite y consulta pública antes y después de check y dos apply. El bloqueo previo al envío queda en `not_applicable`. Los dos envíos inciertos permanecen en `unknown`. Se repitieron los casos de conciliación y aborto previos al envío. |
| R-12 | Corregido en `cursor_attempt_runner.py`, `application/token_usage_capture.py`, `application/cursor_usage.py`, `application/usage_ingestion.py` y `application/usage_backfill.py` | `test_r12_r13_publications` conserva 20 de `get_run()` frente a un stream de 12, con replay normal, error o deadline. Verifica también enriquecimiento opcional y conflicto entre totales 20 y 18. Un envío y el desenlace operativo correspondiente en cada caso. |
| R-13 | Corregido en `application/cursor_usage.py`, `application/token_usage_query.py`, `application/usage_ingestion.py`, `application/usage_backfill.py` y `domain/token_usage.py` | La misma prueba verifica 12 y 8 en offsets distintos, 12 repetido, solapamiento de varios eventos, evento cero y 12 frente a 20 en el mismo offset. El duplicado contradictorio conserva los 12 y registra conflicto. Se comprueban la promoción a 20, la ingesta repetida, la reconstrucción en una copia de prueba y la lectura SQLite sin artefactos. |

### Qué faltaba en las correcciones previas

- **R-01.** La primera corrección solo trataba el salto global explícito.
  La falta de base tras una tarea sin contador y la contradicción entre
  contadores terminaban en un error genérico. La materialización aún podía
  usar el acumulado de stdout. El nuevo diagnóstico viaja en el resultado
  autenticado o en el recibo de interrupción y excluye esa atribución de
  sesión. Los turnos independientes mantienen su tratamiento.
- **R-02.** El savepoint de contadores seguía dentro de la transacción
  que fijaba el digest. Al revertirla quedaba un archivo huérfano.
  Ahora la observación de terminación con propiedad acreditada fija el corte.
  SQLite confirma primero la obligación con los datos numéricos, la ruta,
  el digest y el vínculo de lanzamiento. La segunda transacción publica o
  verifica esos mismos bytes y liquida la obligación. Si se interrumpe, el
  siguiente tick utiliza la prueba ya confirmada. No adopta el digest de
  un archivo encontrado en disco ni vuelve al rollout del proveedor.
- **R-06.** El caso anterior consultaba la conciliación, pero un bloqueo
  directo de preparación puede finalizar sin ese worker. Se autentica el
  journal v2 con su terminal, el intento, despacho, agente, conversación
  y prompt. Cualquier intención de envío impide deducir que no se envió.
  Los candidatos que el aborto debe gestionar tampoco acreditan un envío.

Se actualizaron `docs/operacion/estado-artefactos.md` y
`docs/referencia/cli.md`. El cambio en `token_usage_query.py` extrae
contadores al importar publicaciones autenticadas. La consulta pública
moderna sigue usando solo SQLite. Se conservaron DUX-06/09, la identidad
de ambos roles, la política de recuperación y los permisos Git.

### Validación de la segunda corrección

Se reutilizó el entorno de aislamiento descrito al inicio del informe
(`source /tmp/tmp.0aUAhuGW3X/env` en esta ejecución). HOME, XDG y los
ledgers de prueba son temporales. Solo se usaron proveedores artificiales.
Las tandas se solapan y los recuentos no son aditivos.

```bash
# A
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# E
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_2_sdk_workflow.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase30_1_usage_ingestion.py -k 'r12 or tick_abort_rollback or early_turn_failure or deadline or optional_reasoning or no_progress or conflicting or reconciliation_write_failure' --tb=short
# F
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_6_sdk_busy.py -k 'r12 or missing_creation_proof or unknown_creation_status or pre_send' --tb=short
# G
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/integration/test_phase25_6_sdk_busy.py
# H
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py -k 'stopped_worker or abort or timeout or killed or failed_worker' --tb=short
```

| Tanda | Resultado |
| --- | --- |
| A | 107 correctas en 317,92 s. La ejecución previa al caso de evento cero pasó 106 en 308,85 s. |
| B | 135 correctas en 497,68 s. |
| C | 41 correctas en 249,02 s. |
| D | 110 correctas en 38,13 s. |
| E | 20 correctas y 96 excluidas por filtro en 93,44 s. |
| F | 20 correctas y 39 excluidas por filtro en 105,87 s. |
| G | 69 correctas en 204,97 s. |
| H | 62 correctas y 35 excluidas por filtro en 118,75 s. |

A y B son las dos selecciones del plan. Se ejecutaron en paralelo con las
correcciones de detalle. G repitió las rutas de ingesta, conflicto y backfill
tras incluir la identidad de evento en las revisiones parciales. H repitió
las rutas de terminación tras exigir la observación explícita de propiedad.

### Reproducciones de la segunda corrección

```bash
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_6_sdk_busy.py -k 'stdout_gap or rollback or pending_abort or missing_creation_proof or abort_after_pre_send' --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k r12 --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'stopped_worker or stdout_gap' --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py -k 'pre_send or missing_creation_proof' --tb=short
# 5
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k stdout_gap --tb=short
# 6
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase31_2_failures.py -k 'network_loss_after or zero_event' --tb=short
# 7
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k pending_abort --tb=short
```

1. La selección inicial de Codex y de los flujos previos al envío dio
   11 fallos y 4 casos correctos. Se observaron las atribuciones 140 y 40
   indebidas, el segundo aporte perdido tras rollback, la materialización
   prematura durante un aborto y las clasificaciones incorrectas del SDK.
2. Las publicaciones SDK dieron 6 fallos y 3 casos correctos. Tras la
   primera corrección pasaron los 9. La selección ampliada está en A y F.
3. Una lectura con el adaptador de artefactos incorrecto provocó 9 fallos
   y 5 casos correctos. Tras corregirla pasaron los 14.
4. El cambio inicial de firma para el preflight causó 3 fallos y 5 casos
   correctos. Al separar la verificación del journal de la comprobación
   de preflight pasaron los 8.
5. Al ampliar las pruebas de huecos, dos casos pasaron y dos perdieron
   también el primer aporte. Se preservó la medición de la tarea ya
   cerrada cuando el fixture añade otra tarea sin contador.
6. El control de envío ambiguo legítimo pasó. El evento adicional de cero
   tokens falló porque comparar solo los totales omitía la revisión.
   Ahora la identidad de la revisión parcial incluye los eventos.
7. Una llamada de ingesta sin prueba explícita durante el aborto falló
   porque adquiría la hora actual. Se eliminó ese valor implícito y se
   repitieron los flujos afectados en H.

Se repitieron las selecciones interrumpidas. Sus salidas parciales no
cuentan como resultados. Durante el desarrollo se corrigieron el orden de
imports, el formato, un condicional anidado y el tipo de los diagnósticos.
Se ejecutó de nuevo el bloque Python de cuatro esquemas de la sección
«Esquemas, análisis estático y documentación» de la primera corrección.
Los cuatro pasaron Draft 2020-12 y coincidieron con sus modelos.

```bash
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
git diff --cached --check
git diff HEAD --check
```

Ruff y formato pasaron en `src tests` (449 archivos), mypy en 235 archivos
y MkDocs estricto terminó con código 0. Los tres controles de diferencias
pasaron. El control del índice corresponde al trabajo recibido. Se dejó
la incorporación de las correcciones y la revisión de la instantánea final
al orquestador. Sin cambios en los fixtures de Dashboard.

## Tercera corrección de 31.2

Se verificaron los ocho casos contra la instantánea recibida. Se mantienen
los prerrequisitos y las decisiones de 31.1 registrados arriba. No surgieron
OpenQuestions nuevas. Las rutas de producción de esta tabla parten de
`src/ai_dev_loop/scheduler/`. Las pruebas de los grupos A y E están
identificadas por su nombre y por el comando completo más abajo.

| ID | Estado y rutas | Reproducción, causa y verificación |
| --- | --- | --- |
| R-01 | Corregido en `application/codex_rollout.py`. `application/codex_usage.py` consume el diagnóstico. | `test_r01_stdout_gap` cubre implementer y reviewer con y sin prefijo. La corrección anterior salía con un error genérico al empezar otra tarea tras el cierre. Permitía usar stdout de sesión sin comprobar si había dos tareas medidas. Con 130 y 140 sin turno explícito, ahora se conserva `codex_rollout_attribution_gap` y el último aporte queda desconocido. Una tarea vacía y cerrada después de la primera medición conserva los 100 previos. También se bloquea el acumulado si el modelo ajeno se identifica antes de los contadores. Se repitió el backfill. |
| R-16 | Corregido en `application/usage_ingestion.py` y `application/codex_usage.py`. | `test_f04_stopped_worker_restart[fence_rollback]` y `[fence_insert]` reproducían aportes internos correctos con una lectura pública inválida. El límite tomaba el identificador de cancelación posterior. Se valida el vínculo de ledger original y se conserva la observación `uncertain` con `completion_fence_id` nulo. El intento operativo queda cancelado con su propio identificador. CLI, SQLite restaurada, reinicio, ticks y backfill conservan 120 + 20 con dos lanzamientos. También se verificó el aborto antes de liquidar la escritura alternativa en `fence_preinsert`. No se relajó la validación pública. |
| R-02 | Corregido en `application/usage_ingestion.py`. El corte se obtiene y comprueba en `application/codex_usage.py`. | El fallo simulado anterior ocurría después del INSERT y dejaba una fila que se podía reabrir. Un `sqlite3.OperationalError` anterior a la escritura dejaba la obligación alternativa sin rutas. Se transmiten los mismos bytes, ruta y digest al reintento. `test_f04_stopped_worker_restart` cubre ausencia observada, aborto directo y aborto conciliado por tick en `preinsert`, `preinsert_abort` y `preinsert_tick_abort`. También se ejercitan `postinsert_abort` y `postinsert_tick_abort`. Hay casos con ausencia congelada, rollback, datos añadidos con fecha anterior y dos lanzamientos. El incremento probado es 20 y la ausencia sigue desconocida. |
| R-14 | Corregido en `application/codex_rollout.py`. | `test_r01_stdout_gap[QUOTA_REPEAT]` en ambos roles y `test_r14_repeated_global_notifications` distinguen dos avisos que repiten 100 de un aumento a 130. La tarea cerrada a 140 sin último incremento aporta 40 en el primer caso. Repetir 130 no elimina el hueco del segundo caso. |
| R-15 | Corregido en `application/codex_rollout.py`. | `test_f01_f02_failure_and_successor` usa el reintento forzado real con proveedor falso. Se diferencia una tarea sin cierre en el prefijo histórico de un solape actual. El nuevo turno explícito mide 150 a 210 y conserva 60 parciales, con linaje 200 y tres invocaciones. Con cierre se mantienen los aportes 100, 40 y 70. `test_r15_unclosed_prefix_then_two_distinct_successors` exige identidad y recupera 30 completos de 210 a 240. El control de solape de `test_f01_f02_unverified` sigue activo. |
| R-13 | Corregido en `application/cursor_usage.py`, `application/token_usage_query.py`, `application/usage_ingestion.py`, `application/usage_backfill.py` y `domain/token_usage.py`. | La unión previa solo recibía offsets de publicaciones parciales sin acumulado. `test_r09_r13_mixed_publications` contrasta los eventos de ambas publicaciones antes de confirmar el total, incluso al vencer el plazo del replay. 12 y 8 distintos contradicen 14. Cambiar 12 por 20 en el mismo offset también contradice la prueba. En ambos casos sobreviven 12 parciales y un conflicto. Con eventos distintos y total 20 se contabilizan 20 una vez. Se repite la ingesta, se reconstruye en una copia y se lee solo SQLite. |
| R-12 | Corregido en `cursor_attempt_runner.py`, `application/cursor_usage.py`, `domain/cursor_usage.py` y `../schemas/scheduler-cursor-usage-discovery-v1.json`. | La rama de timeout exigía un identificador nativo ya escrito en el journal. Tras perder la respuesta al envío, el identificador puede descubrirse después. El worker comprueba intención, agente, inventario base, candidato nuevo único y lectura final. Antes del replay publica un recibo numérico protegido vinculado a la fuente, al journal y al publicador. El timeout fija su digest en el resultado autenticado. `test_network_loss_after_an_accepted_run_replays_without_another_send` verifica éxito, error y timeout con un intento de envío, 12 en replay, 20 de `get_run()` y 20 efectivos. Incluye reconstrucción y lecturas sin artefactos. Se conservan el bloqueo operativo y los controles de R-10 sin envío. |
| R-09 | Corregido en `domain/token_usage.py`, `application/usage_ingestion.py` y `application/usage_backfill.py`. | Antes solo se admitía que el terminal rellenara el razonamiento ausente. Ahora se conserva también el valor parcial omitido por el terminal. `test_r09_r13_mixed_publications` confirma 9 de entrada y 3 de salida con razonamiento 2 o 0, enriquecimiento inverso, repetición de offset y contradicciones de categorías obligatorias u opcionales. Se conserva la fila original, y la revisión compatible usa el publicador y digest de conciliación. `test_f03_f04_sdk_replay` mantiene la cobertura de fallo temporal de escritura, confirmación igual o superior y restauración. |

El cambio en `token_usage_query.py` recoge eventos durante la importación
de publicaciones autenticadas. Las lecturas públicas modernas siguen en
SQLite. Se actualizaron `docs/operacion/estado-artefactos.md` y
`docs/referencia/cli.md`. Se mantiene el esquema SQLite 23. El nuevo
recibo privado de descubrimiento se limita a 16 KiB.

### Reproducciones y selecciones de la tercera corrección

Se reutilizó el entorno temporal de la sección de aislamiento.
Los comandos se ejecutaron desde la raíz y los proveedores fueron falsos.
Las selecciones se solapan y sus resultados no se suman.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'fence_ or preinsert or stdout_gap or failure_and_successor' --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_6_sdk_busy.py -k 'mixed_publications or network_loss_after' --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py -k network_loss_after --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'mixed_publications or r12 or f03_f04_sdk_replay' --tb=short
# 5
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py -k 'evidence or preinsert_tick_abort' --tb=short
# 6
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'mixed_publications and replay' --tb=short
# 7
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k FOREIGN_MODEL --tb=short
# F
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py -k 'evidence or stdout_gap or stopped_worker_restart or failure_and_successor' --tb=short
# G
uv run --extra dev pytest -q tests/integration/test_phase25_4_token_usage.py -k 'f05 or f07' --tb=short
# H
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k stopped_worker_restart --tb=short
# A
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# E
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_2_sdk_workflow.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_6_sdk_busy.py -k 'mixed_publications or r12 or f03_f04_sdk_replay or early_turn_failure or sdk_abort or deadline or optional_reasoning or conflicting or reconciliation_write_failure or network_loss_after or pre_send' --tb=short
```

1. La primera selección dio 14 fallos y 3 aciertos. Dos fallos eran de
   la prueba al cambiar el límite de un trabajo reanudado. Se separó
   la aplicación de 50 intentos de la reanudación de un intento.
   Con las correcciones pasaron 17 en 48,26 s.
2. Hubo 7 fallos y 3 aciertos. Cinco comprobaron las publicaciones mixtas
   y dos accedían a un campo de éxito en el estado bloqueado. Se corrigió
   esa aserción y se comprobaron los motivos de bloqueo.
3. Tras corregir la aserción, el timeout mostró un total desconocido y
   los dos controles conservaron 20. Pasaron los tres tras corregir el
   descubrimiento en 9,52 s y otra vez con el recibo tipado y la
   reconstrucción en 12,67 s.
4. Pasaron 24 casos y se excluyeron 37 por filtro en 91,01 s.
5. Pasaron 33 casos y se excluyeron 61 por filtro en 2,43 s.
6. Dos casos compatibles con el mismo offset seguían parciales y el
   control contradictorio pasó. Se corrigió la comparación del valor
   opcional al unir eventos. Los tres pasaron en 17,73 s.
7. Antes de tratar el modelo ajeno como evidencia negativa, ambos roles
   cobraban 40 por la sesión al reanudar. Los dos casos fallaron en 12,52 s.
   Se incluyeron en F y en la última ejecución de A.

### Resultados de la tercera corrección

| Grupo | Alcance | Último resultado completo |
| --- | --- | --- |
| A | Contratos de 31.2 y 31.1, incluidos ambos roles con modelo ajeno | 146 correctas en 424,58 s |
| B | Ingesta 30.1, uso 25.4, recuperación 25.8 y capacidad 27.2 | 135 correctas en 517,96 s |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración 30.2–30.3 | 43 correctas en 310,91 s |
| D | Aborto, timeout, recuperación, esquemas y datos históricos | 110 correctas en 41,51 s |
| E | Conciliación, replay y plazos del SDK | 46 correctas en 215,37 s |
| F | Evidencia Codex, ambos roles, parada y sucesores | 70 correctas en 114,22 s |
| G | Repetición enfocada de 25.4 | 8 correctas en 40,66 s |

A pasó 144 casos en 433,29 s antes de incluir los dos casos del modelo
ajeno. B pasó inicialmente 135 casos en 489,39 s.
En la primera ejecución de E pasaron 45 y falló uno en 228,03 s. En
`test_f05_repeated_deadline_during_close_preserves_authenticated_usage`
no se observó la solicitud de conciliación en 100 ticks. La repetición G
pasó 8 casos con 25 excluidos en 40,66 s. Se conservaron los plazos y
las aserciones originales. Al reanudar el trabajo se descartaron las
salidas parciales de A, de las repeticiones de B y E y de H.
F incluye todos los casos de H.

La repetición de E incluyó el caso de 25.4 que había fallado y excluyó
125 casos por filtro. F excluyó 40. Los filtros excluyen cantidades
diferentes porque se añadieron casos de parada y de modelo ajeno entre
ejecuciones.

### Verificaciones técnicas de la tercera corrección

```bash
uv run python - <<'PY'
import json
from pathlib import Path
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageDiscovery
Path("src/ai_dev_loop/schemas/scheduler-cursor-usage-discovery-v1.json").write_text(json.dumps(SdkUsageDiscovery.model_json_schema(),indent=2,sort_keys=True)+"\n")
PY
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff format tests/integration/test_phase31_2_failures.py
uv run python -m ruff check --fix $(git diff --name-only | grep '\.py$') && uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

Los cinco esquemas pasaron Draft 2020-12 y coincidieron con los modelos.
Ruff pasó en `src tests` y verificó el formato de 449 archivos. Mypy pasó
en 235 archivos. MkDocs estricto terminó con código 0. Los controles del
árbol de trabajo, del índice recibido y de las diferencias frente a HEAD
pasaron. El nuevo esquema se validó directamente y se deja su incorporación
al índice al orquestador. Se respetaron DUX-06/09, las reservas, la
identidad de ambos roles y la política de recuperación.

## Cuarta corrección de 31.2

Se comprobaron los seis hallazgos con proveedores artificiales. La aprobación
de las decisiones 1–3 consta en el informe de 31.1. No hay OpenQuestions
adicionales de 31.2. El cambio conserva la identidad de los dos roles, el
estado operativo, las reservas, las revisiones anteriores y las lecturas
públicas modernas desde SQLite. Se mantienen DUX-06/09 y el esquema SQLite 23.

### Evidencia por hallazgo

Las rutas de producción parten de `src/ai_dev_loop/scheduler/`. Los casos
nuevos están en `tests/integration/test_phase31_2_failures.py`. Las letras
y los números identifican las ejecuciones de la sección siguiente.

| ID | Estado y rutas de producción | Reproducción, causa y resultado |
| --- | --- | --- |
| R-01 | Corregido en `application/codex_rollout.py`, `application/token_usage_capture.py`, `application/codex_usage.py`, `domain/codex_usage.py` y `../schemas/scheduler-codex-usage-boundary-v1.json` | La corrección previa detectaba competencia dentro de la ventana. La tarea a 130 ya estaba en el prefijo al reanudar y el error genérico por falta de contador permitía restar 100 a 140. El runner conserva el extremo local previo a la nueva tarea en `usage_rollout_base`. El límite opcional `fallback_base` permite contrastarlo con el predecesor autenticado. En ambos roles `test_r01_r14_r19_endpoints` da 100 y desconocido con `codex_rollout_attribution_gap` en `intervening`. En `fallback` conserva 100 y 40. Se repiten liquidación y backfill. Grupos 1, 4, A y E. |
| R-13 | Corregido en `application/cursor_usage.py`, `application/usage_ingestion.py` y `application/usage_backfill.py` | Antes se validaban los offsets de las observaciones cargadas. Al faltar la salida lógica se omitía el checkpoint si el worker de conciliación ya publicaba un terminal. Se autentica el journal fijado por la intención de recuperación y se materializa la medición anterior antes de comparar el terminal. `test_r13_active_abort` ejecuta el flujo de aborto activo de `tests/integration/test_phase25_3_sdk_recovery.py`. `test_f04_killed_sdk_stream` cubre pérdida de worker. Con 12 y terminal 8 quedan 12 parciales y `conflicting_cursor_usage_evidence`. Un 20 compatible aporta 20 una vez. Sin terminal se mantienen 12 parciales. La prueba verifica reinicio, un solo envío, digest y offset de la fila original, reingesta y reconstrucción con lectura sin artefactos. Grupos 2, 4, A y C. |
| R-14 | Corregido en `application/codex_rollout.py` y `domain/codex_usage.py` | La igualdad exacta de objetos confundía una categoría opcional añadida u omitida con aumento global. Se compara el incremento de entrada y salida y se combinan solo los datos compatibles del mismo punto. `quota_optional` y `quota_omit` conservan 100 y 40 en ambos roles, incluso con dos avisos. `quota_conflict` rechaza el cambio de caché de 25 a 26 sin aumento de entrada. `test_r14_repeated_global_notifications` mantiene excluidos los aumentos reales. Grupos 1, 4, A y E. |
| R-17 | Corregido en `application/token_usage_capture.py` y `application/cursor_usage.py` | La presencia de metadatos no acreditaba la selección de un acumulado. Captura e importación comparten la validación de los totales de `get_run()` y `wait()`. `test_r09_r13_mixed_publications` prueba un total aislado, categorías inconsistentes y replay solapado. Se conservan 12 + 8 como 20 parciales con `invalid_cursor_usage_evidence`. La ingesta y el backfill verifican los mismos offsets. Los controles de acumulado válido incompatible conservan el conflicto. Grupos 2, 3, 4 y A. |
| R-18 | Corregido en `application/usage_backfill.py`, en concordancia con `merge_usage_snapshot` de `application/usage_ingestion.py` | La reconstrucción podía sustituir los diagnósticos del conflicto con los del publicador posterior. Ahora conserva la primera contradicción confirmada. En `later_abort_deadline` los eventos 12 y 8 contradicen el acumulado 14. Tras el aborto y el terminal 20 se mantienen 12 parciales y el conflicto tanto en vivo como en la copia reconstruida. Se comprueban un envío, la fila original, check, apply repetido y lectura de SQLite restaurada. Grupos 2, 3, 4 y A. |
| R-19 | Corregido en `application/codex_usage.py` y `domain/codex_usage.py` | Se descartaban las categorías de stdout al adoptar el extremo local. Se combinan extremos compatibles y se resta cada categoría cuando se acreditan ambos valores. `categories` verifica 25 y 10 de caché y 2 y 4 de razonamiento. `zero`, `missing` y `conflict` distinguen cero, ausencia e incompatibilidad. Se verifican ambos roles, la CLI y la conservación de las observaciones originales tras liquidar y aplicar backfill repetidamente. Grupos 1, A y E. |

La elección conservadora de R-01 deja sin atribuir el tramo 130–140
cuando falta el contador de la tarea. El nuevo campo de límite se omite en
registros que carecen de esa evidencia. Se actualizaron
`docs/operacion/estado-artefactos.md` y `docs/referencia/cli.md`.

### Comandos de la cuarta corrección

Desde la raíz, con el entorno efímero descrito en «Aislamiento y comandos».
Se usaron repositorios y bases de prueba aislados. Los grupos se solapan.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k r01_r14_r19 --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r13_active or killed_sdk or malformed or later_abort' --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'malformed or later_abort' --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r13_active or killed_sdk or malformed or later_abort or quota_omit or quota_conflict or intervening' --tb=short
# A
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# E
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r01 or r14 or r19 or failure_and_successor' --tb=short
# F
uv run --extra dev pytest -q tests/integration/test_phase25_4_token_usage.py --tb=short
```

1. Antes del cambio hubo 10 fallos y 4 aciertos en 50,94 s. Después
   pasaron los 14 en 58,39 s. Los controles de fallback compatible y
   desacuerdo entre stdout y rollout pasaron desde el inicio.
2. Al reproducir hubo 7 fallos y 3 aciertos en 39,13 s. Uno de los siete
   correspondía a la prueba de pérdida de worker con terminal 8. Pedía a
   `check` un conflicto antes de reconstruir las tablas vacías de la copia.
   Se aplicó primero el backfill en esa copia. Los otros fallos incluían
   pérdida del checkpoint, conflicto al repetir la liquidación sin salida
   lógica, totales malformados y sustitución del conflicto tras abortar.
   Tras la corrección pasaron 10 en 47,90 s.
3. Pasaron 3 casos con 97 excluidos en 12,37 s.
4. Pasaron 17 con 88 excluidos en 98,11 s, incluidas las comprobaciones
   adicionales de procedencia, categorías y solapamiento.

### Resultados de la cuarta corrección

| Grupo | Alcance | Resultado |
| --- | --- | --- |
| A | Contratos 31.2 y regresiones 31.1 | 173 correctas en 587,81 s tras ampliar los casos. La ejecución previa pasó 168 en 583,56 s. |
| B | Ingesta 30.1, uso 25.4, recuperación 25.8 y capacidad 27.2 | 135 correctas en 412,02 s en la repetición. La primera ejecución dio 134 aciertos y un fallo en 564,87 s. |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración 30.2 y 30.3 | 43 correctas en 295,89 s. |
| D | Aborto, recuperación, timeout, almacenamiento, esquemas y lecturas históricas | 110 correctas en 46,19 s. |
| E | Casos Codex con verificación explícita de las revisiones individuales de ambos roles en SQLite | 32 correctas con 73 excluidas en 164,93 s. |
| F | Repetición de todo el archivo 25.4 | 33 correctas en 132,04 s. |

El fallo de B ocurrió en
`test_f05_repeated_deadline_during_close_preserves_authenticated_usage`
al comprobar el marcador `.repeated`. La solicitud de conciliación sí se
observó. El journal de esa prueba sintética incluía `send_intent`,
`native_run_bound` y el registro terminal, sin checkpoint. En los
metadatos había cero bytes de eventos y ninguna cifra de uso. La prueba
pasó en F sin cambiar el plazo de un segundo, sus aserciones ni la política
operativa. La repetición completa de B pasó con menor concurrencia. No se estableció la causa del fallo inicial.

### Verificaciones de la cuarta corrección

```bash
uv run python - <<'PY'
import json
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary
schema_path("scheduler-codex-usage-boundary-v1.json").write_text(json.dumps(CodexBoundary.model_json_schema(),indent=2)+"\n")
PY
uv run python - <<'PY'
import json
from pathlib import Path
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageDiscovery
Path("src/ai_dev_loop/schemas/scheduler-cursor-usage-discovery-v1.json").write_text(json.dumps(SdkUsageDiscovery.model_json_schema(),indent=2,sort_keys=True)+"\n")
PY
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check --fix $(git diff --name-only | grep '\.py$') && uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

El esquema de descubrimiento se regeneró sin diferencias. Los cinco
esquemas pasaron Draft 2020-12 y coincidieron con sus modelos. Ruff pasó
en `src tests` con 449 archivos formateados. Mypy pasó en 235 archivos y
MkDocs estricto terminó con código 0. Se comprobaron las diferencias del
árbol de trabajo, del índice recibido y frente a HEAD. La incorporación
de estas correcciones al índice queda a cargo del orquestador.

## Quinta corrección de 31.2

Se verificaron otra vez la aceptación de 31.1 y las decisiones 1–3 del
contrato común. Sin nuevas OpenQuestions para F-01–04. Se conservaron el
índice recibido, las observaciones originales y las revisiones previas.
Las consultas públicas modernas siguen leyendo solo SQLite. No cambian la
identidad, la política de recuperación, las reservas ni DUX-06/09.

Las rutas de producción parten de `src/ai_dev_loop/scheduler/`. Las pruebas
de esta ronda están en `tests/integration/test_phase31_2_failures.py`. Los
casos de backfill incluyen `check`, `apply` limitado, reanudación cuando
corresponde y aplicación repetida. Las copias de reconstrucción se prepararon
con la API de backup de SQLite y se vaciaron solo sus tablas de uso de prueba.
Se verificaron también las lecturas sin el directorio de artefactos.

| ID | Rutas y resultado | Prueba y evidencia |
| --- | --- | --- |
| R-01 | Corregido en `application/codex_rollout.py` y `application/codex_usage.py`. El cambio anterior exigía un marcador de inicio para conservar el extremo previo. Con el mismo tamaño de archivo se descartaba el prefijo antes de analizarlo. Ahora se verifica también sin extensión y se contrasta el extremo con el límite del scheduler. | `test_r01_r14_r19_endpoints`, ambos roles. Tras 100 y actividad ajena hasta 130, stdout 140 deja el segundo aporte desconocido con el archivo intacto o una notificación global. Una subida global sola también queda excluida. Sin interferencia se conservan 100 y 40. Se repiten ingesta y backfill. Grupos 1, 2 y A. |
| R-18 | Corregido en `application/usage_ingestion.py` y `application/usage_backfill.py`. La protección anterior requería una observación ya almacenada. Cuando el primer evento útil venía con un total contradictorio, la ingesta dejaba el hecho abierto a promoción y el backfill saltaba el evento. Ambos autentican el prefijo y conservan el conflicto desde esa publicación. | `test_r18_r21_r23_first_replay[conflict]`. Origen vacío, 12 en el replay y acumulado 8. Se mantienen 12 parciales con `conflicting_cursor_usage_evidence` antes y después de un aborto con 20, incluso al reconstruir. Un solo envío. Grupos 3, 4 y A. |
| R-19 | Corregido en `application/codex_rollout.py` y verificado al materializar en `application/codex_usage.py`. La combinación previa con stdout ocurría después de sobrescribir las categorías en una repetición local. Se combinan las instantáneas compatibles del mismo extremo antes de ese contraste. | `test_r01_r14_r19_endpoints`, casos `dup_first`, `dup_last`, `dup_zero` y `dup_conflict`. Ambos roles conservan caché 25 y 10, razonamiento 2 y 4, y ceros explícitos. El 36 de stdout frente a 35 local sigue dando `codex_rollout_conflict`. Grupos 1, 2 y A. |
| R-20 | Corregido en `application/codex_rollout.py`, `application/codex_usage.py`, `application/token_usage_query.py`, `domain/codex_usage.py`, `infrastructure/codex_usage.py` y `../schemas/scheduler-codex-usage-boundary-v1.json`. El campo opcional `fallback_task` liga el turno explícito a los prefijos de lanzamiento y cierre. Al reanudar, solo una revisión completa del mismo rol y sesión con prefijo verificado puede restablecer ese límite. El campo ausente se omite al serializar. | `test_r20_fallback_successor`. Para ambos roles, el tercer éxito o fallo conserva 100, 40 y 70 en vivo y al reconstruir sin rollout. Si interviene otra tarea sin medición, el último aporte queda desconocido. Grupos 1, 2, 4 y A. |
| R-21 | Corregido en `application/usage_ingestion.py`. La repetición del resultado autenticado sin observaciones del origen conserva la evidencia de otro publicador. Se mantienen las comprobaciones de integridad y de observaciones incompletas. | `test_r18_r21_r23_first_replay[stale]`. Dos repeticiones del origen dejan intactos el hecho y los 12 parciales. La confirmación posterior permite 20 completos una vez. Se repiten origen y publicador tras el aborto, con un solo envío. Grupos 3, 4 y A. |
| R-22 | Corregido en `application/token_usage_capture.py`, `domain/token_usage.py`, `application/usage_ingestion.py` y `application/usage_backfill.py`. Si ambos extremos miden razonamiento, su incremento debe caber en el de salida. | `test_r22_reasoning_delta`. Captura directa y conciliación desde 9 de entrada, 3 de salida y 2 de razonamiento. El extremo 17/3/3 conserva 12 parciales y conflicto. El 16/4/3 acredita 20 completos. Sin razonamiento final la categoría queda desconocida. Se reconstruyen los seis casos. Grupos 3 y A. |
| R-23 | Corregido en `application/usage_ingestion.py`. Antes de crear una revisión se compara la publicación parcial original, incluidos sus contadores, eventos, procedencia, despacho y digest. | `test_r18_r21_r23_first_replay[exact]`. El replay interrumpido con evento 12 y lectura de 20 conserva una sola fila parcial, su identidad seleccionada y el hecho completo sin modificaciones al repetir liquidación y backfill. Una confirmación posterior puede crear su revisión completa. Grupos 3, 4 y A. |

Se actualizaron `docs/operacion/estado-artefactos.md` y
`docs/referencia/cli.md` para describir estos límites.

### Comandos de la quinta corrección

Desde la raíz, con el entorno temporal de «Aislamiento y comandos».
El grupo 4 usa una copia desechable del código recibido en el índice con
las pruebas nuevas. Los demás grupos usan el árbol de trabajo.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r20 or unchanged or global_only or uncontested or dup_' --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r20 or unchanged or global_after_task or global_only or uncontested or dup_' --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'first_replay or reasoning_delta' --tb=short
# 4
(
probe=$(mktemp -d)
cp -r src tests pyproject.toml uv.lock "$probe/"
for path in $(git diff --name-only -- src); do git show ":$path" > "$probe/$path"; done
cd "$probe"
export PYTHONPATH="$PWD/src"
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'first_replay or (r20 and True and REVIEW)' --tb=short
)
# A
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
```

### Resultados de la quinta corrección

1. Con la primera selección de Codex hubo 14 fallos y 4 aciertos en
   78,32 s. Trece fallos correspondían a la contabilidad. El restante
   pedía por error el estado `blocked` al revisor fallido. Tras la corrección
   del código pasaron 17 de 18 en 95,17 s, con ese mismo error de prueba.
   La consulta al ledger de prueba confirmó `waiting_codex_review_retry`
   para el revisor y se mantuvo `blocked` para el implementador.
2. La selección ampliada de Codex pasó 22 casos en 118,40 s con 114 excluidos.
3. Cursor dio 5 fallos y 4 aciertos en 32,03 s antes de la corrección. Pasaron
   los 9 en 29,92 s y de nuevo los 9 en 49,90 s tras reforzar las aserciones
   de identidad y estado. La última selección excluyó 127 casos.
4. Al contrastar las aserciones finales con el código de partida se
   reprodujeron 4 fallos en 28,89 s. El revisor perdía el incremento de
   70, el primer conflicto de Cursor figuraba como `settled` y las dos
   repeticiones cambiaban filas. El control con tarea intermedia sin medir
   pasó. Se excluyeron 131 casos.

Los grupos se solapan. La suite completa se reserva para integración.

| Grupo | Alcance | Resultado |
| --- | --- | --- |
| A | Contratos 31.2 y 31.1 | 204 correctas en 726,30 s. La ejecución iniciada con la expectativa errónea del grupo 1 terminó con 203 correctas y ese único fallo en 753,36 s. |
| B | Ingesta 30.1, SDK 25.4 y 25.8, capacidad 27.2 | 135 correctas en 524,21 s y las mismas 135 en 471,48 s tras delimitar la repetición exacta de conciliación. |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración 30.2 y 30.3 | 43 correctas en 294,05 s. |
| D | Abortos, recuperación, timeout, almacenamiento, esquemas y consultas históricas | 110 correctas en 43,74 s. |

### Comprobaciones de la quinta corrección

```bash
uv run python - <<'PY'
import json
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary
schema_path("scheduler-codex-usage-boundary-v1.json").write_text(json.dumps(CodexBoundary.model_json_schema(),indent=2)+"\n")
PY
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check --fix $(git diff --name-only | grep '\.py$') && uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

Se regeneró el esquema del límite de Codex. Los cinco esquemas pasaron
Draft 2020-12 y coincidieron con los modelos. Ruff corrigió dos incidencias
de las modificaciones de esta ronda. El primer mypy pidió anotar el tipo
del diccionario de evidencia de `codex_rollout.py`. Tras el ajuste, pasaron
Ruff, el formato de 449 archivos, mypy en 235 archivos y MkDocs estricto.
MkDocs informó de páginas históricas fuera de navegación. Se comprobaron
por separado las diferencias del árbol, el índice recibido y el conjunto
respecto a HEAD sin realizar staging manual.

## Sexta corrección de 31.2

Se confirmó la base `42768ef`, la aceptación de 31.1 y la aprobación de las
decisiones 1–3 del plan común. Sin OpenQuestions nuevas para F-01–04.
Se conservaron el índice recibido, las identidades de ambos roles, el
journal protegido, las revisiones, las reservas y las políticas operativas.
Las consultas modernas siguen leyendo SQLite. DUX-06/09 sin cambios.

### Evidencia por ID

Las rutas de producción parten de `src/ai_dev_loop/scheduler/`.
Las pruebas de integración están en `tests/integration/test_phase31_2_failures.py`.
Se usaron intentos del scheduler, proveedores sintéticos y copias temporales
mediante la API de backup de SQLite. El backfill comprueba `check`, `apply`
limitado, reanudación cuando corresponde y aplicación repetida. Para
reconstruir se vaciaron las tablas de uso en la copia y se usaron los
artefactos protegidos. Las comprobaciones públicas posteriores se ejecutaron
con una ruta de artefactos ausente.

| ID | Resultado y producción | Reproducción y contrato |
| --- | --- | --- |
| R-01 | Corregido en `application/codex_rollout.py` y `application/codex_usage.py`. La corrección previa obtenía el extremo de lanzamiento analizando el archivo al terminar. Un sufijo inválido descartaba el resultado y varios inicios en stdout omitían esa lectura en `application/token_usage_capture.py`. Ahora la invocación autenticada conserva el extremo o la discontinuidad antes del despacho, bajo el mismo presupuesto de lectura privada. Se contrasta al materializar el fallback de sesión. | F-01/02, grupos 1 y A. `test_r01_r20_launch_evidence` verifica ambos roles. Tras 100 y otra tarea a 130, stdout 140 queda desconocido con JSON truncado, JSON inválido o inicio repetido. Sin interferencias se mantienen 100 y 40. Se repite la ingesta sin alterar las filas originales y se reconstruye sin rollout. |
| R-20 | Corregido en `application/codex_rollout.py`, `application/codex_usage.py`, `domain/codex_usage.py` y `../schemas/scheduler-codex-usage-boundary-v1.json`. El cierre anterior exigía el prefijo y la base de una reanudación. El primer turno de una sesión nueva solo tiene prefijo de cierre. El esquema permite `prior` nulo y el límite lo exige en bootstrap, sin fabricar una base. Solo el cierre explícito coincidente con stdout completo y una revisión aceptada del mismo rol y sesión puede anclar el siguiente intento. | F-01/02, grupos 1, 3 y A. `test_r01_r20_launch_evidence` conserva 100 y 40 con éxito o fallo posterior. Otra tarea sin medir o la falta de identidad explícita dejan desconocido el segundo aporte. `tests/unit/scheduler/test_phase31_2_evidence.py::test_r20_bootstrap_closure_requires_explicit_binding` incluye turno ajeno, ausencia de cierre y ausencia de stdout. |
| R-18 | Corregido en `application/token_usage_capture.py`, `application/cursor_usage.py`, `application/usage_ingestion.py` y `application/usage_backfill.py`. La protección anterior partía de una observación publicada. Al discrepar dos acumulados la captura terminaba antes de publicar y la verificación de metadatos rechazaba todo el conjunto. Se autentican los eventos independientemente y se conserva el conflicto incluso al recuperar solo el registro de conciliación. | F-03/04, grupos 2, 3 y A. `test_r18_r22_r24_sdk_events`, variantes `replay` y `lost`. Tras el deadline sin cifras, 12 en el stream y acumulados 20 y 18 dejan 12 parciales con `conflicting_cursor_usage_evidence`. Dos lecturas de 20 aportan 20 una vez. Se repiten origen y publicador. `test_r18_r21_r23_first_replay[conflict]` y `test_r09_r13_mixed_publications[later_abort]` verifican la persistencia del conflicto al llegar otro publicador. |
| R-22 | Corregido en `domain/token_usage.py`, `application/token_usage_capture.py`, `application/cursor_usage.py`, `application/usage_ingestion.py` y `application/usage_backfill.py`. El agregado anterior omitía el razonamiento si algún evento no lo medía y perdía las restricciones de los demás. El razonamiento verificado y el resto de la salida verificada acotan por separado el acumulado. Si solo contradice la categoría, se conserva la suma de los eventos distintos como parcial. | F-03, grupos 2–4 y A. `test_r18_r22_r24_sdk_events` cubre captura directa, replay, confirmación desde otro publicador, eventos separados y prefijo repetido. Con 2 de razonamiento entre 3 de salida y un evento de 8 solo de entrada, informar 1 o 3 deja 20 parciales con conflicto. Se aceptan el control 2 y el cero probado. La categoría sin prueba completa permanece desconocida. |
| R-24 | Corregido en `domain/token_usage.py`, `application/token_usage_capture.py` y `application/cursor_usage.py`. La captura, los checkpoints, los metadatos y la unión entre publicaciones usan la misma comparación por offset. Una omisión conserva el valor explícito, incluso cero. Cifras explícitas contradictorias siguen en conflicto. | F-03, grupos 2, 3 y A. `test_r18_r22_r24_sdk_events` prueba ambos órdenes, duplicado exacto, cero, conflicto, replay y solapamiento entre publicadores. `test_f04_killed_sdk_stream` verifica la recuperación del journal en ambas direcciones. Los duplicados compatibles aportan 12 una sola vez. Se comprueban identidad del publicador, digest, estabilidad de las filas, una inferencia Cursor y un envío. |

Se actualizaron `docs/operacion/estado-artefactos.md` y
`docs/referencia/cli.md` con los límites de atribución y razonamiento.

### Comandos de la sexta corrección

Desde la raíz con el entorno temporal descrito en «Aislamiento y comandos».
Los grupos se solapan.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k launch_evidence --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r18_r22_r24 or (killed_sdk and (duplicate or enriched))' --tb=short
# 3
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py -k 'bootstrap_closure or (r18_r22_r24 and (lost or overlap or split))' --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k repeated_prefix --tb=short
# 5
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r18_r22_r24 and (dup_conflict or disagree or decrease)' --tb=short
# A
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
```

### Resultados de la sexta corrección

1. Antes del ajuste de Codex hubo 10 fallos y 8 aciertos en 72,80 s.
   Tras la corrección pasaron los 18 en 73,92 s con 170 excluidos.
   Se distinguió el caso de línea inválida terminada del registro truncado.
2. El primer arranque de Cursor quedó interrumpido sin resumen de pytest.
   Al repetirlo sobre el código recibido hubo 17 fallos y 17 aciertos en
   127,12 s. La primera corrección dejó 32 aciertos y 2 fallos en 161,20 s.
   El conflicto entre publicadores separados conservaba solo 12 tokens.
   Tras combinar únicamente los eventos compatibles pasaron las 44 pruebas
   ampliadas en 244,25 s con 154 excluidas.
3. Pasaron los 17 casos de cierre, pérdida de resultado, solapamiento y
   publicación separada en 67,57 s con 215 excluidos.
4. El replay que repetía el prefijo y añadía un offset reprodujo dos fallos
   y un control correcto en 17,85 s. La conciliación retenía el conflicto
   antes de combinar los eventos nuevos. Se confirmó la corrección en 2 y A.
5. Pasaron los 10 controles de procedencia y contradicciones en 54,37 s
   con 188 excluidos. Se contrastaron también los digests y el publicador
   de las observaciones tras reconstruir.

| Grupo | Alcance | Resultado |
| --- | --- | --- |
| A | 31.2 y 31.1 | La primera ejecución pasó 256 pruebas en 1.001,28 s. Se amplió con los controles adicionales de identidad, recuperación y solapamiento. La ejecución final pasó 271 pruebas en 1.002,01 s. |
| B | Ingesta 30.1, uso 25.4, recuperación 25.8 y capacidad 27.2 | 135 correctas en 576,39 s y 135 correctas en 512,58 s con el ajuste de prefijo repetido. |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración 30.2 y 30.3 | 43 correctas en 315,92 s. |
| D | Aborto, recuperación, timeout, almacenamiento, esquemas y consultas históricas | 110 correctas en 53,75 s. |

### Comprobaciones de la sexta corrección

```bash
uv run python - <<'PY'
import json
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary
schema_path("scheduler-codex-usage-boundary-v1.json").write_text(json.dumps(CodexBoundary.model_json_schema(),indent=2)+"\n")
PY
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check --fix $(git diff --name-only | grep '\.py$') && uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

Se regeneró el esquema de límites Codex. Los cinco esquemas pasaron
Draft 2020-12 y coincidieron con los modelos. Ruff ajustó importaciones
y formato de los archivos modificados. Se corrigió una condición anidada
señalada por SIM102. Pasaron Ruff, formato de 449 archivos, mypy en 235
archivos y MkDocs estricto, con avisos informativos de páginas de incidentes
fuera de la navegación. Se comprobaron el índice recibido, el árbol de
trabajo y el conjunto frente a HEAD sin staging manual.

## Séptima corrección de 31.2

Se confirmó el prerrequisito de 31.1 en la base `42768ef` y la aprobación
de las decisiones 1–3 del contrato compartido. Sin OpenQuestions adicionales.
Las rutas de producción siguientes parten de `src/ai_dev_loop/scheduler/`.
Se conservan los contratos DUX-06/09, la identidad autenticada de cada rol,
las reservas y las decisiones de recuperación. Las consultas modernas
siguen leyendo exclusivamente SQLite. Las pruebas de integración de esta
corrección están en `tests/integration/test_phase31_2_failures.py`.

### R-25 corregido · F-01/02 y D-02

El último contador del archivo podía pertenecer a un intento anterior
al fallo. Sin marcadores del fallo, la resta usaba 100 como base para
210 y cargaba 110 al reintento. `application/codex_rollout.py` conserva
la primera medición local cuando hay varias. `domain/codex_usage.py`
contrasta la continuidad con el predecesor inmediato del scheduler.
Si falta su cierre verificable, solo acredita el incremento interno y
mantiene el extremo cerrado para el sucesor. El campo opcional
`first_local` se omite en los límites sin esa evidencia, incluidos
los anteriores. Se actualizaron `../schemas/scheduler-codex-usage-boundary-v1.json`
y `../schemas/scheduler-codex-usage-stopped-v1.json`.

`test_r25_retry_gap` usa `ImplementerRetryService` y `ReviewRetryService`.
En ambos roles se comprueban los valores efectivos en SQLite, alcance directo,
linaje, reinicio, reingesta en orden inverso y reconstrucción sin el rollout.
Un único extremo a 210, incluso repetido por cuota, da
`[100, unknown, unknown, 30]`. Dos mediciones a 150 y 210 dan
`[100, unknown, 60 partial, 30]`. Con todos los límites probados se conserva
`[100, 40, 70, 30]`. Grupos 1, 4, A1 y E.

### R-01 corregido · F-01/02

La protección previa congelaba el prefijo antes del despacho. En estos
casos solo contenía el 100 legítimo. La actividad ajena a 130 se escribió
durante la ejecución. `application/token_usage_capture.py` omitía la lectura
con varios inicios en stdout y `application/codex_rollout.py` rechazaba el
archivo entero al faltar el salto de línea final. Ambas ramas permitían
restar 100 del acumulado de sesión a 140.

Ahora ambos runners pasan la ambigüedad a la captura. El lector privado
comprueba el prefijo y vuelve a comprobar el hash del archivo acotado,
incluida su cola. Solo interpreta líneas completas. La ambigüedad o el
truncamiento impiden acreditar un intervalo local, pero una discontinuidad
demostrada por registros completos permanece en el resultado autenticado.
Se comprobó que `application/codex_usage.py` ya excluye el acumulado con
ese diagnóstico tanto en ingesta como en backfill.

`test_r01_stdout_gap` reproduce `FOREIGN_RESUME` y `FOREIGN_MODEL`
con inicio repetido, cola truncada y ambos a la vez. En los dos roles
se conservan 100 y un segundo aporte desconocido, incluso al repetir la
ingesta y reconstruir. `test_r01_r20_launch_evidence` mantiene los controles
sin actividad ajena a 100 y 40. En `tests/unit/scheduler/test_phase31_2_evidence.py`,
`test_r01_incomplete_tail_cannot_prove_usage_or_clear_a_gap` contrasta una
tarea y dos competidoras. Grupos 1, A1, A3 y E.

### R-26 corregido · F-03/04 y D-03

`application/usage_backfill.py` reunía los contadores antes de guardar el
original. El total de 20 quedaba bajo el identificador de 12 y perdía un
vínculo. Reingerir el envío auténtico producía `usage_payload_conflict`.
Ahora la reconstrucción verifica las publicaciones y aplica primero el
original y luego cada lectura según el orden de inserción de los workers.
Reutiliza `merge_usage_snapshot` de `application/usage_ingestion.py` en la
misma transacción tras comprobar la revisión. Se conserva el orden habitual
de los intentos del lote y se respeta un conflicto previo.

`test_r26_rebuild_revisions` cubre offsets separados y solapados.
La copia reconstruida conserva la fila de 12 y la revisión de 20 parcial
con ambas rutas y digests. Compara identificadores, publicador, origen,
vínculos, contadores y procedencia, salvo la hora de verificación.
Reingiere ambas publicaciones en los dos órdenes. La conciliación de
aborto confirma 30 una vez y conserva las dos filas anteriores.
Se reconstruye de nuevo y se consulta con la raíz de artefactos ausente.
Un envío y una inferencia. Grupos 2–4, A1, A2, A3 y E.

### R-27 corregido · F-03/04

`domain/token_usage.py` comparte la validación por offset entre
`application/token_usage_capture.py` y `application/cursor_usage.py`.
Una contradicción o un duplicado malformado invalida ese offset durante
toda la publicación. El journal conserva solo los hashes y `native: null`
para la lectura rechazada en `application/cursor_sdk_journal.py`,
`domain/cursor_usage.py` y `../schemas/scheduler-cursor-usage-checkpoint-v1.json`.
`application/usage_ingestion.py` y `application/usage_backfill.py`
conservan los diagnósticos del conjunto verificado.

`test_r27_independent_offsets` y `test_f04_killed_sdk_stream` prueban
captura directa, primera conciliación útil y pérdida del worker antes
de publicar. Con 12 en A y 8 frente a 7 en B, o un duplicado incompleto,
se conservan 12 parciales y `conflicting_cursor_usage_evidence`.
El dato malformado añade `invalid_cursor_usage_evidence`. Los controles
compatibles, incluido cero explícito, aportan 20 una vez. Se comprueban
ambos órdenes, repetición, reconstrucción, conservación de filas y un
solo envío. Grupos 2, A1, A2 y E.

Se ajustaron `docs/referencia/cli.md` y `docs/operacion/estado-artefactos.md`.
Las pruebas usan HOME/XDG temporales, repositorios de prueba, proveedores
sintéticos y backups SQLite desechables. El backfill prueba `check`,
`apply` limitado, reanudación cuando procede y aplicación repetida.

### Comandos de la séptima corrección

Desde la raíz con el entorno temporal de «Aislamiento y comandos».
Los grupos focalizados se solapan con los contratos.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r25 or r01_stdout_gap' --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r26 or r27' --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r26 or r12_r13_publications or first_replay' --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r25 and repeat or r26' --tb=short
# A
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r25 or r26 or r27 or killed_sdk_stream or r13_active_abort or f01_f02_failure_and_successor or phase31_1 or phase31_2_evidence'
# A1
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27'
# A2
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)'
# A3
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)'
# Colección completa de A y comparación con sus tres partes
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py --collect-only > "$HOME/list9"
for cmd in "uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27'" "uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)'" "uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)'"; do eval "$cmd --collect-only"; done | grep '^tests/' | sort > "$HOME/groups9"
grep '^tests/' "$HOME/list9" | sort | diff -u - "$HOME/groups9" && wc -l "$HOME/groups9"
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# E
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase31_1_usage.py -k 'r25 or r26 or r27 or r01_stdout_gap or first_replay or backfill' --tb=short
```

### Resultados de la séptima corrección

1. Codex dio 16 fallos y 14 aciertos en 123,27 s. Se reprodujeron
   12 fallos R-01 y cuatro R-25. Pasaron los 30 en 135,35 s.
2. Cursor dio diez fallos y ocho aciertos en 70,07 s. Fallaron las dos
   reconstrucciones R-26 y los ocho casos de duplicados incompatibles
   o inválidos de R-27. Pasaron los 18 en 77,44 s.
3. Pasaron 17 casos de conciliación y reconstrucción en 75,01 s.
4. Al añadir la repetición de cuota se reprodujo un cero sin prueba
   en ambos roles. Dos fallos y dos aciertos en 27,59 s. Tras exigir
   variación de contadores para ese mínimo pasaron los cuatro en 29,23 s.

La primera ejecución de A, su selección adicional y las primeras de B y C
se interrumpieron al cerrarse la sesión de ejecución. Se descartaron sus
resultados parciales. Se relanzaron B y C. Para A se compararon los
identificadores de pytest de A1–A3 con los 315 originales, sin diferencias.

| Grupo | Contrato | Resultado |
| --- | --- | --- |
| A1 | Evidencia unitaria, 31.1, R-01, R-25, R-26 y R-27 | 125 aprobadas en 498,57 s. |
| A2 | Fallos, parada, diario, conciliación y abortos | 87 aprobadas en 395,61 s. |
| A3 | Continuidad, R-01, R-18, R-20, R-22 y R-24 | 103 aprobadas en 576,08 s. |
| B | Ingesta 30.1, SDK 25.4 y 25.8, capacidad 27.2 | 135 aprobadas en 592,72 s. |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración | 43 aprobadas en 330,96 s. |
| D | Aborto, recuperación, SDK, almacén, esquema y deltas | 110 aprobadas en 41,25 s. Repetición con los ajustes finales, 110 aprobadas en 58,68 s. |
| E | Repetición tras limitar el cambio de orden a los publicadores de conciliación | 63 aprobadas en 395,54 s. |

A1–A3 suman los 315 casos de 31.2 y 31.1. B, C y D suman 288
regresiones. Los 63 casos de E ya están incluidos en esas selecciones.

### Esquemas y calidad de la séptima corrección

```bash
source /tmp/tmp.0aUAhuGW3X/env
uv run python - <<'PY'
import json
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint
for name, model in [("codex-usage-stopped",StoppedRolloutV1),("cursor-usage-checkpoint",SdkUsageCheckpoint)]:
    schema_path(f"scheduler-{name}-v1.json").write_text(json.dumps(model.model_json_schema(),indent=2,sort_keys=name=="codex-usage-stopped")+"\n")
schema_path("scheduler-codex-usage-boundary-v1.json").write_text(json.dumps(CodexBoundary.model_json_schema(),indent=2)+"\n")
PY
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check --fix $(git diff --name-only | grep '\.py$') && uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

La comprobación inicial del límite Codex detectó que el esquema de parada
también incorpora `RolloutInterval`. Se regeneraron los tres esquemas
afectados y se verificaron los cinco con Draft 2020-12 y comparación con
los modelos. Se corrigió la asignación de un tipo de excepción al resultado
de lectura señalada por mypy. Pasaron Ruff, formato de 449 archivos y mypy
en 235 archivos. MkDocs estricto pasó con avisos informativos de Material
y de páginas de incidentes fuera de la navegación. Se comprobaron los
diffs del árbol de trabajo, del índice recibido y del conjunto frente a
HEAD. Sin staging manual ni cambios en fixtures del Dashboard.

## Octava corrección de 31.2

Se comprobó la aceptación de 31.1 en la base `42768ef` y la aprobación
de las decisiones 1–3 del plan común. Sin OpenQuestions adicionales.
Se mantiene el alcance F-01–04, la autoridad de los roles, el historial
de observaciones, las reservas, las políticas de recuperación y DUX-06/09.
Las consultas públicas modernas se verificaron con SQLite y una raíz de
artefactos ausente. Se usaron HOME/XDG aislados, repositorios temporales,
proveedores sintéticos y copias desechables mediante backup de SQLite.

Las rutas de producción parten de `src/ai_dev_loop/scheduler/`.
Los casos de integración están en `tests/integration/test_phase31_2_failures.py`
y los unitarios en `tests/unit/scheduler/test_phase31_2_evidence.py`.

### R-01 corregido · F-01/02

La corrección anterior conservaba las excepciones que indicaban una
discontinuidad. Cuando `_interval` devolvía un intervalo, la captura lo
descartaba al detectar una cola truncada o varios inicios en stdout.
Se perdía tanto la prueba de un incremento global como la posibilidad de
contrastar un contador local de 130 con stdout de 140. La resta de sesión
atribuía 40 a la tarea.

`application/token_usage_capture.py` pasa el extremo de stdout de sesión a
`application/codex_rollout.py`. Tras verificar la estabilidad del archivo,
un intervalo descartado por truncamiento o ambigüedad todavía permite
detectar cobertura incompleta o contradicción. `application/codex_usage.py`
excluye ese acumulado con `codex_rollout_attribution_gap` o
`codex_rollout_conflict` durante la ingesta y el backfill. La cola
incompleta sigue fuera del cálculo. Los presupuestos de lectura y los
controles de identidad permanecen intactos.

`test_r01_partial_window` prueba ambos roles y las cuatro combinaciones
de truncamiento e inicio repetido. Con 100 previos, actualización global
a 130 y último uso 10 hasta 140, el control intacto aporta 10 parciales.
En las variantes inseguras el segundo aporte queda desconocido. Un
extremo de 130 que contradice stdout de 140 también deja el importe
desconocido. El control sin interferencias conserva 100 y 40.
Se repiten la ingesta, la lectura CLI, el backfill y la reconstrucción
sin el rollout. Grupos 1, A1, A3 y A4.

### R-15 corregido · F-01/02 y D-02

La protección R-25 comprobaba el intento inmediatamente anterior, pero
`complete` representaba simultáneamente la cobertura del tramo y la
existencia del cierre. Con un inicio incierto se perdía el extremo de
210 y el intento siguiente quedaba sin los 30 verificados.

`application/codex_rollout.py` registra el cierre comprobado tras un
intervalo incompleto en el campo opcional `closed_after_gap`.
`application/codex_usage.py` materializa la condición de cierre y
`domain/codex_usage.py` calcula la cobertura del aporte por separado.
Un extremo aislado sin base deja el aporte desconocido. El campo ausente
conserva la interpretación y la serialización de los intervalos anteriores.
Se actualizaron `../schemas/scheduler-codex-usage-boundary-v1.json` y
`../schemas/scheduler-codex-usage-stopped-v1.json`.

`test_r25_retry_gap` ejecuta las recuperaciones reales de implementador
y reviewer, reinicia el scheduler, consulta directo y linaje, reingiere en
orden inverso y reconstruye sin la fuente mutable. Con `OPEN_FAILURE`
se obtiene `[100, 40 partial, 60 partial, 30]`. Con `NO_TARGET` se obtiene
`[100, unknown, 60 partial, 30]` si hay mediciones de 150 y 210, o
`[100, unknown, unknown, 30]` con solo el cierre de 210. Los controles
R-25 siguen cubriendo el fallo silencioso y la repetición de cuota.
`test_r15_only_a_verified_close_survives_a_missing_start` y
`test_r15_unclosed_prefix_then_two_distinct_successors` contrastan cierre,
ausencia de cierre, ambigüedad y compatibilidad. Grupos 2, A1, A4 y E.

### R-18 corregido · F-03/04

La recuperación anterior solo fijaba el digest de una observación.
Cuando el replay no añadía eventos y los acumulados válidos discrepaban,
el diagnóstico quedaba en el resultado que el worker no llegó a publicar.

`cursor_attempt_runner.py` fija el digest de los metadatos del conflicto
en el registro protegido antes de la barrera. `domain/cursor_sdk_recovery.py`
y `../schemas/scheduler-cursor-sdk-reconciliation-record-v1.json` permiten
`usage_conflict_metadata_sha256` para un único candidato, sin otra
observación. `application/cursor_usage.py` verifica el digest, origen,
despachos, publicador, journal, intención de envío, agente, run nativo y
contadores. `application/usage_ingestion.py` y `application/usage_backfill.py`
recogen los diagnósticos después de restaurar la evidencia.

`test_r17_r18_recovered_diagnostics` compara el cierre ordinario con
`AI_DEV_LOOP_SDK_INTERRUPT_AFTER=reconciliation_record`. En
`conflict_only`, tras el deadline de la fuente, el replay vacío y
`get_run()` de 20 frente a `wait()` de 18 dejan la fila original de 12
parciales y `conflicting_cursor_usage_evidence`. Ese replay completa el
flujo operativo. Para probar una lectura posterior por una vía admitida,
`conflict_abort` provoca otro conflicto sin observación mediante dos
lecturas incompatibles del mismo offset y un fallo de transporte. El
aborto publica después una confirmación compatible de 20 sobre el
mismo run nativo. Se conserva la fila de 12 y el conflicto. Ambas variantes
comprueban los digests, reinicio, reingesta, backfill y reconstrucción con
una inferencia y un solo envío. Grupos 3, 4, A2, A3 y A4.

### R-17 corregido · F-03/04

`sdk_event_parts` conservaba los errores de los eventos y descartaba el
indicador de acumulado inválido. En ausencia de offsets salía antes de
registrarlo. `application/cursor_usage.py` conserva el indicador antes de
esa salida y lo combina con el de los eventos. La ingesta y el backfill
en `application/usage_ingestion.py` y `application/usage_backfill.py`
recuperan `invalid_cursor_usage_evidence` también tras perder el worker.

En `test_r17_r18_recovered_diagnostics`, `invalid_split` conserva la fila
de 12 y la revisión parcial de 20 con el evento de 8 en el offset 3.
`invalid_first` verifica la primera lectura útil de 12. En
`invalid_cumulative` un acumulado válido de 20 y otro malformado, sin
eventos, conservan 20 parciales y el diagnóstico. Se comparan las filas,
procedencia y cobertura con y sin interrupción tras reinicio, reingesta
inversa, backfill y reconstrucción. Solo hubo un envío. Grupos 3 y A4.

Se actualizaron `docs/referencia/cli.md` y
`docs/operacion/estado-artefactos.md`. El backfill ejercita `check`,
`apply` limitado, reanudación cuando procede y aplicación repetida.

### Comandos de la octava corrección

Desde la raíz con el entorno temporal de «Aislamiento y comandos».
Los grupos de reproducción y E se solapan con los contratos.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r01_partial_window' --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r25 and (open or marked)' --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k r17_r18_recovered --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r17_r18_recovered and conflict' --tb=short
# A1
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27'
# A2
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)'
# A3
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)'
# A4
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered or r15_only'
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# E
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase31_2_failures.py -k 'phase31_2_evidence or phase30_1 or r18_r21 or r09_r13_mixed or r18_r22_r24 and lost or killed_sdk_stream or r13_active_abort' --tb=short
# Comprobación de los identificadores de A1–A4 frente al contrato
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py --collect-only | grep '^tests/' | sort > "$HOME/contract10"
{
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k '(phase31_2_evidence and not r15_only) or phase31_1 or r01_stdout or r25 or r26 or r27' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered or r15_only' --collect-only
} | grep '^tests/' | sort > "$HOME/groups10"
diff -u "$HOME/contract10" "$HOME/groups10" && wc -l "$HOME/groups10"
```

### Resultados de la octava corrección

1. Antes del cambio fallaron 12 de 24 casos en 97,86 s. Tras la corrección
   pasaron 24 en 95,67 s.
2. Se reprodujeron los seis fallos de continuidad en 44,68 s. Después
   pasaron los seis en 41,15 s.
3. Los cuatro controles ordinarios pasaron y las cuatro variantes de
   pérdida del worker fallaron en 31,12 s. Tras el cambio pasaron los
   ocho casos en 31,25 s.
4. Al añadir la publicación de aborto pasaron cuatro casos de conflicto
   en 26,08 s.

A1 se inició antes de añadir los dos casos unitarios `r15_only`. Se
incluyeron en A4 y se excluyeron de A1 al comparar la colección. El
`diff` confirmó los mismos 357 identificadores de las tres rutas
obligatorias de 31.2 y 31.1, sin duplicados.

| Grupo | Contratos | Resultado |
| --- | --- | --- |
| A1 | Evidencia, 31.1, R-01, R-15, R-25–27 | 131 aprobadas en 565,45 s. |
| A2 | Fallos, paradas, abortos y conciliación | 87 aprobadas en 419,65 s. |
| A3 | Continuidad y regresiones R-01, R-18, R-20, R-22 y R-24 | 103 aprobadas en 598,73 s. |
| A4 | R-01, R-15, R-17 y R-18 | 36 aprobadas en 236,12 s. |
| B | Ingesta 30.1, SDK 25.4 y 25.8, capacidad 27.2 | 135 aprobadas en 612,21 s. |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración SQLite | 43 aprobadas en 351,85 s. |
| D | Aborto, recuperación, capacidad, contratos de almacén y esquemas | 110 aprobadas en 64,66 s. |
| E | Repetición de evidencia e ingesta tras consolidar la lectura de diagnósticos | 100 aprobadas en 288,69 s. |

Pasaron los 357 casos del contrato y 288 regresiones, 645 en total.
La selección E repite 100 de esos casos.

### Esquemas y calidad de la octava corrección

```bash
source /tmp/tmp.0aUAhuGW3X/env
uv run python - <<'PY'
import json
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
schema_path("scheduler-cursor-sdk-reconciliation-record-v1.json").write_text(json.dumps({**CursorSdkReconciliationRecordV1.model_json_schema(), "$schema":"https://json-schema.org/draft/2020-12/schema"}, indent=2)+"\n")
schema_path("scheduler-codex-usage-stopped-v1.json").write_text(json.dumps(StoppedRolloutV1.model_json_schema(),indent=2,sort_keys=True)+"\n")
schema_path("scheduler-codex-usage-boundary-v1.json").write_text(json.dumps(CodexBoundary.model_json_schema(),indent=2)+"\n")
PY
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check --fix $(git diff --name-only | grep '\.py$') && uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

Pasaron los cinco esquemas Draft 2020-12 y la comparación con los modelos.
Se corrigieron los dos errores iniciales de mypy en la anotación de
retorno de la validación de acumulados y la comprobación del tipo de
diagnósticos. Pasaron Ruff, formato de 449 archivos, mypy en 235 archivos
y MkDocs estricto. Material mostró su aviso sobre MkDocs 2.0 y el
constructor enumeró páginas de incidentes fuera de la navegación.
Se comprobaron los diffs del índice recibido, del árbol de trabajo y del
conjunto frente a HEAD. Sin staging manual ni cambios de fixtures del
Dashboard.

## Novena corrección de 31.2

Se verificaron los prerrequisitos y las decisiones 1–3 registrados al
inicio del informe. El plan no añade preguntas pendientes. Se mantuvieron
la identidad exacta de ambos roles, los presupuestos de lectura privada,
las reservas, la recuperación operativa y las lecturas públicas modernas
desde SQLite. Sin cambios de esquema ni de presentación DUX-06/09.

Las rutas de producción siguientes se expresan desde
`src/ai_dev_loop/scheduler/`. Las regresiones están en
`tests/integration/test_phase31_2_failures.py` y
`tests/unit/scheduler/test_phase31_2_evidence.py`. Se actualizaron
`docs/referencia/cli.md` y `docs/operacion/estado-artefactos.md`.

### R-01 corregido · F-01/02

En `application/codex_rollout.py`, la corrección anterior detectaba la
cola sin salto de línea. Si el JSON incompleto terminaba en LF, el lector
lo entregaba al decodificador y la excepción impedía contrastar los
registros anteriores con stdout. La captura devolvía el error genérico
que permite la resta de sesión.

Ahora la interpretación se detiene en la línea malformada. Se termina la
lectura acotada, se comprueba el digest y se vuelve a abrir la sesión para
verificar el archivo antes de usar los registros estables. Estos registros
pueden refutar la atribución. La línea dañada no acredita uso ni identidad.
La materialización existente de `application/codex_usage.py` aplica
`codex_rollout_attribution_gap` o `codex_rollout_conflict` en ambos roles.

En `test_r01_partial_window`, un salto externo de 100 a 130 seguido por
140 con último incremento 10 y un extremo local 130 frente a stdout 140
daban ambos [100, 40] con la línea malformada. Ahora dan [100, desconocido],
también con inicios de turno repetidos. Los controles mantienen los 10
parciales del intervalo íntegro y los 40 de la resta sin oposición.
`test_r01_malformed_line_requires_stable_read` altera bytes sin cambiar
el tamaño en la segunda apertura y comprueba el rechazo. Se verificaron
CLI, ingesta inversa, backfill y reconstrucción sin el rollout mutable.
Grupos 1, 5, A1 y A4.

### R-15 corregido · F-01/02

En `application/codex_rollout.py` la salida anticipada por aumento global
descartaba el extremo antes de evaluar su cierre. Ahora se conserva como
`closed_after_gap` cuando el contador avanza, el turno explícito coincide
y se acredita su cierre dentro de la ventana del worker reanudado.
`domain/codex_usage.py` ya interpreta ese extremo como límite para el
sucesor y deja el intervalo anterior desconocido. Se reutiliza esa
representación sin cambiar la interpretación de evidencia antigua.

En `test_r25_retry_gap[global_close]` el fallo sin uso en stdout viene
después de una lectura global de 130 y se cierra en 140. Los servicios de
reintento reales de implementer y reviewer pasaron de [100, desconocido,
desconocido, 30] a [100, desconocido, 70, 30]. Se verificaron reinicio,
orden inverso, totales directos y del linaje, backfill repetido y
reconstrucción sin el archivo local. `test_r15_global_gap_worker_endpoint`
cubre además falta de cierre, turno implícito, ambiguo o ajeno, contador
repetido y retroceso. Grupos 2, 5 y A1.

### R-18 corregido · F-03/04

`application/usage_ingestion.py` protegía el conflicto cuando había una
observación seleccionada. Sin cifras, repetir el origen podía sustituir el
diagnóstico por `missing_cursor_usage` y un publicador posterior podía
imponer 20 completos. La ingesta conserva ahora la contradicción autenticada
en el hecho lógico aunque no haya observaciones. Sigue la clasificación
existente de `application/usage_backfill.py` para este caso. El hecho queda
asentado con cobertura `unknown` y `conflicting_cursor_usage_evidence`,
sin fabricar una fila numérica. El contador de hechos en estado
`conflict` sigue distinguiendo el caso con medición en disputa.

En `test_r17_r18_recovered_diagnostics[conflict_empty]` se verifican el
origen y el replay vacíos con acumulados 20 y 18. En `conflict_abort_empty`
los valores 8 y 7 del mismo offset preceden a un fallo de transporte y
una confirmación de 20 durante el aborto. Ambas variantes conservan el
conflicto sin atribuir tokens, con cierre ordinario y con
`AI_DEV_LOOP_SDK_INTERRUPT_AFTER=reconciliation_record`. Se comprueban
el digest protegido, el origen, una inferencia y un envío, reinicio,
reingesta y reconstrucción. Grupos 3, 6, A4 y E.

### R-17 corregido · F-03/04

La verificación de metadatos ya recuperaba el diagnóstico, pero las
salidas tempranas de `merge_usage_snapshot` en
`application/usage_ingestion.py` equiparaban repetir los mismos contadores
a repetir toda la evidencia. Se conserva el diagnóstico nuevo en el
hecho lógico sin crear una revisión ni cambiar el publicador por repetir
offsets. La reingesta del origen conserva ese diagnóstico. La reconstrucción
en `application/usage_backfill.py` usa la misma operación.

En `test_r17_r18_recovered_diagnostics[invalid_repeat]`, repetir 12 en el
offset 2 con un terminal que solo contiene `total_tokens=20` conserva
una única observación original de 12 parciales con su procedencia y
`invalid_cursor_usage_evidence`. Se verifican un envío y una inferencia,
cierre ordinario, interrupción, reinicio, reingesta inversa y copia
reconstruida. El control de offsets distintos conserva 12 y la revisión
parcial de 20. Grupos 4, 6, A2, A4 y E.

### Comandos de la novena corrección

Desde la raíz con el entorno temporal de «Aislamiento y comandos».
Se usaron repositorios y bases temporales, CLI y SDK sintéticos, sin
acceso a proveedores reales. Los grupos 1–6 y E se solapan con A1–A4.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r01_partial_window and malformed' --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r25 and global_close' --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r17_r18_recovered and empty' --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r17_r18_recovered and invalid_repeat' --tb=short
# 5
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r25 and global_close or r01_partial_window and malformed' --tb=short
# 6
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r17_r18_recovered and (empty or invalid_repeat)' --tb=short
# A1
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27'
# A2
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)'
# A3
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)'
# A4
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered'
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# E
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r17_r18_recovered' --tb=short
# Evidencia unitaria y comparación de la colección
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py --collect-only | grep '^tests/' | sort > "$HOME/contract11"
{
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered' --collect-only
} | grep '^tests/' | sort > "$HOME/groups11"
diff -u "$HOME/contract11" "$HOME/groups11" && wc -l "$HOME/groups11"
uniq -d "$HOME/groups11" | wc -l
```

### Resultados de la novena corrección

| Grupo | Comprobación | Resultado |
| --- | --- | --- |
| 1 | R-01, antes | 8 fallos y 4 controles aprobados en 46,51 s. |
| 2 | R-15, antes | 2 fallos en 17,47 s. |
| 3 | R-18, antes | 4 fallos en 18,00 s con la expectativa inicial de estado `conflict`. Al comprobar por separado la pérdida del diagnóstico y la promoción indebida, 4 fallos en 13,82 s. |
| 4 | R-17, antes | 2 fallos en 9,87 s. |
| 5 | R-01 y R-15 corregidos | 14 aprobadas en 63,62 s. |
| 6 | R-18 y R-17 corregidos | 6 aprobadas en 22,82 s. |
| A1 | Evidencia, 31.1, reintentos y continuidad | 144 aprobadas en 584,83 s. |
| A2 | Fallos, paradas, abortos y conciliación | 86 aprobadas y 1 fallo en 418,33 s. El caso fallido pasó en F y G. |
| A3 | Atribución Codex, cierres y evidencia SDK | 103 aprobadas en 599,38 s. |
| A4 | R-01, R-17 y R-18 | 52 aprobadas en 351,87 s. |
| B | Ingesta 30.1, SDK 25.4 y 25.8, capacidad 27.2 | 134 aprobadas y 1 fallo en 622,08 s. El caso fallido pasó en F y G. |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración SQLite | 43 aprobadas en 358,46 s. |
| D | Abortos, recuperación, almacenamiento, timeouts y esquemas | 110 aprobadas en 59,88 s. |
| E | Tras ampliar la comprobación de procedencia y reingesta sobre la copia reconstruida de Cursor | 16 aprobadas en 114,52 s. |
| F | Repetición de los dos casos fallidos | 2 aprobadas en 18,01 s y nuevamente en 10,06 s al concluir las tandas. |
| G | Pérdida del worker y deadline repetido durante el cierre | 11 aprobadas en 65,70 s. |

Pasaron también las 50 pruebas unitarias de evidencia en 0,35 s y 1,29 s.
La comparación de la colección confirmó los mismos 386 identificadores
de 31.2 y 31.1 en A1–A4, sin omisiones ni duplicados. A1–D cubrieron 674 casos distintos.
672 pasaron en la primera tanda y los otros dos pasaron en las repeticiones.

### Repetición de fallos de las tandas concurrentes

En A2, `test_f04_killed_sdk_stream[8]` agotó la espera de cinco segundos
del marcador `deadline.armed` antes de las aserciones contables.
En B, `test_f05_repeated_deadline_during_close_preserves_authenticated_usage`
no observó la solicitud de conciliación en 100 ticks. La primera ejecución
en paralelo no permite establecer la causa de estos dos fallos intermitentes.
Se repitieron los casos sin modificar código, límites de espera ni
temporizadores entre el fallo y las repeticiones.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# F
uv run --extra dev pytest -q 'tests/integration/test_phase31_2_failures.py::test_f04_killed_sdk_stream[8]' tests/integration/test_phase25_4_token_usage.py::test_f05_repeated_deadline_during_close_preserves_authenticated_usage --tb=short
# G
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py tests/integration/test_phase25_4_token_usage.py -k 'killed_sdk_stream or repeated_deadline_during_close' --tb=short
```

### Verificaciones de esquema, calidad y documentación

```bash
source /tmp/tmp.0aUAhuGW3X/env
uv run python -m ruff check --fix $(git diff --name-only | grep '\.py$') && uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff format tests/integration/test_phase31_2_failures.py
set -e
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

La primera pasada de Ruff señaló SIM102 en el control del cierre global.
Se simplificó esa condición y se formatearon únicamente los archivos
Python modificados en esta ronda. Pasaron los cinco esquemas Draft 2020-12
y la igualdad con los modelos, Ruff y formato de 449 archivos, mypy en
235 archivos y MkDocs estricto. Material mostró el aviso sobre MkDocs 2.0
y MkDocs enumeró páginas de incidentes fuera de la navegación.
Se comprobó la integridad de los diffs del índice recibido, del trabajo
sin preparar y del conjunto frente a HEAD.

## Décima corrección de 31.2

Se confirmaron la aceptación de 31.1 y las decisiones 1–3 del contrato
común. La fase no tiene preguntas abiertas adicionales. Se preservaron
las decisiones operativas, la identidad de los dos roles, los artefactos
originales y las consultas públicas modernas desde SQLite. Se actualizaron
`docs/referencia/cli.md` y `docs/operacion/estado-artefactos.md` sin cambios
de presentación ni de alcance DUX-06/09.

Rutas de producción relativas a `src/ai_dev_loop/scheduler/`. Las pruebas
afectadas están en `tests/integration/test_phase31_2_failures.py` y
`tests/unit/scheduler/test_phase31_2_evidence.py`.

### R-01 corregido · F-01/02

La protección anterior trataba los errores del decodificador al capturar
el resultado. En el lanzamiento, `_prefix` rechazaba la cola sin LF antes
de examinar las líneas válidas y `anchor` perdía la base ante JSON inválido
con LF. Durante la captura, el acceso a un campo obligatorio podía fallar
fuera del tratamiento de líneas dañadas. La salida temprana por cola
dañada también descartaba la base cuando el analizador devolvía una tupla.

En `application/codex_rollout.py`, ambas lecturas incluyen los bytes finales
en el hash y detienen la interpretación en el primer registro malformado.
Se mantienen los límites de directorios, registros, bytes y tiempo. La
segunda apertura de la sesión privada verifica la estabilidad antes de
conservar evidencia. Una base previa puede impedir la resta de sesión
aunque falte el cierre. Una cola dañada no acredita un intervalo ni un
cierre de tarea. La materialización de `application/codex_usage.py` y
la comparación de `domain/codex_usage.py` ya aceptan esa base.

- `test_r01_r20_launch_evidence` reproduce en ambos roles el paso de 100 a
  130 por otra tarea antes del despacho. Con stdout 140 sin nuevos marcadores
  y la cola dañada con o sin LF, el total CLI bajó de 140 a 100 y el segundo
  intento quedó desconocido. El control sin la tarea ajena conserva los 40.
- `test_r01_partial_window` añade un evento sin payload o un contador sin
  timestamp. Tanto el aumento global previo a los últimos 10 como el
  desacuerdo 130 frente a 140 dejan el segundo intento desconocido en
  la ventana dañada. Se mantienen los 10 parciales en la ventana íntegra.
  Se verifican CLI, reingesta inversa, backfill y reconstrucción sin rollout.
- `test_r01_launch_rechecks_damaged_prefix` altera bytes entre aperturas
  sin cambiar el tamaño. `test_r01_damaged_suffix_preserves_only_baseline`
  comprueba la tupla sin cierre. `test_r01_launch_structural_damage`
  cubre contador sin total, evento sin tarea y desorden temporal.
  `test_r01_valid_metadata_only_launch_keeps_measured_partial` detectó
  durante la corrección que una cabecera válida sin contador perdía su
  posición. Se conserva el prefijo y se computa el incremento local
  verificado de 130 a 140. Grupos 1, 2, 5, U, A1, A3, A4 y E.

### R-18 corregido · F-03/04

La corrección anterior conservaba la contradicción de un publicador de
conciliación sin cifra. Al abortar un envío aún activo, sin envelope del
origen, `interrupted_sdk_usage` podía devolver indicadores válidos del
journal y ninguna observación. Ambos consumidores comprobaban los
indicadores solo si recuperaban una fila numérica.

`application/cursor_usage.py` comprueba el origen, despacho y run lógico
antes de devolver los indicadores del journal autenticado. La ingesta
en `application/usage_ingestion.py` y la reconstrucción en
`application/usage_backfill.py` aplican los diagnósticos antes de aceptar
el resultado nativo. Sin offsets válidos, una contradicción deja el hecho
en cobertura `unknown` con `conflicting_cursor_usage_evidence`, sin crear
observaciones. El estado de liquidación conserva la distinción existente
entre desconocido con diagnóstico y medición en conflicto.

`test_r13_active_abort_checkpoint` utiliza la barrera y las comprobaciones
de reserva y liberación del aborto de 25.3. Ante 8 y 7 en el mismo offset,
antes se perdía el diagnóstico o se aceptaban 20 completos. Ahora se
conserva la contradicción con y sin lectura final. Un offset independiente
de 12 queda parcial. Un checkpoint malformado aislado deja
`invalid_cursor_usage_evidence` y permite los 20 si están acreditados
independientemente por la lectura nativa. Sin lectura queda desconocido.
Se verifican un envío, una inferencia, reinicio, orden inverso, backfill,
reconstrucción y los controles de pérdida del worker. Grupos 4, A2, C y F.

### R-17 corregido · F-03/04

El arreglo anterior presuponía la publicación de al menos una observación,
aunque repitiera un offset. Sin eventos ni acumulados válidos, la captura
salía antes de publicar el diagnóstico de evidencia inválida. Al perder
el worker solo quedaban mecanismos para recuperar una observación o una
contradicción. La ingesta y la reconstrucción podían ignorar un resultado
sin nuevos contadores.

`application/token_usage_capture.py` distingue acumulados inválidos de
ausencia de uso. `cursor_attempt_runner.py` fija el digest de los metadatos
en el registro protegido antes de la barrera. El campo opcional
`usage_invalid_metadata_sha256` de `domain/cursor_sdk_recovery.py` y
`../schemas/scheduler-cursor-sdk-reconciliation-record-v1.json` exige un
único candidato nativo y excluye los otros vínculos de uso en ese registro.
Se omite al serializar registros antiguos. `application/cursor_usage.py`
verifica digest, publicador, origen, despachos, agente, run, intención de
envío y journal, y comprueba de nuevo los contadores. La ingesta y el
backfill en `application/usage_ingestion.py` y
`application/usage_backfill.py` mantienen el diagnóstico en el hecho
lógico sin modificar la observación seleccionada.

`test_r17_r18_recovered_diagnostics` compara `only_wait`, `only_get` y
`only_absent` con cierre ordinario e interrupción en
`reconciliation_record`. Con replay vacío y solo `total_tokens=20`, las
dos primeras variantes conservan `invalid_cursor_usage_evidence`, los 12
parciales originales y sus vínculos, incluso tras reinicio, reingesta
inversa, backfill y reconstrucción. Sin acumulado no se diagnostica
invalidez. En una copia con metadatos alterados, la recuperación rechaza
el digest y mantiene los 12. Un envío y una inferencia. Grupos 3, A4 y F.

### Comandos de la décima corrección

Desde la raíz del checkout con el entorno efímero descrito en
«Aislamiento y comandos». HOME y XDG temporales, uv sin red, repositorios,
artefactos protegidos y SQLite de prueba. Solo se usaron proveedores
sintéticos. Se preservaron las barreras y los tiempos de espera.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# 1
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r01_r20_launch_evidence and (launch_lf or launch_tail)' --tb=short
# 2
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r01_partial_window and (nopayload or notimestamp)' --tb=short
# 3
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r17_r18_recovered and only_' --tb=short
# 4
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k r13_active_abort_checkpoint --tb=short
# 5
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'launch_lf or launch_tail or nopayload or notimestamp' --tb=short
# U
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py -k valid_metadata_only_launch --tb=short
# Contratos y regresiones
# A1
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27'
# A2
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)'
# A3
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)'
# A4
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered'
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# E
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py -k 'phase31_2_evidence or test_r01_r20_launch_evidence or test_r01_partial_window and (nopayload or notimestamp)' --tb=short
# F
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'r13_active_abort or r17_r18_recovered or killed_sdk_stream' --tb=short
# G
uv run --extra dev pytest -q tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase30_1_usage_ingestion.py -k 'abort_active_sdk or killed_abort_reconciliation or f05_stream_usage_survives or deadline_usage_stays or active_inference_cancellation or s03_deadline' --tb=short
# Comparación de las colecciones al completar las pruebas
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py --collect-only | grep '^tests/' | sort > "$HOME/contract13final"
{
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k '(phase31_2_evidence and not valid_metadata_only_launch) or phase31_1 or r01_stdout or r25 or r26 or r27' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py -k valid_metadata_only_launch --tb=short --collect-only
} | grep '^tests/' | sort > "$HOME/groups13final"
diff -u "$HOME/contract13final" "$HOME/groups13final" && wc -l "$HOME/groups13final"
uniq -d "$HOME/groups13final" | wc -l
```

### Resultados de la décima corrección

Los grupos 1–5 y U corresponden a reproducciones y controles. Los
recuentos incluyen las variantes disponibles en cada ejecución.

| Grupo | Antes del ajuste correspondiente | Tras el ajuste |
| --- | --- | --- |
| 1 | R-01, 4 fallos y 4 controles aprobados en 33,25 s. | Incluido en 5 y E. |
| 2 | R-01, 8 fallos y 4 controles aprobados en 50,34 s. | Incluido en 5 y E. |
| 3 | R-17, 4 fallos y 2 controles aprobados en 25,25 s. | 6 aprobadas en 29,48 s y 6 en 31,42 s al añadir la copia alterada. |
| 4 | R-18, 4 fallos y 2 controles aprobados en 19,55 s. | 6 aprobadas en 19,23 s. |
| 5 | Repetición conjunta de 1 y 2. | 20 aprobadas en 81,41 s. |
| U | Tras 55 controles aprobados, 3 casos adicionales perdieron la base en 0,80 s. El caso de cabecera aislada falló en 0,18 s. | 58 aprobadas en 0,63 s y 59 en 0,50 s al conservar la cabecera válida. |

La primera ejecución de A1–A4, B y C se interrumpió antes del resumen.
D pasó 110 casos en 56,45 s. Se repitieron los siete grupos completos.
Al arrancar esa repetición había 426 identificadores en A1–A4. El caso
unitario de cabecera aislada se añadió después y se ejecutó en U y E.
La comparación final de la colección incluyó ese caso una sola vez.
E, F y G vuelven a ejercitar las rutas modificadas tras el arranque de
las tandas, incluidas las verificaciones del origen lógico del journal
y de exclusión mutua de los vínculos del registro SDK.

| Grupo | Contrato o regresión | Resultado |
| --- | --- | --- |
| A1 | Evidencia, 31.1, R-01, R-25, R-26 y R-27 | 152 aprobadas en 634,40 s. |
| A2 | Fallos, cierres y conciliación SDK | 93 aprobadas en 503,71 s. |
| A3 | Atribución y continuidad de Codex, evidencia SDK | 111 aprobadas en 683,96 s. |
| A4 | Ventanas parciales y diagnóstico en conciliación | 70 aprobadas en 505,22 s. |
| B | Ingesta 30.1, SDK 25.4 y 25.8, capacidad 27.2 | 135 aprobadas en 668,44 s. |
| C | SDK 25.6 y 25.3, backfill, estadísticas y restauración SQLite | 43 aprobadas en 388,09 s. |
| D | Abortos, recuperación, timeouts, almacenamiento y esquemas | 110 aprobadas en 57,80 s. |
| E | Evidencia unitaria y captura de Codex tras los últimos ajustes | 97 aprobadas en 281,99 s. |
| F | Aborto activo, pérdida del worker, conciliación y evidencia alterada | 41 aprobadas en 296,81 s. |
| G | Recuperación, interrupción y cancelación en 25.3, 25.4 y 30.1 | 6 aprobadas en 29,97 s. |

Resultado final de las selecciones en aislamiento. Pasaron 427 casos
distintos del contrato de 31.2 y 31.1 y 288 regresiones adicionales de
B, C y D, en total 715. La comparación de la colección no mostró diferencias
ni identificadores duplicados. Las repeticiones E, F y G se solapan con
estas pruebas y quedan fuera del recuento. La suite global y la revisión
independiente siguen pendientes de integración.

### Esquemas, formato, tipos, documentación y diffs

```bash
source /tmp/tmp.0aUAhuGW3X/env
uv run python - <<'PY'
import json
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
schema_path("scheduler-cursor-sdk-reconciliation-record-v1.json").write_text(json.dumps({**CursorSdkReconciliationRecordV1.model_json_schema(),"$schema":"https://json-schema.org/draft/2020-12/schema"},indent=2,ensure_ascii=False)+"\n")
PY
uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check --fix tests/integration/test_phase31_2_failures.py
set -e
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

Se mantuvo la declaración Draft 2020-12 al regenerar el esquema. Se
corrigieron I001 en las importaciones de la prueba nueva y el uso de
un ID opcional en la validación del turno detectado por mypy. Los cinco
esquemas pasaron la validación y la comparación con sus modelos. Pasaron
Ruff, formato de 449 archivos, mypy de 235 archivos y MkDocs estricto.
Material mostró el aviso sobre MkDocs 2.0. MkDocs enumeró páginas de
incidentes que no figuran en la navegación. Pasaron los tres controles
de integridad del diff. No se modificó manualmente el índice.

## Undécima corrección de 31.2

Se verificaron los prerrequisitos y las decisiones del contrato compartido.
No hay otra OpenQuestion pendiente para F-01–04. Las rutas de producción
que siguen son relativas a `src/ai_dev_loop/scheduler/`. Las reproducciones
usan `tests/integration/test_phase31_2_failures.py`. Se actualizaron los
ejemplos de `docs/referencia/cli.md` y la descripción de evidencia en
`docs/operacion/estado-artefactos.md`. Se conservan DUX-06/09, las
consultas modernas desde SQLite y las reglas de recuperación y reserva.

### R-01 corregido · F-01/02

La corrección anterior conservaba los registros estables anteriores a
una línea dañada. Con JSON válido, la rama sin tarea activa de
`application/codex_rollout.py::_interval` solo examinaba el contador
externo mientras aún no había identificado el turno. Tras el cierre,
`target` seguía asignado y el contador ajeno quedaba fuera de esa prueba.
El cierre sin medición podía habilitar el acumulado de stdout.

Ahora, si falta una medición de la tarea, el lector contrasta los
contadores externos hasta el fin del worker con el extremo disponible,
incluido el origen del primer turno. Si el contador avanza, el camino
existente de `capture` comprueba la estabilidad del archivo y comunica
`codex_rollout_global_gap` antes de aceptar un cierre basado en stdout.
`application/codex_usage.py` ya excluye esa resta al materializar. Se
conservan el extremo medido en la tarea, las notificaciones compatibles
sin incremento, el anclaje del sucesor y los límites de lectura privados.

En `test_r01_after_close` el CLI falso cierra el turno explícito y emite
un contador con otro ID de turno, total 130 o 140, último uso 40 y stdout
de sesión 140. Antes se atribuían 140 al arrancar y 40 al reanudar.
Para implementador y revisor se obtienen `[unknown]` y `[100, unknown]`.
Los controles con cuota repetida o extremo propio 140 seguido por lectura
ajena 180 conservan `[140]` y `[100, 40]`. Se comprueban CLI, orden inverso,
check, apply, reanudación, repetición y reconstrucción sin rollout.
Cuando ninguna contribución tiene cifra, el total público queda nulo.
Un cero acreditado sigue siendo cero.

### R-17 corregido · F-03/04

La corrección anterior protegía diagnósticos sin una observación nueva.
Quedaban dos transiciones en las que la evidencia ya estaba autenticada.

- En `application/usage_backfill.py::_collect_reconcile_publications`,
  adoptar la primera cifra reemplazaba la lista anterior de diagnósticos.
  Ahora se conserva `invalid_cursor_usage_evidence`, como hace
  `application/usage_ingestion.py::merge_usage_snapshot` en vivo.
  Con envío vacío, deadline, replay vacío fallido y un get_run con solo
  `total_tokens=20`, el bloqueo `cursor_sdk_native_unavailable` mantiene la
  reserva y la cobertura desconocida. Tras el aborto, la lectura válida
  acredita 20 completos y libera la reserva. Antes, al reconstruir se
  perdía el diagnóstico tanto con publicación normal como interrumpida.
- En `application/cursor_usage.py::sdk_event_parts`, devolver enseguida
  cuando no había offsets aceptados omitía los eventos rechazados. Se
  comprueban también en ese caso los metadatos verificados por
  `application/token_usage_query.py::_load_published_observations`.
  Se rechazan eventos válidos sin el vínculo de offsets y se conserva
  la señal de lecturas inválidas. Con un evento que solo trae
  `total_tokens=8` y get_run válido de 20, antes se perdía el diagnóstico
  al interrumpir tras `reconciliation_record`. Ahora ambos modos conservan
  20 parciales y el diagnóstico. Sin eventos se obtienen 20 completos y
  ningún aviso de evidencia inválida.

`test_r17_first_total` verifica una inferencia y un envío, una sola
observación del publicador de conciliación, ID, procedencia, hashes,
cobertura y diagnóstico en vivo, al reiniciar y al reconstruir una copia
sin hechos ni observaciones derivados de Cursor. Repite la ingesta en orden
inverso y el backfill. Se consulta con los artefactos ausentes. Alterar
los metadatos en otra copia da `usage_observation_integrity_error` y no
acredita cifra ni diagnóstico de uso inválido. La captura y el registro
de conciliación ya fijaban los vínculos necesarios. No cambian esquemas,
propiedad, umbrales ni política operativa. El grupo A4 conserva además
los controles anteriores con prefijo de 12.

### Comandos y reproducciones

Desde la raíz, con HOME y XDG temporales, entorno existente sin descarga
ni sincronización, proveedores falsos, repositorios y bases de prueba.
El archivo temporal de entorno contenía estas instrucciones.

```bash
export HOME=$(dirname "${BASH_SOURCE[0]}")
export UV_CACHE_DIR=$HOME/uv XDG_CONFIG_HOME=$HOME/config XDG_STATE_HOME=$HOME/state XDG_DATA_HOME=$HOME/data XDG_CACHE_HOME=$HOME/cache UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT=$HOME/venv PYTHONPATH=$PWD/src TMPDIR=/tmp TMP=/tmp TEMP=/tmp
unset CODEX_HOME CURSOR_API_KEY OPENAI_API_KEY
export UV_NO_SYNC=1
```

```bash
source /tmp/tmp.0aUAhuGW3X/env
# Reproducciones antes y después del arreglo
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k r01_after_close --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k r17_first_total --tb=short
# Formato y comprobación inicial
uv run python -m ruff format $(git diff --name-only | grep '\.py$')
uv run python -m ruff check src tests
```

R-01 falló en 8 casos y pasó 8 controles en 44,59 s. Tras el cambio
pasaron los 16 en 83,59 s. R-17 falló en los tres casos descritos y
pasó los tres controles en 23,87 s. Pasaron los 6 en 40,56 s y otra
vez en 48,68 s con las aserciones de reserva y alteración de metadatos.

### Contratos y regresiones

A1–A4 dividen la selección obligatoria de 31.2 y 31.1. B cubre la segunda
selección obligatoria. C y D amplían conciliación, recuperación, abortos,
timeout, persistencia, backfill, restauración y esquemas.

```bash
source /tmp/tmp.0aUAhuGW3X/env
# A1
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27'
# A2
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)'
# A3
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)'
# A4
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered or r01_after_close or r17_first_total'
# B
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
# C
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase25_3_sdk_recovery.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_3_database_only_restore.py
# D
uv run --extra dev pytest -q tests/unit/scheduler/test_phase17_6_abort.py tests/unit/scheduler/test_phase17_6_abort_corrections.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase27_4_implementer_timeout_retry.py tests/unit/scheduler/test_schema.py tests/unit/scheduler/test_schema_readonly_historical.py tests/unit/integration_api/test_phase25_4_historical_usage.py
# Comparación de los IDs recogidos con la selección sin filtros
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py --collect-only | grep '^tests/' | sort > "$HOME/contract14"
{
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_evidence or phase31_1 or r01_stdout or r25 or r26 or r27' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_f0 or test_r07 or test_r12 or test_r09 or test_r13 or test_r22)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'phase31_2_failures and (test_r01_r or test_r20 or test_r18)' --collect-only
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py -k 'r01_partial_window or r17_r18_recovered or r01_after_close or r17_first_total' --collect-only
} | grep '^tests/' | sort > "$HOME/groups14"
diff -u "$HOME/contract14" "$HOME/groups14" && wc -l "$HOME/groups14"
uniq -d "$HOME/groups14" | wc -l
```

La colección devolvió los mismos 449 IDs y cero duplicados.

| Grupo | Pruebas aprobadas | Duración |
| --- | ---: | ---: |
| A1 | 153 | 602,33 s |
| A2 | 93 | 452,13 s |
| A3 | 111 | 657,97 s |
| A4 | 92 | 528,23 s |
| B | 135 | 640,01 s |
| C | 43 | 343,40 s |
| D | 110 | 61,61 s |

Pasaron las 737 pruebas de los siete grupos. Las reproducciones y las
repeticiones focalizadas ya están incluidas en la cobertura de A4 y se
cuentan una sola vez. No hubo que repetir grupos ni cambiar los tiempos
de espera.

### Validación de esquemas, código y documentación

```bash
source /tmp/tmp.0aUAhuGW3X/env
set -e
uv run python - <<'PY'
import json
from jsonschema import Draft202012Validator
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, StoppedRolloutV1
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery
for name, model in [
    ("codex-usage-boundary", CodexBoundary),
    ("codex-usage-stopped", StoppedRolloutV1),
    ("cursor-sdk-reconciliation-record", CursorSdkReconciliationRecordV1),
    ("cursor-usage-checkpoint", SdkUsageCheckpoint),
    ("cursor-usage-discovery", SdkUsageDiscovery),
]:
    data = json.loads(schema_path(f"scheduler-{name}-v1.json").read_text())
    Draft202012Validator.check_schema(data)
    data.pop("$schema", None)
    assert data == model.model_json_schema(), name
    print(name, "OK")
PY
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check && git diff --cached --check && git diff HEAD --check
```

Pasaron las cinco validaciones Draft 2020-12 y la comparación con los
modelos, Ruff, la comprobación de formato de 449 archivos, mypy sobre
235 archivos, MkDocs estricto y los tres controles de diff. Material
mostró el aviso de MkDocs 2.0 y MkDocs enumeró páginas de incidentes
fuera de la navegación. El índice sigue bajo control del orquestador.

## Duodécima corrección de 31.2

Se importó la instantánea Astra 31.2 sobre `42768ef` tras comprobar
`sha256sum` `5b5a39bfae69df14570723d0f5c8d6771f23e447d2c413ab032a2502f92171b7`.
Los inputs del plan no se modificaron. Se conservó R-01. Esta ronda cierra
solo R-14 y R-17. Sin 31.3, 31.4, mantenimiento, proveedores reales ni
staging manual.

### R-14 corregido · F-01/02

En `application/codex_rollout.py::_interval`, la primera notificación
global de una sesión nueva encontraba la línea base vacía y marcaba
`global_update`. Eso impedía inicializar el origen cero autenticado,
aunque el aviso fuera compatible con ese origen. La corrección anterior
solo cubría avisos repetidos contra una línea base ya medida.

Ahora, si no hay prefijo de reanudación ni extremo previo, el lector
compara el aviso con el origen cero de la sesión nueva. Un aviso a cero
compatible actualiza el extremo sin clasificar consumo global. Un aumento
real, una sesión reanudada o contadores contradictorios conservan las
restricciones anteriores.

`test_r14_bootstrap_zero_notifications_keep_fresh_origin` cubre el lector
con y sin `last_token_usage`. `test_r14_bootstrap_zero_quota` cubre ambos
roles, éxito y fallo de cuota, el control de aumento previo a 130 y la
ausencia de medición. Antes del cambio, dos avisos a cero dejaban
`[unknown]` o `[10]` en lugar de `[140]`. Tras el cambio ambos roles
conservan 140. El aumento a 130 sigue aportando solo 10. Sin medición el
consumo permanece desconocido. Replay, orden inverso y reconstrucción
SQLite conservan el resultado.

### R-17 corregido · F-03/04

La captura rechazaba un total de `wait()` con `reasoning_tokens="unknown"`.
`_safe_cursor_usage_metadata` convertía esa cadena en nulo, y la
relectura aceptaba el nulo como categoría opcional omitida. El total
rechazado de 18 pasaba a competir con los 20 verificados de `get_run()`.

La captura registra ahora el rechazo de cada total terminal y de cada
evento de stream antes de sanitizar. Los metadatos protegidos guardan
`usage_rejected`, `get_run_usage_rejected` o `rejected` sin persistir la
cadena inválida. `application/cursor_usage.py` omite esos candidatos al
revalidar totales y retira el offset rechazado igual que la captura.
Un razonamiento omitido o un cero explícito siguen siendo válidos. Dos
totales válidos contradictorios siguen en conflicto.

`test_r17_sanitized_terminal` usa SDK falso, un solo envío, stream vacío,
`get_run()` a 20 y `wait()` a 18 con razonamiento `"unknown"`. Antes,
la cobertura quedaba desconocida, sin observaciones importadas, y la
reconstrucción informaba `usage_observation_integrity_error`. Después,
los 20 permanecen parciales con `invalid_cursor_usage_evidence` y la
misma procedencia en cierre normal, interrupción tras
`reconciliation_record`, reinicio, ingesta inversa y backfill repetido.
Los controles de contador obligatorio malformado y razonamiento numérico
inválido conservan 20 parciales. Ningún metadato `sdk-metadata.json`
contiene la cadena `unknown`.

### Comandos y reproducciones

Desde la raíz, con HOME y XDG temporales, entorno existente sin descarga
ni sincronización, proveedores falsos, repositorios y bases de prueba.

```bash
export HOME=$(dirname "${BASH_SOURCE[0]}")
export UV_CACHE_DIR=$HOME/uv XDG_CONFIG_HOME=$HOME/config XDG_STATE_HOME=$HOME/state XDG_DATA_HOME=$HOME/data XDG_CACHE_HOME=$HOME/cache UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT=$HOME/venv PYTHONPATH=$PWD/src TMPDIR=/tmp TMP=/tmp TEMP=/tmp
unset CODEX_HOME CURSOR_API_KEY OPENAI_API_KEY
export UV_NO_SYNC=1
```

```bash
# Reproducciones antes del arreglo
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py -k r14_bootstrap --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r14_bootstrap_zero_quota and IMPLEMENTER and (zeros or quota_last or external)' --tb=line
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r17_sanitized_terminal and (sanitized_reasoning or contradictory or omitted_reasoning) and not lost' --tb=line
# Tras el arreglo
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py -k r14 --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r14_bootstrap_zero_quota or test_r17_sanitized_terminal' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r27_independent_offsets or test_r17_sanitized_terminal or test_r17_first_total or test_r17_r18' --tb=short
```

R-14 unitario falló en 2 casos y pasó 2 controles en 0,50 s. R-14 de
integración falló en 3 casos y pasó el control externo en 17,12 s. R-17
falló en los dos modos de `sanitized_reasoning` en 34,24 s; el control
de razonamiento omitido pasó. Tras el cambio pasaron 6 unitarias R-14
en 0,19 s y las 24 regresiones nuevas en 64,57 s. Tras ajustar la
retirada de offsets rechazados pasaron 56 casos R-17/R-18/R-27 en
195,42 s.

### Contratos y regresiones

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase30_2_usage_backfill.py
uv run --extra dev pytest -q tests/integration/test_phase25_3_sdk_recovery.py -k 'killed or failed_worker or abort_reconciliation or abort_active_sdk_send'
uv run --extra dev pytest -q tests/integration/test_phase25_6_sdk_busy.py tests/integration/test_phase30_2_database_statistics.py tests/unit/scheduler/test_schema.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
git diff --check && git diff --cached --check && git diff HEAD --check
```

| Orden | Resultado |
| --- | --- |
| 1 | 477 aprobadas en 1373,90 s. Incluye R-01 y las regresiones nuevas. |
| 2 | 135 aprobadas en 377,18 s. |
| 3 | 58 aprobadas en 25,19 s. |
| 4 | 5 aprobadas, 12 descartadas por filtro, en 16,62 s. |
| 5 | 33 aprobadas en 88,31 s. |
| 6–8 | MkDocs estricto con código 0, Ruff sin errores, 449 archivos con formato correcto, mypy sin errores en 235 archivos y controles de diff limpios. |

La primera tanda de contratos 31.2/31.1, anterior al ajuste de offsets
rechazados, terminó con 4 fallos R-27 y el resto aprobado. Esos 4 casos
pasaron en la repetición focalizada y en la tanda completa posterior.
Las cinco validaciones Draft 2020-12 coincidieron con sus modelos.
Material mostró el aviso de MkDocs 2.0. El índice sigue bajo control
del orquestador.

## Decimotercera corrección de 31.2

Se conservaron el plan aprobado, los inputs congelados, R-01, R-14 y el
trabajo ya preparado de la ronda anterior. No se reaplicó la instantánea
Astra. Esta ronda cierra R-17 y R-28. Sin 31.3, 31.4, mantenimiento,
proveedores reales ni staging manual.

### R-17 corregido · F-03/04

La corrección anterior guardaba `get_run_usage` solo cuando
`observed_usage != terminal_usage`. Esa comparación usa la igualdad de
diccionarios de Python, que compara valores con `==`. En Python,
`0 == False` y `0 == 0.0`. Un `get_run()` válido de 20 con
`reasoning_tokens=0` y un `wait()` del mismo total con
`reasoning_tokens=False` o `0.0` se consideraban el mismo origen. La
captura conservaba solo `usage`, tomado de `wait()`. Si `wait()` era el
origen inválido, `usage_rejected` descartaba el único total publicado y
el 20 verificado desaparecía. Si se invertían las fuentes, quedaba el
total válido de `wait()` y se perdía `invalid_cursor_usage_evidence`.
La ronda anterior cubrió cadenas como `"unknown"`, cuyos diccionarios
sí diferían tras sanitizar, y no ejercitó tipos numéricos distintos con
el mismo valor de igualdad.

`_sdk_capture_payload` conserva ahora ambos orígenes siempre que
`get_run()` y `wait()` aporten un total, cada uno con su propio rechazo
registrado antes de sanitizar. La igualdad de diccionarios ya no decide
si una fuente existe.

`test_r17_equal_terminal_types` usa SDK falso, un solo envío,
`reasoning_tokens` `False` o `0.0`, fuentes en ambos órdenes, stream
vacío o un evento válido de 12, cierre normal e interrupción tras
`reconciliation_record`. El comando previo al arreglo registró 7
fallos, 8 aprobados y 391 descartados en 55,24 s. Esa salida cubre 15
resultados; el resultado del caso 16 no está en esa evidencia. Una
recolección posterior del mismo filtro selecciona los 16 nodos. Tras
el cambio, los 16 formaron parte de las 40 regresiones aprobadas y
conservan exactamente 20 parciales, el diagnóstico y la misma
procedencia en reinicio, ingesta inversa, backfill repetido y
reconstrucción SQLite. Los 12 controles de
`test_r17_sanitized_terminal` siguen distinguiendo razonamiento
omitido, cero explícito y totales contradictorios.

### R-28 corregido · F-03/04

`integrations/cursor_sdk/adapter.py::_safe_payload` omitía un
`reasoning_tokens` de tipo cadena. El runner recibía un sobre ya
sanitizado y `_cursor_usage_rejected` veía un evento con razonamiento
omitido, que es válido. Un evento de 30 con `reasoning_tokens="unknown"`
aportaba 30 parciales en conflicto con el total verificado de 20, o 42
si había además un evento válido de 12. Un único evento malformado de
12 podía quedar como cobertura completa.

El adaptador omite el valor no numérico y marca `rejected: true` en el
mismo objeto de uso, sin persistir la cadena ni la credencial.
`normalize_cursor_usage` rechaza esa marca. El checkpoint del journal
deja `native: null`. La captura, el replay de metadatos, la ingesta y
la reconstrucción retiran el offset y conservan solo las
contribuciones verificadas de forma independiente.

`test_r28_sanitized_stream_rejection` parametriza `lost`, `live` y
tres casos: 2 × 2 × 3 = 12 nodos, no 24. En la rama `live` el
parámetro `lost` no interrumpe, porque el cierre en vivo no escribe
`reconciliation_record`. La interrupción tras ese registro solo ocurre
en replay con `lost=True`. Antes del cambio, el filtro `alone`
ejecutó 4 nodos, todos con 30 en lugar de 20, en 13,40 s. Tras el
cambio, esos 12 casos formaron parte de las 40 regresiones aprobadas
en 148,20 s, junto con 16 de R-17 y 12 controles sanitizados.
`test_safe_payload_marks_non_numeric_usage_without_persisting_the_value`
comprueba el rechazo privado, el razonamiento omitido, el cero
explícito y la redacción de la credencial.
`test_u01_cursor_rejects_privacy_safe_stream_rejection_flag` rechaza la
marca aunque los contadores restantes sean válidos. Esa corrección
dejó abierta la dependencia del orden de campos descrita en la ronda
siguiente.

### Comandos y reproducciones

Desde la raíz, con el entorno aislado de la ronda anterior, HOME y XDG
temporales, proveedores falsos, repositorios y bases de prueba.

```bash
# Reproducciones antes del arreglo
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r17_equal_terminal_types and not reverse and not stream and not lost' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r28_sanitized_stream_rejection and alone and not live and not lost' --tb=short
# Tras el arreglo
uv run --extra dev pytest -q tests/unit/test_phase25_1_sdk_adapter.py::test_safe_payload_marks_non_numeric_usage_without_persisting_the_value tests/unit/scheduler/test_phase25_4_token_usage.py::test_u01_cursor_rejects_privacy_safe_stream_rejection_flag --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r17_equal_terminal_types or test_r28_sanitized_stream_rejection or test_r17_sanitized_terminal' --tb=short
```

La salida previa de R-17 registró 7 fallos y 8 aprobados en 55,24 s,
sin el resultado de un decimosexto caso. El filtro `-k` no recortó
parámetros en la recolección posterior, que selecciona 16 nodos.
R-28 ejecutó 4 nodos `alone` y falló los 4 en 13,40 s; el filtro
`not live` y `not lost` no recortó porque esos nombres no aparecen en
el identificador parametrizado. Tras el cambio pasaron las 2
unitarias nuevas en 0,26 s y 40 regresiones en 148,20 s: 16 de
`test_r17_equal_terminal_types`, 12 de
`test_r28_sanitized_stream_rejection` y 12 de
`test_r17_sanitized_terminal`.

### Contratos y regresiones

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/unit/test_phase25_1_sdk_adapter.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/integration/test_phase25_4_token_usage.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/integration/test_phase25_3_sdk_recovery.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/integration/test_phase30_1_usage_ingestion.py
uv run --extra dev pytest -q tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase30_2_database_statistics.py tests/unit/scheduler/test_schema.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
git diff --check && git diff --cached --check && git diff HEAD --check
```

| Orden | Resultado |
| --- | --- |
| 1 | 505 aprobadas en 1484,45 s. Incluye R-01, R-14 y las regresiones nuevas. |
| 2 | 70 aprobadas en 109,47 s. Adaptador SDK y uso 25.4. |
| 3 | 26 aprobadas en 89,69 s. Recuperación SDK. |
| 4 | 41 aprobadas en 90,38 s. Ingesta y backfill. |
| 5 | 77 aprobadas en 181,01 s. No-progress, deltas, estadísticas y esquema. |
| 6–8 | MkDocs estricto con código 0, Ruff sin errores, 449 archivos con formato correcto, mypy sin errores en 235 archivos y controles de diff limpios. |

Material mostró el aviso de MkDocs 2.0 y MkDocs enumeró páginas de
incidentes fuera de la navegación. El índice sigue bajo control del
orquestador.

## Decimocuarta corrección de 31.2

Se conservaron el plan aprobado, los inputs congelados, R-01, R-14,
R-17 y el trabajo ya preparado. No se reaplicó la instantánea Astra.
Esta ronda cierra R-28 y R-29. Sin 31.3, 31.4, mantenimiento,
proveedores reales ni staging manual.

### R-28 corregido · F-03/04

`_safe_payload` escribía `rejected=True` en el mismo diccionario que
después copiaba propiedades del proveedor. Un campo posterior
`rejected=False` sustituía esa marca. La corrección anterior no
reservó el resultado de validación: lo publicó como una clave más del
objeto sanitizado y no ignoró un `rejected` aportado por el
proveedor. El orden `reasoning_tokens="unknown"` seguido de
`rejected=False` convertía de nuevo el evento malformado en un total
aparentemente válido.

El adaptador ahora descarta cualquier `rejected` del proveedor,
acumula el rechazo en una variable local y escribe la marca interna
después de copiar el resto de campos. Un `rejected=True` del
proveedor tampoco fabrica el rechazo. Se mantienen la omisión de
cadenas no numéricas, la redacción de credenciales y la validación
estricta de enteros, booleanos y flotantes.

Antes del arreglo, la unitaria del adaptador aceptó `rejected is
False` cuando el campo falso iba detrás de la categoría inválida.
`test_r28_provider_rejected_cannot_override` con
`malformed_then_false` registró 30 en vivo, replay e interrupción
tras `reconciliation_record`, 3 fallos en 13,59 s. El orden inverso
`false_then_malformed` ya conservaba 20 en 4,38 s. Tras el cambio
pasaron 6 casos de ambos órdenes y 4 controles de razonamiento
omitido, cero explícito, extensión ajena con `rejected=True` y offset
válido independiente, en 34,52 s. Los controles válidos cierran en 20
completos; el offset independiente con el evento malformado conserva
20 parciales e `invalid_cursor_usage_evidence`. Un envío, procedencia
estable, reinicio, ingesta inversa, backfill y reconstrucción SQLite.
Ningún JSON o JSONL persistido contiene `unknown`.

### R-29 corregido

La evidencia de la decimotercera corrección atribuía 24 casos a
`test_r28_sanitized_stream_rejection`, que recoge 12, y trataba
`lost` como interrupción también en vivo. El desglose previo de R-17
decía 7 fallos y 8 aprobados junto a 16 casos. Esas frases quedan
corregidas arriba con la salida disponible y con el resultado
ausente del decimosexto caso previo.

### Comandos y reproducciones

```bash
# Antes del arreglo
uv run --extra dev pytest -q tests/unit/test_phase25_1_sdk_adapter.py::test_safe_payload_marks_non_numeric_usage_without_persisting_the_value --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r28_provider_rejected_cannot_override and malformed_then_false and not lost' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r28_provider_rejected_cannot_override and false_then_malformed and False-False' --tb=line
# Recuento de nodos
uv run --extra dev pytest --collect-only -q tests/integration/test_phase31_2_failures.py -k 'test_r17_equal_terminal_types'
uv run --extra dev pytest --collect-only -q tests/integration/test_phase31_2_failures.py -k 'test_r28_sanitized_stream_rejection'
# Tras el arreglo
uv run --extra dev pytest -q tests/unit/test_phase25_1_sdk_adapter.py::test_safe_payload_marks_non_numeric_usage_without_persisting_the_value tests/unit/scheduler/test_phase25_4_token_usage.py::test_u01_cursor_rejects_privacy_safe_stream_rejection_flag --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py -k 'test_r28_valid_stream_controls or test_r28_provider_rejected_cannot_override' --tb=short
```

### Contratos y regresiones

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/unit/test_phase25_1_sdk_adapter.py tests/unit/scheduler/test_phase25_4_token_usage.py tests/integration/test_phase25_4_token_usage.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_3_sdk_dispatch_uncertainty.py tests/integration/test_phase25_3_sdk_recovery.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/integration/test_phase30_1_usage_ingestion.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
uv run python -m ruff check src tests && uv run python -m ruff format --check src tests && uv run python -m mypy src
git diff --check && git diff --cached --check && git diff HEAD --check
```

| Orden | Resultado |
| --- | --- |
| 1 | 515 aprobadas en 1509,16 s. Incluye R-01, R-14, R-17 y las regresiones nuevas. |
| 2 | 70 aprobadas en 109,34 s. Adaptador SDK y uso 25.4. |
| 3 | 26 aprobadas en 90,20 s. Recuperación SDK. |
| 4 | 41 aprobadas en 89,96 s. Ingesta y backfill. |
| 5–7 | MkDocs estricto con código 0, Ruff sin errores, 449 archivos con formato correcto, mypy sin errores en 235 archivos y controles de diff limpios. |

Material mostró el aviso de MkDocs 2.0. El índice sigue bajo control
del orquestador.

## Pendientes y límites

La suite completa queda para integración y la revisión independiente sigue
pendiente. Ninguna acción de producción, instalación de driver, proveedor
real, timer, hook, retención, mantenimiento, staging manual ni publicación
Git. Se excluyeron la auditoría histórica de 31.3 y la publicación o
restauración de 31.4. La intervención de Beelink conserva su autorización
independiente.
