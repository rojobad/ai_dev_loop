# Estado y artefactos

`ai_dev_loop` guarda estado fuera del repositorio objetivo. Esto evita mezclar auditoria del orquestador con el codigo que Cursor modifica.

## Autoridad del scheduler (Phase 17.7)

El flujo soportado persiste estado durable en:

```text
$XDG_STATE_HOME/ai_dev_loop/engine.sqlite3
$XDG_STATE_HOME/ai_dev_loop/artifacts/
```

Los comandos `scheduler status`, `scheduler list` y `scheduler history` leen solo
ese ledger central.

## Layout del scheduler

```text
$XDG_STATE_HOME/ai_dev_loop/
├── engine.sqlite3              # autoridad: runs, eventos, leases, attempts
├── artifacts/
│   └── runs/<sha256(run_id)>/  # snapshots inmutables verificados por hash
│       plan/plan.md
│       prompts/cursor-initial.txt
│       effective-config.yaml
│       source-config.yaml
│       implementer/session.json
│       implementer/timeouts/<attempt-id>.intent.json
│       implementer/iterations/<NN>/final.txt
│       implementer/turns/<NN>.<attempt-id>.{jsonl,stderr.txt,metadata.json,...}
│       cursor/sdk-identity.json
│       cursor/sdk-attempts/<attempt-id>/dispatch-journal.jsonl
│       cursor/sdk-attempts/<attempt-id>/wait-progress.jsonl
│       cursor/iterations/<NN>/<attempt-id>/{sdk-envelopes.jsonl,sdk-metadata.json,final.txt,stderr.txt}
│       codex/fresh-reviewer-input.json
│       codex/fresh-reviewer-binding.json
│       git/admission-status.txt
├── repository-locks/
├── codex-sessions/             # metadata minima del hook SessionStart
└── locks/                      # locks de cutover y otros control-plane
```

- `scheduler submit` congela un run `queued` sin lanzar agentes ni mutar el repo.
- Schema 21 añade `scheduler_usage_attempt_facts` y
  `scheduler_usage_observations`. La migración solo crea tablas e índices; no
  recorre artefactos ni infiere consumo. Tras autenticar el resultado de un
  intento terminal, el scheduler guarda atribución, cobertura y contadores
  nativos/normalizados, o una obligación de reconciliación solo estadística.
  Esas filas no contienen prompts, parches, errores libres, rutas absolutas ni
  secretos. Un conflicto de la misma clave conserva el hecho conocido anterior.
  Un fallo transitorio de escritura, también desde un publicador de
  reconciliación sobre un hecho ya asentado, deja una obligación pendiente que
  nombra el intento lógico y ese publicador, conserva los contadores ya
  conocidos y no se clasifica como deuda por evidencia ausente. Una carga
  Codex parcial recupera las contribuciones publicadas que falten desde el
  JSONL autenticado y asienta esa materialización. La cobertura del proveedor
  sigue parcial cuando un turno completado omitió usage. Una contribución
  publicada que no se puede recuperar conserva los contadores sobrevivientes
  como deuda estadística. La confianza queda fijada en la importación.
- Schema 22 añade `scheduler_usage_backfill_jobs` y
  `scheduler_usage_backfill_items` para `scheduler usage-backfill`. Esas filas
  guardan alcance, cursor, revisión y códigos de diagnóstico; no guardan
  prompts, parches ni texto fuente. `--check` no migra ni escribe.
  `--apply` migra con el store normal e importa un lote acotado. El recibo de
  texto incluye `job_id` y `job_status` para reanudar ese trabajo. Reanudar usa
  el mismo alcance. Un intento terminal sin fila cuenta como cobertura
  desconocida del proveedor y, por separado, como deuda de materialización.
  La deuda de asentamiento no cuenta como desconocido asentado y deja la
  preparación estadística incompleta; un desconocido asentado no la bloquea.
  Los contadores sobrevivientes de una fuente parcial se conservan. Un hecho
  ya conocido no se borra si la fuente desaparece, y un conflicto de la misma
  clave conserva los contadores anteriores. La lectura pública y la
  preparación de `--check` usan solo los `observation_ids` del hecho y fallan
  si falta una fila exigida, no pertenece a ese hecho o su contador no
  coincide. Esa comprobación no repara filas ni abre artefactos.
