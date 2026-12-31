# Referencia CLI

Comando raiz:

```bash
ai_dev_loop [OPTIONS] COMMAND [ARGS]...
```

Opciones globales:

```text
--version
--help
```

## Contrato vigente

El flujo de un run nuevo es `scheduler submit` -> `scheduler start` ->
`scheduler tick`. Para varias fases, usa `scheduler sequence prepare` ->
`scheduler sequence start` -> ticks. El ledger `engine.sqlite3` y los artefactos
protegidos son la autoridad; los `state.json` del motor anterior son históricos.

| Momento | Efecto |
| --- | --- |
| Submit / preparación de secuencia | Congela plan, prompt, configuración y modelos; no invoca agentes ni Git. |
| Start | Registra autorización; la ejecución progresa mediante ticks. |
| Admisión del primer tick elegible | Verifica identidad, entradas, baseline y el handshake `app-server --stdio` de cada comando Codex congelado, antes del trabajo de agentes. |
| Turno Cursor completado | Normaliza staging y conserva el snapshot que revisará Codex. |
| Primera revisión | Crea reviewer B con `codex exec` y registra su identidad exacta. |
| Revisiones y reintentos posteriores | Reanuda el B autenticado con `codex exec resume`. |

Controller A es proveniencia opcional: no hace falta un fork, un mensaje a otra
conversación ni una sesión desktop preexistente para enviar o controlar un run.
Si se proporciona A, su ID debe ser exacto; no se usa como reviewer B. Nunca se
selecciona una sesión mediante `--last`.

La admisión no es una exigencia continua de worktree limpio durante el trabajo
de los agentes. Permanecen las comprobaciones implementadas de identidad,
reservas, entradas inmutables y artefactos revisados en sus respectivos límites.

El preflight Codex usa el comando congelado de cada rol. Un run Cursor SDK
valida solo el reviewer. Un run Codex valida implementer y reviewer; si ambos
roles congelaron el mismo ejecutable, el handshake se hace una vez y un fallo
nombra ambos roles. Cada comando se lanza como
`<comando-congelado> app-server --stdio` con el entorno sanitizado de
subprocesos Codex de ese rol. El handshake envía `initialize`, acepta la
respuesta correlacionada, escribe `initialized` por completo y cierra. El
preflight omite `account/rateLimits/read` e inferencia: establece compatibilidad
de transporte. Un wrapper estricto debe reenviar estas invocaciones del
comando congelado:

```text
login status
--version
debug models
debug models --bundled
app-server --stdio
exec --cd <repo> --sandbox workspace-write -c approval_policy="never" ...
exec --cd <repo> --sandbox workspace-write -c approval_policy="never" resume ...
exec --cd <repo> --sandbox workspace-write ...
exec --cd <repo> --sandbox workspace-write resume ...
```

Las opciones raiz van entre `exec` y `resume`. El implementer usa
`exec --cd <repo> --sandbox workspace-write -c 'approval_policy="never"'`
tanto en el bootstrap como en el resume; `--model` y
`-c model_reasoning_effort=...` van despues en el bootstrap, y `resume`,
`--model`, el esfuerzo, el session id y `-` van despues de esa opcion raiz
en el resume. El reviewer usa `exec --cd <repo> --sandbox workspace-write`
en el bootstrap y `exec --cd <repo> --sandbox workspace-write resume` en
el resume, sin `approval_policy`. En ambos resumes, `--model`,
`-c model_reasoning_effort=...` y el session id van despues de `resume`.

Solo `app-server --stdio` exige stdout de protocolo JSON-RPC limpio hacia el
scheduler. `login status` sigue leyendo el texto de autenticacion en stdout o
stderr. `--version` usa la primera linea de stdout o stderr. `debug models` y
`debug models --bundled` esperan el catalogo JSON del CLI. El `exec` y
`exec resume` del implementer emiten JSONL de eventos. El `exec` y
`exec resume` del reviewer emiten JSONL de eventos y el ultimo mensaje
estructurado del schema de review.

Si el handshake falla, el tick bloquea el run antes de despachar agentes. El
resumen persistido nombra el rol afectado, `app-server --stdio` y un motivo
seguro (`timeout`, `premature_eof`, `protocol_error`, `process_failure`,
`cleanup_failure`, `output_limit` u otro valor tipado; `unknown` si falta).
El recibo del tick usa la accion `blocked` y el detalle `failure_kind`
(`preflight_validation_failed`); no repite ese resumen.

## `scheduler submit`

```bash
ai_dev_loop scheduler submit [OPTIONS]
```

Lee el prompt exacto desde stdin y congela un run `queued` en el ledger central
(`engine.sqlite3`) mas artefactos protegidos bajo `$XDG_STATE_HOME/ai_dev_loop/artifacts/`.
No crea `state.json` legacy, no lanza agentes, no ejecuta preflight ni muta el repositorio
objetivo.

Opciones principales:

```text
--config-path PATH
--short-name TEXT             (obligatorio; 1..35 code points Unicode tras trim)
--project-name TEXT
--repo-path PATH
--plan-path PATH
--prompt-source-path TEXT
--controller-session-id TEXT   (opcional; proveniencia A)
--codex-review-model TEXT      (obligatorio)
--codex-review-reasoning-effort TEXT (obligatorio)
--codex-command TEXT
--review-skill TEXT
--max-review-iterations INTEGER
--cursor-timeout-minutes INTEGER
--codex-timeout-minutes INTEGER
--implementer-provider [cursor|codex]
--implementer-command TEXT
--implementer-model TEXT
--implementer-reasoning-effort TEXT
--implementer-timeout-minutes INTEGER
--resubmission-id UUID   (opcional; envio fresco idempotente tras un run terminal)
--output [text|json]
```

No admite `--codex-session-id`. Repetir submit sin `--resubmission-id` reutiliza
el run existente y reporta su `state_kind` real (por ejemplo `aborted` sin accion
de `start`). Tras un run terminal, usa `--resubmission-id` con un UUID elegido
por el operador para crear un run `queued` distinto; reutiliza el mismo UUID
solo para replay idempotente de ese envio. El primer review del scheduler crea exactamente un
reviewer B con `codex exec` en `--sandbox workspace-write`; los reviews posteriores reanudan
esa misma sesion con `codex exec resume` (nunca `--last` ni un segundo B).

Modelo y razonamiento del reviewer deben ser explícitos en los flags de submit.
Los campos YAML `codex.review_model` y `codex.review_reasoning_effort`, los datos
de A y los defaults del CLI no sustituyen esos flags. Los valores quedan
congelados para bootstrap, correcciones y reintentos. El modelo Cursor se declara
en la selección SDK de config v2 o manifest v4; no cambia el modelo ni el
razonamiento del reviewer.

`--implementer-provider` elige `cursor` (default) o `codex`. Si se omite, el run
sigue siendo Cursor. Para `codex`, `--implementer-model` y
`--implementer-reasoning-effort` son obligatorios y quedan congelados aparte del
reviewer. `--implementer-command` default `codex` y `--implementer-timeout-minutes`
default 90. Esos campos se rechazan si el proveedor es Cursor. Los flags nuevos
que elegían comando/modelo/formato de Cursor CLI ya no existen. El sandbox del
implementer Codex es `workspace-write` y la política de aprobación no interactiva es explícita
(`never`); no hay bypass. En un run standalone o una hoja con definición congelada v2, los ticks ejecutan la
implementación inicial, normalizan staging, crean un reviewer B independiente y
reanudan la sesión implementer exacta para correcciones. Una cuota detectada por
evidencia estructurada/provider, o por un probe post-fallo `EXHAUSTED` con identidad
autenticada y terminación resuelta,
entra en `waiting_codex_capacity` y se reanuda automáticamente solo cuando el
probe actual informa capacidad. Si el probe de espera queda `unavailable`, el
recibo del tick conserva `codex_capacity_probe_unavailable` y añade un detalle
acotado `role=<implementer|reviewer> reason=<motivo tipado>` (`unknown` si falta
el motivo). `EXHAUSTED` permanece en `codex_capacity_exhausted`. Solo
`AVAILABLE` reanuda la sesión, el turno y el presupuesto pendientes del mismo
rol. Un wait histórico sin rol de continuación usa el reviewer. Un contexto v1 histórico sigue ejecutándose si
su provider efectivo es Codex; una selección efectiva Cursor CLI se conserva
para lectura, pero no puede start/retry/extend ni originar trabajo nuevo. Los
timeouts Codex confirmados usan la política acotada compartida de tres reintentos
automáticos por turno.

El scheduler impone `workspace-write` al proceso Codex. El wrapper y la skill de
review siguen exigiendo revisar únicamente el staged y no editar, stagear ni
eliminar intencionalmente archivos del repositorio. Se permite ejecutar pruebas;
la capacidad de escritura no autoriza corregir código para que pasen.

Ejemplo:

```bash
ai_dev_loop scheduler submit \
  --short-name "Mi cambio" \
  --repo-path /path/al/repo \
  --plan-path docs/plans/mi-plan.md \
  --prompt-source-path docs/plans/prompt_mi-plan.txt \
  --codex-review-model "<review-model>" \
  --codex-review-reasoning-effort high \
  --output json < docs/plans/prompt_mi-plan.txt
```

## `scheduler sequence prepare` / `start` / `status` / `abort`

```bash
ai_dev_loop scheduler sequence prepare --manifest /path/to/sequence.yaml [OPTIONS]
ai_dev_loop scheduler sequence start <sequence-id> [--output text|json]
ai_dev_loop scheduler sequence status <sequence-id> [--output text|json]
ai_dev_loop scheduler sequence abort <sequence-id> [--output text|json]
```

Todo prepare nuevo exige un manifest con nombres: v3 para secuencias efectivamente
Codex-only o v4 para Cursor SDK y mezclas. V3 conserva la selección de implementer
de v2 y añade un `short_name` explícito para la secuencia y para cada fase:

