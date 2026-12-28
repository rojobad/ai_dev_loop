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
- `scheduler usage-recalculate --all --check` lee el ledger y los artefactos
  protegidos sin migrar ni escribir. No crea tablas de trabajo, no cambia
  `user_version` y no altera hechos, observaciones ni revisiones. El recibo
  explica por intento la clasificación, la cifra original, el acumulado
  observado, la corregida conocida, las exclusiones, los diagnósticos y
  la evidencia que falta. `--include-codex-rollouts` añade la lectura
  confinada de las sesiones autenticadas y separa el incremento ya
  probado del recuperado. Sin esa opción no abre esos árboles. El original histórico no se colapsa al último
  extremo observado cuando el alcance corregido no se puede acreditar.
  Autentica el digest, el objeto de estado y la identidad del
  checkpoint del run antes de atribuir proyecto o secuencia, y comprueba
  bindings, fences y digest de envelope o ledger de los hechos
  comprometidos y de cada observación, incluidas las de reconciliación,
  también en esquema 22. El publisher del hecho debe coincidir con la
  procedencia, el origen de importación y la observación seleccionada.
  El despacho lógico y la procedencia de origen de esa observación,
  Cursor o Codex, deben coincidir con las columnas SQLite y con la
  pareja autorizada de ruta y digest del hecho.
  El original histórico suma las observaciones almacenadas aunque el
  alcance reconstruido sea de sesión. Un terminal autenticado compatible
  prevalece sobre un prefijo de evento; un conflicto Cursor conserva los
  aportes de evento independientes ya verificados. Si falta el envelope
  de finalización, se reconstruye el journal fijado por la intención de
  reconciliación. Los diagnósticos autenticados de conflicto o
  invalidación se aplican antes de una publicación posterior. Un journal
  de origen ausente conserva un Cursor ya verificado; bytes alterados
  del journal o de la observación fijada entran en conflicto aunque
  falten los hechos. La ausencia de metadata o de la observación
  directa no omite el journal presente. Un journal ausente en un
  publisher de reconciliación no omite la metadata fijada por la
  observación del publisher. Un exceso de tamaño de esa evidencia
  presente deja el inventario incompleto. Un mapping `cursor_events` presente vacío o `null`
  que contradice offsets no vacíos entra en conflicto; la omisión
  histórica sigue admitida. Un total acumulado válido prevalece sobre
  un prefijo de evento aunque la captura esté incompleta. Una
  obligación pendiente de reconciliación conserva el original de la
  observación directa retenida. Metadata de diagnóstico fijada y
  alterada entra en conflicto. Si solo falta la revisión posterior,
  permanece el prefijo anterior verificado únicamente cuando esa
  observación coincide con el digest de su publicación autorizada.
  Una primera observación fijada alterada entra en conflicto. Si la
  revisión posterior está autenticada y falta la prueba anterior, se
  conserva el aporte posterior sin usar bytes anteriores no
  verificados. Los archivos de observación se inspeccionan contenidos,
  sin symlink, como archivo regular, con permisos de usuario y el
  límite de 32 KiB, también si falta la metadata o el journal de
  origen. Un hold de preparación o una interrupción previa al envío
  autenticados quedan `not_applicable`. El journal se autentica
  contenido, sin seguir un symlink y dentro del límite de lectura.
  Un error de
  permiso o de E/S al localizar el journal deja el inventario
  incompleto. Un ledger anterior a 21 se inventaría sin crear las
  tablas de estadísticas. El prerrequisito es una base ya
  checkpointed: si `engine.sqlite3-wal` existe y no está vacío, la
  consulta se detiene sin abrir el ledger ni crear `-shm`. La URI
  inmutable escapa la ruta absoluta del archivo para que `#`, `?` o
  `%` literales no cambien el destino. El guardia WAL y la conexión
  resuelven el mismo archivo físico, también cuando `engine.sqlite3`
  es un enlace. Un WAL pendiente no se ignora, aunque el sidecar ya
  exista. Un error técnico posterior, incluido un publisher oversized
  o un journal que supera el límite, deja el inventario incompleto.
  La publicación de una revisión nueva queda fuera de esta consulta.
