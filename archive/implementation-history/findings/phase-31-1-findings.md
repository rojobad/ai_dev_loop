# 31.1 · Codex por intento

23/12/2026 · Rama `codex/phase-31-1-astra-approved` en `a1de9ae`.
[Plan 31.1](../plans/phase-31-1-codex-deltas.md) y
[contrato común](../plans/phase-31-token-accounting.md).

El operador aprobó las decisiones 1–3. No quedan OpenQuestions de 31.1.
La base incluye `61223f8`, las migraciones 21/22 y la API 1.13.
Se verificaron la captura de `turn.completed`, la suma en `_aggregate_scope`,
la entrada `collect_direct` y el literal compartido `provider-usage-v1`.
El esquema libre era 23. Se conserva el preflight actual.

## Evidencia por contrato

Las rutas Python de la tabla son relativas a `src/ai_dev_loop/`. Las pruebas
nuevas están en `tests/unit/scheduler/test_phase31_1_deltas.py` y
`tests/integration/test_phase31_1_usage.py`.

| ID | Ruta de producción | Prueba y resultado observado |
| --- | --- | --- |
| D-01 | `scheduler/codex_attempt_runner.py`, `scheduler/codex_implementer_attempt_runner.py`, `scheduler/application/token_usage_capture.py`, `scheduler/application/codex_usage.py` | `test_d01_d02_d04_successor_uses_previous_outside_filter` ejecutó ambos roles con CLI falsa, bloqueo y sucesor mediante `ImplementerRetryService.retry`. El reintento de la misma iteración conserva sesión y tiene intento propio. `test_d01_conflicting_thread_and_mixed_format_are_unverified` rechaza evidencia contradictoria. La respuesta pública omite las identidades y sus claves opacas. |
| D-02 | `scheduler/domain/codex_usage.py` y normalización existente en `scheduler/domain/token_usage.py` | Los acumulados 100, 160 y 210 producen 100, 60 y 50. La última entrada es 36 y la salida 14. Caché leída 12, escrita 3 y razonamiento 5. Las pruebas unitarias cubren cero, campos ausentes, tipos, desbordamiento, contradicción, duplicado de instantánea, cambio de formato, sesión ajena y descenso. `test_d02_failure_gap_does_not_transfer_cost` mide 150 en el linaje con hueco, con 50 en el sucesor. |
| D-03 | `scheduler/infrastructure/migrations/0023_codex_usage.sql`, `scheduler/infrastructure/sqlite_store.py`, `scheduler/infrastructure/codex_usage.py`, `scheduler/application/usage_ingestion.py`, `schemas/scheduler-codex-usage-boundary-v1.json` y `schemas/scheduler-codex-usage-revision-v1.json` | `test_d03_reversed_commit_ack_replay_and_integrity` cubre interrupciones antes de commit y ack, fallo de escritura, deuda, orden inverso, replay, corrupción y conflicto de digest. Quedan cinco revisiones y tres selecciones. `test_d03_late_discontinuity_replaces_dependent_projection` comprueba la propagación atómica. `test_d03_d04_real_v22_migration_and_mixed_cohort` crea SQLite con el escritor de `git archive 61223f8`, interrumpe la migración, reabre y compara íntegramente las filas v1. |
| D-04 | `scheduler/application/token_usage_query.py`, `dashboard/adapters/token_usage_read.py`, `dashboard/domain/token_analytics.py`, `integration_api/run_service.py` y `integration_api/dashboard_service.py` | CLI, inspect, `integration dashboard token-usage` y `DashboardHttpDispatcher` devuelven 50 en directo y 210 en linaje o cohorte, con SQLite restaurado y fuentes prohibidas. Las hojas de 24, 12, 9 y 5 suman 50. La cohorte mixta excluye los 165 históricos y muestra 260 con cobertura parcial. `test_d04_sequence_zero_and_independent_roles` verifica 630 en secuencia y una corrección de cero. Las regresiones 25.4 y 30 verifican Cursor. |
| DUX-06/09 | `dashboard-web/src/dashboard/{tokenCharts.ts,TokenAnalytics.tsx,RunTokenConsumption.tsx}` y `src/ai_dev_loop/dashboard/web_dist/` | Se conserva el filtro local por modelo y rol, la zona IANA, el alcance automático, los límites y el diseño. El texto distingue Historical v1 en cobertura y tooltips. `tokenCharts.test.ts` y `TokenAnalytics.test.tsx` verifican proyección, filtros y refresco. `test_d04_deadline_cli_and_http_in_memory` cubre tres puntos de interrupción por CLI y por el manejador HTTP con transporte en memoria. |

