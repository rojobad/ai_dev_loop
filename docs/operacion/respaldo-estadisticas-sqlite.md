# Respaldo de estadísticas SQLite

Este procedimiento es documentación para una ventana de mantenimiento ya
autorizada. No instala el paquete, no importa el ledger vivo, no cambia el
timer, restic ni la retención, y no borra artefactos.

La frontera es: materialización aceptada, snapshot SQLite consistente, restaure
de un solo archivo en otra copia, equivalencia de solo lectura y evidencia del
operador. Una instantánea importada a medias permanece visiblemente parcial.
Perder la fuente no degrada un hecho conocido ya importado. Verificar una
restauración no autoriza ejecución, Git ni borrado.

Los contadores actuales por modelo, rol y etapa son autoridad de la base una
vez importados. Prompts, parches, reviews y la evidencia de sesión que permite
reanudar un agente no viajan en una copia de solo `engine.sqlite3`. El tamaño
depende de los hechos guardados; no hay un tamaño fijo ni una razón de
compresión prometida.

## 1. Aceptar e instalar el paquete final

Durante la ventana autorizada, instala el wheel o sdist ya aceptado con el
intérprete del entorno del scheduler. El paquete base exige Python 3.11 o
posterior y no exige el extra `cursor-sdk` para leer estadísticas. No cambies
el driver instalado mientras el árbol de fuentes todavía está en revisión, y
no hagas esa instalación como parte de la validación de esta fase.

## 2. Respaldo inicial consistente, conservando artefactos

Detén writers antes de copiar. Comprueba el timer solo si esa comprobación fue
autorizada, y no lo deshabilites desde este documento. Con el writer detenido,
toma una copia SQLite mediante la API de backup (`sqlite3 ... .backup` o
`Connection.backup`). Respalda juntos:

- esa copia consistente de `engine.sqlite3`;
- `artifacts/` completo;
- la configuración XDG y el `ai_dev_loop.yaml` aprobado.

No copies el archivo principal mientras un WAL sin checkpoint todavía contiene
commits: esa copia pierde la transacción. No trates `engine.sqlite3-wal` como
un snapshot. Conserva los permisos restrictivos. Este respaldo inicial retiene
los artefactos porque la importación todavía puede necesitarlos.

## 3. Comprobar y aplicar el backfill acotado

```bash
ai_dev_loop scheduler usage-backfill --all --check --output json
ai_dev_loop scheduler usage-backfill --all --apply --batch-size 32 --max-attempts 100 --output json
ai_dev_loop scheduler usage-backfill --resume JOB_ID --output json
ai_dev_loop scheduler usage-recalculate --all --check --output json
```

Hace falta exactamente un alcance (`--all`, `--run-id` o `--project-name`) y
exactamente un modo (`--check` o `--apply`). `--check` no migra, no escribe y
no abre artefactos para validar observaciones ya comprometidas; si falta una
fila exigida, no pertenece al hecho o su contador no coincide, el comando falla
sin reparar. `--apply` abre el store normal, migra si el ledger todavía no está
en el esquema 24 e importa como máximo `--max-attempts` intentos. El recibo de
texto y el JSON incluyen `job_id` y `job_status`. `--resume` implica apply y
rechaza otro alcance u otros límites. Repite apply o resume hasta que el
trabajo termine o se detenga de forma explícita. No lances agentes y no borres
fuentes porque un job figure `completed`.