- El esquema 23 registra en `scheduler_codex_usage_legacy` los intentos de
  Codex anteriores a la migración, sin modificar hechos ni observaciones v1.
  La migración recoge las identidades completas disponibles en el estado
  del scheduler y guarda sus huellas opacas en `scheduler_codex_usage_identities`.
  En intentos nuevos la huella autenticada se guarda en la transacción del
  scheduler antes de escribir los contadores. Si esa escritura queda pendiente,
  la huella sigue impidiendo contar otra vez la sesión desde cero. Su único uso
  es descartar orígenes nuevos. La autoridad para vincular y reanudar sesiones
  permanece en el scheduler.
  En la ingesta de los nuevos, `scheduler_codex_usage_boundaries` vincula el
  límite nativo a la clave opaca de sesión, rol, intento, despacho, fence,
  ordinal y huellas de la evidencia autenticada. La clave identifica la
  sesión entre roles y runs. Cada lectura moderna comprueba el fence y el
  vínculo de cada observación con el hecho y el límite seleccionados.
  La cadena sigue el orden de lanzamiento del ledger por rol y los
  sucesores de recuperación.
  `scheduler_codex_usage_revisions` conserva las contribuciones inmutables de
  `codex-delta-v1`. `scheduler_codex_usage_active` selecciona una por intento.
  El cierre tardío y los cambios de selección dependientes se publican en la
  misma transacción. La reconciliación de una escritura fallida solo repite
  trabajo estadístico. Si el backfill recupera primero un hecho nuevo,
  instala su límite y las contribuciones dependientes antes de confirmarlo.
  Los intentos anteriores a la activación conservan la lectura histórica.
- Solo un inicio nuevo autenticado permite partir de cero. Los eventos
  `turn.completed` del formato actual de Codex contienen acumulados de sesión.
  Se usa el último límite verificado, sin sumar sus instantáneas previas.
  Un formato que declara explícitamente `usage_scope=turn` comunica importes
  independientes. Un cambio de formato, sesión ajena o descenso incompatible
  deja un diagnóstico. Si falta un cierre, el siguiente límite cierto permite
  medir desde ahí sin cargar al nuevo intento el consumo del hueco.
  Los contadores por turno de Cursor mantienen su tratamiento.
- Desde schema 21, `scheduler usage`, `scheduler sequence usage`, `tokenUsage`
  y las consultas de tokens del Dashboard leen hechos SQLite. No reabren
  artefactos para validar números. Un intento terminal sin hecho informa
  `backfill_required` y cobertura desconocida. Un ledger anterior a schema 21
  sigue en solo lectura sobre artefactos y no se migra al consultarlo. La
  materialización (qué intentos tienen fila) es distinta de la cobertura del
  proveedor (cuántos contadores eran utilizables). La integridad numérica en
  SQLite no reautentica el contenido fuente ni autoriza recuperación, review
  o Git. El procedimiento de operador para importar, comparar y respaldar ese
  archivo está en [Respaldo de estadísticas SQLite](respaldo-estadisticas-sqlite.md).
  Esta fase no ejecuta ese procedimiento sobre el ledger vivo.
- Schema 17 guarda aliases editables en `scheduler_run_presentation`,
  `scheduler_sequence_presentation` y `scheduler_planned_run_presentation`. La
  migración desde schema 16 rellena valores acotados sin tocar payloads/hashes y
  es rerunnable con `ON CONFLICT DO NOTHING`; una edición posterior sobrevive.
- `scheduler start` autoriza el run para ticks; la proveniencia controller A es opcional.
- `scheduler tick` ejecuta preflight, el implementer congelado, staging, review y
  correcciones segun el checkpoint.
- Un submit con implementer Codex congela provider, modelo, effort y timeout aparte
  del reviewer. La admisión prueba ese Codex sin exigir el binario Cursor. El tick
  captura una sesión implementer autenticada, conserva cada intento bajo
  `implementer/`, normaliza staging al completar el turno y solo entonces crea el
  reviewer B independiente. Los contextos históricos sin esa metadata se
  proyectan como Cursor para lectura; su runtime CLI ya no puede iniciar trabajo.