```yaml
schema_version: 3
name: codex-only
short_name: Entrega Codex autenticada
phases:
  - name: implementation
    short_name: Implementación
    plan_path: docs/plans/implementation.md
    prompt_source_path: docs/plans/prompt_implementation.txt
    commit_message: "checkpoint: implementation accepted"
    implementer:
      provider: codex
      model: gpt-5.6-sol
      reasoning_effort: xhigh
      timeout_minutes: 90
    codex:
      review_model: gpt-6.1-sol
      review_reasoning_effort: high
  - name: final-validation
    short_name: Validación final
    plan_path: docs/plans/final-validation.md
    prompt_source_path: docs/plans/prompt_final-validation.txt
    implementer:
      provider: codex
      model: gpt-5.6-sol
      reasoning_effort: xhigh
      timeout_minutes: 90
    codex:
      review_model: gpt-6.1-sol
      review_reasoning_effort: high
```

Manifest v4 conserva esos nombres y exige la selección SDK completa por fase;
puede mezclar implementers Cursor y Codex sin compartir sus identidades:

```yaml
schema_version: 4
name: sdk-then-codex
short_name: SDK y Codex
phases:
  - name: sdk-implementation
    short_name: Implementación SDK
    plan_path: docs/plans/sdk.md
    prompt_source_path: docs/plans/prompt_sdk.txt
    commit_message: "checkpoint: sdk accepted"
    implementer: {provider: cursor}
    cursor:
      runtime: sdk-local
      model: grok-4.7
      parameters: {context: 256k, fast: false, reasoning_effort: high}
    codex: {review_model: gpt-6.1-sol, review_reasoning_effort: high}
  - name: codex-final
    short_name: Cierre Codex
    plan_path: docs/plans/final.md
    prompt_source_path: docs/plans/prompt_final.txt
    implementer:
      provider: codex
      model: gpt-6.1-sol
      reasoning_effort: high
      timeout_minutes: 90
    cursor:
      runtime: sdk-local
      model: grok-4.7
      parameters: {context: 256k, fast: false, reasoning_effort: high}
    codex: {review_model: gpt-6.1-sol, review_reasoning_effort: high}
```

Los `short_name` se recortan en los extremos, deben tener 1..35 code points
Unicode y no admiten controles. No tienen que ser únicos. Manifest v1/v2 nuevo
falla indicando el upgrade antes de publicar una secuencia; una preparación
v1/v2 ya aceptada se puede repetir exactamente sin reescribir sus bytes, hashes,
identidades ni un alias editado posteriormente. Si cualquier hoja efectiva usa
Cursor CLI, `sequence start` y los límites posteriores de materialización,
handoff y recovery la rechazan antes de trabajo o checkpoint. Una definición
Codex-only histórica conserva ejecución y recovery.

Los nombres de presentación se editan localmente, fuera de los inputs
congelados:

```bash
ai_dev_loop scheduler run set-short-name <run-id> --short-name "Nombre corto"
ai_dev_loop scheduler sequence set-short-name <sequence-id> --short-name "Nombre corto"
```

Ambos comandos aceptan records preparados o terminales y cambian solo metadata;
no reservan, autorizan, despachan ni reinician trabajo. Una hoja planificada
hereda su alias al materializarse y cada sucesor de recovery lo copia una sola
vez, por lo que replay/restart no pisa una edición manual.

```bash
ai_dev_loop scheduler sequence prepare --repo-path /path/al/repo --manifest /path/to/sequence.yaml
ai_dev_loop scheduler sequence start <sequence-id>
ai_dev_loop scheduler tick
ai_dev_loop scheduler sequence status <sequence-id>
```

Cada fase crea identidades implementer/reviewer independientes. Una espera Codex
inicial o de corrección conserva la hoja actual, ordinal, reserva, prompt y
trabajo parcial; ni crea checkpoint ni materializa sucesor hasta el review
aceptado. `AVAILABLE` desde el probe reanuda la misma sesión exacta, incluso tras
reiniciar el servicio. `EXHAUSTED` o `UNAVAILABLE` conserva la espera; un tick
con probe `unavailable` informa `role=` y `reason=` en el detalle del recibo.
No existe `resume` manual de implementer Codex; el siguiente paso es `scheduler tick`.
Abort impide la siguiente fase y conserva trabajo/evidencia. Una terminación
incierta mantiene la reserva hasta reconciliar el proceso exacto.

Phase 20.1 congela una definicion lineal inmutable de 2 a 32 fases sin reservar el
repositorio, sin invocar Git y sin crear filas en `scheduler_runs`. Cada fase congela
plan, prompt, configuracion efectiva, rutas ejecutables, limites de workflow, modelo y
reasoning de review, y (para fases no finales) el mensaje de commit intermedio. Los
artefactos viven bajo `$XDG_STATE_HOME/ai_dev_loop/artifacts/sequences/`.

`scheduler sequence start <sequence-id>` es la autorizacion explicita de la secuencia
congelada. Materializa solo la fase 1 como un run normal de scheduler con el
`planned_run_id` preasignado, reclama la reserva del repositorio, inserta los eventos
`run_submitted` y `run_authorized`, y deja el run en `authorized` para que el tick
existente haga la admision Git. El comando no invoca Git, Cursor, Codex ni systemd.

Phase 20.3 agrega checkpoint de secuencia entre fases no finales aceptadas por Codex.
Tras un review aceptado de fase intermedia, el run entra en `checkpoint_pending` y el
tick reconcilia un commit local sin firmar (via `write-tree` / `commit-tree` /
`update-ref` CAS), transfiere la reserva al sucesor y materializa la siguiente fase sin
liberar el repositorio. La fase final pasa la secuencia a `awaiting_finalization` sin
commit y libera la reserva con los cambios staged intactos. Los runs standalone no
crean commits.

Phase 20.4 completa el ciclo de vida de secuencias: estados `active`,
`abort_pending`, `blocked`, `aborted` y `awaiting_finalization`; reconciliacion de
outcomes terminales no exitosos del run materializado (`blocked`,
`max_iterations_reached`, `aborted` por abort de secuencia) sin materializar sucesores;
`scheduler sequence abort` como control no destructivo (prepared sin runs, active
delegando al abort de run existente); status enriquecido con conteos agregados,
marcadores de residual risk y prefijos de checkpoint; y reporte seguro
`reports/completion-v1.json` al llegar a `awaiting_finalization` (sin commit/push/PR).

Phase 20.7 y 20.8 anaden lineage de intentos por fase y reintentos manuales
`scheduler review retry` con sucesor same-reviewer. Phase 20.9 hace de esa lineage la
proyeccion de status/report (`attempt_count`, `accepted_run_id_prefix`,
`attempt_kind_labels`, conteo agregado `attempts`) y amplia la reconciliacion para
secuencias con holds de checkpoint en el run actual. La autoridad sigue siendo el ledger
validado mas la lineage autenticada. Los únicos commits del flujo son los
checkpoints locales de fases no finales autorizados al iniciar la secuencia;
no hay commit final, push, PR ni merge automáticos.

Tras `scheduler sequence prepare`, la accion segura es `scheduler sequence start <sequence-id>`; tras un
start exitoso, `scheduler tick` y `scheduler sequence status <sequence-id>`.
`scheduler sequence abort` persiste la intencion antes de delegar al run activo y
cancela fases futuras sin crear filas `scheduler_runs` para ellas.
`scheduler abort <run-id>` durante `checkpoint_pending` impide nuevas mutaciones Git;
un abort de secuencia despues de un ref CAS ya aplicado reconcilia el checkpoint ya
aplicado (sin nuevas mutaciones Git ni sucesor) y completa el abort registrado. Mientras
una secuencia activa o `abort_pending` gobierna el run, o queden holds de
checkpoint/proceso, `scheduler abort` no libera la reserva del repositorio. Un abort de
secuencia con el run materializado ya terminal (p. ej. `max_iterations_reached`) finaliza
la secuencia sin reintentar abort del run. El reporte `reports/completion-v1.json` se publica solo despues de persistir
`awaiting_finalization` y `finalized_at` en el ledger; `completion_report_sha256` se
registra en una reconciliacion replayable por `tick` (sin escribir el artefacto dentro de
la transaccion de finalizacion). Los checkpoints del reporte se verifican contra los
objetos commit reales del repositorio.

Opciones de repositorio, `--config-path`, `--controller-session-id`, `--resubmission-id`
y overrides globales siguen el contrato de `scheduler submit`. Cada fase del manifest
debe declarar `codex.review_model` y `codex.review_reasoning_effort`; la fase final no
puede incluir `commit_message`.
Los dos valores de review provienen del manifest de cada fase, no de flags
globales de review ni de una sesión previa. Cada run planificado crea su propio
B al llegar a su primera revisión; un sucesor de recuperación same-reviewer
conserva el B de su origen autenticado.

## `scheduler start` / `tick` / `status` / `list` / `abort` / `history` / `timeline`

```bash
ai_dev_loop scheduler start <run-id>
ai_dev_loop scheduler tick
ai_dev_loop scheduler status <run-id> [--output text|json]
ai_dev_loop scheduler usage <run-id> [--output text|json]
ai_dev_loop scheduler usage-backfill (--all | --run-id ID | --project-name NAME)
    (--check | --apply) [--batch-size N] [--max-attempts N] [--resume JOB_ID]
    [--output text|json]
ai_dev_loop scheduler usage-recalculate --all --check
    [--include-codex-rollouts] [--batch-size N] [--offset N] [--max-attempts N]
    [--output text|json]
ai_dev_loop scheduler usage-recalculate --all --apply --expected-digest SHA256
    [--include-codex-rollouts] [--batch-size N] [--max-attempts N]
    [--output text|json]
ai_dev_loop scheduler usage-recalculate --resume JOB_ID
    [--batch-size N] [--max-attempts N] [--output text|json]
ai_dev_loop scheduler usage-recalculate --revert REVISION --expected-digest SHA256
    [--output text|json]
ai_dev_loop scheduler list [--output text|json]
ai_dev_loop scheduler abort <run-id> [--output text|json]
ai_dev_loop scheduler history <run-id> [--limit N] [--order oldest|newest] [--output text|json]
ai_dev_loop scheduler timeline <run-id> [--limit N] [--order oldest|newest] [--output text|json]
ai_dev_loop scheduler sequence usage <sequence-id> [--output text|json]
```