`scheduler usage-recalculate --all --check` es una operación distinta: evalúa
el histórico y emite una propuesta sin publicar. `--include-codex-rollouts`
ensaya la recuperación de incrementos Codex demostrables sobre una copia
aislada; no publica el histórico real ni cambia permisos de las sesiones. No sustituye al backfill de
materialización y no escribe revisiones. Úsala sobre una copia aislada y
checkpointed para separar cifras originales, extremos observados,
corregidas conocidas, candidatos sin verificar y conflictos. El original
histórico permanece aunque el alcance corregido o la continuidad no se
puedan establecer. Un original de 290 en un intento con acumulados 100
y 160 más revisor 30 no se colapsa al extremo 160. El texto y el JSON
describen el mismo resultado, incluido `correctable`. Si
`engine.sqlite3-wal` no está vacío, checkpoint primero; la consulta no
abre un WAL pendiente. La URI de solo lectura escapa la ruta
absoluta del ledger, y el guardia WAL usa ese mismo archivo físico
aunque `engine.sqlite3` sea un enlace. Un checkpoint de run cuyo
digest, objeto o `run_id` no coincide, un binding o publisher de
hecho alterado, un
journal, metadata fijada o una observación fijada con digest
contradictorio, también si falta la fuente hermana, una
procedencia `cursor_events` contradictoria, un inventario truncado, un
error técnico de lectura o una deuda pendiente no autorizan a publicar.
Un terminal compatible prevalece sobre un prefijo de evento, también
cuando la captura está incompleta o un candidato hermano fue
rechazado. Un conflicto Cursor conserva la cifra de evento
independiente ya verificada. Un aborto posterior no promociona un
total sobre un conflicto ya establecido. Una obligación pendiente
conserva el original retenido. Metadata de diagnóstico alterada,
`cursor_events` vacío o `null` con offsets, una observación
anterior alterada, un despacho o una procedencia contradictorios
en la observación seleccionada Cursor o Codex, un orden de digest
del hecho distinto de sus rutas, y un archivo de observación con
permisos inseguros o por encima de 32 KiB entran en conflicto o
dejan el inventario incompleto, también si falta el journal de
origen. Si la revisión posterior está autenticada y la prueba
anterior no está disponible, se conserva el aporte posterior. Un
hold de preparación o una interrupción previa al envío autenticados
quedan `not_applicable`.

## 4. Comparar totales y preparación

Compara, por proyecto, run, secuencia y Dashboard:

```bash
ai_dev_loop scheduler usage RUN_ID --output json
ai_dev_loop scheduler sequence usage SEQUENCE_ID --output json
ai_dev_loop integration run inspect RUN_ID
ai_dev_loop integration sequence inspect SEQUENCE_ID
ai_dev_loop scheduler usage-backfill --all --check --output json
```

La consulta del Dashboard es `dashboard.token-usage`, con el mismo alcance
automático de DUX-06: `fromUtc` inclusivo, `toUtc` exclusivo y zona IANA. No
hay un botón Apply nuevo. Revisa `knownTotalTokens`, cobertura, modelos
configurados, rol, etapa y `statistically_ready`. Un intento terminal sin hecho
sigue visible como `backfill_required` y deja la preparación incompleta. Un
desconocido ya asentado no bloquea la preparación por sí solo. Una deuda de
asentamiento o un conflicto sí dejan `remaining` por encima de cero.

En el esquema 23, compara además los diagnósticos de atribución y los
incrementos de Codex en directo y en linaje. La copia SQLite incluye los
límites, las revisiones, la selección activa y las huellas opacas de sesión.
En el esquema 24 la misma copia incluye también la publicación histórica
activa, si existe.
La preparación del backfill comprueba la materialización de hechos y la
integridad de las atribuciones seleccionadas. Un hecho materializado puede seguir
sin incremento atribuible. Los totales históricos v1 pueden solaparse.

## 5. Respaldar solo SQLite y verificar la restauración

Cuando la comparación anterior sea aceptable para el operador, un respaldo
posterior de estadísticas puede ser únicamente la copia consistente de
`engine.sqlite3`. Para verificarla, restaura ese único archivo bajo un
`XDG_STATE_HOME` nuevo, sin `artifacts/`, sin comandos de proveedor y sin
credenciales, y repite las lecturas del paso 4. Los totales, nombres cortos,
estados, rondas de review, tiempo de proceso observado, buckets de calendario
y filtros de cohorte deben coincidir. Pueden cambiar la hora de observación de
la consulta y la disponibilidad de archivos.