- Un submit Cursor con config v2 congela runtime SDK, versión, modelo+parámetros,
  referencia de credencial, fuentes, sandbox, policy y SQLite/layout en contexto
  v9. El worker
  persiste `create_intent` antes de crear, liga el agent exacto antes del primer
  send y persiste `send_intent` antes de inferir. Los envelopes NDJSON acotados,
  final, metadata y hashes permanecen separados. La identidad lógica no expone
  roots privados del host. La unidad systemd usa `KillMode=control-group` para
  incluir bridge y herramientas descendientes en timeout/abort.
- Una cuota por evidencia estructurada/provider o por un probe post-fallo
  `EXHAUSTED` autenticado durante implementación inicial o corrección entra en
  `waiting_codex_capacity` con rol, turno, prompt, identidad y evidencia del intento.
  `AVAILABLE` reanuda esa misma sesión; `EXHAUSTED` o `UNAVAILABLE` conserva la espera,
  los cambios parciales y los artefactos sin iniciar staging ni review. El único
  bootstrap sin sesión permitido es un reintento autenticado sin trabajo observado.
  Los fallos con identidad incierta o evidencia incompleta bloquean conservando la
  reserva; `scheduler abort` explícito permite cancelarlos sin borrar cambios ni
  artefactos. Si la terminación sigue incierta, la reserva permanece retenida.
- `require_clean_worktree` se congela en submit y se aplica en la admision one-shot del primer tick.

## Estado legacy retirado

Los arboles historicos siguientes ya no tienen comandos de ejecucion:

```text
$XDG_STATE_HOME/ai_dev_loop/runs/<project>/<run-id>/   # state.json legacy
$XDG_STATE_HOME/ai_dev_loop/pr-review-v2/              # motor PR-review v2
```

Eliminalos solo con `scheduler cutover cleanup --confirm delete-legacy-state` tras
aceptacion humana independiente (ver [Desinstalacion y limpieza](desinstalacion-limpieza.md)).
Ese cutover no alcanza `cursor-sdk/`. Una conversación SDK terminada se dispone
con `scheduler cursor-store cleanup` o, si la política del ledger sigue
habilitada, 168 horas después de la última terminación autenticada de todo el
trabajo relacionado, incluida una reconciliación nativa posterior al abort. El
root nativo desaparece; el ledger, los artefactos y el tombstone
`cursor-sdk-disposals/<key>.json` quedan como evidencia.

El layout legacy `runs/` incluia `state.json`, `cursor/`, `codex/`, `git/`, etc.
Esa informacion ya no es la autoridad operativa; conservala solo para auditoria
manual hasta el cutover.

## Recuperacion

No existe `recover` publico en el scheduler central. Ante fallos:

- usa `scheduler status` y `scheduler history` para el checkpoint durable;
- usa `scheduler review retry` para una revisión recuperable, `scheduler
  cursor-retry` para un timeout Cursor elegible, `scheduler cursor-retry <run-id>
  --check` para inspeccionar evidencia de un fallo `cursor_failure` sin mutar el
  ledger, `scheduler cursor-retry <run-id> --force` para un turno inicial o una
  corrección ya terminados en `blocked(cursor_failure)`, incluido el de la hoja
  actual de una secuencia, o `scheduler extend` para
  autorizar más reviews tras agotar el presupuesto; consulta las condiciones en
  la [referencia CLI](../referencia/cli.md);
- usa `scheduler implementer-retry <run-id> --force` para un fallo genérico Codex
  terminado y con sesión ligada. La relación vive en
  `scheduler_codex_implementer_recoveries`; el sucesor guarda el intent y el record
  inmutables bajo `implementer/failure-recovery/`. Un estado `pending` conserva la
  reserva pero no puede ejecutar. Para la hoja vigente de secuencia,
  `scheduler_sequence_implementer_replacements` liga ordinal, generación, entrada
  congelada y adopción; lineage registra `implementer_retry`;