- El esquema 24 añade versiones inmutables de publicación histórica,
  ítems por intento, la selección activa, trabajos de recálculo y
  recibos. Esas filas guardan ids, revisiones, contadores y códigos de
  diagnóstico. No guardan prompts, parches, ids de sesión ni texto
  fuente. Un trabajo candidato no alimenta las lecturas públicas.
  `--apply`, `--resume` y `--revert` escriben esas tablas después de
  una admisión de solo lectura. `--check` y un pedido administrativo
  rechazado no migran ni escriben. Las consultas públicas de uso,
  inspect y Dashboard autentican la selección activa contra el recibo
  durable de publicación o reversión, el digest de pertenencia, la
  atribución de cada ítem del alcance y los contadores publicados
  dentro del mismo snapshot SQLite, y fallan cerrado si esa evidencia
  falta o cambió. Un puntero histórico solo es válido en la generación
  inicial o tras un recibo de reversión coincidente.
  La propuesta y la activación exigen que una fila de identidad
  existente coincida con la sesión reconstruida; si no hay fila, la
  reconstrucción histórica sigue siendo válida. Un conflicto de
  fuente queda en el trabajo y entra en la huella de `--check`, así
  que restaurar la fuente no reautoriza la propuesta anterior. Un
  apply con límites distintos de un trabajo interrumpido no lo
  marca en conflicto. El recibo durable se autentica por el esquema
  v1 completo; un recibo de publicación exige el trabajo completado.
  En el esquema 24 la aprobación y la revalidación transaccional
  atan los contadores nativos y normalizados efectivos, incluido el
  razonamiento opcional, y el digest de cada observación autenticada.
  El trabajo posterior al corte publicado permanece visible y
  separado.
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
- Al preparar una reanudación de Codex, la invocación protegida puede fijar
  tamaño y SHA-256 del prefijo de la sesión exacta. El runner o la liquidación
  de un worker detenido verifica la extensión y una única tarea dentro de
  la ventana. La lectura bajo `CODEX_HOME/sessions` (por defecto
  `~/.codex/sessions`) exige raíz privada y archivos regulares sin enlaces.
  Cada lectura está limitada a 2 segundos, 20.000 entradas de directorio,
  64 MiB y 100.000 registros de hasta 4 MiB. El límite en SQLite conserva
  hashes, ventana y contadores. La captura estadística omite transcripciones.
  `task_complete` cierra la tarea incluso si falló. Un tramo medido sin
  cierre aporta solo el mínimo probado. Sin sesión autenticada, como en un
  bootstrap perdido antes de publicar su identidad, el uso queda desconocido.
  Las notificaciones repetidas del mismo extremo, globales o dentro de la
  tarea, conservan las categorías opcionales compatibles. En una sesión
  nueva, un aviso de cuota a cero anterior a la primera tarea se compara
  con el origen autenticado y no impide medir esa tarea. Un aumento
  global real sigue fuera del aporte. Los datos de
  caché y razonamiento de stdout pueden completar el mismo extremo del
  rollout. Cada incremento por categoría requiere prueba en ambos extremos.
  Si la tarea reanudada carece de contador local, el límite opcional
  `fallback_base` conserva la lectura previa a esa tarea. Para usar stdout
  de sesión, esa lectura debe coincidir con el límite anterior del scheduler.
  La invocación fija el extremo del prefijo antes del despacho. Así conserva
  la prueba de actividad ajena incluso si el sufijo queda truncado o stdout
  contiene varios inicios de turno. Durante la ejecución, los registros
  completos y estables también pueden demostrar actividad ajena. El hash
  cubre la cola incompleta, que se excluye al interpretar los eventos.
  Tanto al lanzar como al liquidar, una línea JSON malformada o un evento
  sin los campos necesarios detiene la interpretación. El lector termina
  la lectura acotada y verifica de nuevo el hash del archivo. Si el prefijo
  de lanzamiento quedó incompleto, los registros anteriores pueden descartar
  una resta de sesión. El prefijo dañado no acredita un nuevo intervalo.
  Si hay varios inicios en stdout o falta el final del archivo, los
  registros estables aún permiten detectar una medición parcial o un
  desacuerdo con stdout. En esos casos se descarta la resta de sesión.
  Si la tarea cierra sin medición, se comprueban también los contadores
  externos hasta el fin del worker. Un avance impide usar el acumulado
  de sesión. Una medición propia ya verificada conserva su extremo.
  Si el turno explícito coincide con la tarea cerrada y el stdout completo
  acredita el límite, `fallback_task` guarda el hash del turno y los prefijos
  de lanzamiento y cierre. En el primer turno de una sesión nueva solo hay
  prefijo de cierre y `prior` es nulo. La próxima invocación puede recuperar ese límite
  al verificar el prefijo y la misma tarea. Otra tarea sin medir rompe la
  continuidad.
  Los aumentos globales entre tareas quedan fuera del incremento siguiente.
  Si dos tareas medidas compiten por la misma ventana sin identidad de
  turno, el acumulado de sesión tampoco permite elegir entre ellas.
  Tras una tarea anterior sin cierre, el primer contador del nuevo turno
  identificado sirve de base para medir su incremento interno.
  Si un fallo no dejó siquiera marcadores, la liquidación también consulta
  el intento anterior inmediato del scheduler. Con varias mediciones,
  `first_local` guarda el primer contador de la tarea para calcular ese
  mínimo. Un cierre aislado puede delimitar el próximo intento aunque
  se desconozca el consumo hasta ese cierre. El indicador opcional
  `closed_after_gap` acredita el cierre de una tarea con cobertura
  incompleta. Tras un aumento global, un único contador sin desglose puede
  fijar ese cierre si avanza, se identifica el turno explícito y se verifica
  su final dentro de la ventana del worker. Los intervalos parciales
  anteriores sin ese indicador conservan su interpretación original.
  Si falta el límite de una tarea intermedia o los contadores se contradicen,
  el acumulado de sesión en stdout no prueba cuánto consumió la tarea actual.
  Los incrementos independientes verificados siguen contando.
  Si se confirma la identidad y terminación del worker sin resultado, se
  fija un corte en `usage/stopped/<launch_intent_sha256>.json` incluso si
  faltan contadores. Primero se confirman en SQLite los datos numéricos
  del corte, su ruta y su digest. Una segunda transacción publica o verifica
  el archivo protegido y liquida el hecho. Si se interrumpe, el reintento
  estadístico verifica esa captura y no amplía la ventana leyendo
  actividad posterior. Si el operador aborta durante esa espera, el hecho
  y su límite conservan el estado y el `completion_fence_id` de la parada.
  Mientras la propiedad sea incierta, el backfill
  espera la comprobación del scheduler.