Esas lecturas no migran ni reescriben la base. `scheduler sequence status`
no crea el root de artefactos. `aggregate_counts.checkpointed` cuenta eventos
`sequence_checkpoint_committed` del ledger con digest y payload validados, así
que ese conteo se conserva en una copia que solo tiene la base. La
disponibilidad del archivo de checkpoint, su prefijo y el prefijo del informe
de cierre siguen dependiendo de `artifacts/` y quedan ausentes si esos
archivos no están en la copia. El resto del estado sigue legible. `integration run review-content`
sobre un prompt cuyo archivo no está en la copia responde `available: false` y
`reason: not_recorded`, con el contenido vacío. No llama a un proveedor para
reconstruirlo. `integration run initial-prompt` sigue fallando con integridad
si el artefacto congelado no está, porque el ledger ata su digest.

## 6. Registrar desconocidos y conservar la evidencia

Anota intentos `unknown`, filas `backfill_required`, conflictos y diagnósticos
`usage_source_missing`. Conserva los artefactos originales hasta resolverlos.
Un reimport explícito informa el conflicto y conserva el total conocido
anterior. Perder la fuente después de una importación verificada no baja ese
total. Una copia tomada a medias se reconoce porque `--check` no está
`statistically_ready`.

La integridad numérica de SQLite es distinta de la autenticación del contenido
fuente y de la autoridad de recuperación. La copia de un solo archivo no
autoriza `scheduler start`, reintentos, review, commits, push, limpieza ni
borrado.

## 7. Publicación histórica en la Beelink

Este apartado es el procedimiento de mantenimiento posterior a 31.4. No
autoriza a ejecutarlo. Hace falta una ventana, un respaldo verificado y
la aprobación explícita del operador sobre la propuesta. La aprobación
de diseño o de una secuencia no concede ese permiso. Los comandos no
instalan el paquete, no cambian el timer, no borran datos y no acceden
a respaldos externos por sí solos.

1. **Preparar el corte.** Identifica el paquete actual y el aceptado,
   `user_version`, usuario, raíces XDG, espacio y destino privado del
   respaldo. Espera una ventana sin ejecuciones ni escritores. Coordina
   el timer solo por la vía del operador. No canceles agentes ni liberes
   reservas. Si no hay ventana, aplaza.
2. **Respaldar antes de migrar.** Con writers detenidos, checkpoint y
   copia SQLite por la API de backup. Verifica `PRAGMA integrity_check`,
   `PRAGMA foreign_key_check` y una restauración en otra raíz. No copies
   el archivo principal con WAL pendiente. Conserva artefactos,
   manifiestos, configuración aprobada y el paquete anterior con
   permisos restringidos. No copies secretos ni transcripciones.
3. **Ensayar en una copia aislada.** Sin ticks, agentes ni servicios.
   El CLI resuelve el ledger por `XDG_STATE_HOME`, no por un argumento
   `COPY`. Cada comando de este paso corre en el entorno aislado de
   abajo. No reutilices el `HOME` ni el `XDG_STATE_HOME` por defecto
   del operador. Sobre esa copia, migra al esquema 24 con el paquete
   aceptado en un paso separado de `--apply`, checkpoint, descubre el
   `JOB_ID` y los límites congelados si un trabajo quedó a medias, y
   entonces:

```bash
# Raíz de ensayo. Distinta del ledger por defecto del operador.
export REHEARSAL_ROOT="$(mktemp -d)"
export HOME="$REHEARSAL_ROOT/home"
export XDG_STATE_HOME="$REHEARSAL_ROOT/state"
export XDG_CONFIG_HOME="$REHEARSAL_ROOT/config"
export XDG_CACHE_HOME="$REHEARSAL_ROOT/cache"
export CODEX_HOME="$REHEARSAL_ROOT/codex"
mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" \
  "$XDG_STATE_HOME/ai_dev_loop/artifacts" \
  "$CODEX_HOME/sessions"
chmod 700 "$XDG_STATE_HOME" "$XDG_STATE_HOME/ai_dev_loop" \
  "$CODEX_HOME" "$CODEX_HOME/sessions"
# El lector honra CODEX_HOME heredado aunque HOME y XDG ya estén aislados.
python -c "import os; from pathlib import Path; root=Path(os.environ['REHEARSAL_ROOT']).resolve(); home=Path(os.environ['CODEX_HOME']).resolve(); assert home == root / 'codex' and home.is_relative_to(root)"
# COPY es el directorio de la copia checkpointed: engine.sqlite3 y artifacts/.
# Copia solo rollouts sintéticos de esa copia; no copies sesiones, auth ni secretos del operador.
cp COPY/engine.sqlite3 "$XDG_STATE_HOME/ai_dev_loop/engine.sqlite3"
cp -a COPY/artifacts/. "$XDG_STATE_HOME/ai_dev_loop/artifacts/"
if [ -d COPY/codex-sessions ]; then
  cp -a COPY/codex-sessions/. "$CODEX_HOME/sessions/"
  chmod -R u=rwX,go= "$CODEX_HOME"
fi
python -c "from ai_dev_loop.scheduler.infrastructure.paths import default_engine_db_path, default_artifact_root; print(default_engine_db_path()); print(default_artifact_root())"
# Las dos rutas impresas deben ser
# $XDG_STATE_HOME/ai_dev_loop/engine.sqlite3 y
# $XDG_STATE_HOME/ai_dev_loop/artifacts.
python -c "from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore; SqliteSchedulerStore('$XDG_STATE_HOME/ai_dev_loop/engine.sqlite3')"
sqlite3 "$XDG_STATE_HOME/ai_dev_loop/engine.sqlite3" "PRAGMA wal_checkpoint(TRUNCATE);"
sqlite3 "$XDG_STATE_HOME/ai_dev_loop/engine.sqlite3" "PRAGMA user_version;"
sqlite3 "$XDG_STATE_HOME/ai_dev_loop/engine.sqlite3" "SELECT job_id, status, batch_size, max_attempts, proposal_digest FROM scheduler_usage_recalculate_jobs;"
# Alternativa A · history-recalculate-v1. No reutilices SHA256_V1 con --include-codex-rollouts.
ai_dev_loop scheduler usage-recalculate --all --check --output json
ai_dev_loop scheduler usage-recalculate --all --apply --expected-digest SHA256_V1 --output json
# Alternativa B · history-recalculate-codex-rollouts-v1. Verifica CODEX_HOME y toma SHA256_ROLLOUTS
# sobre la misma selección activa. No apliques A y B en secuencia sobre la misma copia:
# apply de A cambia la selección y invalida un digest de rollouts obtenido antes.
# Si la selección cambió, ejecuta de nuevo --check y usa el digest fresco.
ai_dev_loop scheduler usage-recalculate --all --check --include-codex-rollouts --output json
ai_dev_loop scheduler usage-recalculate --all --apply --include-codex-rollouts --expected-digest SHA256_ROLLOUTS --output json
ai_dev_loop scheduler usage-recalculate --resume JOB_ID --batch-size N --max-attempts N --output json
ai_dev_loop scheduler usage RUN_ID --output json
ai_dev_loop scheduler usage-recalculate --revert REVISION --expected-digest SHA256 --output json
```

   El `python -c` del store abre esa copia ya colocada en el ledger
   aislado y la migra; no publica. `--check` no migra. Conserva el
   mismo `HOME`, `CODEX_HOME` y las mismas raíces XDG en todos los
   comandos de este paso. Un `CODEX_HOME` heredado del operador
   seguiría abriendo sesiones ajenas aunque `HOME` y XDG ya apunten
   al ensayo. Verifica la raíz sintética antes de cualquier check,
   apply o resume con `--include-codex-rollouts`. `--resume` conserva
   el modo y el digest congelados del trabajo; no cambies de
   algoritmo al reanudar. Elige una sola alternativa de check/apply
   por copia: v1 o rollouts. Aplicar v1 primero cambia la selección
   activa; un `SHA256_ROLLOUTS` obtenido antes de ese apply deja de
   coincidir y exige un preview nuevo. Verifica cada alternativa de
   forma independiente sobre una copia sintética propia. Conserva los
   originales de `COPY`. No copies `auth.json`, tokens, transcripciones
   ni el árbol real de sesiones. Sustituye `COPY`, `SHA256_V1`,
   `SHA256_ROLLOUTS`, `SHA256`, `JOB_ID`, `N`, `RUN_ID` y `REVISION`
   por los valores de esa copia. Los pasos 1, 2, 5 y 6 de esta sección 7 son la ventana
   de producción y no usan este entorno de ensayo.

   `--check` no migra. `--apply` tampoco migra: un ledger en esquema 23
   se rechaza sin cambiar autoridad ni `user_version`. La huella
   aprobada se toma después de migrar la copia, porque incluye
   `user_version`. En el esquema 24 esa huella incluye los contadores
   nativos y normalizados efectivos, también el razonamiento opcional,
   y las observaciones autenticadas de todo el inventario. Compara
   proyecto, modelo, rol, etapa, cobertura, categorías disjuntas, run
   directo, linaje, inspect y secuencia.
   Coteja la ventana fija por intentos congelados, no por el total
   actual de una sesión. La cohorte del Dashboard usa el primer
   lanzamiento y puede diferir. Si faltan fuentes, informa el
   subconjunto verificable y conserva los originales. Restaura también
   una copia de solo `engine.sqlite3` y repite `scheduler usage` sin
   artefactos ni proveedores. Un trabajo interrumpido se reanuda con
   `--resume JOB_ID` y los mismos `--batch-size` y `--max-attempts`.
   Un conflicto queda persistido; no se reanuda ese trabajo.