- para Cursor SDK v7-v10, el ledger
  `scheduler_cursor_sdk_reconciliations` y los records protegidos enlazan el
  intento fallido, journal, owner/key/agent, inventario pre-envío y resultado
  nativo. Solo una reconciliación exacta habilita el retry automático o manual.
  El status público exacto de resume sin progreso añade
  `scheduler_cursor_sdk_no_progress` y `cursor/sdk-no-progress/<attempt>/witness-v1.json`.
  Esa fila reserva una continuación, vence a los 60 segundos y consume una sola
  vez el turno lógico; no cambia los hashes históricos de reconciliación ni de
  sucesor. El testigo ata el digest de la captura completa y rechaza una
  secuencia terminal contradictoria. La relectura nativa corre en el worker de
  reconciliación. Si el run sigue en `error`, un tick posterior publica; si
  terminó con salida válida, la ingesta terminal reinyecta sin otro prompt. El
  sucesor de esa reinyección no puede despachar hasta instalar la salida; un
  fallo de copia deja el efecto cercado y el mismo sucesor se reanuda. Una
  lectura perdida se retira contra la reconciliación ready, sin cambiar su hash
  ni el consumo, y solo se reprograma si no publicó resultado. El
  envío vuelve a comprobar ese digest. Abortar la hoja vigente, o su secuencia,
  cancela una reinyección que aún espera instalar la salida, aunque la
  autorización todavía no tenga `successor_run_id`, y conserva el consumo y los
  hashes de la recuperación ready. Abortar el origen no reescribe una
  continuación que ya empezó o fue entregada.
  Sin el testigo, el fallo sigue siendo manual.
  `cursor-retry --check/--force` y la rama Cursor de `implementer-retry` conservan
  agente, reviewer, presupuesto, ordinal y short name. Una creación incierta o
  cero/varios candidatos retienen la reserva sin redispatch; `scheduler abort`
  también espera cancelación/confirmación nativa antes de liberar ownership.
  El journal de creación v2 guarda el inventario público tomado antes de cerrar
  el bridge. El primer envío, si ese inventario prueba un único ocupante sin
  trabajo, persiste la intención de cancelarlo, confirma el estado terminal y
  solo entonces envía. Un ID de ese inventario nunca se adopta como run de
  implementación.   `cursor_sdk_creation_readiness_hold` retiene la reserva; no es
  un fallo reintentable por `cursor-retry`. Un turno posterior no reabre esa
  puerta cuando el lanzamiento trae el path, el digest durable y el binding de
  intento, dispatch y prompt del journal autorizado. Un journal v2 sellado sin
  `send_intent` reconcilia `prompt_unsent` en el record v2 (`record-v2.json`) y
  el evento `cursor_sdk_reconciled_v2`, y despacha el mismo turno; ese resultado
  no adopta el run de creación. Un sobre de resultado perdido no descarta el
  record ya publicado de ese intento: se autentica su path y digest y no se
  abre otra observación. Los records v1 conservan sus resultados
  anteriores. Los journals v1 siguen leyéndose con su autoridad anterior y no
  habilitan esta cancelación.   El presupuesto de preparación no sustituye el
  deadline congelado de un envío ya autorizado. Ping, autenticación, inventario,
  get y cancel conservan un tope corto de transporte. Resume, send y stream
  usan el resto de ese deadline congelado; el temporizador del worker y la
  terminación del árbol de procesos siguen siendo el reloj de pared. Un timeout
  HTTP por inactividad no diagnostica un bloqueo. `wait-progress.jsonl` (schema 1)
  anota la autorización del send, el enlace del handle nativo y la observación
  terminal. Un fallo ordinario de send, readiness o stream sella esa espera.
  `scheduler timeline` y el stderr de resultado del intento muestran la etapa
  y el tiempo, o `unknown` si falta la evidencia. Una espera abierta crece; un
  sello `interrupted` sin handle nativo queda cerrado, sin inventar el handle
  ni un resultado terminal, y no crece en inspecciones posteriores. El stderr
  autenticado del hijo SDK no recibe esas líneas. Silencio, CPU o
  un estado nativo `running` no cuentan como progreso ni como stall. Un send
  perdido sigue la reconciliación nativa autenticada ya existente, sin un
  segundo prompt.