- El journal protegido de Cursor SDK puede incluir registros numéricos
  `usage_checkpoint` ligados al intento, despacho, run nativo y offset.
  Sobreviven a la pérdida del worker y quedan sujetos al digest del journal.
  Si la fuente carece de resultado al abortar, la intención de conciliación
  autenticada puede fijar el journal. Antes de aceptar el resultado del
  worker se comprueban las mediciones y los diagnósticos del journal.
  Si el único offset es contradictorio, el consumo queda desconocido
  incluso si el worker encuentra un acumulado. Otros offsets independientes
  conservan su aporte parcial. Un acumulado
  malformado deja un diagnóstico y los eventos válidos siguen siendo
  parciales. Si un acumulado válido contradice la evidencia, tanto la
  ingesta como el backfill conservan el conflicto y la medición anterior,
  incluso si llega otro publicador. Esto también se aplica cuando el primer
  evento verificable llega en la misma conciliación que el total contradictorio.
  Repetir el resultado vacío del intento original o la misma publicación
  parcial conserva la observación seleccionada y su procedencia.
  Una lectura de conciliación puede fijar además el digest de su observación
  en el registro de recuperación. Cuando solo hay conflicto, el registro
  guarda `usage_conflict_metadata_sha256`. Si se pierde el worker, la
  ingesta y el backfill verifican el vínculo con el envío, la identidad
  nativa y los metadatos antes de confirmar el conflicto. En ausencia de
  observaciones, el hecho conserva la cobertura desconocida y el diagnóstico
  de conflicto al repetir el origen o recibir otra confirmación. El diagnóstico
  de un acumulado malformado se guarda incluso cuando el replay solo repite
  offsets conocidos. Si la conciliación solo aporta evidencia inválida, el
  registro fija `usage_invalid_metadata_sha256` antes de la interrupción.
  La reconstrucción valida el digest y el vínculo del único candidato, y
  vuelve a comprobar los contadores. Una lectura sin uso no genera ese
  diagnóstico. Al adoptar la primera cifra, el hecho conserva el diagnóstico
  y la observación mantiene su procedencia. La captura registra el rechazo
  de cada total terminal antes de sanitizar categorías no numéricas y
  conserva ambos orígenes aunque sus contadores sanitizados coincidan.
  Un evento de stream con una categoría no numérica guarda `rejected`
  en el sobre sanitizado, sin persistir el valor original. Esa marca la
  escribe el adaptador después de copiar los campos del proveedor, de
  modo que un `rejected` posterior o anterior no la sustituye ni la
  fabrica. El journal deja `native: null` para ese offset. La ingesta y la reconstrucción
  respetan esos rechazos y no aceptan el candidato sanitizado como un
  segundo acumulado válido. La recuperación
  comprueba los eventos de los metadatos autenticados incluso si ninguno
  aportó un offset válido.
  Una lectura interrumpida puede aportar eventos completos como uso parcial.
  Cada offset del mismo run nativo cuenta una vez.
  El journal, la captura y la conciliación combinan categorías
  opcionales compatibles para ese offset, incluido un cero explícito.
  Dos cifras explícitas incompatibles generan un conflicto. Si un duplicado
  está incompleto, el checkpoint guarda `native: null` y los hashes de
  vínculo y offset. El conflicto excluye ese offset de la publicación
  y conserva las mediciones independientes. Al reconstruir, el backfill
  aplica las publicaciones autenticadas en orden de registro. La observación
  original y la revisión que reúne varios eventos conservan identificadores
  distintos y el hecho guarda los vínculos de las fuentes que aportaron.
  Si `get_run()` y `wait()` discrepan, el scheduler conserva los eventos
  verificados con cobertura parcial y registra el conflicto. Un total
  nativo de `get_run()` sigue siendo evidencia aunque
  falle el replay o falte el total de `wait()`. Si el journal acredita la
  intención de envío sin registrar el identificador nativo y se descubre
  un único candidato nuevo del agente, el worker guarda la lectura final
  antes del replay en `usage/discovery/<attempt_id>.json`. El recibo vincula
  los contadores al journal, al candidato y al intento de conciliación.
  Ante un timeout, la ingesta comprueba su digest en el resultado autenticado.
  Cuando la conciliación confirma el
  total o lo aumenta, la observación parcial conserva su evidencia original.
  El hecho selecciona una sola observación con el publicador de la conciliación.
  El journal v2 autenticado puede acreditar un bloqueo de preparación
  previo al envío. También puede acreditarlo junto con una conciliación
  tras una interrupción o un aborto. El intento queda en `not_applicable`.
  Encontrar otro run del mismo agente durante el aborto no acredita un envío.
  Una nueva publicación puede quedar en `usage/revisions/` dentro de los
  artefactos del run. La deuda estadística se procesa en tandas acotadas,
  sin enviar prompts ni cambiar la reserva o el estado de recuperación.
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
