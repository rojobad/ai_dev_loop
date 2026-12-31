# 31.4 · Publicación y restauración

27/12/2026 · Base `de50c20` en `codex/phase-31-4-grok`.
[Plan de la fase](../plans/phase-31-4-history-publication.md) y
[contrato común](../plans/phase-31-token-accounting.md).

## Prerrequisitos y autoridad

Se comprobó la base aceptada de [31.1](phase-31-1-findings.md),
[31.2](phase-31-2-findings.md) y [31.3](phase-31-3-findings.md).
El operador aprobó las decisiones 1–3. No quedan OpenQuestions de 31.4.
`--check` de 31.3 permanece de solo lectura y no migra.

Esta fase implementa y ensaya en aislamiento `--apply`, `--resume` y
`--revert`. No se accedió al ledger, sesiones, artefactos ni respaldos
reales de la Beelink. No se instaló el driver, no se ejecutaron
proveedores reales y no se publicó el histórico de producción.

La corrección de revisión conservó la vista previa de 31.3 y los
contratos de contabilidad anteriores.

## P-01 · Preparación · Implementado

`scheduler usage-recalculate` acepta exactamente un modo: `--check`,
`--all --apply --expected-digest`, `--resume JOB_ID` o
`--revert REVISION --expected-digest`. Enteros, ids y digests se
validan de forma estricta. `--check` sigue sin migrar: un ledger en
esquema 23 permanece intacto.

`--apply`, `--resume` y `--revert` admiten el pedido en solo lectura.
Un ledger en esquema 23 se rechaza sin migrar, sin cambiar autoridad
ni `user_version`. La migración al esquema 24 es un paso aparte; la
huella incluye `user_version`, así que la propuesta aprobada se toma
después de migrar la copia. Un digest distinto, una propuesta no apta
o actividad incompatible rechazan la escritura. Un pedido repetido de
la misma propuesta ya publicada devuelve la revisión existente.

Rutas: `src/ai_dev_loop/cli.py`,
`src/ai_dev_loop/scheduler/application/usage_recalculate.py`,
`src/ai_dev_loop/scheduler/application/usage_publication.py`,
`src/ai_dev_loop/scheduler/infrastructure/migrations/0024_usage_publication.sql`,
`src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py`.

## P-02 · Construcción · Implementado

El trabajo guarda alcance, límites, algoritmo, huellas, revisión base,
generación de selección y progreso. Los candidatos se escriben por
lote y no son fuente pública. Una interrupción antes del commit de
lote no deja candidatos visibles. Tras el commit, el trabajo queda
reanudable. Un escritor vivo, también en el mismo proceso, bloquea el
relevo; un pid muerto permite reanudar el mismo trabajo. `--resume` y
un apply repetido comparan la metadata congelada del trabajo con la
propuesta original: digest esperado, propuesta, entrada, revisión
base, conjunto de intentos, algoritmo, límites y recuento. Un ítem en
conflicto deja el trabajo en conflicto terminal, libera al escritor y
rechaza resumes posteriores. Si la fuente cambia mientras el trabajo
aprobado sigue interrumpido, un apply de esa misma huella o un
`--resume` deja el trabajo en conflicto durable. Restaurar los bytes
no rehabilita la huella anterior. Un apply con límites distintos de
ese trabajo se rechaza sin cambiarlo. Antes de publicar se verifican
recuento, pertenencia, checkpoint, contenido y equivalencia con la
propuesta aprobada.

## P-03 · Publicación · Implementado

Antes de activar se revalidan exhaustividad, sumas, categorías,
huella, generación de selección, revisión base autenticada y
comparación concurrente. La misma autenticación de selección y base
se repite dentro de la transacción de activación. La propuesta y la
activación exigen que una fila de identidad existente coincida con
la sesión reconstruida; si no hay fila, la reconstrucción histórica
sigue siendo válida. La selección activa y el recibo se confirman en
una transacción. El ejemplo histórico de 31.1 pasa de 470 a 210 en
la lectura pública de linaje. Una mutación de observación, también
intercalada en `before_activate`, hace fallar la publicación y deja
el trabajo en conflicto. Lectores sincronizados ven 470 o 210, sin
estados intermedios. Una caída después de activar y un reintento
dejan una sola revisión. Los hechos y observaciones originales se
conservan.