## Comandos y resultados

Se usaron HOME y XDG temporales, cachés locales copiadas, SQLite de prueba,
repositorios temporales, procesos simulados y proveedores falsos. La preparación
equivalente en Bash desde la raíz es la siguiente.

```bash
d=$(mktemp -d)
cp -a ~/.cache/uv "$d/uv"
mkdir -p "$d/.npm"
cp -a ~/.npm/_cacache "$d/.npm/_cacache"
export HOME="$d"
export UV_CACHE_DIR=$HOME/uv XDG_CONFIG_HOME=$HOME/config XDG_STATE_HOME=$HOME/state XDG_DATA_HOME=$HOME/data XDG_CACHE_HOME=$HOME/cache UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT=$HOME/venv PYTHONPATH=$PWD/src TMPDIR=/tmp TMP=/tmp TEMP=/tmp
unset CODEX_HOME CURSOR_API_KEY OPENAI_API_KEY
uv sync --locked --extra dev --no-install-project
export UV_NO_SYNC=1
uv run --no-sync python -m ai_dev_loop.cli scheduler usage --help
uv run --no-sync python -m ai_dev_loop.cli integration dashboard token-usage --help
```

El módulo ejecutable es `ai_dev_loop.cli`. La primera consulta de ayuda
con `python -m ai_dev_loop` falló porque el paquete carece de `__main__`.
Ambas consultas corregidas pasaron. No se instaló el proyecto.

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py -k 'not test_f01_public_deadline_checkpoints_return_narrow_scope_errors' --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_4_token_usage.py tests/integration/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_3_database_only_restore.py tests/unit/scheduler/test_phase27_2_codex_implementer.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_3_database_only_restore.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_3_database_only_restore.py --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase{20_1_reviewer_retry,20_8_sequence_review_retry,23_2_initial_recovery,23_4_sequence_recovery,25_3_sdk_recovery,25_7_sdk_lifecycle,27_5_implementer_failure_recovery,27_6_sequence_implementer_recovery}.py tests/integration/test_phase28_short_names.py -k 'migration or current_schema or schema_v16 or test_cli_inspection_does_not_create_or_migrate_a_ledger' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase30_2_usage_backfill.py -k 'codex or bindings_debt' --tb=short
uv run --extra dev pytest -q tests/unit/integration_api/test_phase25_4_historical_usage.py tests/integration/test_phase25_4_dashboard_compatibility.py --tb=short
```

- **31.1** pasó las 21 pruebas finales. Las rondas anteriores de 15, 19 y 20
  pasaron antes de ampliar la cobertura.
- **Selección obligatoria** obtuvo 39 aprobadas y una fallida.
  `test_f01_public_deadline_checkpoints_return_narrow_scope_errors` de 29.1
  falla en `_reserve_port` al crear un socket IPv4 con `PermissionError: EPERM`.
  Se conservó la prueba original. La repetición sin ese nodo dio 39 aprobadas
  y una deseleccionada. El transporte en memoria valida la respuesta 400 y
  `INVALID_ARGUMENT` sin comprobar el bind de loopback.
- La primera ejecución de esa selección dio 38 aprobadas y dos fallidas.
  La otra aserción de 30.1 esperaba perder el total al quitar la raíz de
  artefactos. Se corrigió a 140 según el contrato SQLite vigente de 30.2/3.
- **Regresiones adicionales** dieron 64 aprobadas y un fallo en la lectura de
  una copia creada durante una modificación del modelo de límite. La copia
  intermedia carecía de `first_snapshot`. La repetición de restauración con
  escritor y lector finales pasó (1/1). La selección previa sin el archivo
  27.2 había dado 59 aprobadas y tres fallidas. Se corrigió la comparación
  contra el vínculo importado, se hizo explícito el formato por turno en las
  simulaciones antiguas y se conservó el subconjunto verificado de turnos
  independientes en deuda. Backfill y restauración pasaron juntos (5/5).
- **Migraciones** pasaron 13 pruebas con 104 deseleccionadas. La compatibilidad
  histórica de API y Dashboard pasó 3/3. La repetición final de Codex y
  deuda pasó 6/6 con 31 deseleccionadas. Los recuentos de las repeticiones
  se solapan.

```bash
export PATH=/home/rodrigo/.local/share/info-funels/toolchains/node-v22.23.4-linux-x64/bin:$PATH
cd dashboard-web
npm ci --offline --no-audit --no-fund
npm ci --offline --ignore-scripts --no-audit --no-fund
npm run typecheck
npm test -- --run src/dashboard/tokenCharts.test.ts src/dashboard/TokenAnalytics.test.tsx src/dashboard/RunTokenConsumption.test.tsx
npm run build
npm test -- --run src/dashboard/tokenCharts.test.ts src/dashboard/TokenAnalytics.test.tsx
cd ..
uv run python -c 'from pathlib import Path; from scripts.hatch_build import validate_phase26_build_inputs; validate_phase26_build_inputs(Path.cwd())'
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
uv run python -m mypy src
uv run python -m ruff check .
uv run python -m ruff format --check .
uv run python -m ruff check src tests
uv run python -m ruff format --check src tests
git diff --check
git diff --cached --check
```

- Node disponible 22.23.4, npm 10.9.9. El proyecto declara Node 24. El primer
  `npm ci` falló con `EPERM` en la verificación de esbuild. La segunda
  preparación offline pasó. TypeScript, 18 pruebas en los dos archivos
  existentes, build y validación del manifiesto pasaron. Vitest no encontró
  un archivo independiente `RunTokenConsumption.test.tsx`. La repetición con
  los dos archivos existentes pasó 18/18, incluido el consumo directo. Vite avisó por
  el tamaño del bundle.
- MkDocs estricto, mypy (232 archivos), Ruff sobre `src tests` (444 archivos
  en formato) y los controles de whitespace pasaron. Ruff global conserva
  dos incidencias previas fuera del cambio, I001 en
  `dashboard-web/e2e/fixture_server.py` y formato en
  `dashboard-web/e2e/token_fixture.py`. Ambos archivos permanecen sin cambios.

## Pendientes y límites

Queda verificar el socket real en un entorno con loopback y repetir el
frontend con Node 24. La suite completa y las pruebas de paquete instalado
corresponden a integración. No se ejecutaron proveedores reales, lecturas
de sesiones locales reales, instalación del driver, operaciones de producción,
cambios de timer o de permisos, staging manual, commit ni publicación de este
checkout. Se mantienen fuera de alcance los rollouts de fallos, el recálculo
histórico y la intervención en Beelink.

## Corrección de revisión F-01 a F-05

Se mantienen las decisiones aprobadas 1–3 y el alcance de 31.1. Se
reprodujeron F-01 a F-04 antes de corregirlos. F-05 se confirmó en el
código y se verificó con datos sintéticos. Las rutas de
producción de F-01 a F-04 parten de `src/ai_dev_loop/scheduler/`. Las rutas
de F-05 parten de `dashboard-web/src/dashboard/`.

| ID y contrato | Cambio comprobado | Evidencia automática |
| --- | --- | --- |
| F-01 · D-01/02 · corregido | `application/token_usage_capture.py` y `application/codex_usage.py` usan la clave opaca de sesión de `domain/codex_usage.py`. En `infrastructure/codex_usage.py` un inicio acumulativo comprueba también los intentos anteriores de otros roles y runs. Una publicación tardía vuelve a evaluar los inicios afectados. La resta sigue la línea de sucesión autorizada por rol. | En `test_reviewer_identity_collision_blocks_instead_of_sharing_implementer_session`, el bloqueo `agent_identity_collision` conserva los originales 100 y 160. La lectura pasó de 260 completos a 100 parciales con `codex_unverified_origin`. En `test_d04_sequence_zero_and_independent_roles` las fases con identidades distintas dan 630 y reutilizarlas da 260 parciales, también al invertir la publicación. `test_d01_d02_d04_successor_uses_previous_outside_filter` conserva 100, 60, 50 y la privacidad de las sesiones en ambos roles. |
| F-02 · D-01/02 · corregido | `application/codex_usage.py` reconoce el primer intento de cuota autenticado sin sesión ni trabajo. `domain/codex_usage.py` permite el inicio siguiente del mismo implementer y run. La contabilidad deja la autorización del reintento en el scheduler. | `test_proven_no_session_quota_gets_one_bootstrap_retry` pasó de 160 a 260 conocidos. Con corrección, el implementer añade 60 y el reviewer añade cero, para 320. `test_f02_only_proven_no_session_quota_allows_a_new_origin` rechaza orígenes ambiguos, ajenos o reutilizados. |
| F-03 · D-03/04 · corregido | `application/usage_backfill.py` utiliza la misma materialización de `application/codex_usage.py` que `application/usage_ingestion.py`. Publica límite, revisión y dependientes en la transacción del hecho antes de confirmar. La comprobación detecta un hecho moderno con observaciones y sin selección. El marcador de activación conserva el histórico. | `test_f03_modern_backfill_repairs_dependent_delta` inyecta `insert_observation`. En la reproducción local se perdían los 160 del implementer y quedaban 100 del reviewer. Ambos órdenes de reconciliación y backfill recuperan 260 completos, incluidos los 60 de corrección. Se prueban hecho ausente, deuda parcial, selección ausente, replay sin revisiones extra y copia SQLite sin fuentes. |
| F-04 · D-01/03/04 · corregido | `application/token_usage_query.py` valida los vínculos de cada observación moderna frente al hecho, el límite seleccionado y el intento. Un sobre entrante rechazado conserva la evidencia comprometida original. | `test_f04_corrupt_committed_binding_fails_closed` altera por separado `completion_fence_id` y `binding_sha256`. La CLI antes terminaba con éxito. Ahora falla y tanto inspect como Dashboard devuelven `DATA_INTEGRITY` antes y después de reproducir el conflicto, con apertura de fuentes prohibida. `test_b01_b02_backfill_preserves_counters_across_resume_conflict_and_source_loss` conserva 140 ante una publicación entrante conflictiva. |
| F-05 · D-04 y DUX-06/09 · corregido | `tokenCharts.ts`, `TokenAnalytics.tsx` y `RunTokenConsumption.tsx` acotan Historical v1 al importe visible con Codex histórico. El control de información conserva el diagnóstico original. Se regeneraron `src/ai_dev_loop/dashboard/web_dist/assets/dashboard.js` y `src/ai_dev_loop/dashboard/web_dist/build-manifest.json`. | `tokenCharts.test.ts` cubre 140 de Cursor, 115 de Codex y 255 mixtos con cobertura parcial en los cuatro gráficos. `TokenAnalytics.test.tsx` comprueba el filtro, la información de auditoría y las filas del run seleccionado. Cursor recupera su cota inferior. |

La referencia de operador se actualizó en `docs/referencia/cli.md`,
`docs/referencia/dashboard.md` y `docs/operacion/estado-artefactos.md`.

### Comandos de la corrección

Se reutilizó el entorno temporal ya preparado arriba. Cada bloque parte
de la raíz del worktree con el entorno cargado. Los fixtures de pytest
crean repositorios, CLI falsas y bases SQLite aisladas.

```bash
source /tmp/tmp.n30C6pkAJx/env
uv run --extra dev pytest -q tests/unit/scheduler/test_phase27_2_codex_implementer.py::test_reviewer_identity_collision_blocks_instead_of_sharing_implementer_session tests/unit/scheduler/test_phase27_2_implementer_capacity.py::test_proven_no_session_quota_gets_one_bootstrap_retry tests/integration/test_phase31_1_usage.py::test_d04_sequence_zero_and_independent_roles
uv run --extra dev pytest -q tests/integration/test_phase31_1_usage.py -k 'f03 or f04' --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase27_2_codex_implementer.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py -k 'not test_f01_public_deadline_checkpoints_return_narrow_scope_errors' --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_4_token_usage.py tests/integration/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_3_database_only_restore.py tests/unit/integration_api/test_phase25_4_historical_usage.py tests/integration/test_phase25_4_dashboard_compatibility.py --tb=short
```

- Las dos reproducciones previas dieron 4 fallos y 1 paso para F-01/02,
  y 5 fallos y 1 paso para F-03/04. Los recuentos se solapan con las
  ejecuciones posteriores.
- Identidad y capacidad pasaron 39/39 desde la raíz. Un primer intento
  fuera del proyecto no encontró pytest y no ejecutó pruebas.
- 31.1 pasó 28/28 y después 30/30 al ampliar la cobertura.
- La selección obligatoria dio 39 aprobadas y un fallo en
  `test_f01_public_deadline_checkpoints_return_narrow_scope_errors`.
  El entorno rechazó crear el socket IPv4 con `EPERM`. Al excluir solo
  ese caso pasaron 39 con uno deseleccionado. Los tres puntos de control
  HTTP en memoria de 31.1 pasaron.
- Las regresiones de 25.4 y 30.1–3, API histórica y Dashboard pasaron 65/65.

```bash
source /tmp/tmp.n30C6pkAJx/env
cd dashboard-web
npm run typecheck
npm test -- --run src/dashboard/tokenCharts.test.ts src/dashboard/TokenAnalytics.test.tsx
npm run build
cd ..
uv run python -c 'from pathlib import Path; from scripts.hatch_build import validate_phase26_build_inputs; validate_phase26_build_inputs(Path.cwd())'
uv run python -m ruff check src tests
uv run python -m ruff format --check src tests
uv run python -m ruff check .
uv run python -m ruff format --check .
uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
git diff --cached --check
git diff --check HEAD
```

- TypeScript, Vitest (20/20), Vite y la validación de los recursos
  empaquetados pasaron con Node 22.23.4 y npm 10.9.9. Vite avisó por
  el tamaño del JavaScript generado.
- Pasaron Ruff sobre `src tests` (444 archivos en formato), mypy (232),
  MkDocs estricto y las tres comprobaciones de whitespace. Ruff global
  conserva el I001 de `dashboard-web/e2e/fixture_server.py` y el formato
  previo de `dashboard-web/e2e/token_fixture.py`. Ambos permanecen intactos.
- **Pendientes de entorno** siguen el socket real en loopback y Node 24.
  La suite completa y la prueba del paquete instalado quedan para integración.
  Se mantuvieron el índice inicial y los límites de Git, sin instalación
  del driver, proveedores reales ni operaciones en producción.

## Segunda corrección de revisión · F-01 y F-06

El checkout sigue en `a1de9ae`. Se verificó que la base histórica
`61223f8` está disponible. El esquema 23 sigue perteneciendo a 31.1 y
las decisiones 1–3 siguen aprobadas. Esta sección sustituye la conclusión
anterior sobre F-01 y mantiene F-02 a F-05. Las rutas de producción
siguientes parten de `src/ai_dev_loop/scheduler/`.

### F-01 · D-01/02 · corregido

La corrección anterior unificó la clave entre roles, pero consultaba solo
`scheduler_codex_usage_boundaries`. Confundía la ausencia de un límite
publicado con la ausencia de una identidad previa. Los intentos de esquema
22 conservan deliberadamente la lectura v1 y carecen de límites nuevos.
Un fallo de inserción también revierte el límite del intento afectado. El
estado final de un bloqueo por colisión puede además perder el checkpoint.

- `infrastructure/migrations/0023_codex_usage.sql`,
  `infrastructure/sqlite_store.py` e `infrastructure/codex_usage.py`
  conservan una huella opaca independiente en
  `scheduler_codex_usage_identities`. En la migración se verifica la huella
  del estado y se toman los vínculos completos que conserva SQLite. La
  migración evita buscar sesiones por prefijo, abrir artefactos antiguos
  o calcular contribuciones para la época anterior. Las pruebas que recrean esquemas
  anteriores eliminan también esta tabla al preparar las bases sintéticas.
- `application/codex_usage.py` y `application/usage_ingestion.py`
  obtienen la identidad de la invocación y el resultado autenticados. La
  huella se conserva en la transacción del scheduler antes de la escritura
  separada de contadores. Solo permite descartar un origen nuevo. El orden
  sigue el ledger y las restas siguen las relaciones autorizadas. Una
  identidad anterior publicada tarde invalida los inicios afectados.
- En `tests/integration/test_phase31_1_usage.py`,
  `test_d03_d04_real_v22_migration_and_mixed_cohort` usa el escritor v22 real.
  Con dos identidades nuevas el directo suma 260 completos. Reutilizar
  la del implementer deja 160 y reutilizar la del reviewer deja 100.
  Reutilizar ambas deja el total desconocido. El histórico sigue en 165
  con idénticos hechos y observaciones v1. Se comprueba también el Dashboard.
  `test_d04_sequence_zero_and_independent_roles` repite la publicación en
  orden inverso. `test_d01_d02_d04_successor_uses_previous_outside_filter`
  mantiene los incrementos 100, 60, 50 para ambos roles.
- En `tests/unit/scheduler/test_phase27_2_codex_implementer.py`,
  `test_reviewer_identity_collision_blocks_instead_of_sharing_implementer_session`
  inyecta `insert_observation` al implementer durante los ticks. Con dos
  huellas y un solo límite, el reviewer bloqueado aporta un importe
  desconocido. Antes aportaba 160. La reconciliación deja 100 parciales,
  conserva los originales 100 y 160 y mantiene `agent_identity_collision`.
  En `tests/unit/scheduler/test_phase27_2_implementer_capacity.py`,
  `test_proven_no_session_quota_gets_one_bootstrap_retry` conserva 260
  conocidos y el incremento posterior de 60.

### F-06 · D-03/04 · corregido

`application/token_usage_query.py` y `application/usage_backfill.py`
comparten la validación del hecho y de la selección Codex. La existencia
del puntero activo antes bastaba para declarar preparada la estadística.
Ahora se comprueban la revisión, el límite, las huellas de observaciones,
el despacho, el fence y los vínculos con el intento y el hecho.
Una revisión malformada produce `SchedulerEngineErrorKind.CORRUPTION`.

En `tests/integration/test_phase31_1_usage.py`,
`test_f04_f06_corrupt_committed_binding_fails_closed` comprueba alteraciones
independientes de `source_digest`, revisión, `completion_fence_id`,
`binding_sha256` y del vínculo conjunto de hecho y observación. Se exige
error en `scheduler usage` y `scheduler usage-backfill --check`, y
`DATA_INTEGRITY` en inspect y Dashboard. Las pruebas prohíben abrir fuentes
de uso y comparan el contenido de SQLite antes y después de las consultas.
`test_f03_modern_backfill_repairs_dependent_delta` mantiene la preparación
incompleta cuando falta la selección requerida. Las regresiones de 30.2
cubren los contadores intactos ante publicaciones entrantes rechazadas.

### Comandos de la segunda corrección

Se reutilizó el entorno temporal de esta fase, con HOME y XDG aislados,
sin sincronización ni red. Las pruebas usan proveedores sintéticos y
repositorios temporales. Se ejecutaron desde la raíz del worktree.

```bash
source /tmp/tmp.n30C6pkAJx/env
uv run --extra dev pytest -q tests/integration/test_phase31_1_usage.py tests/unit/scheduler/test_phase27_2_codex_implementer.py -k 'real_v22 or collision or f04_f06' --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase27_2_codex_implementer.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase27_2_codex_implementer.py::test_reviewer_identity_collision_blocks_instead_of_sharing_implementer_session --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase{20_1_reviewer_retry,20_8_sequence_review_retry,23_2_initial_recovery,23_4_sequence_recovery,25_3_sdk_recovery,25_7_sdk_lifecycle,27_5_implementer_failure_recovery,27_6_sequence_implementer_recovery}.py tests/integration/test_phase28_short_names.py -k 'migration or current_schema or schema_v16 or test_cli_inspection_does_not_create_or_migrate_a_ledger' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py --tb=short
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py -k 'not test_f01_public_deadline_checkpoints_return_narrow_scope_errors' --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase25_4_token_usage.py tests/integration/test_phase25_4_token_usage.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_3_database_only_restore.py tests/unit/integration_api/test_phase25_4_historical_usage.py tests/integration/test_phase25_4_dashboard_compatibility.py --tb=short
uv run python -m ruff check src tests
uv run python -m ruff format --check src tests
uv run python -m ruff check . --output-format concise
uv run python -m ruff format --check .
uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
git diff --cached --check
git diff --check HEAD
```

### Resultados de la segunda corrección

- La selección previa reprodujo seis fallos, con cuatro pruebas aprobadas y
  16 deseleccionadas. Tres fallos correspondían a las identidades históricas,
  uno al estado intermedio de publicación y dos a la validación de `--check`.
- Identidad y capacidad pasaron 40/40. Al trasladar la inyección del fallo
  al tick del scheduler se repitió la colisión en sus dos variantes, 2/2.
  Las migraciones pasaron 13 pruebas con 104 deseleccionadas.
- Ingesta, estadísticas SQLite, consultas 29.1 y Dashboard dieron 39
  aprobadas y un fallo. En
  `test_f01_public_deadline_checkpoints_return_narrow_scope_errors`,
  `_reserve_port` recibió `PermissionError: EPERM` al crear el socket IPv4.
  La repetición excluyendo solo ese nodo dio 39 aprobadas y una
  deseleccionada. La prueba de HTTP en memoria cubre tres interrupciones.
- Las regresiones de 25.4, almacenamiento, backfill, restauración SQLite,
  API histórica y compatibilidad del Dashboard pasaron 65/65.
- Pasaron Ruff sobre `src tests`, formato de 444 archivos, mypy sobre
  232 archivos, MkDocs estricto y las tres comprobaciones de whitespace.
  Ruff global sigue informando I001 en `dashboard-web/e2e/fixture_server.py`
  y formato en `dashboard-web/e2e/token_fixture.py`. Ninguno cambió.
- Los contratos 31.1 pasaron 35/35 en la primera ejecución. Una ejecución
  ampliada quedó sin resultado final y se repitió con el mismo comando.
  La ejecución final pasó 37/37, incluidos el vínculo conjunto alterado
  y `test_f06_verified_unknown_remains_ready_without_reading_sources`.
  Este último conserva dos intentos desconocidos con preparación completa.
  Los recuentos de repeticiones se solapan.

**Límites y pendientes.** La protección histórica utiliza las identidades
completas disponibles en el estado SQLite del scheduler. Un prefijo aislado
no permite identificar una sesión. El socket real requiere un entorno con
loopback permitido. Sigue pendiente Node 24 para el frontend de la ronda
anterior, sin cambios de frontend en esta corrección. La suite completa y la
comprobación del paquete instalado quedan para integración. Se conservaron
el índice previo, los hechos v1 y los límites de producción y Git. No se
instaló el driver ni se ejecutaron proveedores reales.

## Tercera corrección de revisión · F-06 · D-03/04

La corrección anterior traducía los errores en
`application/token_usage_query.py::_validated_codex_selection`, al leer
estadísticas o comprobar la preparación. En `--apply` y `--resume`,
`application/usage_backfill.py::_commit_candidate` llama antes a
`application/codex_usage.py::materialize`. Esa ruta llega a
`infrastructure/codex_usage.py::publish` y `selected` dentro de la
transacción del intento. El error escapaba antes de la comprobación final.
Las rutas Python de este apartado parten de `src/ai_dev_loop/scheduler/`.

**Corrección.** `infrastructure/codex_usage.py::selected` traduce la
validación de los dos modelos persistidos y los vínculos incoherentes
al error `SchedulerEngineErrorKind.CORRUPTION`. Comparte el constructor
`usage_statistics_corrupt` de `application/contracts.py` con la lectura
pública y el backfill. La propagación de identidades tardías comprueba
el tipo de inicio en el límite validado. Los conflictos de una publicación
entrante conservan su tratamiento separado.

La escritura comprueba la selección dentro de la transacción antes de
confirmar el intento. Esto cubre también la recuperación de un puntero
ausente que volvería a seleccionar una revisión inmutable dañada. El
fallo revierte los cambios del candidato y evita que `_apply_job` avance
el cursor. El contrato de operador figura en `docs/referencia/cli.md`.

**Pruebas.** En `tests/integration/test_phase31_1_usage.py`,
`test_f04_f06_corrupt_committed_binding_fails_closed` cubre una revisión
incompleta, JSON inválido en el límite y una selección de otro intento.
`test_f06_backfill_cannot_reselect_a_damaged_revision` cubre la recuperación
del puntero con evidencia dañada. Los casos usan SQLite temporal y los
artefactos originales de los procesos falsos. Las lecturas se prueban con
las fuentes prohibidas. Las escrituras vuelven a disponer de las fuentes
autenticadas. La CLI se invoca con estas formas, sustituyendo RUN_ID y
JOB_ID por los identificadores de la prueba.

```bash
ai_dev_loop scheduler usage-backfill --run-id RUN_ID --check --output json
ai_dev_loop scheduler usage-backfill --run-id RUN_ID --apply --output json
ai_dev_loop scheduler usage-backfill --resume JOB_ID --output json
```

Se usó `CliRunner` sobre `ai_dev_loop.cli.app` sin instalar el driver.
Con una selección dañada, los tres modos salen con código 1, stdout
vacío y `usage statistics payload is invalid` en stderr. Las llamadas a
`run_usage_backfill` verifican el tipo de error. Se compara el contenido
SQLite salvo las tablas de progreso y se comprueba que el trabajo sigue
en `running`, `high_water` coincide con el ordinal fallido y ese elemento
sigue en `pending`. Los elementos previos conservan su progreso.

### Comandos de validación

Desde la raíz del worktree en `a1de9ae`, con el entorno HOME/XDG temporal
ya preparado, dependencias locales y proveedores sintéticos.

```bash
source /tmp/tmp.n30C6pkAJx/env
uv run --extra dev pytest -q tests/integration/test_phase31_1_usage.py -k 'f04_f06 and (revision or boundary or selection)' --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_1_usage.py::test_f06_backfill_cannot_reselect_a_damaged_revision --tb=short
uv run --extra dev pytest -q tests/integration/test_phase31_1_usage.py -k 'f04_f06 or f06_backfill or f06_verified or f03_modern' --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase30_1_usage_ingestion.py --tb=short
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py --tb=short
uv run python -m ruff check src tests
uv run python -m ruff format --check src tests
uv run python -m mypy src
uv run python -m ruff check . --output-format concise
uv run python -m ruff format --check .
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
git diff --cached --check
git diff --check HEAD
```

También se ejecutó `git diff --exit-code HEAD -- dashboard-web/e2e` para
comprobar que los archivos de E2E permanecen intactos.

### Resultados y pendientes

- **F-06 corregido.** La primera reproducción dio 3 fallos. Escapaban
  `ValidationError` en la revisión y el límite, y `ValueError` en la
  selección cruzada. La segunda dio 1 fallo al marcar como materializada
  una revisión dañada que se había vuelto a seleccionar. Las cuatro
  regresiones pasan en los contratos finales.
- Pasaron 14 pruebas enfocadas (13 excluidas), 35 de backfill, ingestión
  y estadísticas, y los 40 contratos de 31.1. Las 14 enfocadas están
  incluidas en los 40 contratos. Se verificaron también la cobertura
  desconocida válida, la recuperación de selecciones ausentes y la
  conservación de evidencia ante publicaciones en conflicto.
- Pasaron Ruff sobre `src tests` (444 archivos con formato correcto),
  mypy sobre `src` (232 archivos), MkDocs estricto y las comprobaciones
  de Git. Ruff global sigue señalando el orden de imports en
  `dashboard-web/e2e/fixture_server.py:18` y el formato de
  `dashboard-web/e2e/token_fixture.py`. Ambos archivos siguen sin cambios.
- La suite completa y la comprobación del paquete instalado quedan para
  integración. Esta corrección no requiere cambios de frontend. Siguen
  pendientes las comprobaciones anteriores que requieren Node 24 o un
  socket IPv4 local permitido por el entorno. No se instaló el driver,
  se accedió a producción ni se ejecutaron proveedores reales.

## Comprobación posterior a la ronda 4 de Astra

Los identificadores siguientes corresponden a la ronda 7 de Grok.
Se reprodujeron los escenarios sobre el worktree de Astra en la Beelink
con proveedores simulados y bases de datos temporales.

| Caso | Resultado en Astra y regresión |
| --- | --- |
| F-03 · D-02/03/04 | Antes se perdían 50 tokens al truncar únicamente `stderr` de la segunda revisión. Ahora los dos runners determinan la integridad de los contadores por `stdout`. El revisor aporta 100, 60 y 50 tras ingestión, repetición y backfill. CLI, inspect y Dashboard suman 420 entre los dos roles. Al truncar `stdout` después de 160, el último incremento sigue sin determinar y el total es 370. El bloqueo operativo del implementador se mantiene. |
| F-06 · D-02/03/04 | Astra ya verificaba la huella del límite. Alterar `ordinal` o `closed` provoca `CORRUPTION`. La prueba de publicación tardía verifica que se revierte la transacción y que restaurar la evidencia recupera exactamente las selecciones previas. |
| F-12 · D-03 | Los contadores dañados podían provocar excepciones de JSON o Pydantic y los diagnósticos inconsistentes pasaban inadvertidos. Se valida el hecho antes de reutilizarlo y se traducen los errores de lectura de contadores a `CORRUPTION`. El trabajo conserva el estado `running` y el elemento fallido queda en `pending`, según el contrato de Astra. Tras restaurar el campo, `--resume` completa el mismo trabajo. |
| F-13 · D-03 | Astra creaba un hecho, pero la conciliación podía pasarlo a `debt` mientras seguía dañado el límite anterior. Ahora el intento queda en `pending` con `usage_statistics_write_failed`. Tras restaurar el límite, dos ticks mantienen el total en 320 con solo dos invocaciones del revisor. |

### Validación aislada

Se usaron Python 3.11 y las dependencias locales existentes, con el
`src` del worktree de Astra, HOME y XDG temporales. Se probó la
lectura de JSONL histórico mediante el almacén de artefactos protegidos.
Las 57 pruebas de 31.1 incluyen 17 casos nuevos. Pasaron además 116
regresiones de ingestión, consultas, backfill y ejecución de Codex.

```bash
python -m pytest -p no:cacheprovider -q --tb=short \
  tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py
python -m pytest -p no:cacheprovider -q --tb=short \
  tests/integration/test_phase30_1_usage_ingestion.py \
  tests/integration/test_phase30_2_database_statistics.py \
  tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py \
  tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase25_4_token_usage.py \
  tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase25_4_token_usage.py \
  tests/unit/scheduler/test_phase27_2_codex_implementer.py tests/unit/scheduler/test_phase17_5_codex_corrections.py
ruff check --no-cache src tests
ruff format --no-cache --check src tests
python -m mypy --cache-dir "$scratch/mypy" src
python -m mkdocs build --strict --site-dir "$scratch/site"
git diff --check
git diff --cached --check
```

La suite global queda para integración. No se instaló el driver, no se
recalculó el histórico real y no se inició 31.2.