`scheduler abort` persiste primero la cancelacion durable, invalida effects/timers/claims
pendientes y no borra artefactos ni cambios staged o unstaged del repositorio objetivo.
Un bloqueo Codex implementer por identidad incierta o evidencia incompleta conserva
la reserva del repositorio. Ese bloqueo permite `scheduler abort` explícito para
cancelar el run; la reserva se libera solo cuando la terminación del intento está
resuelta. Los demás estados terminales mantienen su política de rechazo de abort.

`scheduler history` devuelve eventos acotados y redactados.

`scheduler status` y `scheduler list` exponen `review_iterations_completed` y
`max_review_iterations` segun el techo efectivo de reviews del run. Cuando un run
fue extendido explicitamente, el techo efectivo puede superar el limite congelado en
el contexto enviado; la salida indica el limite enviado solo cuando difiere.

`scheduler usage` es una consulta de solo lectura. Separa el consumo directo del
run y el total de su linaje de recuperación; `scheduler sequence usage` agrega una
vez cada run adoptado por el linaje de fases. Ambos muestran el total conocido y
la cobertura `complete`, `partial`, `unknown` o `not_applicable`.
Conservan categorías nativas y atribuyen Cursor/Codex por rol y etapa. No calculan
costos, no ejecutan proveedores y no reescriben artefactos históricos. En un
ledger schema 21 o posterior leen hechos SQLite ya importados. Si un intento
terminal todavía no tiene hecho, el total permanece desconocido y el diagnóstico
es `backfill_required`. Un ledger más antiguo sigue leyendo artefactos y no se
migra al consultarlo.

Desde el esquema 23, `codex_delta_v1` indica que los intentos nuevos de Codex
aportan el incremento de su propia sesión y rol. Por ejemplo, tres cierres de
100, 160 y 210 tokens aportan 100, 60 y 50. Si el último pertenece a un
sucesor, su directo muestra 50 y el linaje 210. El filtro nunca cambia el
límite de partida. Sin un límite anterior verificable, `codex_boundary_gap`
deja ese tramo fuera del total. Un cero medido sí cuenta.

Desde el esquema 24, una publicación histórica activa sustituye esas
lecturas públicas por la contribución publicada de cada intento incluido.
`history_publication_v1` marca esa selección cuando el alcance
consultado incluye intentos de la revisión activa. Un intento posterior
al corte publicado sigue el contrato vigente y no se mezcla con el
original histórico.

Codex puede emitir los contadores en `stdout`. Si solo se trunca `stderr`, el
scheduler conserva los incrementos verificados aunque bloquee al implementador
por salida incompleta. Si se trunca `stdout`, el prefijo medido puede aportar
tokens, pero no sirve de base para calcular el incremento siguiente. En el
ejemplo anterior, si solo hay evidencia de `stdout`, truncarla después de
recibir 160 deja el tercer incremento sin determinar y el total conocido en 160.

Un fallo, una cancelación o un timeout también pueden aportar tokens. Si el
rollout privado de la sesión autenticada de Codex permite delimitar la tarea,
el scheduler mide su incremento. Con un éxito a 100, un fallo hasta 140 y un
reintento a 210, los aportes respectivos son 100, 40 y 70. Un desacuerdo
entre ambos acumulados produce `codex_rollout_conflict` y excluye esa cifra.
Si una tarea intermedia carece de contadores o el último incremento contradice
el acumulado, `codex_rollout_attribution_gap` impide atribuir a la tarea nueva
el salto de toda la sesión. Se conservan los tramos medidos por separado.
Si entre el último límite a 100 y la reanudación otra tarea llegó a 130,
un stdout de sesión a 140 sin contador local de la tarea reanudada deja
el aporte desconocido, incluso si el rollout permanece sin cambios o el
último registro llega truncado. Se conserva esa exclusión si el archivo
ya estaba dañado al lanzar el intento o si un evento posterior carece
de datos obligatorios. Si la tarea cierra sin medición y el contador
avanza fuera de ella antes de terminar el worker, `codex_rollout_global_gap`
deja el aporte desconocido incluso en la primera tarea. Una notificación
que repite el acumulado sin cambios permite usar el stdout verificado.
En una sesión nueva, las notificaciones de cuota a cero anteriores a la
primera tarea conservan el origen autenticado y no descartan el consumo
verificado de esa tarea. Un aumento global previo sigue excluyendo el
consumo ajeno.
Si el contador global pasa de 100 a 130
y la tarea demuestra un incremento de 10 hasta 140, aporta 10 parciales.
Si el último registro está truncado, su JSON es inválido o los inicios de
turno son ambiguos, ese aporte queda desconocido y se excluye el salto de
40 de la sesión. Si tras el aumento global se verifica el cierre del turno
a 140 pero falta la prueba de su incremento, el fallo queda sin cifra.
Un reintento que llega a 210 desde ese cierre aporta 70.
Desde la primera tarea, si el turno explícito
y su cierre están verificados y no hay actividad ajena, el stdout completo
puede servir de base para medir el siguiente incremento.
Para caché y razonamiento se combinan lecturas
compatibles del mismo extremo, incluido un cero explícito.
Si el fallo a 140 carece de cierre y el nuevo turno identificado solo
demuestra el paso de 150 a 210, el reintento aporta 60 con cobertura
`partial`. El tramo de 140 a 150 queda sin atribuir.
Si el fallo carece de mediciones y el reintento solo acredita el cierre a
210, ambos consumos quedan desconocidos. Un cierre posterior a 240
permite atribuir 30 al siguiente intento.

Para Cursor SDK, si solo se verifican eventos distintos por 12 tokens, el
informe muestra 12 con cobertura `partial`. Un resultado final autenticado de
20 para el mismo envío lleva el total a 20. La conciliación puede completar
la cobertura. Cada offset verificado cuenta una vez. Si se repite con otros
contadores incompatibles o si el total final es inferior a la suma de
eventos distintos, el informe conserva la cifra anterior y señala el conflicto.
Dentro de una publicación, un duplicado contradictorio o incompleto excluye
ese offset. Los demás eventos verificados siguen aportando uso parcial.
Cuando ambas mediciones incluyen razonamiento, su incremento tampoco puede
superar el aumento de los tokens de salida. Si un evento omite esa categoría,
los demás siguen acotando el total posible. Por ejemplo, si un evento acredita
2 tokens de razonamiento entre 3 de salida y otro solo añade entrada, un
acumulado con 1 de razonamiento deja el uso de los eventos como `partial`
con el diagnóstico `conflicting_cursor_usage_evidence`.
Si el acumulado es inválido, `invalid_cursor_usage_evidence` acompaña a
los eventos válidos. Repetir el mismo evento de 12 conserva esos 12
parciales y el diagnóstico. También se conserva el diagnóstico si la
conciliación solo aporta un acumulado inválido y ningún evento nuevo.
Si más tarde llega el primer total válido, el informe conserva el
diagnóstico junto a esa cifra. Si una conciliación recuperada acredita
20 tokens y su único evento es inválido, el informe muestra 20 parciales
con el diagnóstico. La ausencia de eventos por sí sola no lo genera.
Si `get_run()` acredita 20 y `wait()` entrega un total con una categoría
no numérica, la captura rechaza ese segundo total. Los metadatos
protegidos conservan el rechazo de cada fuente aunque los contadores
sanitizados coincidan, incluso cuando un cero entero, un booleano y un
flotante se igualan en Python. La reconstrucción no reinterpreta el
candidato rechazado como otra cifra válida. El informe mantiene 20
parciales con `invalid_cursor_usage_evidence`. Un razonamiento omitido o
un cero explícito siguen siendo válidos. Un evento de stream con una
categoría no numérica conserva un rechazo privado antes de omitir el
valor original, y no aporta su total. Un campo `rejected` del
proveedor no sustituye ni fabrica esa marca.
Un checkpoint de 12 y otro evento distinto de
8 aportan 20 parciales. Un acumulado válido pero incompatible conserva el
conflicto aunque se publique otra lectura después. Si los acumulados se
contradicen y ningún evento aporta una cifra verificable, la cobertura
queda en `unknown` con el diagnóstico de conflicto. Lo mismo ocurre si
el único offset del journal tiene cifras contradictorias al abortar. Si el worker se detiene
tras guardar el registro de conciliación, la recuperación conserva los
diagnósticos acreditados por la evidencia protegida.
A igual total y con categorías compatibles, el informe conserva los tokens
de razonamiento verificados aunque la confirmación omita esa categoría.
Un envío sin cifra queda `unknown`. Un preflight, un bloqueo de preparación
o una conciliación que acredita que no hubo envío queda `not_applicable`.
La consulta lee SQLite sin contactar
al proveedor ni abrir la sesión local.

Si un límite anterior está dañado cuando llega el siguiente intento, la
contabilidad de ese intento queda pendiente. Tras restaurar la evidencia,
el scheduler puede conciliarla en un tick posterior sin repetir la inferencia.

Si otro rol o run ya usó la sesión, un nuevo bootstrap acumulativo queda
fuera de la suma con `codex_unverified_origin`. Esto incluye las identidades
autenticadas conservadas al migrar y las que esperan publicación estadística.
Cuando el scheduler permite
reintentar el primer arranque del implementer por cuota y hay prueba de que
no hubo sesión ni trabajo, el arranque autenticado siguiente puede partir de cero.

Los informes con solo Codex anterior a la activación indican
`codex_historical_v1`. Esos valores pueden contener acumulados solapados y
no sirven como cota inferior. En un alcance con intentos Codex de ambas
épocas, `codex_historical_excluded` señala que los anteriores quedan como
desconocidos. El total parcial corregido sí es una cota inferior.
Los diagnósticos se muestran en texto y en `diagnostics` del JSON.