Las lecturas públicas de `token_usage_query`, inspect y Dashboard
autentican la selección activa contra el recibo durable y superponen
esa revisión en el mismo snapshot SQLite. Un puntero nulo solo es
válido en la generación inicial o tras un recibo de reversión
coincidente. El trabajo posterior al corte publicado sigue el
contrato vigente.

## P-04 · Vuelta atrás · Implementado

`--revert` exige la revisión activa y su huella. Restaura la
selección previa, conserva las versiones publicadas y no borra runs
ni reservas posteriores independientes. Un segundo revert del mismo
objetivo se rechaza. Un descendiente de la misma sesión o del
predecesor publicado bloquea la reversión y deja el total publicado.
La pertenencia y las dependencias se comprueban con uniones y
subconsultas acotadas a la revisión, sin listas de parámetros
proporcionales al inventario. Un Codex posterior independiente,
también tras un corte solo Cursor, no bloquea. El rollback sano entre
dos revisiones corregidas restaura la primera revisión corregida y el
linaje 210. Tras revertir hace falta una aprobación nueva; reanudar
el trabajo completado no republica lo retirado.

## P-05 · Aceptación y documentación · Implementado

Se restauró una instantánea a medias y otra publicada usando solo
`engine.sqlite3`. El progreso incompleto no se activa. En el sucesor
histórico, la copia a medias lee linaje 470 y directo 210, cobertura
`partial`, categorías de linaje 366/241/125/104 y modelos
`gpt-5.5`/`gpt-5.6-sol`. La copia publicada lee linaje 210 = 100+60+50
y directo 50, con las mismas coberturas, modelos y categorías
corregidas 161/109/52/49. Esas cifras coinciden en uso directo,
linaje, inspect, Dashboard y el wheel base instalado, sin artefactos
ni proveedores. Una secuencia publicada de dos fases lee 15 en cada
fase y 30 en la secuencia, cobertura completa y modelo `gpt-5.6-sol`.
Un `user_version` 25 es rechazado. Las lecturas no reescriben la base.

El ensayo aislado exporta `HOME` y las raíces XDG, coloca la copia en
`$XDG_STATE_HOME/ai_dev_loop/engine.sqlite3` y comprueba que el CLI
resuelve ese ledger. Check, apply, resume y revert sobre esa copia no
alteran una raíz por defecto sintética, que permanece en 470.

El procedimiento de mantenimiento de la Beelink está en
`docs/operacion/respaldo-estadisticas-sqlite.md`. También se
actualizaron `docs/referencia/cli.md`,
`docs/operacion/estado-artefactos.md` y
`docs/referencia/dashboard.md`. DUX-06/09 no cambian.

## Corrección de revisión

- **F-01.** La publicación conserva contadores nativos y normalizados
  y el razonamiento verificado. Cursor nativo deja el input sin
  caché; el input normalizado suma lectura y escritura de caché. El
  vector mixto Cursor 10/4/3/6/2 más review Codex 30 con razonamiento
  3 publica 53 y cobertura completa en uso, linaje, inspect y
  Dashboard, con hojas de flujo disjuntas.
- **F-02.** La huella de `--check` en el esquema 24 incluye la
  generación y la revisión de selección. Crear el trabajo, reclamarlo
  y activar comparan esa base. Reutilizar el digest anterior tras
  revertir resuelve el recibo durable y no republica. Un revert
  obsoleto tras una reaplicación fresca se rechaza. Dos apply
  intercalados antes de crear el trabajo dejan una sola revisión.
- **F-03.** Cada publicación y reversión persiste un recibo distinto
  por acción, revisión origen/destino, huella, trabajo y generación.
  Un ciclo publicar/revertir/publicar/revertir deja cuatro recibos.
- **F-04.** La revisión se autentica por digest, pertenencia,
  contenido de ítems, atribución, clasificación, cobertura,
  diagnósticos y dependencias. La selección activa se autentica
  contra el último recibo durable, incluida la generación inicial y
  un puntero histórico tras reversión. Borrar solo `revision_id` no
  restaura 470. Una base activa dañada después de aprobar, o dentro
  de la activación, impide publicar un sucesor. El rollback sano
  entre revisiones corregidas se conserva.