4. **Decidir.** Entrega diferencias, incertidumbres, conflictos,
   cobertura, hashes de entrada y versión candidata. Exige aprobación
   explícita de esa propuesta. Ante conflicto de integridad, diferencia
   inexplicada o corte cambiado, detén y renueva el ensayo. Si volvieron
   writers, crea un respaldo nuevo.
5. **Aplicar y verificar.** En la ventana confirmada usa solo el paquete
   aceptado. Conserva recibos. Valida `integrity_check`, el puntero
   activo, las cifras públicas, categorías, cobertura, un replay de
   `--apply` sin otra revisión y el estado del scheduler. El trabajo
   posterior al corte sigue visible y separado. Reanuda el servicio
   solo con la acción operativa autorizada. Éxito sale 0; uso inválido
   2; validación o esquema 4; conflicto, trabajo ausente, escritor
   ocupado o corrupción 1.
6. **Recuperar.** Antes de publicar, `--resume` el mismo `JOB_ID` o deja
   el trabajo inactivo. Un trabajo en conflicto no se reanuda. Después,
   `--revert` la revisión activa con su huella. Tras revertir, una
   nueva publicación exige `--check` y aprobación frescas. Si
   aparecieron descendientes dependientes, la reversión se detiene y
   hace falta un ensayo nuevo que preserve lo posterior. Si el
   problema es de esquema o paquete, una restauración física solo
   procede con autorización, writers detenidos y prueba de que no se
   perderán commits posteriores. No degrades el binario sobre un
   `user_version` superior, no sustituyas la base a ciegas y no borres
   nada. La vuelta atrás estadística no deshace la migración de esquema.