`scheduler usage-backfill` importa esos hechos históricos. Hace falta exactamente
un alcance (`--all`, `--run-id` o `--project-name`) y exactamente un modo
(`--check` o `--apply`). `--check` informa materialización y cobertura sin crear
tablas, directorios ni progreso. También valida las observaciones
comprometidas de cada hecho; si falta una fila exigida, no pertenece a ese
hecho o su contador no coincide, el comando falla sin reparar ni leer
artefactos. Para Codex moderno comprueba también la revisión seleccionada,
el límite y las huellas de origen con las mismas reglas que `scheduler usage`.
Si hay observaciones sin selección, la preparación queda incompleta.
`--apply` migra el ledger existente e importa
como máximo `--max-attempts` intentos, en lotes de `--batch-size`. El recibo
de texto, igual que el JSON, incluye `job_id` y `job_status`. `--resume`
continúa ese identificador y rechaza un alcance o unos límites distintos.
Si `--apply` o `--resume` detectan una revisión, un límite de Codex,
contadores o diagnósticos dañados al procesar un intento, el comando informa
`usage statistics payload is invalid`. Ese intento queda pendiente y el
trabajo conserva el progreso anterior. El backfill no borra artefactos,
no lanza agentes y no convierte un cursor de trabajo completado en permiso
para borrar fuentes. Un intento terminal todavía no importado entra
en la cobertura del proveedor como `unknown` y queda contado aparte como deuda
de materialización. Una deuda de asentamiento no es un desconocido ya asentado
y deja `remaining` por encima de cero. Un desconocido asentado no bloquea la
preparación. Una historia materializada puede seguir teniendo cobertura
`unknown` si el proveedor no registró contadores. El procedimiento para
hacer esa importación y un respaldo posterior de un solo archivo está en
[Respaldo de estadísticas SQLite](../operacion/respaldo-estadisticas-sqlite.md).
Documentarlo no autoriza ejecutarlo sobre el ledger de producción.

`scheduler usage-recalculate --all --check` es una vista previa de solo
lectura, distinta del backfill. Inventaría proyectos, runs, linajes,
secuencias, intentos y publishers del ledger existente y propone, por
intento, qué cifra se puede corregir, qué evidencia falta y qué importes
deben permanecer separados. `--check` no migra, no escribe, no crea
directorios y no abre el SDK. Un ledger en esquema 23 sigue siendo
legible para esa vista previa. `usage-backfill --check` sigue sin
consultar fuentes para hechos ya comprometidos. Sin
`--include-codex-rollouts` la vista previa conserva el algoritmo
`history-recalculate-v1` y no abre árboles de sesión de Codex.
`--include-codex-rollouts` autoriza la lectura confinada de las
sesiones autenticadas del ledger para recuperar incrementos
demostrables, también en fallos y sucesores. Esa propuesta usa
`history-recalculate-codex-rollouts-v1`. `--apply` exige la misma
opción y el digest de esa propuesta. `--resume` conserva la selección
congelada del trabajo. `--revert` no reabre sesiones. El texto y el
JSON muestran el original, el incremento ya probado, el recuperado,
los desconocidos y los motivos. Una raíz o un archivo con escritura
de grupo, un enlace o un prefijo alterado deja el hueco inexplicado
como cifra y no cambia permisos.

La publicación histórica usa modos exclusivos. `--all --apply
--expected-digest SHA256` exige la huella de una propuesta apta,
completa y sin actividad incompatible. En el esquema 24 la huella
aprobada incluye los contadores nativos y normalizados efectivos,
también el razonamiento opcional, y las observaciones autenticadas
de todo el inventario. `--resume JOB_ID` continúa el mismo trabajo
con los límites congelados. Un apply repetido con
límites distintos de un trabajo interrumpido se rechaza sin cambiar
ese trabajo. `--revert REVISION
--expected-digest SHA256` retira la publicación activa si la huella
coincide y no aparecieron descendientes dependientes. Los modos no se
combinan. La migración al esquema 24 es un paso aparte: se ensaya
sobre una copia, se checkpointa y se aprueba la propuesta de `--check`
posterior a esa migración. `--apply`, `--resume` y `--revert` admiten
el pedido en solo lectura y no migran un ledger histórico. Un rechazo
por esquema, digest, trabajo ausente, actividad incompatible o
propuesta inválida deja autoridad y `user_version` intactos. Tras la
admisión, la escritura checkpointa el WAL. Un trabajo candidato nunca
es fuente pública. Un pedido repetido de la misma propuesta ya
publicada no crea otra revisión. La huella de `--check` en el esquema
24 incluye la generación y la revisión de selección vigentes. Tras
`--revert` esa huella cambia; reutilizar el digest anterior resuelve
el recibo durable y no republica lo retirado. Un reintento de un
trabajo ya completado usa el recibo congelado aunque falten fuentes o
haya actividad posterior independiente, e informa si esa transición
sigue efectiva. `--resume` reclama el escritor antes de cualquier
cambio de estado y rechaza límites distintos, un trabajo en
conflicto, metadata congelada alterada o una propuesta cambiada.
Un ítem en conflicto deja el trabajo en conflicto terminal y no
se reanuda. Si la fuente cambia mientras un trabajo aprobado sigue
interrumpido, un apply de esa misma huella o un `--resume` deja el
trabajo en conflicto durable. Restaurar los bytes no rehabilita la
huella anterior: hace falta un `--check` nuevo. Una identidad de
sesión contradictoria invalida la propuesta y la activación. El
recibo almacenado se valida contra
`scheduler-usage-publication-receipt-v1.json`; un recibo de
publicación con un trabajo no completado es corrupción y no se
reanuda. El
`JOB_ID` de un trabajo interrumpido está en el recibo y en
`scheduler_usage_recalculate_jobs`; los límites congelados son
`batch_size` y `max_attempts` de esa fila. `--revert` rechaza un
objetivo obsoleto, ajeno o bloqueado por un descendiente dependiente
y pide un ensayo nuevo. El texto y el JSON informan `job_id`,
`job_status`, `revision_id`, las huellas y si la selección quedó
publicada. Los códigos de salida administrativos son 0 en éxito, 2
en uso inválido, 4 en validación o esquema y 1 en conflicto,
ausencia, ocupación o corrupción.