- **F-05.** Un pedido administrativo rechazado no migra ni escribe un
  ledger histórico. Esquema 23, digest incorrecto y trabajo ausente
  dejan autoridad y esquema intactos.
- **F-06.** `--resume` reclama el escritor antes de cualquier cambio
  mutable. Un resume concurrente con raíz de artefactos ausente no
  libera al escritor vivo. El relevo de un pid muerto sigue
  permitido.
- **F-07.** Fallos de fuente, base o candidato en verificación y
  publicación persisten conflicto sanitizado y liberan al dueño
  verificado. Resume y apply repetido validan la metadata congelada.
  Cambiar solo `base_revision` deja el trabajo en conflicto y no
  publica. Un ítem `conflict` es terminal. Una interrupción
  recuperable sigue reanudable. Si la fuente cambia con el trabajo
  interrumpido, un apply de la huella aprobada o un `--resume` deja
  el conflicto durable. Restaurar los bytes no reautoriza esa huella;
  un `--check` nuevo sí publica.
- **F-08.** `_freeze` conserva la clave de sesión ya opaca. Sin filas
  de identidad, un descendiente de la misma sesión bloquea el
  revert. Un corte Cursor admite Codex posterior independiente.
- **F-09.** Los ítems publicados conservan modelo, proveedor, rol,
  etapa, inferencia y cobertura. Sin hechos, el Dashboard agrupa el
  modelo SDK autenticado. Un preflight no enviado permanece
  `not_applicable` tras publicación y restauración SQLite.
- **F-10.** Los fixtures históricos eliminan las tablas 24 en orden
  seguro. Las aserciones de autoridad originales se conservan.
- **F-11.** El paquete base instalado lee respaldos SQLite a medias y
  publicados con totales, categorías, modelos y cobertura fijados de
  antemano, incluida la secuencia 15/15/30. Un lector determinista
  atraviesa la activación de una segunda revisión corregida y el
  rollback a la primera, siempre con linaje 210 y sin excepciones.
- **F-12.** La pertenencia recorre hashes de payload y checkpoint por
  fila. Solo se recuperan payloads completos de los runs pedidos. Un
  fixture de 240 ítems cancela durante la pertenencia y falla cerrado
  si un hash ajeno al alcance pedido está dañado. Un run posterior al
  corte no emite `history_publication_v1`.
- **F-13.** Un apply o resume ya confirmado se resuelve desde el
  recibo SQLite antes de reevaluar fuentes. El recibo se autentica
  por identidad, esquema v1 completo, trabajo completado, vínculo
  trabajo-recibo y transición congelada. Un `mode` que no es texto,
  un campo obligatorio ausente, o un trabajo `stopped`/`running`
  con recibo de publicación se rechazan sin traceback y sin mutar
  el trabajo, la selección ni la huella. Los reintentos válidos
  conservan totales congelados e informan si la transición sigue
  efectiva, también tras revertir.
- **F-14.** El procedimiento de ensayo aísla `HOME` y XDG, verifica
  el ledger resuelto por el CLI y separa los pasos de producción.
  Dos raíces sintéticas demuestran que check, apply, resume y revert
  no alteran la autoridad por defecto.
- **F-15.** `_dependent_descendants` une la revisión publicada con
  identidades, límites y predecesores posteriores. Un revert con
  `SQLITE_LIMIT_VARIABLE_NUMBER` bajado a 9 restaura 470, conserva un
  run posterior independiente y rechaza un descendiente de la misma
  sesión sin cambiar el total publicado.
- **F-16.** Una identidad de sesión contradictoria invalida la
  propuesta y, si aparece en `before_activate`, deja el trabajo en
  conflicto sin sucesor. Sin filas de identidad, el ejemplo histórico
  sigue publicando 210. La lectura pública no se relaja.