- `scheduler abort` cancela sin borrar artefactos ni cambios staged;
- para trabajo nuevo tras un run terminal, `scheduler submit` con
  `--short-name`, `--resubmission-id <uuid>`, modelo y razonamiento de review
  explícitos (controller A sigue siendo opcional);
  repetir submit sin esa opcion reutiliza el run terminal existente.

Los comandos mutantes anteriores aplican a Cursor SDK o Codex según su contrato.
Para Cursor CLI histórico, `cursor-retry --check` devuelve una clasificación
read-only `ineligible_cursor_cli_runtime_retired` sin abrir SDK, CLI, credencial,
store ni repositorio; start/retry/review-retry/extend y successors se rechazan.

Los contratos de recovery legacy (`recover`, sucesores `interrupted`, checkpoints
`cursor`/`staging`) aplicaban solo al motor `runs/` retirado.

## Locks

`ai_dev_loop` usa:

- locks del scheduler en SQLite (tick lease, capacity, attempts);
- un lock por worktree bajo `$XDG_STATE_HOME/ai_dev_loop/repository-locks/`;
- `locks/cutover.cleanup.lock` durante cleanup destructivo legacy.

## SessionStart records

El hook global guarda metadata minima de sesiones Codex bajo:

```text
$XDG_STATE_HOME/ai_dev_loop/codex-sessions/<session-id>.json
```

No guarda transcript content.

## Proyeccion `integration` (solo lectura)

Los comandos `integration run …`, `integration sequences …` y lecturas de contenido
leen `engine.sqlite3` y artefactos bajo `artifacts/` en transacciones de solo
lectura; no migran esquema ni reservas de escritura. `integration codex-capacity`
no persiste resultados de cuota: solo devuelve una proyeccion JSON efimera tras la
sonda acotada al CLI Codex en `PATH`.

## Secuencias con implementer por fase

Manifest v3 exige `short_name` de secuencia y fase, mientras definición/entrada
v2 sigue congelando runtimes históricos por ordinal y las hojas usan contexto
submitido v6. Manifest SDK v4 conserva los nombres y exige runtime/modelo/parámetros
completos por fase; las preparaciones nuevas usan definición/entrada v4 y contexto
v10 para congelar también SQLite/layout, incluso en secuencias mixtas
Cursor-SDK/Codex. Definición/entrada v3 y contexto v8 permanecen históricos y
JSONL. Los envelopes de ciclo de vida de secuencia siguen v1.
Entradas históricas v1 y contextos v4 conservan Cursor, identidad y hashes.
Preparaciones v1/v2 ya aceptadas conservan replay exacto. Si tienen una hoja
Cursor CLI efectiva no pueden start/materializar/handoff/recovery; una definición
Codex-only histórica conserva esas operaciones. Inputs nuevos deben usar v3
Codex-only o v4 SDK-capable.
El layout protegido `implementer/` aplica igualmente a hojas Codex. Una espera
inicial o de corrección conserva hoja, ordinal, reserva, prompt exacto, sesión y
trabajo parcial entre ticks/reinicio. Solo aceptación de review autoriza el
checkpoint no final; la fase final queda staged en `awaiting_finalization`.

Cada timeout Codex reintentable publica un intent write-once por intento fuente.
El ledger enlaza su hash, sesión, turno, prompt exacto, generación, contador y
espera. Un artefacto publicado antes de un CAS fallido queda huérfano e inerte;
`publish-or-verify` hace idempotente la convergencia del mismo intento.

Después de validar fuentes, instalar/actualizar el paquete es trabajo explícito
del operador. El scheduler instalado no carga automáticamente cambios unstaged,
staged o commits del worktree: ejecuta su versión instalada. No instalar ni
cambiar timers/linger como efecto de tests o revisión de esta fase. La validación
repository-wide, build y aceptación de instalación pertenecen al gate separado
de pipeline/operador. Los tests con fakes no equivalen a aceptación con modelos.

El dashboard instalado es otra proyección de solo lectura sobre esas mismas
autoridades. `dashboard serve` no crea ni repara `engine.sqlite3`, no migra el
schema y no cambia archivos bajo `artifacts/`. Prompt, review y output se leen
por los readers confinados existentes, solo después de una acción deliberada;
el navegador los conserva únicamente en memoria. Ver [Dashboard
local](dashboard-local.md).