La vista previa usa primero los hechos SQLite autenticados. Un JSONL de
Codex o un resultado de Cursor solo completa límites cuando el digest de
origen autorizado y el formato están acreditados. El JSONL histórico de
Codex sin digest y el resultado Cursor CLI con `inputTokens`,
`outputTokens`, `cacheReadTokens` y `cacheWriteTokens` quedan como
candidatos sin verificar, fuera del total corregido. Un resultado CLI
sin `events_sha256` conserva esa clasificación de candidato y no recibe
diagnósticos de recuperación SDK. No se aplica por analogía la fórmula
del SDK. Una fuente ausente no invalida un aporte ya verificado. Un
digest distinto, un symlink o una ruta no contenida es un conflicto de
integridad. Los acumulados históricos de Codex no se copian al total
corregido solo porque el hecho v1 figure completo. El original histórico
suma las observaciones almacenadas y permanece separado del extremo
observado, de la contribución corregida y de las exclusiones. La cadena
causal incluye huecos, fallos y sucesores; un intervalo ambiguo queda
excluido y la resta se reanuda en el siguiente extremo cierto. Las
reclamaciones de origen se leen de las identidades autenticadas y de los
checkpoints SQLite, aunque falten los artefactos del run anterior. Un
bootstrap posterior que reutiliza esa sesión no se cuenta desde cero.
Si un predecesor legado se reconstruye después, la vista previa
reevalúa el sucesor seleccionado, reconstruye diagnósticos y
exclusiones, y no reescribe la revisión almacenada. El replay histórico
de Codex honra identidad de hilo, alcance declarado, huecos negativos
de rollout y el intervalo autenticado solo de rollout. Un alcance mixto
o no verificado, o un error de contador que descalifica, no se limpia
con el rollout almacenado. El extremo fusionado de stdout y rollout,
incluidos los contadores opcionales, queda para los deltas posteriores.
Cursor exige identidad nativa acreditada, el digest del artefacto de
observación y la unión de eventos autenticados antes de elegir un
aporte. Los flags de rechazo de captura, los totales terminales
validados, las partes de evento y la compatibilidad de razonamiento se
aplican antes de aceptar metadata sanitizada. Un terminal autenticado compatible de 20 prevalece sobre un prefijo
de evento 12. Un terminal rechazado o inválido no impide extender
con offsets de evento disjuntos ya verificados. Un conflicto de Cursor
conserva los aportes de evento verificados de forma independiente, tanto
en la reconstrucción directa como en la de reconciliación: 20 cuando la
unión independiente sigue acreditada, y 12 cuando solo el primer offset
permanece cierto. Una evidencia incompleta del primer publisher queda
parcial con `invalid_cursor_usage_evidence`, aunque falten los hechos
Cursor. Si la cancelación deja al origen sin envelope de finalización,
la vista previa reconstruye el journal fijado por la intención de
reconciliación, también cuando el worker ya publicó un total terminal.
Un aborto sin hechos con terminal 8 conserva 12 en conflicto; un
checkpoint contradictorio no inventa 20. Un checkpoint autenticado
como único aporte no se clasifica `cursor_identity_mismatch`. Los
`usage_diagnostics` autenticados, incluidos los registros solo de
conflicto o solo de invalidación, se aplican antes de aceptar una
publicación posterior. Un aborto posterior no promociona 20 sobre un
conflicto ya establecido. Una observación comprometida ya representa la unión; el replay
se compara contra esa unión completa y las revisiones posteriores
compatibles no generan un conflicto falso. Un objeto `usage` inline no
sustituye contadores autenticados contradictorios. El publisher de un
hecho Cursor debe coincidir con la procedencia, el origen de
importación y la observación seleccionada; sustituir otro publisher
elegible, o un publisher ajeno del mismo run, entra en conflicto. La
observación seleccionada, Cursor o Codex, autentica el despacho
lógico, la procedencia de origen disponible y la pareja autorizada
de ruta y digest del hecho; un despacho, una ruta, un digest o un
orden de digest contradictorio entra en conflicto aunque falten los
artefactos. Una observación opcional ausente, o solo el journal
ausente, tampoco en un publisher de reconciliación, no invalida un
aporte SQLite ya verificado. Un journal ausente no omite la
inspección de la observación directa ni de la revisión fijada del
publisher. La ausencia de metadata o de la observación directa
tampoco omite la autenticación del journal presente. En un
publisher de reconciliación, un journal ausente no omite la
metadata fijada por la observación del publisher. Bytes presentes
de la observación fijada que no coinciden
con el digest autorizado entran en conflicto, con o sin hechos; no
se tratan como ausencia. Un journal o una metadata presente con
bytes alterados entra en conflicto aunque falten los hechos Cursor
o falte la fuente hermana. La huella de entrada distingue por fuente
el digest esperado, la disponibilidad y el digest de los bytes leídos.
La huella de propuesta incluye la de entrada. Ambas cambian aunque
la clasificación y los importes se mantengan. Antes de leer el journal
o la metadata, incluso para calcular huellas, se comprueban contención,
permisos y tamaño. Un enlace simbólico en el archivo o en sus directorios
padre, o una ruta no contenida, entra en conflicto. Un exceso de
tamaño, un padre inaccesible u otro error de lectura deja el
inventario incompleto. Solo la ausencia genuina sigue el tratamiento
de fuente ausente. Cambiar los bytes de la observación directa entra
en conflicto. `provenance_json.cursor_events` presente debe coincidir
con `source_event_offsets` y el agregado seleccionado; un mapping
vacío o `null` con offsets no vacíos entra en conflicto y la huella
de entrada incluye esa evidencia de evento. La omisión histórica del
miembro sigue admitida. Un total acumulado válido de 20 prevalece
sobre un prefijo de evento 12 aunque la captura esté incompleta o un
candidato hermano haya sido rechazado; el recibo queda parcial con
`invalid_cursor_usage_evidence` cuando aplica. Una obligación
pendiente de reconciliación autentica el publisher outstanding por
separado de la observación directa retenida y conserva el original
con `fit_to_publish=false`. Un registro solo de diagnóstico que fija
`usage_conflict_metadata_sha256` o `usage_invalid_metadata_sha256`
exige esos bytes de metadata; alterarlos entra en conflicto con o
sin hechos. Si falta solo la revisión posterior y permanece la
observación anterior auténtica, se conserva el prefijo verificado
sin un conflicto falso, y solo si esa observación anterior coincide
con el digest de su propia publicación autorizada. Una primera
observación fijada alterada entra en conflicto. Si la revisión
posterior está autenticada y la prueba anterior no está disponible,
se conserva el 20 posterior sin admitir bytes anteriores no
verificados. Los archivos de observación se leen contenidos, sin
symlink, como archivo regular, con permisos de usuario y dentro de
32 KiB, también cuando falta la metadata, falta el journal de origen
o se recupera una publicación interrumpida; un permiso inseguro
impide publicar y un exceso de tamaño deja el inventario incompleto.
La apertura inmutable escapa la ruta absoluta
del ledger antes de añadir `mode=ro` e `immutable=1`. El guardia WAL
resuelve el mismo archivo físico que la conexión, también si
`engine.sqlite3` es un enlace. Un bloqueo de preparación
autenticado o una interrupción previa al envío confirmada queda
`not_applicable`; un envío ambiguo permanece `unknown`. El
checkpoint del run se autentica por digest, objeto de estado e
identidad `run_id` antes de atribuir proyecto o secuencia. Los
bindings, fences y digest de envelope o ledger de un hecho y de
cada observación, incluidas las publicadas por
reconciliación, deben coincidir con la evidencia de origen aceptada,
también en esquema 22. Las reclamaciones de origen Codex se cargan solo
para las sesiones del inventario visitado, y un reclamante anterior de
otro linaje sigue invalidando el origen aunque su intento quede fuera
del límite. Un bootstrap Codex sin sesión solo se acepta
como `codex_no_session_quota` con la prueba autenticada de identidad
ausente, sin trabajo y con envelope de finalización. `correctable`
sigue la atribución final: un hueco, un origen reutilizado o una
discontinuidad no quedan corregibles. La compatibilidad `uncertain`→`cancelled` solo vale para la
transición autenticada del worker detenido. Los runs idle se
cuentan por existencia de intentos, no por haberlos visitado. Una deuda
o un pendiente de liquidación permanece visible aunque sobrevivan
contadores. El prerrequisito de lectura es una base checkpointed: un WAL
no vacío detiene la consulta sin abrir SQLite. El recibo de texto y el JSON incluyen la
versión `history-recalculate-v1` o
`history-recalculate-codex-rollouts-v1`, las huellas de entrada y de propuesta,
la revisión base, el resumen, el detalle paginado y si el inventario está
completo. El texto expone las mismas categorías numéricas, diagnósticos,
atribución, publishers, exclusiones y subtotales que el JSON, incluidos
candidatos CLI sin total. Un inventario truncado o un error técnico de
lectura, también en publishers de reconciliación, no se puede publicar.
Documentar el comando no autoriza ejecutarlo sobre el ledger de
producción ni publicar cifras.

## `scheduler cursor-retry`

```bash
ai_dev_loop scheduler cursor-retry <run-id> [--check | --force] [--output text|json]
```

`--check` y `--force` son excluyentes. Sin ninguna de las dos banderas, el comando
sigue autorizando solo el reintento de un timeout Cursor ya terminado, con el mismo
prompt, chat y salida que antes.

En contextos Cursor SDK v7-v10, el scheduler prueba primero la ausencia del árbol
de procesos y reconcilia el run nativo con un cliente fresco ligado al mismo
owner/key/agent. Un run terminal conocido se reproduce sin otro envío; uno no
terminal se cancela y confirma antes de habilitar la política normal de retry. Si
se perdió la respuesta de `send`, el inventario público posterior se compara con
el inventario durable anterior: solo un candidato nuevo único se adopta. Cero o
varios candidatos, un backend no observable o una creación sin identidad exacta
permanecen bloqueados con la reserva retenida y cero redispatch especulativo.
Antes del primer envío de un agente con inventario de creación autenticado, el
worker observa como máximo tres veces y durante como máximo diez segundos, dentro
del deadline del intento. Cancela una sola vez el ocupante exclusivo `queued` o
`running` público solo si no hubo envío autorizado y la historia pública del
agente está vacía; confirma que quedó terminal y después envía el prompt una vez.
Un ocupante ya terminal no se cancela. Un estado desconocido, historia pública,
otro run o una prueba ausente dejan `cursor_sdk_creation_readiness_hold` con la
reserva retenida. Esa cancelación no es salida de implementación ni incrementa
reviews. `SendOptions.local.force` no se usa. Un rechazo definitivo
(`AgentBusyError` o `InternalServerError` con código `agent_busy`) autoriza como
máximo un reenvío del mismo prompt en el mismo intento cuando una observación
nueva prueba que ningún run de prompt fue aceptado y que el bloqueador propio ya
es terminal. Un mensaje genérico, un fallo de red o un run nuevo único no
reenvían: el run único se reconcilia y los demás casos siguen retenidos. Los
journals v1 y los agentes sin ese inventario no infieren esta elegibilidad.
Un turno posterior del mismo agente no repite la puerta cuando el lanzamiento
aporta el journal, el digest durable y el binding de intento, dispatch y prompt
de un envío ya autorizado. Un hash recién calculado del archivo, o un journal
huérfano del directorio, no es esa autoridad. El `authorized_send_count`
original del inventario no prueba que ningún prompt posterior fue autorizado.
Si el journal v2 sellado prueba que el prompt nunca se envió, la reconciliación
escribe el record v2 en `record-v2.json` con `prompt_unsent` y el evento
`cursor_sdk_reconciled_v2`, y despacha ese mismo turno una vez. Si el sobre de
resultado se pierde después de publicar ese record, la recuperación autentica
ese path y digest exactos y no abre otra observación nativa. Los records v1
conservan sus resultados anteriores. Un `send_intent` ya escrito conserva el
hold de aceptación incierta. El presupuesto de diez segundos acota las lecturas
de preparación, la cancelación, la confirmación y la comprobación previa a cada
envío o reintento de rechazo. Después de un `send_intent` autorizado, la espera
del handle nativo sigue el deadline congelado del turno.

Con `--check`, el comando es solo lectura: abre el ledger en modo readonly, reconstruye
la evidencia causal del fallo `cursor_failure` (si existe) o autentica el intent y
record de reconciliación SDK, y devuelve un recibo JSON
acotado (`evidence_status`, `turn_kind`, `reason_code`, `safe_summary`,
`sequence_id`, `ordinal`, `recovery_supported`). `recovery_supported` es `true` para
un turno inicial autenticado, sin reviewer B y sin reviews completadas, y también
para una corrección autenticada con reviewer B, el fix exacto, el sobre fallido y
el presupuesto autorizado. Eso incluye la hoja actual de una secuencia bloqueada
en el mismo ordinal. Una hoja de secuencia que ya no es la actual, una secuencia
abortada, un proceso activo o una reserva ajena siguen en `false`. Un run
inspeccionado pero no elegible devuelve recibo, no un fallo de proceso inventado.
Los artefactos protegidos se resuelven con raíces confinadas existentes; no se
crean directorios ni se alteran permisos.

Con `--force`, un fallo terminal autenticado de `cursor.run_turn` en un turno inicial
o una corrección publica un sucesor del mismo chat o, para SDK, del mismo
owner/key/agent. En una secuencia, el sucesor
ocupa el mismo ordinal y la misma entrada congelada; no crea otra fase ni reordena
las entradas. El prompt efectivo es el sobre exacto del intento fallido más una
nota operativa fija. Una corrección conserva el fix crudo, el reviewer B, la
iteración, las reviews completadas y el techo efectivo, incluido un techo extendido;
no reescribe la configuración enviada. El turno inicial de secuencia no inventa
reviewer ni parche staged. El sucesor conserva el índice y los archivos parciales;
`--force` no hace admisión limpia, `git add` ni commit. La publicación pendiente no
despacha un agente: la secuencia tiene que adoptar el sucesor y el cierre listo
instala un solo efecto `cursor.run_turn`. Repetir `--force` sobre el origen
devuelve la relación ya autenticada aunque la secuencia haya avanzado. Un origen
obsoleto sin esa relación se rechaza. Un sucesor que vuelva a fallar puede
forzarse de nuevo con su propio intento y el prompt base original, sin apilar la
nota. La inspección, la publicación `--force`, la repetición de un registro listo
y el despacho autentican cada registro inicial ancestro exigido, su configuración
congelada y los bytes del acarreo de presupuesto. Abortos, procesos activos,
holds sin resolver y dueños de worktree en conflicto se rechazan. `scheduler
sequence abort` cancela un reemplazo pendiente y no materializa fases futuras.