- **F-17.** Un apply repetido compara primero los límites congelados
  del trabajo interrumpido. `max_attempts=1`, un tope superior al
  inventario pero distinto del trabajo, o un `batch_size` distinto
  se rechazan sin marcar `source_changed`. El trabajo original
  reanuda con sus límites y publica 210. Un cambio real de fuente
  sigue dejando conflicto durable.
- **F-18.** En el esquema 24 la huella de entrada y de propuesta
  incluye los contadores nativos y normalizados efectivos de todo
  el inventario, también el razonamiento opcional, y el digest
  semántico de cada observación autenticada. Completar el
  razonamiento Cursor de desconocido a 2, con total 53 intacto,
  cambia ambas huellas. Apply, apply repetido, resume, revalidación
  de lote y la transacción de activación rechazan esa evidencia
  cambiada. La activación compara los candidatos con la vista
  concurrente autenticada. Un trabajo interrumpido queda en
  conflicto durable y libera solo al escritor verificado. La
  selección pública anterior y las observaciones originales se
  conservan. Un `--check` fresco publica razonamiento 2, total 53,
  aritmética de categorías y cobertura completa. La vista previa
  pública de 31.3 y los esquemas anteriores no cambian de forma.

### Qué faltaba en F-07, F-13 y F-17

La corrección anterior de F-07 validaba metadata congelada y el
conflicto de ítems, pero un apply repetido con la huella aprobada,
tras cambiar el digest de observación, rechazaba el pedido en solo
lectura y dejaba el trabajo interrumpido en `running`. Tras restaurar
los bytes, `--resume` publicaba. Si el resume registraba el conflicto
y luego se restauraba la fuente, `_prepare_job` ignoraba el trabajo
en conflicto y un apply de la huella antigua creaba otro trabajo.
Ahora el apply de esa huella marca `source_changed`, los trabajos en
conflicto entran en la huella de `--check` del esquema 24 y un digest
incorrecto sin trabajo interrumpido coincidente sigue siendo de solo
lectura.

La corrección anterior de F-13 autenticaba totales e identificadores
y comparaba algunos campos a mano, pero no validaba el esquema v1
completo. `mode=[]` hacía `not in` sobre un conjunto y producía
`TypeError` en apply y resume. Quitar `diagnostics` se aceptaba.
Además, resume solo trataba como reintento durable un trabajo
`completed`; si el trabajo publicado pasaba a `stopped`, la admisión
mutable lo reclamaba y un fallo posterior lo dejaba en conflicto,
cambiando también la huella. Ahora el payload se valida contra
`scheduler-usage-publication-receipt-v1.json` y el modelo tipado
antes de cualquier comparación semántica, y apply/resume detectan un
recibo de publicación con trabajo no completado antes de reclamar el
escritor. Los dos caminos de reintento quedan cubiertos: apply por
huella y resume por `job_id`.

La corrección de F-07 trataba cualquier desajuste de huella como
cambio de fuente. Un apply con `max_attempts` menor truncaba la
vista previa, la huella dejaba de coincidir y el trabajo sano se
marcaba `source_changed`. F-17 exige comprobar los límites
congelados antes de esa conclusión.

### Qué faltaba en F-18

Las huellas de 31.3 cubrían importes, digest de artefacto de
fuente y vínculos de observación, pero no el razonamiento opcional
ni el `payload_sha256` de la observación. `_merge_observation`
podía completar Cursor de razonamiento desconocido a 2 sin cambiar
el total 53 ni esas huellas. Apply, resume tras el primer lote y
la activación aceptaban la aprobación anterior. En
`before_activate` la vista bloqueada veía razonamiento 2 y la
publicación confirmaba el nulo aprobado, ocultando la observación
enriquecida en las lecturas públicas. Ahora el esquema 24 ata esos
contadores y dependencias en todo el inventario, independiente de
la paginación, y la activación exige equivalencia con la evidencia
concurrente autenticada. F-13 y F-17 se conservan: un trabajo ya
completado se resuelve desde el recibo, y un apply con límites
distintos no se trata como conflicto de fuente.

## Validación

HOME y XDG temporales, SQLite de prueba, repositorios temporales, CLI
y SDK falsos. Sin instalación en producción.