Una corrección bloqueada por `cursor_sdk_preflight_failed` tiene una ruta manual
adicional con `--check` y `--force` cuando la evidencia autenticada registra
`timeout` en la operación `preflight`, no existe el dispatch journal del intento,
`native_run_id` es nulo y la captura de eventos está vacía. Exige terminación,
cero abortos/efectos pendientes y reserva disponible o todavía propia. Reconstruye
`waiting_for_cursor_fix` desde la admisión, identidad SDK, staging, reviewer B,
revisión y prompt persistidos; compara el patch guardado con los bytes actuales
de `git diff --cached --binary`. Una falta o discrepancia rechaza la recuperación.
No llama al SDK para decidir elegibilidad ni crea una reconciliación nativa.
Publica la prueba `cursor/sdk-recovery/preflight-unsent-v1.json` y marca el evento
de sucesor con `recovery_reason: preflight_unsent`. Conserva owner/key/agent,
reviewer, fix, staged, presupuesto y ordinal, y encola una sola corrección en el
sucesor. El origen queda bloqueado. Esta ruta no cubre turnos iniciales, otros
fallos de preflight ni intentos con evidencia de envío; requiere `--force`.

`reason_code` estable (resumen): `authenticated_cursor_failure` o
`authenticated_cursor_sdk_reconciliation` o
`authenticated_cursor_sdk_preflight_unsent` (evidencia causal autenticada);
`sdk_reconciliation_missing`, `insufficient_evidence_history` /
`insufficient_evidence_ambiguous_failure`
/ `incomplete_event_history` (historial incompleto o ambiguo); `insufficient_chat_binding`,
`insufficient_reviewer_binding`, `insufficient_correction_envelope` (faltan enlaces);
`insufficient_sequence_*` (secuencia/hash/ordinal no verificados); `ineligible_*`
(estado, abort, reserva, hoja de secuencia obsoleta); `corrupt_*` (ledger o artefactos
no autentican). `safe_summary` está acotado y no incluye prompts, parches ni salidas de
agentes.

Tras un timeout confirmado de un turno Cursor, el scheduler conserva el mismo run,
chat o agente SDK, reviewer, prompt e iteracion, incluidos los cambios staged y unstaged. Programa
un nuevo intento a los 30 minutos, con un maximo de tres reintentos automaticos por
turno. Cada intento conserva sus propios artefactos; no consume una review adicional.

El comando manual esta disponible desde el primer timeout: adelanta cualquier espera
pendiente y tambien permite continuar tras agotar los tres automaticos. Adelantar una
espera no consume un reintento automatico. El comando encola el intento para el siguiente
tick; repetirlo antes del lanzamiento no crea otro intento. Requiere que el proceso
anterior haya terminado, que el run conserve su reserva y que no haya un abort pendiente.
No repite la admision ni exige limpiar el worktree. Al terminar Cursor, siguen el staging
y la revision normales, incluida la continuacion de la misma secuencia.

`status` expone `cursor_wait_until` y el comando manual; `history` muestra
`cursor_timeout_retry` con la accion, el contador y la fecha. Tras agotar los automaticos,
el run conserva su reserva y espera el comando manual o `scheduler abort`.
Los bloqueos `cursor_timeout` de versiones anteriores no se migran. El timeout de
`create-chat`, los fallos de integridad y las terminaciones inciertas no son reintentables
por este comando.

## `scheduler implementer-retry`

```bash
ai_dev_loop scheduler implementer-retry <run-id> [--force] [--output text|json]
```

Sin flags, autoriza la continuación de un timeout terminal autenticado del
implementador seleccionado. Para Cursor SDK delega a la política existente de
`cursor-retry`; un binding Cursor CLI histórico se rechaza. Para Codex conserva
el mismo run, sesión autenticada, provider, modelo, effort, timeout y bytes del prompt.
El scheduler permite como máximo tres reintentos automáticos por turno, separados por
30 minutos. El consumo acompaña a un sucesor `--force` que continúa el mismo turno y
solo se reinicia al comenzar un turno inicial/corrección genuinamente nuevo. Una
invocación manual adelanta la espera sin consumir su autorización automática, o
autoriza otra continuación después de agotarlas. La CLI solo persiste o adelanta el
efecto; `scheduler tick` es quien despacha el proceso.

Un timeout Codex requiere terminación confirmada, resultado e invocación autenticados,
identidad ya capturada y reserva vigente. El intent inmutable bajo
`implementer/timeouts/` fija el intento fuente, sesión, prompt y configuración. La
continuación no repite admisión, staging ni review. Si encuentra capacidad agotada,
entra en `waiting_codex_capacity` y luego reanuda el mismo turno y presupuesto. Abort,
identidad incierta, evidencia corrupta o terminación no resuelta no autorizan el retry;
los holds de integridad conservan la reserva hasta abort explícito.

Con `--force`, un run bloqueado por
`codex_implementer_failure` puede publicar un único sucesor si el intento terminó,
la sesión implementer quedó autenticada y la evidencia de invocación, resultado y
artefactos coincide. El origen bloqueado permanece inmutable. El sucesor conserva
provider, comando, modelo, effort, timeout, sandbox, sesión y bytes exactos del prompt;
una corrección conserva además el mismo reviewer B, fix crudo, patch revisado,
reviews completadas y techo efectivo extendido. No repite admisión limpia ni descarta
trabajo parcial: en el límite de recuperación comprueba que el estado actual coincide
con el capturado al terminar el intento, sin exigir un baseline limpio. Una publicación
pendiente no despacha; `tick` reconcilia los artefactos y solo una relación `ready`
instala `codex.implementer_resume`. Repetir el comando devuelve el mismo sucesor, y un
sucesor que falle de nuevo necesita otro `--force`. Si el origen es la hoja vigente
de una secuencia, el sucesor se adopta en el mismo ordinal y entrada congelada mediante
intent durable, lineage `implementer_retry` y transferencia de reserva antes del
dispatch. Tras aceptación continúa el checkpoint no final ordinario o el staging final.

Para provider Cursor, este comando compartido delega en la misma recuperación
autenticada de `scheduler cursor-retry`. En SDK, tanto el timeout sin `--force`
como el sucesor manual exigen primero el record de reconciliación nativa; el
sucesor conserva owner/key/agent, reviewer B, presupuesto y short name. El comando
Cursor existente conserva su compatibilidad y sus recibos propios.

Un turno SDK cuyo evento público `status` termina exactamente con
`Agent turn stopped after repeated resume attempts made no progress`, el agente
y el run nativo propios, y el estado nativo final `error`, reserva una sola
continuación automática de ese turno lógico. El despacho más temprano es 60
segundos después de la autorización. `status` muestra la categoría, la acción,
el consumo `1` y `due_at`; durante la espera no pide otro `--force`. Un segundo
fallo igual queda para `implementer-retry --force` y conserva el consumo. Un
fallo distinto, un timeout, una espera de capacidad o un registro histórico sin
ese testigo siguen el camino manual. Antes de publicar, el worker de
reconciliación —con su plazo y su terminación de proceso ya existentes— vuelve
a leer el run nativo. Si sigue en `error`, un tick posterior publica el sucesor.
Una observación no terminal o desconocida no envía otro prompt; un `finished`
con salida recuperable se reinyecta por la ingesta terminal y, si el origen es
una secuencia, por la adopción de la hoja vigente. Ese sucesor no puede
despachar hasta que la salida recuperada queda instalada; si la copia falla, el
efecto queda cercado y el siguiente tick reanuda el mismo sucesor. Una lectura
cuyo worker se pierde se retira sin cambiar la reconciliación ready ni el
consumo, y solo se reprograma cuando no llegó a publicar resultado. El envío vuelve a autenticar
el digest completo de la captura original. Abortar la hoja vigente, o su
secuencia, cancela una reinyección que aún espera instalar la salida y conserva
el consumo y los hashes de la recuperación ready. Abortar el origen solo cancela la
continuación mientras no ha empezado ni se ha entregado. El diagnóstico no
atribuye una causa de red ni imprime el mensaje crudo o IDs nativos completos.

`--force` rechaza timeouts, esperas de capacidad, abortos, terminación incierta,
identidad no ligada, hojas obsoletas sin relación y evidencia corrupta sin crear
sucesor. `status` e inspect de run/secuencia exponen
`implementer_retry_wait_until`, el contador automático y el límite de timeout.
`history` registra `codex_implementer_timeout_retry` sin publicar IDs completos,
prompts ni salida del agente.

## `scheduler extend`

```bash
ai_dev_loop scheduler extend <run-id> --max-review-iterations <higher-total> [--output text|json]
```

Autoriza un techo absoluto mayor de reviews Codex para el mismo run cuando esta en
`max_iterations_reached`. El comando es process-free: no invoca Cursor ni Codex;
reacquire la reserva del worktree, registra el evento `review_budget_extended`,
transiciona a `waiting_for_cursor_fix` con el fix prompt exacto de la review
agotada y encola el efecto de correccion del implementer congelado: `cursor.run_turn`
para Cursor o resume de la misma sesión implementer para Codex. Repetir el mismo
objetivo absoluto es idempotente. Fuera de ese replay, un objetivo menor o igual al
techo efectivo actual se rechaza.

## `scheduler review retry`

```bash
ai_dev_loop scheduler review retry <run-id> [--output text|json]
```

Autoriza una revisión de nuevo sin lanzar procesos; el siguiente tick ejecuta
el intento. La acción depende del checkpoint durable:

| Estado de origen | Comportamiento |
| --- | --- |
| `waiting_codex_review_retry` | Encola un reintento del mismo run, reviewer, modelo, razonamiento e iteración. |
| `waiting_codex_capacity` con rol reviewer histórico/actual | Permite autorizar explícitamente el reintento conservando el reviewer; no cambia de modelo ni garantiza cuota disponible. Un wait con rol implementer se rechaza sin mutación porque lo gobierna el probe automático del tick. |
| `blocked` elegible | Crea o reutiliza un sucesor con el mismo reviewer y evidencia autenticada; conserva inmutable el origen. |

En una secuencia, la recuperación coordina el reemplazo con su lineage y reserva.
No vuelve a ejecutar una implementación ya completada para reintentar la review.
Un reintento operativo no consume por sí solo una revisión completada.
La repetición de una autorización ya registrada no debe duplicar el intento.

Cuando el fallo clasificado es `codex_workspace_routing_timeout` (mensaje terminal
exacto `workspace routing discovery timed out` en `turn.failed`), el scheduler
puede autorizar hasta doce reintentos automáticos por iteración de review: el
primer reintento queda debido 300 segundos después de registrar el fallo y cada
fallo elegible posterior programa otro retraso de 300 segundos. Los ticks en o
después de la hora debida comparten la misma autorización durable que
`scheduler review retry` (origen `automatic` en el ledger). Agotado el cupo, el
run permanece en `waiting_codex_review_retry` y requiere `scheduler review retry`
manual; un timeout de la sonda de capacidad no bloquea un reintento de routing
elegible. Los waits históricos no ganan autorización automática al actualizar.

No todos los bloqueos admiten recuperación: una identidad B incierta o evidencia
de integridad inválida no se resuelve creando otra sesión. Consulta `scheduler
status` y su acción segura; conserva los artefactos de diagnóstico. Este comando
no es el antiguo `recover` ni un envío fresco con `--resubmission-id`.

## Detalle de `scheduler timeline`

`scheduler timeline` devuelve una tabla acotada de intentos Cursor/Codex por
iteracion: fase, ordinal de reintento, estado seguro, marcas de tiempo durables
y `observed_duration_seconds` solo cuando existen `launch_requested_at` y
`completed_at`. Para un turno Cursor SDK tambien proyecta `sdk_wait_stage`,
`sdk_wait_waiting_for_initial_response` y `sdk_wait_elapsed_seconds` desde el
artefacto `wait-progress.jsonl` de ese intento. Si el artefacto no existe o no
se puede autenticar, los tres campos son `unknown`. Una espera abierta crece
con el reloj de inspeccion. Un sello `interrupted` sin handle nativo queda
cerrado: `sdk_wait_stage` es `interrupted`, la espera ya no esta abierta y el
tiempo queda congelado entre la autorizacion y el sello, o `unknown` si ese
cierre no se puede establecer. No inventa un handle ni un resultado terminal.
Si el handle ya estaba enlazado, la etapa sigue siendo ese enlace y el tiempo
queda congelado en el enlace. La espera del primer
resultado nativo no afirma que el modelo este detenido ni que haya progresado:
un estado nativo `running`, el uso de CPU o la ausencia de texto no cambian
esa proyeccion. No incluye cola, preflight, IDs internos, prompts ni salidas
raw. Limite por defecto 50; maximo duro 200. Valores mayores se truncan y
`truncated` indica overflow.

## `scheduler cutover cleanup`

```bash
ai_dev_loop scheduler cutover cleanup --confirm delete-legacy-state [--dry-run] [--output text|json]
```

Elimina solo `$XDG_STATE_HOME/ai_dev_loop/runs/` y `pr-review-v2/` tras validar el state
root, rechazar symlinks, comprobar que no hay trabajo scheduler activo y adquirir
coordinacion contra ticks concurrentes.

En modo JSON, el anuncio de rutas exactas va a stderr; stdout contiene un unico documento JSON.

Ese comando no inspecciona ni borra `cursor-sdk/`. La retención de conversaciones
SDK tiene un comando distinto.

## `scheduler cursor-store`

```bash
ai_dev_loop scheduler cursor-store policy [--automatic enabled|disabled] [--output text|json]
ai_dev_loop scheduler cursor-store cleanup [--conversation-key KEY | --owner-run-id RUN] [--dry-run] [--output text|json]
ai_dev_loop scheduler cursor-store cleanup --conversation-key KEY --confirm delete-cursor-sdk-conversation
```

La política efectiva vive en el ledger, no en `ai_dev_loop.yaml` ni en la edad
de un directorio. El operador la fijó el 2026-10-20: limpieza automática
habilitada y 168 horas desde la terminación durable de todo el trabajo
relacionado. `policy` la muestra. `--automatic disabled` o `enabled` cambia
solo ese interruptor y conserva la ventana, la fuente y el instante de la
decisión. Si la fila no existe, la limpieza automática no corre y no se
reconstruye a partir de directorios ni de un recibo antiguo; `policy
--automatic enabled` vuelve a escribir la misma decisión.

`cleanup` sin `--confirm`, y también con `--dry-run`, solo previsualiza. No
borra, no abre el bridge y no llama a un modelo. Esa inspección, igual que
`policy` sin `--automatic`, abre el ledger en solo lectura cuando el archivo ya
existe. Un ledger ausente o un esquema anterior a la retención no crea
directorios, no migra, no siembra la política y no cambia permisos. Apply exige
`delete-cursor-sdk-conversation` y exactamente un `--conversation-key` o
`--owner-run-id`. Borra un único root de aplicación
`$XDG_STATE_HOME/ai_dev_loop/cursor-sdk/<sha256-owner>/` cuando el owner, el
backend y la ruta autentican, no queda un intento vivo o incierto, y ninguna
referencia relacionada puede despachar, extender, reintentar o reanudar.
Persiste la intención antes de borrar y después un recibo con tombstone en
`cursor-sdk-disposals/`. La publicación exige un directorio real del mismo
usuario y crea el temporal con `O_EXCL|O_NOFOLLOW`; un enlace simbólico en el
directorio, el temporal o el destino se rechaza sin escribir fuera. Si otra
generación del fence ya completó el recibo, el worker vencido republica esos
bytes y no sustituye el tombstone. Cada publicación usa un temporal propio;
no borra el temporal de otra publicación en curso. Si dos publicaciones crean
`cursor-sdk-disposals/` a la vez, la que pierde `mkdir` acepta el directorio
real del mismo usuario y sigue; un enlace o un archivo en ese path se rechaza. Un tick posterior republica
el tombstone ausente de un recibo ya confirmado, sin volver a borrar ni ocupar
el cupo de borrados nuevos. Repetir el apply converge al mismo recibo.

La limpieza automática usa las mismas reglas dentro de `scheduler tick`, en
lotes acotados, solo cuando la política está habilitada y el reloj UTC está
en o después de `terminación + 168h`. Ese instante es el máximo de la
terminación autenticada de cada run relacionado y, cuando existe, de la
reconciliación nativa autenticada (`cursor_sdk_reconciled` /
`cursor_sdk_reconciled_v2`). Un abort cuyo checkpoint ya no tiene `cursor.sdk`
sigue identificándose por esa intención autenticada. Un ancestro `blocked`
tampoco impide la limpieza cuando una publicación de sucesor `ready` y
autenticada lo reemplazó y todo ese linaje ya terminó; el estado histórico no
se reescribe. El reloj no empieza en `aborted_at` si la reconciliación
terminó después. Un tick anterior
no borra. La ausencia del scheduler no promete una hora exacta de borrado:
ocurre en el siguiente tick de mantenimiento. La política deshabilitada deja
el apply manual disponible. Un `aborted` limpio cuenta como terminado;
`max_iterations_reached`, esperas, checkpoints, recovery, handoff y abort sin
reconciliar no se borran. La edad no sale de `mtime`, de `updated_at` ni de
otra columna SQL mutable. Falta de evidencia de terminación o un payload
dañado impide el borrado.

Se conservan el ledger, `artifacts/`, credenciales, repositorios, backups del
operador, estado Codex, conversaciones no relacionadas y el estado global de
Cursor. No hay barrido global del CLI ni parser de blobs nativos. El cutover
sigue limitado a `runs/` y `pr-review-v2/`.

## `scheduler timer`

```bash
ai_dev_loop scheduler timer validate [--output text|json]
ai_dev_loop scheduler timer install [--enable] [--output text|json]
ai_dev_loop scheduler timer status [--output text|json]
ai_dev_loop scheduler timer disable [--output text|json]
```

`install` escribe unidades empaquetadas bajo `~/.config/systemd/user/` y recarga
`systemctl --user`. `--enable` es explicito; `submit` y `tick` no habilitan timers.

La unidad de servicio empaquetada invoca `ai_dev_loop scheduler tick` mediante
`/usr/bin/env` con un `PATH` acotado que incluye `%h/.local/bin` (instalacion
habitual con `uv tool`) mas los directorios binarios del sistema. No ejecuta un
shell ni lee archivos de perfil interactivos.

La configuración real en WSL (systemd, `linger`, habilitación, actualización,
verificación y deshabilitación) se documenta en
[Timer del scheduler en WSL](../operacion/timer-systemd-wsl.md).

## `controller status`

```bash
ai_dev_loop controller status \
  --repo-path PATH \
  (--run-id TEXT | --controller-session-id TEXT) \
  [--include-terminal] \
  [--output text|json]
```

Lookup read-only. Con `--run-id` y `--repo-path` basta; no requiere A. Con
`--controller-session-id` se conserva el descubrimiento legacy por proveniencia A.
Sin ninguno de los dos selectores, falla con un error de validacion. Ante
ambiguedad (0 o N matches legacy) no elige por timestamp; usa `--run-id`.

## `doctor`

```bash
ai_dev_loop doctor [--repo PATH] [--output text|json]
```