```bash
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run python -m pytest -q tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py
# 55 passed in 253.94s
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run python -m pytest -q tests/integration/test_phase31_3_preview.py
# 280 passed in 910.38s
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run python -m pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_3_database_only_restore.py tests/integration/test_phase30_3_installed_statistics.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/scheduler/test_phase31_3_history.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py
# 51 passed in 121.21s
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
# Documentation built; avisos de páginas de incidentes fuera de nav, ya existentes
uv run python -m ruff check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_publication.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/application/token_usage_query.py src/ai_dev_loop/scheduler/domain/usage_publication.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/domain/codex_usage.py src/ai_dev_loop/scheduler/domain/token_usage.py src/ai_dev_loop/scheduler/infrastructure/usage_publication.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/integration/test_phase28_short_names.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_3_database_only_restore.py tests/integration/test_phase30_3_installed_statistics.py tests/integration/test_phase31_3_preview.py tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py tests/unit/scheduler/test_phase20_1_reviewer_retry.py tests/unit/scheduler/test_phase20_8_sequence_review_retry.py tests/unit/scheduler/test_phase23_2_initial_recovery.py tests/unit/scheduler/test_phase23_4_sequence_recovery.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_7_sdk_lifecycle.py tests/unit/scheduler/test_phase27_5_implementer_failure_recovery.py tests/unit/scheduler/test_phase27_6_sequence_implementer_recovery.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_3_history.py
# All checks passed
uv run python -m ruff format --check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_publication.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/application/token_usage_query.py src/ai_dev_loop/scheduler/domain/usage_publication.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/domain/codex_usage.py src/ai_dev_loop/scheduler/domain/token_usage.py src/ai_dev_loop/scheduler/infrastructure/usage_publication.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/integration/test_phase28_short_names.py tests/integration/test_phase30_2_usage_backfill.py tests/integration/test_phase30_3_database_only_restore.py tests/integration/test_phase30_3_installed_statistics.py tests/integration/test_phase31_3_preview.py tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py tests/unit/scheduler/test_phase20_1_reviewer_retry.py tests/unit/scheduler/test_phase20_8_sequence_review_retry.py tests/unit/scheduler/test_phase23_2_initial_recovery.py tests/unit/scheduler/test_phase23_4_sequence_recovery.py tests/unit/scheduler/test_phase25_3_sdk_recovery.py tests/unit/scheduler/test_phase25_7_sdk_lifecycle.py tests/unit/scheduler/test_phase27_5_implementer_failure_recovery.py tests/unit/scheduler/test_phase27_6_sequence_implementer_recovery.py tests/unit/scheduler/test_phase30_1_usage_store.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/unit/scheduler/test_phase31_3_history.py
# 28 files already formatted
uv run python -m mypy src
# Success: no issues found in 240 source files
uv run python -m build
# Successfully built ai_dev_loop-0.1.0.tar.gz and ai_dev_loop-0.1.0-py3-none-any.whl
```

Las regresiones F-18 parten del vector mixto con razonamiento
Cursor desconocido y artefactos no disponibles. Completan esa
observación a razonamiento 2 por `_merge_observation`, con la
misma identidad, contadores normalizados y digest semántico. El
total permanece 53. Cubren el enriquecimiento después del
`--check` y antes del apply, después de un lote confirmado y
antes de resume o apply repetido, y en `before_activate`.

La regresión F-15 baja el límite de variables de la conexión a 9
durante el revert. El ejemplo histórico publica 5 ítems, así que una
consulta que ligara cada id dos veces superaría ese límite. No se
materializaron 16384 intentos reales. El tope anunciado
`--max-attempts` 100000 se conserva.

La primera pasada de 31.3 falló en
`test_f14_small_attempt_limit_does_not_load_every_attempt` porque la
comprobación de identidad leía toda la tabla. El lookup quedó acotado
por `attempt_id` y la prueba admite esa consulta acotada. La pasada
posterior de 280 tests es la evidencia vigente.

## Pendiente

La suite completa del repositorio queda para el gate de integración.
La publicación del histórico real de la Beelink, la instalación del
paquete aceptado y cualquier ventana de mantenimiento siguen fuera de
esta fase y requieren autorización operativa posterior.