Verifica el entorno local y, opcionalmente, la configuración de un repositorio.
Si está instalado el SDK de Cursor, `cursor_sdk_version` informa su versión y
comprueba el mínimo del paquete sin iniciar el bridge ni leer la credencial.
`cursor_version` corresponde al ejecutable `agent`. Es una consulta de solo lectura.

## `config validate`

```bash
ai_dev_loop config validate [--repo PATH] [--config-path PATH] [--output text|json]
```

Valida `ai_dev_loop.yaml`.

## `integrations install`

```bash
ai_dev_loop integrations install [OPTIONS]
```

Opciones:

```text
--output [text|json]
--target [wsl-cli|codex-desktop-wsl]
--windows-codex-home PATH
--wsl-distro TEXT
--wsl-hook-python TEXT
--wsl-hook-script-path PATH
--install-session-bridge
```

## `integrations uninstall`

```bash
ai_dev_loop integrations uninstall [OPTIONS]
```

Opciones:

```text
--output [text|json]
--target [wsl-cli|codex-desktop-wsl]
--windows-codex-home PATH
--wsl-distro TEXT
--wsl-hook-python TEXT
--wsl-hook-script-path PATH
```

## `integrations status`

```bash
ai_dev_loop integrations status [OPTIONS]
```

Opciones:

```text
--output [text|json]
--target [wsl-cli|codex-desktop-wsl]
--windows-codex-home PATH
--wsl-distro TEXT
--wsl-hook-python TEXT
--wsl-hook-script-path PATH
```

## `integration` (API local JSON)

```bash
ai_dev_loop integration info [--output json]
ai_dev_loop integration runs list [--kind all|standalone|sequence] [--offset N --limit N]
ai_dev_loop integration run inspect RUN_ID
ai_dev_loop integration run attempts RUN_ID [--offset N --limit N]
ai_dev_loop integration run timeline RUN_ID [--offset N --limit N]
ai_dev_loop integration run history RUN_ID [--offset N --limit N]
ai_dev_loop integration run plan RUN_ID [--offset BYTE_OFFSET --limit BYTE_LIMIT]
ai_dev_loop integration run initial-prompt RUN_ID [--offset BYTE_OFFSET --limit BYTE_LIMIT]
ai_dev_loop integration run reviews RUN_ID [--offset N --limit N]
ai_dev_loop integration run review RUN_ID --attempt ATTEMPT_ID
ai_dev_loop integration run review-content RUN_ID --attempt ATTEMPT_ID --kind prompt|response|review-markdown|cursor-fix-prompt [--offset BYTE_OFFSET --limit BYTE_LIMIT]
ai_dev_loop integration sequences list [--offset N --limit N]
ai_dev_loop integration sequence inspect SEQUENCE_ID
ai_dev_loop integration sequence phase-runs SEQUENCE_ID --ordinal N [--offset N --limit N]
ai_dev_loop integration sequence phase-plan SEQUENCE_ID --ordinal N [--offset BYTE_OFFSET --limit BYTE_LIMIT]
ai_dev_loop integration sequence phase-prompt SEQUENCE_ID --ordinal N [--offset BYTE_OFFSET --limit BYTE_LIMIT]
ai_dev_loop integration sequence report SEQUENCE_ID [--offset BYTE_OFFSET --limit BYTE_LIMIT]
ai_dev_loop integration run output RUN_ID --attempt ATTEMPT_ID --stream stdout|stderr [--offset BYTE_OFFSET --limit BYTE_LIMIT]
ai_dev_loop integration codex-capacity [--output json]
ai_dev_loop integration dashboard projects [--offset N --limit N]
ai_dev_loop integration dashboard summary --from UTC --to UTC [--project NAME] [--time-zone IANA]
ai_dev_loop integration dashboard runs --from UTC --to UTC [--project NAME] [--time-zone IANA] [--offset N --limit N]
ai_dev_loop integration dashboard activity --from UTC --to UTC --metric submissions|review-rounds|process-hours [--project NAME] [--time-zone IANA]
ai_dev_loop integration dashboard token-usage --from UTC --to UTC [--project NAME] [--time-zone IANA] [--run-id RUN_ID]
```

Namespace singular para el contrato JSON que consumirá el Bridge futuro. Todas
las órdenes de este namespace emiten un único documento JSON en stdout; `--help`
sigue siendo ayuda normal de Typer. El namespace plural `integrations` (instalación
Codex global) no cambia.

La API actual **1.13** expone `dashboard`, nombres cortos, `tokenUsage` y
`dashboardTokenUsage`. La ausencia de la
capacidad dashboard en un payload histórico significa que las consultas de
dashboard no están disponibles; la ausencia de `dashboardTokenUsage` significa
que `token-usage` no está disponible. Las
lecturas de runs, secuencias, revisiones, salidas de procesos y dashboard abren el
ledger en solo lectura y no migran la base de datos.
`integration info` no requiere ledger. `integration codex-capacity` ejecuta una
sonda acotada de capacidad sin persistir cuotas en el ledger. El único formato
admitido es JSON; la presencia obligatoria del flag `--output json` depende del
subcomando, según su ayuda.

Las consultas dashboard tienen rango `[from,to)`, zona IANA, proyecto exacto
opcional y páginas de 25 por defecto. `dashboard.runs` admite hasta 1000 por
página; las demás colecciones conservan el máximo de 100. `summary`/`runs` usan
el primer lanzamiento de ejecución; `activity` fecha eventos o intervalos y
entrega segundos para `process-hours`. `token-usage` agrega el uso directo de
esa misma cohorte, o de un run directo cuando `--run-id` pertenece a ella. El
modelo es el configurado en la invocación autenticada. Las categorías pueden
solaparse; las hojas de flujo no se solapan y suman el total conocido. El
Dashboard muestra esa consulta como flujo, composición y categorías de la
cohorte, y como consumo directo del run seleccionado. Los límites de
scope/tiempo/envelope fallan sin resultados parciales. Estas órdenes no leen
contenido sensible ni
observan capacidad actual.

Detalle del sobre, códigos de error, paginación y lecturas sensibles:
[API de integración local](integration-api.md).

## `dashboard serve`

```bash
ai_dev_loop dashboard serve [--port PORT]
```

Inicia en primer plano el servidor de lectura local del dashboard. `PORT` es un
entero entre 1 y 65535 y su valor por defecto es `8765`. El proceso enlaza
exclusivamente `127.0.0.1`; no existe opción para cambiar host, ejecutarlo como
daemon, abrir el navegador ni habilitar acceso LAN.

La ruta `/` sirve el frontend React/ECharts empaquetado: filtros válidos de
proyecto/preset inmediatos y campos escritos con debounce de 400 ms,
resumen por proyecto/estado, workload por secuencia o standalone y capacidad
Codex actual, mapa/timeline enlazados y calendario de actividad seleccionable.
El cliente refresca solo widgets visibles con cadencias acotadas (30 segundos
para summary/map/activity, 10 para el run seleccionado y 60 para capacidad), un
máximo de dos lecturas activas, Pause/Resume, cancelación por visibilidad y
`Refresh current scope` explícito incluso durante Pause. El mapa carga la cohorte
completa automáticamente, con lotes adaptativos ante el error tipado de sobre.
Nunca refresca contenido sensible automáticamente. Los assets son same-origin y
no usan CDN; Node solo interviene al
construir o probar el frontend. `POST /api/dashboard/read` expone únicamente las
operaciones tipadas y allowlisted documentadas en la [API de integración
local](integration-api.md). El proceso no inicia, aborta, reintenta ni repara
trabajo del scheduler. `Ctrl-C` cierra el socket y el trabajo de lectura propio.
Un puerto inválido u ocupado falla antes de abrir el ledger o crear storage XDG.

La guía [Dashboard local](../operacion/dashboard-local.md) documenta instalación,
uso y refresco. [Referencia del dashboard](dashboard.md) fija las definiciones
de cohorte, métricas, cobertura, roles y límites.

## `integrations sessions`

```bash
ai_dev_loop integrations sessions install [--output text|json] [--windows-codex-home PATH] [--wsl-codex-home PATH]
ai_dev_loop integrations sessions status  [--output text|json] [--windows-codex-home PATH] [--wsl-codex-home PATH]
ai_dev_loop integrations sessions list    [--output text|json] [--windows-codex-home PATH] [--wsl-codex-home PATH] [--desktop-sessions-dir PATH] [--limit INTEGER]
ai_dev_loop integrations sessions remove  [--output text|json] [--wsl-codex-home PATH]
```

Gestiona el symlink seguro `sessions/from-desktop`.

## Comandos retirados (Phase 17.7)

Los siguientes comandos ya no existen en la CLI publica:

- `prepare`, `start`, `resume`, `recover`, `extend`, `launch`
- `abort`, `status`, `list`, `logs`, `inspect` de nivel superior
- `pr-review` y `github doctor`

La accion segura para trabajo nuevo es `scheduler submit` + `scheduler start` + `scheduler tick`
(o timer habilitado explicitamente). Para retirar estado legacy, usa
`scheduler cutover cleanup` solo tras aceptacion humana independiente.

## Ejemplo standalone Codex

```bash
ai_dev_loop scheduler submit \
  --short-name "Implementación con Codex" \
  --repo-path /path/al/repo \
  --plan-path docs/plans/implementation.md \
  --prompt-source-path docs/plans/prompt_implementation.txt \
  --implementer-provider codex \
  --implementer-model gpt-5.6-sol \
  --implementer-reasoning-effort xhigh \
  --codex-review-model gpt-6.1-sol \
  --codex-review-reasoning-effort high \
  < /path/al/repo/docs/plans/prompt_implementation.txt
ai_dev_loop scheduler start <run-id>
ai_dev_loop scheduler tick
```

La recuperación manual y automática de timeout/fallo genérico del implementer
Codex, los sucesores de recuperación y el cambio de provider/modelo quedan
diferidos. `cursor-retry` y recovery de review no pueden recuperar implementación
Codex ni convertir su espera de capacidad en review. La continuidad automática
por capacidad sí está implementada. El probe compartido no separa cuota por
modelo: conserva ventanas relevantes con política conservadora; una fecha
transcurrida por sí sola no autoriza reintento.
