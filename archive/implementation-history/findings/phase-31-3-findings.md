# 31.3 · Auditoría histórica

26/12/2026 · Base `a16a3c0` en `codex/phase-31-3-grok`.
[Plan de la fase](../plans/phase-31-3-history-preview.md) y
[contrato común](../plans/phase-31-token-accounting.md).

## Prerrequisitos y autoridad

Se comprobó la base aceptada de [31.1](phase-31-1-findings.md) y
[31.2](phase-31-2-findings.md). El operador aprobó las decisiones 1–3.
No quedan OpenQuestions de 31.3. D-01–04 y F-01–04 siguen en el código
aceptado: deltas `codex-delta-v1`, captura de fallos, esquema 23 y
`usage-backfill --check` sin lectura de fuentes para hechos comprometidos.

La CLI de vista previa es `scheduler usage-recalculate --all --check`.
No hay apply, resume ni reversión. 31.4 queda fuera de alcance. No se
accedió al ledger, sesiones, artefactos ni respaldos reales. No se instaló
el driver ni se ejecutaron proveedores reales.

El prerrequisito de lectura es una base ya checkpointed. Si
`engine.sqlite3-wal` existe y no está vacío, la consulta se detiene antes
de abrir SQLite. Un WAL pendiente no se ignora, aunque el sidecar ya
exista. La apertura posterior usa `immutable=True`.

## F-07 · Dependencias pendientes del publicador tardío · Corregido

### Qué faltaba

En `src/ai_dev_loop/scheduler/application/usage_recalculate.py`, la
corrección previa registraba la metadata del publicador pero solo terminaba
la inspección si ya había conflicto o error técnico. Una atribución
`unknown` por ausencia del journal y de la observación podía dejar esa
metadata sin verificar. El registro de reconciliación se leía durante la
atribución, pero su pareja de ruta y digest no figuraba entre las
dependencias independientes cuando un conflicto directo cortaba esa ruta.

`_evaluate` ahora ejecuta `_complete_sdk_evidence` para todos los intentos
con dependencias registradas antes de calcular resumen, aptitud y huellas.
`_apply_cursor_reconciliation` registra los vínculos del resultado
autenticado antes de las salidas anticipadas. `_register_sdk_dependencies`
incluye el registro de reconciliación tras verificar el run, el origen y
el despacho. El lector protegido conserva los límites de 8 MiB para
metadata y journal y 32 KiB para observaciones. El registro se limita a
1 MiB, como en `cursor_usage.py`, también en `_pinned_publication_state`
y `_pinned_observation_bindings`. La verificación final no atribuye uso.

### Reproducción y cierre

Las cinco regresiones de `tests/integration/test_phase31_3_preview.py`
usan `sdk_replay_sources[True]`. Antes de alterar los archivos,
`_sdk_bound_files` autentica los resultados mediante
`authenticate_process_attempt` y verifica ruta y SHA-256. Las variantes
son archivo intacto, uno y dos espacios adicionales, un byte sobre el
límite y archivo ausente.

- `test_f07_unknown_checks_publisher_metadata` quita los hechos Cursor,
  el journal directo y la observación del publicador. El evaluador y
  la CLI JSON del índice devolvían el mismo recibo `ready`, completo y
  apto en los cinco estados. Ahora la metadata intacta y la ausencia
  genuina conservan `unknown` sin tokens atribuidos. Ambos cambios de bytes
  producen conflicto e impiden publicar. El exceso de tamaño deja el
  inventario incompleto y bloqueado. Ninguna variante añade tokens.
- `test_f07_conflict_checks_reconciliation_record` fija un conflicto en
  la metadata o la observación directa, con y sin hechos Cursor. En cada
  serie el evaluador del índice devolvía un único recibo de conflicto en
  los cinco estados. Ahora se mantienen el conflicto, el resumen y la
  negativa a publicar. El exceso de tamaño además impide declarar el
  inventario completo.

Cada serie exige cinco huellas distintas de entrada y cinco de propuesta,
cero aperturas del archivo sobredimensionado, JSON sin rutas privadas e
igualdad de huellas para la variante ausente en otra raíz con lote de uno.

### Validación de las dependencias del publicador

Se usaron las funciones Bash `isolated` y `run_groups` reproducidas más
abajo, con una raíz temporal nueva y el entorno existente. Los datos,
repositorios, CLI de proveedores y SDK fueron sintéticos. No se reaplicó
la instantánea de Grok ni se modificaron el índice o los inputs.

```bash
run_groups 7 failures tests/integration/test_phase31_2_failures.py
run_groups 5 before tests/integration/test_phase31_3_preview.py -k 'unknown_checks_publisher_metadata or conflict_checks_reconciliation_record'
run_groups 5 after tests/integration/test_phase31_3_preview.py -k 'unknown_checks_publisher_metadata or conflict_checks_reconciliation_record'
run_groups 6 preview tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py
isolated python -m ruff check src/ai_dev_loop/scheduler/application/usage_recalculate.py tests/integration/test_phase31_3_preview.py
isolated python -m ruff format --check src/ai_dev_loop/scheduler/application/usage_recalculate.py tests/integration/test_phase31_3_preview.py
isolated python -m mypy src
isolated python -m mkdocs build --strict --site-dir "$(mktemp -d)"
h=$(mktemp -d)
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/integration/test_phase31_3_preview.py::test_h01_preview_is_read_only_and_inventories_runs
h=$(mktemp -d)
mkdir -p "$h/control"
cp -R src/ai_dev_loop "$h/control/"
git show :src/ai_dev_loop/scheduler/application/usage_recalculate.py > "$h/control/ai_dev_loop/scheduler/application/usage_recalculate.py"
isolated env PYTHONPATH="$h/control:$PWD" python -m pytest -o "pythonpath=$h/control ." -q --tb=short --basetemp="$h/tests" tests/integration/test_phase31_3_preview.py::test_h01_preview_is_read_only_and_inventories_runs
h=$(mktemp -d)
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py::test_h01_preview_is_read_only_and_inventories_runs
h=$(mktemp -d)
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py -k h01
git diff --check
```

Las cinco pruebas nuevas fallaron antes del cambio y pasaron después.
Una comprobación adicional antes del cambio contó un solo JSON y un solo
par de huellas por serie, incluidas las diez lecturas de la serie de
metadata (cinco por la aplicación y cinco por la CLI).

- Pasaron los 416 casos de 31.2 y los 13 de backfill 30.2 y consulta
  histórica 25.4. En paralelo pasaron 284 de 285 casos de 31.3, incluidos
  F-07 (66), F-13 (22), F-19 (19) y F-23 (6). Se conservó el control del
  replay interrumpido sin hechos. Una observación contradictoria no autorizó
  la apertura de metadata sin vínculo independiente.
- Falló `test_h01_preview_is_read_only_and_inventories_runs`. En la tanda
  y en el control con el evaluador del índice, `engine.sqlite3-shm`
  desapareció durante `_snapshot` antes de la vista previa. En los
  reintentos individuales también se observó el mismo `FileNotFoundError`
  en la instantánea posterior, incluso al terminar las tandas.
  Sin cambiar H-01, pasaron las cinco pruebas unitarias junto con ese caso
  (6/6) y luego todo el grupo `-k h01` (8/8). La inestabilidad de la
  prueba aislada sigue pendiente, fuera de F-07.
- Pasaron Ruff y formato en los dos archivos Python, mypy en 237 archivos,
  MkDocs estricto y `git diff --check`. Los 714 casos distintos pasaron
  al menos una vez (416 + 285 + 13). La suite global queda para integración.

## F-07 · Observaciones y dependencias independientes · Corregido

### Reproducción sobre el índice recibido

La corrección previa comprobaba el journal y la metadata en algunas
salidas por conflicto. Si fallaba una observación, la atribución podía
terminar antes de comprobar el journal o la metadata. A la inversa, una
metadata contradictoria podía omitir la observación directa. La huella de
propuesta ya incorporaba la de entrada, pero faltaban fuentes en esa entrada.

En `tests/integration/test_phase31_3_preview.py`, `_sdk_bound_files`
autentica los resultados con `authenticate_process_attempt` y contrasta
las rutas y los SHA-256 antes de alterar los archivos de `sdk_replay_sources`.
`test_f07_observation_dependencies` usa la vista previa de producción.
Fija un conflicto añadiendo un espacio y varía la segunda fuente entre
intacta, uno o dos espacios adicionales, un byte sobre el límite y ausente.

En las ocho series siguientes, el evaluador del índice devolvió por serie
un solo JSON, una sola huella de entrada y una sola de propuesta para los
cinco estados. Incluso el exceso de tamaño dejó `inventory_complete=true`.

| Replay | Conflicto fijo | Fuente variable | Hechos Cursor |
| --- | --- | --- | --- |
| Directo | Observación directa | Journal | Con y sin |
| Directo y tardío | Metadata directa | Observación directa | Con y sin |
| Tardío | Observación del publicador | Metadata del publicador | Sin |
| Tardío | Metadata del publicador | Observación directa | Con |

### Corrección y límites

En `src/ai_dev_loop/scheduler/application/usage_recalculate.py`,
`_register_sdk_dependencies` registra las parejas de ruta y digest con
su límite al autenticar el intento o la publicación. `_authenticate`,
`_apply_cursor_reconciliation` y `_pinned_publication_state` conservan
así los vínculos aunque `_enrich_cursor_from_sources`,
`_authenticate_committed_observation_files` o
`_verify_bound_observation_files` terminen antes de atribuir uso.
`_evaluate` completa la evidencia de intentos en conflicto o con error
técnico después de reconciliar y antes de resumir y paginar.
`_complete_sdk_evidence` usa `_read_preview_artifact` para los vínculos
pendientes, sin incorporar importes. Las lecturas verificadas de
observaciones también indican explícitamente el límite de 32 KiB.
Journal y metadata conservan el límite de 8 MiB.

Los casos con vínculo independiente exigen cinco huellas distintas de
cada tipo, conflicto, rechazo de publicación, inventario incompleto ante
exceso de tamaño, redacción de rutas y las mismas huellas desde otra raíz
con lote de uno. Un guardia impide abrir el archivo sobredimensionado.
En el replay interrumpido sin hechos, el registro fija la observación,
pero no la metadata del publicador. Si la observación es contradictoria,
el guardia exige cero aperturas de esa metadata y los cinco recibos
permanecen idénticos.

Sin hechos, cuando se altera la metadata del publicador tardío o
interrumpido, el prefijo directo de 12 tokens subsiste con observación
directa intacta o ausente. Una observación directa contradictoria o
demasiado grande impide acreditarlo. Las pruebas exigen los mismos
resúmenes dentro de cada grupo y no admiten los 20 tokens del publicador.

### Validación sintética de F-07

Se usaron las funciones Bash `isolated` y `run_groups` de la sección de
validación de la corrección anterior, con una raíz temporal nueva y
el entorno Python existente. Las tandas usan HOME y XDG temporales,
SQLite y proveedores falsos. No se modificaron el índice ni los inputs.

```bash
run_groups 7 failures tests/integration/test_phase31_2_failures.py
run_groups 6 before tests/integration/test_phase31_3_preview.py -k 'f07_observation_dependencies'
run_groups 5 after tests/integration/test_phase31_3_preview.py -k 'f07_observation_dependencies'
run_groups 6 preview tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/integration/test_phase31_3_preview.py::test_h01_preview_is_read_only_and_inventories_runs
h=$(mktemp -d)
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py
isolated python -m ruff check src/ai_dev_loop/scheduler/application/usage_recalculate.py tests/integration/test_phase31_3_preview.py
isolated python -m ruff format --check src/ai_dev_loop/scheduler/application/usage_recalculate.py tests/integration/test_phase31_3_preview.py
isolated python -m mypy src
isolated python -m mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
```

- La primera ejecución de 31.2 se interrumpió y quedó fuera del recuento.
  Al repetir el archivo completo pasaron los 416 casos.
- De 24 casos nuevos, inicialmente pasaron 12. Diez no distinguían
  las cinco entradas y dos devolvían `unknown` ante un conflicto.
  La matriz incluye los dos nombres de la misma metadata cuando el
  publicador es el propio intento directo. Una comprobación adicional
  cargó en memoria el evaluador de `git show :src/ai_dev_loop/scheduler/application/usage_recalculate.py`
  y confirmó la igualdad de los recibos en las ocho series de la tabla.
- Tras la corrección pasaron 22 de 24. Las dos expectativas restantes
  exigían erróneamente el mismo resumen aun cuando se perdía el prefijo
  acreditado de 12. Se contrastaron los importes y se corrigieron las
  expectativas según los grupos descritos arriba.
- En la tanda final de 31.3 pasaron 279 de 280, incluidos los 24 casos
  nuevos y todos los de F-07 (61 en total), F-13 (22), F-19 (19) y
  F-23 (6). En `test_h01_preview_is_read_only_and_inventories_runs`
  desapareció `engine.sqlite3-shm` durante `_snapshot`, antes de invocar
  la vista previa. El caso pasó al repetirlo por separado sin cambios.
- Pasaron los 13 casos de backfill 30.2 y consulta histórica 25.4.
  Ruff y formato pasaron en ambos archivos Python, mypy en 237 archivos
  y MkDocs estricto construyó el sitio en un directorio temporal.
  Pasó `git diff --check`. En total, los 709 casos distintos pasaron al
  menos una vez (416 + 280 + 13).

La suite global se reserva para integración. La preparación del índice
y la revisión independiente corresponden al scheduler.

## Corrección posterior a la revisión de Codex · 31.3

Se conservó el índice de la entrega anterior. No se reaplicó la instantánea
de Grok ni se cambiaron los inputs. Se usaron únicamente SQLite, artefactos,
repositorios, CLI y SDK de prueba, sin instalación ni publicación.

### F-19 · H-02 · Corregido

El control anterior empezaba dentro de la raíz devuelta por
`ReadOnlyProtectedArtifactStore.run_root`. En
`src/ai_dev_loop/scheduler/infrastructure/paths.py`,
`readonly_confined_run_artifact_root` ya había interpretado un enlace
roto como ausencia al consultar existencia o tipo siguiendo el destino.
Ahora `_check_readonly_directory` llama a `lstat` en orden sobre
`artifacts`, `runs` y el directorio registrado del run. Rechaza los
enlaces antes de descender. Solo `FileNotFoundError` indica ausencia
y los demás errores de E/S siguen la vía de error técnico.

En `tests/integration/test_phase31_3_preview.py`,
`test_f19_protected_directory_symlink` falló en las nueve combinaciones
de los tres directorios y los replays directo, tardío e interrumpido.
La clasificación era `known` ante el enlace roto. La prueba compara la
ausencia genuina (20 verificados, apto) con enlaces rotos y enlaces a
árboles existentes (conflicto, no apto, huellas distintas de la ausencia).
Un guardia intercepta aperturas tanto por el alias como por el destino.
No se abrió ningún archivo enlazado ni se creó el destino ausente.

### F-07 · H-04 · Corregido

En `src/ai_dev_loop/scheduler/application/usage_recalculate.py`,
`_classify_row` salía cuando `_verify_committed_sources` detectaba una
contradicción. Sin hechos, `_enrich_cursor_from_sources` podía salir
tras leer la metadata. `_apply_cursor_reconciliation` omitía el publicador
si el intento lógico ya estaba en conflicto. La propuesta dependía de la
entrada, pero a la entrada le faltaban fuentes con vínculos independientes.

Ahora esas tres rutas usan `_inspect_conflicting_sdk_sources` con la
invocación y el resultado autenticados. Se verifican el origen y el
despacho de la reconciliación, el journal del intento y la metadata
directa o fijada por el publicador. Se reutilizan `_read_source` y
`_verify_pinned_observation_metadata` con los controles de contención,
permisos y tamaño. La inspección conserva el conflicto y termina antes
de atribuir uso.

`test_f07_fixed_sibling_conflict` mantiene una fuente contradictoria y
varía la otra entre intacta, uno o dos espacios adicionales y ausente.
Con hechos y metadata alterada, los tres replays daban una sola huella
de entrada para los cuatro estados del journal. También se reprodujo
la omisión sin hechos en el directo y, en sentido inverso, en ambas
reconciliaciones. Una comprobación adicional detectó que la metadata
del primer envío aún podía omitirse si faltaba el journal y la metadata
del publicador era contradictoria. Se incorporó esa dependencia en las
dos variantes de reconciliación.

Con hechos, las cuatro entradas y las cuatro propuestas son distintas
en cada serie con el mismo resumen y conflicto. Se verifican también
la copia en otra raíz con lote de uno y la redacción del JSON. Sin
hechos, la primera expectativa de resumen constante era demasiado
amplia en dos series. Con metadata del publicador alterada, el journal
intacto aún acredita el prefijo directo de 12 tokens. Al alterarlo o
retirarlo no queda un importe acreditado. La prueba exige ese resultado
y el mismo resumen en los tres estados sin journal válido. Ninguno
admite los 20 tokens de la metadata contradictoria.

### Validación de esta corrección

Se repitió la selección obligatoria completa de la fase. Los grupos
usan los IDs recogidos por pytest, separados sin solapamiento dentro
de cada tanda. Los siguientes comandos usan el entorno ya disponible
y una caché temporal de Python.

```bash
base=$(mktemp -d)
v="$HOME/project/ai_dev_loop/.venv/bin"
h=$(mktemp -d)
isolated() {
    env -i PATH="$v:/usr/bin:/bin" HOME="$h" XDG_STATE_HOME="$h/state" XDG_CONFIG_HOME="$h/config" XDG_CACHE_HOME="$h/cache" TMPDIR=/tmp TMP=/tmp TEMP=/tmp LANG=C.UTF-8 PYTHONPATH="$PWD/src:$PWD" PYTHONPYCACHEPREFIX="$base/pycache" "$@"
}
run_groups() {
    local count=$1 dir=$base/$2
    mkdir "$dir"
    shift 2
    isolated python -m pytest --collect-only -q "$@" > "$dir/nodes" || return 1
    grep '^tests/.*::' "$dir/nodes" > "$dir/ids"
    wc -l "$dir/ids"
    for ((i=0;i<count;i++)); do
        (
            h=$(mktemp -d)
            mapfile -t ids < <(awk -v i="$i" -v n="$count" '(NR-1)%n==i' "$dir/ids")
            isolated python -m pytest -q --tb=short -p no:cacheprovider --basetemp="$h/tests" "${ids[@]}" > "$dir/log$i" 2>&1
            echo $? > "$dir/status$i"
            tail -2 "$dir/log$i"
        ) &
    done
    wait
    cat "$dir"/status*
}

# Reproducción sobre el índice recibido, con las nuevas pruebas
run_groups 7 before tests/integration/test_phase31_3_preview.py -k 'protected_directory or fixed_sibling_conflict'
# Con la corrección de directorios compartidos
run_groups 7 failures tests/integration/test_phase31_2_failures.py
# Primera corrección de huellas y ampliación a la metadata directa
run_groups 5 after tests/integration/test_phase31_3_preview.py -k 'protected_directory or fixed_sibling_conflict'
run_groups 2 extra 'tests/integration/test_phase31_3_preview.py::test_f07_fixed_sibling_conflict[True-metadata-True]' 'tests/integration/test_phase31_3_preview.py::test_f07_fixed_sibling_conflict[lost_reconciliation-metadata-True]'
# Verificaciones finales
run_groups 6 preview tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
isolated python -m pytest -q --tb=short --basetemp="$h/tests" 'tests/integration/test_phase31_3_preview.py::test_f07_fixed_sibling_conflict[True-metadata-True]' 'tests/integration/test_phase31_3_preview.py::test_f07_fixed_sibling_conflict[lost_reconciliation-metadata-True]' tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py tests/unit/scheduler/test_protected_artifacts.py tests/unit/integration_api/test_artifact_reader.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase23_1_cursor_recovery_evidence.py
h=$(mktemp -d)
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/integration/test_phase31_3_preview.py::test_h01_preview_is_read_only_and_inventories_runs 'tests/integration/test_phase31_2_failures.py::test_f04_killed_sdk_stream[enriched]'
h=$(mktemp -d)
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/unit/integration_api/test_{review_artifact_io,review_evidence_auth,review_projection,review_service_resolution,sequence_projection}.py
h=$(mktemp -d)
isolated python -c 'from pathlib import Path; import pytest, sys; from tests.conftest import create_fake_clis; create_fake_clis(Path.home(), pytest.MonkeyPatch()); sys.exit(pytest.main(sys.argv[1:]))' -q --tb=short --basetemp="$h/tests" tests/unit/integration_api/test_{review_artifact_io,review_evidence_auth,review_projection,review_service_resolution,sequence_projection}.py
isolated python -m ruff check src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/paths.py tests/integration/test_phase31_3_preview.py
isolated python -m ruff format --check src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/paths.py tests/integration/test_phase31_3_preview.py
isolated python -m mypy src
isolated python -m mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
```

- Reproducción inicial de 21 casos. Fallaron los nueve de F-19 y
  ocho de F-07, incluidos los dos que exigían indebidamente igualdad
  del resumen sin hechos. Pasaron cuatro controles de F-07.
- Tras el primer ajuste pasaron los 21 casos. La ampliación a la
  metadata directa falló en las dos reconciliaciones antes de
  incorporar su vínculo independiente.
- En 31.3 pasaron 255 de 256 en paralelo, incluidos los 84 de F-07
  (37), F-19 (19), F-13 (22) y F-23 (6). En
  `test_h01_preview_is_read_only_and_inventories_runs` desapareció
  `engine.sqlite3-shm` al obtener `_snapshot` antes de llamar a la vista
  previa. En 31.2 pasaron 415 de 416 en paralelo. En
  `test_f04_killed_sdk_stream[enriched]` se agotó la espera del marcador
  `deadline.armed`. El comando de repetición de esos dos casos dio
  dos aprobados durante la validación y otros dos al repetirlo sin
  grupos concurrentes. No se cambiaron los tests anteriores ni sus plazos.
- Pasaron los 133 casos de la tanda de backfill, histórico, lectores
  protegidos y evidencia. Incluye las dos repeticiones de F-07 con
  metadata directa, también presentes en la tanda de 31.3.
- De las pruebas adicionales de lectura y proyección de la API pasaron
  14 de 15 en el primer intento. La preparación de secuencia no encontró
  el ejecutable `codex` en el PATH aislado. Al crear los ejecutables
  falsos del repositorio con `create_fake_clis` pasaron las 15.
- Ruff y su comprobación de formato pasaron en los tres archivos Python
  modificados. Mypy pasó en 237 archivos. MkDocs estricto construyó el
  sitio temporal y `git diff --check` pasó.

En conjunto, los 818 casos distintos pasaron al menos una vez
(256 + 416 + 131 + 15), incluidas las repeticiones indicadas.
La suite global se reserva para integración. La preparación final del
índice y la revisión independiente corresponden al scheduler.

## Revisión 12 de Grok · Corrección de F-19 y F-07

El árbol de `a16a3c0` estaba limpio según `git status --porcelain`.
`sha256sum archive/implementation-history/plans/prompt_input-31-3-grok-snapshot.txt`
dio `35c730de71ae70b18f5c2a71de6736bdd4d8266a84d391cfd353fecde44bf3e3`.
Se aplicó una vez con `git apply --check` y `git apply` sobre ese archivo.
Se conservaron los 15 archivos importados y las pruebas anteriores.

### F-19 · H-02 · Corregido

La corrección anterior calculaba una huella antes de comprobar los
directorios padre. En `src/ai_dev_loop/scheduler/application/usage_recalculate.py`
se retiró `_record_present_artifact_digest` de todas las rutas.
`_read_preview_artifact` comprueba los componentes desde la raíz del run,
el tipo, los permisos y el límite antes de leer. Un enlace roto dentro
del run también se rechaza. `_preview_journal` y `_read_source` usan esa
misma comprobación. `_inspect_observation_bytes` conserva el límite de
32 KiB de F-23.

En `src/ai_dev_loop/scheduler/infrastructure/readonly_protected_artifacts.py`,
el lector acota la lectura y comunica el digest observado en
`ArtifactHashMismatch`, subclase de `ProtectedArtifactError`. Conserva
el mensaje de error y no entrega bytes que contradigan el digest esperado.
Así la vista previa puede identificar el cambio sin reabrir el archivo.

En `tests/integration/test_phase31_3_preview.py`,
`test_f19_linked_parent_blocks_reads` intercepta la apertura del destino
antes de leerlo. Cubre journal y metadata en replay directo, tardío e
interrumpido. La instantánea intentó abrir los seis destinos. Tras el
cambio, hubo cero aperturas con padres enlazados o permisos 0644,
conflicto y `fit_to_publish=false`. El control positivo permite llegar
al guardia con el archivo privado y fuerza un error de E/S que deja
el inventario incompleto. La variante con padre enlazado a un destino
inexistente también exige conflicto.

### F-07 · H-04 · Corregido

Antes se deduplicaban juntos los digests esperados y los observados.
Además, la propuesta omitía la huella de entrada. En el mismo evaluador,
`_input_payload` incluye por intento el conjunto ordenado de ruta relativa,
digest esperado, estado de lectura y digest observado. La ruta solo
participa en el cálculo interno. `_proposal_payload` incorpora la huella
de entrada antes de paginar. Se precisó el contrato en
`docs/referencia/cli.md`.

En los tres replays, `test_f07_additional_source_loss_changes_both_digests`
quita el journal y después la metadata. En la instantánea coincidían las
huellas de entrada. Ahora cambian ambas huellas y ambos recibos mantienen
`ready` y 20 tokens verificados. `test_f07_distinct_conflicting_bytes`
compara uno y dos espacios añadidos al mismo archivo. Los seis pares de
la instantánea tenían la misma huella de propuesta. Ahora cambian ambas
huellas con idéntico resumen y conflicto, incluso sin la fuente hermana.
La copia en otra raíz con lote de un intento conserva las huellas.
El JSON no expone la ruta temporal.

### Validación de la revisión 12

Se usó el entorno Python 3.12 ya disponible, con `PYTHONPATH` del checkout,
HOME y XDG temporales, CLI y SDK falsos y datos sintéticos. Sin instalación,
datos reales, publicación ni acciones Git de entrega. Para distribuir los
casos se enumeraron los nodos con pytest y se ejecutaron grupos disjuntos
en procesos con directorios temporales independientes. Los recuentos de
las repeticiones se indican por separado.

Comandos de validación en Bash, con la salida de cada grupo resumida al
terminar. Las primeras tandas usaron `PYTHONDONTWRITEBYTECODE=1`. Las
posteriores usaron `PYTHONPYCACHEPREFIX` temporal.

```bash
v="$HOME/project/ai_dev_loop/.venv/bin"
h=$(mktemp -d)
cache=PYTHONDONTWRITEBYTECODE=1
isolated() {
    env -i PATH="$v:/usr/bin:/bin" HOME="$h" XDG_STATE_HOME="$h/state" \
        XDG_CONFIG_HOME="$h/config" XDG_CACHE_HOME="$h/cache" TMPDIR=/tmp TMP=/tmp TEMP=/tmp \
        LANG=C.UTF-8 PYTHONPATH="$PWD/src:$PWD" "${cache:-PYTHONPYCACHEPREFIX=$h/pycache}" "$@"
}
run_groups() {
    local count=$1 order=$2 dir
    dir=$(mktemp -d)
    shift 2
    isolated python -m pytest --collect-only -q "$@" > "$dir/nodes" || return 1
    grep '^tests/.*::' "$dir/nodes" | "$order" > "$dir/ids"
    for ((i=0;i<count;i++)); do
        (
            h=$(mktemp -d)
            mapfile -t ids < <(awk -v i="$i" -v n="$count" '(NR-1)%n==i' "$dir/ids")
            isolated python -m pytest -q --tb=short -p no:cacheprovider --basetemp="$h/tests" "${ids[@]}"
            echo $? > "$dir/status$i"
        ) &
    done
    wait
    cat "$dir"/status*
}

run_groups 6 cat tests/integration/test_phase31_2_failures.py
# Reproducción sobre la instantánea con las nuevas pruebas
run_groups 3 cat tests/integration/test_phase31_3_preview.py -k 'linked_parent or additional_source_loss or distinct_conflicting_bytes'
# Tras la corrección inicial
run_groups 4 cat tests/integration/test_phase31_3_preview.py -k 'f07 or f13 or f19 or f23'
unset cache
run_groups 6 tac tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
isolated python -m pytest -q --tb=short --basetemp="$h/tests" tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py tests/unit/scheduler/test_protected_artifacts.py tests/unit/integration_api/test_artifact_reader.py tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase31_2_evidence.py
h=$(mktemp -d)
isolated python -m pytest -q --tb=short --basetemp="$h/tests" 'tests/integration/test_phase31_2_failures.py::test_f04_killed_sdk_stream[20]' tests/integration/test_phase31_2_failures.py::test_f03_f04_sdk_replay
# Repetición de 31.3 con la comprobación del enlace roto
run_groups 6 tac tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
# Repetición de 31.2 con el lector protegido final
run_groups 8 cat tests/integration/test_phase31_2_failures.py
isolated ai_dev_loop scheduler usage-recalculate --help
isolated python -m ruff check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/{readonly_protected_artifacts,sqlite_store}.py tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
isolated python -m ruff format --check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/{readonly_protected_artifacts,sqlite_store}.py tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
isolated python -m mypy src
isolated python -m mkdocs build --strict --site-dir "$(mktemp -d)"
git diff --check
```

Resultados de reproducción y regresión

- Los 15 casos nuevos fallaron sobre la instantánea por los motivos de F-19
  y F-07. Las 63 pruebas centradas en F-07, F-13, F-19 y F-23 pasaron
  tras la primera corrección. Después se añadieron controles de permisos,
  error de E/S, pérdida de la fuente hermana y enlace roto.
- Pasaron los 235 casos de 31.3 en la primera ejecución completa y los
  mismos 235 en la repetición final con el control de enlace roto.
- La primera pasada de 31.2 empezó antes del cambio del lector compartido.
  Pasaron 415 de 416. En `test_f04_killed_sdk_stream[20]` se agotó el
  tiempo de espera del marcador sintético `deadline.armed`. La repetición
  de ese caso junto a los cinco de `test_f03_f04_sdk_replay` dio seis
  aprobados sin cambiar los tiempos de espera ni las pruebas de 31.2.
  En la repetición completa con el lector final pasaron los 416 casos.
- Backfill 30.2, consulta histórica 25.4, lector de artefactos, deltas de
  31.1 y evidencia de 31.2 pasaron en los 126 casos.
- La ayuda se verificó con el ejecutable `ai_dev_loop`. El intento previo
  con `python -m ai_dev_loop` no encontró `__main__`. Ruff y formato
  pasaron en siete archivos, mypy en 237. MkDocs estricto completó la
  construcción con los avisos informativos de páginas fuera de navegación.

En total pasaron 777 casos distintos (235 + 416 + 126), sin sumar
repeticiones. La comparación final con la instantánea confirmó que las
pruebas originales de Grok permanecen intactas y que solo cambiaron el
evaluador, las pruebas de integración, la referencia de CLI y este informe
entre los 15 archivos importados. El lector protegido compartido es el
único archivo adicional. El SHA-256 del input se conservó y el índice
quedó vacío.

La suite global queda para el gate de integración. La revisión independiente
del staging corresponde al scheduler. No se amplió el alcance a 31.4.

## Corrección F-13

La corrección F-23 autentica los archivos de observación cuando
falta el journal, y esa ruta se conserva. Seguía omitiendo otra
evidencia autenticada si faltaba una fuente hermana. En la ruta
directa comprometida, `_enrich_cursor_from_sources` continuaba
antes de verificar el journal cuando faltaba la metadata o la
observación. En reconciliación, `_apply_cursor_reconciliation`
verificaba los bindings de observación con journal ausente y salía
antes de comprobar la metadata fijada por la observación del
publisher. F-05, F-08, F-22 y F-23 se conservan.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-13 | fixed | La verificación de journal, observación y metadata autenticados dependía de que la fuente hermana estuviera presente | `_enrich_cursor_from_sources`, `_apply_cursor_reconciliation`, `_verify_available_journal`, `_verify_pinned_observation_metadata`, `_preview_journal` | `test_f13_direct_missing_sibling_still_verifies_journal`: sin metadata o sin observación directa, el control de ausencia genuina conserva 20 con hechos; añadir un espacio al journal entra en conflicto y cambia ambas huellas, con y sin hechos; superar 8 MiB deja `inventory_complete=false` y `fit_to_publish=false`. `test_f13_late_missing_journal_still_verifies_metadata[True/lost_reconciliation]`: la observación del publisher fija la metadata original; con journal presente, alterar esa metadata entra en conflicto; sin journal, el control conserva 20 con hechos y no admite uso sin hechos; alterar o agrandar la metadata entra en conflicto o bloquea y cambia ambas huellas. Siguen F-23, la ausencia genuina del journal y los casos F-13 anteriores. |

Validación de esta corrección, en aislamiento:

```bash
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py::test_f03_f04_sdk_replay
uv run --extra dev ruff check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/integration/test_phase31_3_preview.py tests/unit/scheduler/test_phase31_3_history.py
uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Resultados: 220 passed; 5 passed; Ruff sin hallazgos; mypy sin
incidencias; MkDocs estricto construyó el sitio. La suite completa
del repositorio queda para el gate de integración.

## Corrección F-23

La corrección anterior autenticaba la observación cuando faltaba la
metadata SDK, pero la admisión seguía dependiendo del journal de
origen. Sin hechos comprometidos, `_enrich_cursor_from_sources`
omitía `_verify_bound_observation_files` si `_cursor_identity_ok`
fallaba. En reconciliación, `_apply_cursor_reconciliation` continuaba
antes de inspeccionar los bindings del publisher o el registro
fijado. F-05, F-08, F-13 y F-22 se conservan.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-23 | fixed | Un journal de origen ausente cortaba la verificación de observaciones independientes en la ruta directa sin hechos y en la reconciliación tardía o interrumpida | `_enrich_cursor_from_sources`, `_apply_cursor_reconciliation`, `_verify_bound_observation_files`, `_pinned_publication_state` | `test_f23_missing_journal_authenticates_observation[False/True/lost_reconciliation]`: sin el journal, el control positivo conserva 20 con hechos y no admite uso sin verificar si faltan los hechos. Añadir un espacio o el modo 0644 a la observación del publisher entra en conflicto y cambia la huella de propuesta, con y sin hechos. Superar 32 KiB deja `inventory_complete=false` y `fit_to_publish=false`. Siguen la ausencia genuina del journal con observación intacta, la metadata ausente, los casos comprometidos y F-13. |

Validación de esta corrección, en aislamiento:

```bash
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py::test_f03_f04_sdk_replay
uv run --extra dev ruff check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/integration/test_phase31_3_preview.py tests/unit/scheduler/test_phase31_3_history.py
uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Resultados: 217 passed; 5 passed; Ruff sin hallazgos; mypy sin
incidencias; MkDocs estricto construyó el sitio. La suite completa
del repositorio queda para el gate de integración.

## Corrección F-08, F-05, F-13 y F-23

La corrección anterior escapaba la URI inmutable y autenticaba la
observación Cursor seleccionada, pero el guardia WAL seguía el
nombre suministrado mientras SQLite resolvía el enlace; la
autenticación de origen no cubría Codex histórico ni la pareja
ruta/digest del hecho; exigir el digest anterior aunque la revisión
posterior coincidiera convertía una prueba anterior no disponible
en conflicto; y la recuperación sin metadata omitía la inspección
protegida de la observación. F-22 se conserva.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-08 | fixed | `run_usage_recalculate` buscaba `engine.sqlite3-wal` junto al nombre suministrado, y `_connect` abría el archivo resuelto | `run_usage_recalculate` | `test_f08_symlinked_database_wal_guard_matches_physical_file`: un ledger de un run y tres intentos confirmado solo en el WAL del destino hace fallar la vista directa, el alias y la CLI; los archivos, permisos y contenidos circundantes no cambian. Siguen el escape URI de F-22 y el rechazo ordinario de WAL. |
| F-05 | fixed | `_authenticate_selected_observation_sources` solo corría para Cursor y comprobaba rutas y digest por pertenencia independiente | `_classify_row`, `_authenticate_selected_observation_sources` | `test_f05_codex_selected_observation_source_contradiction_conflicts[schema22/legacy23 × dispatch/path/digest]`: sustituir solo la observación implementer entra en conflicto en copia completa y solo SQLite; el recibo base conserva 110+30. `test_f05_reversed_fact_source_digests_conflict[r12/r26]`: invertir solo `source_digests` entra en conflicto y cambia ambas huellas. Los rewrites sintéticos de JSONL reatan digest, procedencia y pareja del hecho para conservar la atribución `unknown` de una fuente discontinua. Siguen la obligación pendiente, el worker detenido, la selección Codex moderna y la ausencia genuina. |
| F-13 | fixed | `_pinned_publication_state` exigía `_logical_observation_digest` aunque la revisión posterior coincidiera, y trataba una prueba anterior no disponible como contradicción | `_pinned_publication_state` | `test_f13_missing_logical_result_keeps_later_revision[True/lost_reconciliation]`: quitar solo `result_artifact_path` conserva 20 ready con y sin hechos, con la observación anterior 12 y la revisión 20 intactas. Siguen el rechazo de la primera observación alterada, de un prefijo anterior con digest conocido, de revisiones y metadata de diagnóstico, y el prefijo 12 cuando solo falta la revisión posterior. |
| F-23 | fixed | Con metadata ausente, `_verify_bound_observation_files` no se ejecutaba y `_recover_interrupted_cursor` absorbía el fallo | `_enrich_cursor_from_sources`, `_recover_interrupted_cursor`, `_verify_bound_observation_files` | `test_f23_missing_metadata_recovery_authenticates_observation`: sin hechos Cursor y sin `sdk-metadata.json`, un espacio o el modo 0644 entran en conflicto; 32 KiB dejan el inventario incompleto e impublicable. La ausencia genuina de la observación no se clasifica como conflicto. Siguen los casos comprometidos, del primer publisher y de reconciliación. |

Validación de esta corrección, en aislamiento:

```bash
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py::test_r17_first_total tests/integration/test_phase31_2_failures.py::test_f03_f04_sdk_replay tests/integration/test_phase31_2_failures.py::test_r12_r13_publications tests/integration/test_phase31_2_failures.py::test_r26_rebuild_revisions tests/integration/test_phase30_1_usage_ingestion.py::test_s02_codex_initial_and_review_persist_exact_counters_once
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py::test_r17_r18_recovered_diagnostics tests/integration/test_phase31_2_failures.py::test_r28_valid_stream_controls
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py
uv run --extra dev ruff check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/integration/test_phase31_3_preview.py tests/unit/scheduler/test_phase31_3_history.py
uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Resultados: 214 passed; 26 passed; 26 passed; 13 passed; Ruff sin
hallazgos; mypy sin incidencias; MkDocs estricto construyó el sitio.
La suite completa del repositorio queda para el gate de integración.

## Corrección F-13, F-05, F-22 y F-23

La corrección anterior autenticaba metadata de diagnóstico y una
observación anterior parseable, pero todavía trataba una primera
observación fijada alterada como instantánea previa cuando faltaba
la revisión posterior; aceptaba contadores de la observación
seleccionada sin contrastar su despacho ni su procedencia SQLite;
abría el ledger inmutable con una URI sin escapar; y leía la
observación candidata sin permisos, archivo regular ni el límite
de 32 KiB. F-04, F-07, F-14, F-16, F-19, F-20 y F-21 se conservan.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-13 | fixed | `_earlier_identity_snapshot` aceptaba cualquier observación Cursor parseable del mismo origen cuando faltaba la revisión posterior, sin autenticar el digest de una publicación anterior | `_earlier_identity_snapshot`, `_pinned_publication_state`, `_logical_observation_digest` | `test_f13_mutated_first_identity_observation_conflicts[absent_event/invalid_event]`: añadir un espacio a la única observación de identidad entra en conflicto con y sin hechos Cursor y `fit_to_publish=false`. Siguen el prefijo 12 cuando solo falta la revisión 20, la ausencia opcional genuina, la metadata solo de diagnóstico y la primera publicación intacta. |
| F-05 | fixed | `_classify_row` autenticaba el despacho del hecho y los bindings, pero no el `source_dispatch_id`, la ruta ni el digest de la observación seleccionada frente a su procedencia | `_authenticate_selected_observation_sources`, `_classify_row` | `test_f05_selected_observation_source_contradiction_conflicts[False/True × dispatch/path/digest]`: sustituir solo la observación seleccionada entra en conflicto, invalida la huella y deja `fit_to_publish=false` en copia completa y solo SQLite. Siguen la obligación `update_fact` pendiente, la propiedad asentada, el esquema 22 y la ausencia genuina de fuente. |
| F-22 | fixed | `SqliteSchedulerStore._connect` construía `file:{path}?mode=ro&immutable=1` sin escapar `#`, `?` ni `%` | `SqliteSchedulerStore._connect` | `test_f22_immutable_uri_escapes_literal_state_roots[one#1/two?1/three%20one]`: la CLI sobre ledgers vacíos checkpointed produce el mismo recibo que una raíz simple y no crea ni altera el conjunto de archivos circundante. Siguen el rechazo de WAL, el directorio ausente y la apertura de solo lectura. |
| F-23 | fixed | `_candidate_bytes` leía la observación con `lstat`/`read_bytes` y el límite de fuente de 8 MiB | `_inspect_observation_bytes`, `_pinned_publication_state`, `_authenticate_committed_observation_files` | `test_f23_unsafe_or_oversized_observation_blocks_publication[r17/lost]`: modo 0644 entra en conflicto; añadir 32 KiB deja `inventory_complete=false` y `fit_to_publish=false`, con hechos y sin hechos Cursor. Siguen las rutas alternativas válidas y la ausencia opcional genuina. |

Validación de esta corrección, en aislamiento:

```bash
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py::test_r17_first_total tests/integration/test_phase31_2_failures.py::test_f03_f04_sdk_replay tests/integration/test_phase31_2_failures.py::test_r17_r18_recovered_diagnostics tests/integration/test_phase31_2_failures.py::test_r12_r13_publications tests/integration/test_phase31_2_failures.py::test_r28_valid_stream_controls
TMPDIR=/tmp TMP=/tmp TEMP=/tmp uv run --extra dev pytest -q tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py
uv run --extra dev ruff check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/integration/test_phase31_3_preview.py tests/unit/scheduler/test_phase31_3_history.py
uv run python -m mypy src
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Resultados: 202 passed; 49 passed; 13 passed; Ruff sin hallazgos;
mypy sin incidencias; MkDocs estricto construyó el sitio. La suite
completa del repositorio queda para el gate de integración.

## Corrección F-04, F-05, F-13, F-21 y F-07

La corrección anterior promocionaba un terminal completo, pero todavía
caía al prefijo de evento 12 cuando la captura estaba incompleta o un
candidato hermano había sido rechazado; exigía que el publisher del
hecho poseyera la observación retenida durante una obligación
pendiente auténtica; ignoraba metadata de diagnóstico fijada sin
digest de observación y trataba una observación anterior auténtica
como contradicción de la revisión posterior ausente; omitía
`direct_unsent` y no clasificaba `confirmed_unsent` como
`not_applicable`; y trataba `cursor_events` presente vacío o `null`
como omisión histórica. F-14, F-16, F-19 y F-20 se conservan.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-04 | fixed | `_select_cursor_publication` descartaba el terminal válido si `invalid` y `_apply_cursor_reconciliation` unía solo eventos cuando `capture_complete` era falso | `_select_cursor_publication`, `_apply_cursor_reconciliation` | `test_f04_deadline_keeps_validated_twenty` y `test_f04_r17_valid_twenty_survives_rejected_sibling`: hechos y copia sin hechos quedan partial 20; R17 añade `invalid_cursor_usage_evidence`. Siguen R12/R17/R28 compatibles y contradictorios. |
| F-05 | fixed | `_cursor_fact_publisher_owned` exigía que el publisher de reconciliación poseyera la observación directa retenida | `_cursor_fact_publisher_owned` | `test_f05_pending_reconciliation_obligation_keeps_original[True/lost_reconciliation/equal]`: backup tras `update_fact` conserva original 12, 12 y 20, deuda, `pending=1`, `fit_to_publish=false` en copia completa y solo SQLite; el reinicio restaura 20. Siguen publishers ajenos y sustituciones incompatibles en hechos asentados. |
| F-13 | fixed | `_pinned_publication_state` no autenticaba metadata de diagnóstico sin `usage_observation_sha256`, y una observación anterior en la ruta de identidad se comparaba con la revisión posterior ausente | `_pinned_publication_state`, restore de publicación | `test_f13_altered_pinned_diagnostic_metadata_conflicts[conflict_abort/conflict_only/only_get]`: metadata fijada alterada entra en conflicto con y sin hechos. `test_f13_missing_later_revision_keeps_earlier_snapshot`: hechos conservan 20; sin hechos el prefijo 12 no entra en conflicto falso; mutar esa observación anterior sí entra en conflicto. Siguen observación, revisión y journal alterados. |
| F-21 | fixed | El camino directo solo usaba `unsent_preflight`, y `confirmed_unsent` no asignaba `not_applicable` al origen lógico | `_direct_cursor_unsent`, `_apply_cursor_reconciliation` | Holds de creación y aborto previo al envío: `not_applicable` con y sin hechos. Interrupción resuelta: primer intento `not_applicable`, segundo `unknown`. Envío ambiguo: `unknown`. |
| F-07 | fixed | `_load_cursor_event_parts` trataba `cursor_events` presente `{}` o `null` como omisión histórica | `_load_cursor_event_parts` | `test_f07_present_empty_cursor_events_conflict` y `test_f07_r12_present_empty_cursor_events_conflict`: `{}` y `null` con dos offsets entran en conflicto y cambian la huella, en copia completa y solo SQLite. La omisión histórica sigue ready 20. Siguen mutación de clave/contador e invariancia por lote. |
| F-14 | fixed | Se conserva la corrección de sesión acotada y linaje reclamante | `_origin_claims`, `_apply_codex_session_deltas` | `test_f14_small_attempt_limit_does_not_load_every_attempt` sigue unknown con `max_attempts=1`. |
| F-16 | fixed | Se conserva la aplicación de diagnósticos autenticados antes de una publicación posterior | `_apply_cursor_reconciliation` | `test_f16_conflict_abort_preview_keeps_established_evidence` sigue 12 en conflicto. |
| F-19 | fixed | Se conserva la lectura acotada y contenida del journal | `_preview_journal` | Padre inaccesible sigue inventario incompleto. |
| F-20 | fixed | Se conserva la fusión del checkpoint fijado | `_merge_source_checkpoint` | Aborto activo None 12 partial, 8 conserva 12, 20 known. |

## Corrección F-04, F-20, F-16, F-05, F-13, F-07 y F-19

La corrección anterior conservaba uniones independientes y publishers
ajenos, pero todavía prefería un prefijo de evento 12 frente a un
terminal compatible 20, no fusionaba el journal de un origen cancelado
sin envelope, promocionaba 20 tras diagnósticos de conflicto, aceptaba
sustituir el publisher del hecho por el intento lógico, trataba bytes
presentes de la observación fijada como ausencia, consumía
`cursor_events` sin validarlos y trataba un padre de journal inaccesible
como ausencia. F-14 se conserva.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-04 | fixed | `_apply_cursor_reconciliation` y `_retain_independent_cursor_conflict` dejaban el prefijo 12 cuando el terminal autenticado 20 era compatible, y un terminal rechazado podía impedir la extensión disjunta | `_select_cursor_publication`, `_apply_cursor_reconciliation`, `_retain_independent_cursor_conflict` | Copia sin hechos: `test_f04_r28_valid_stream_preview` omitted/zero/extension 20 known, independent 20 partial con `invalid_cursor_usage_evidence`; `replay-agree` y `lost-agree` 20 known; `invalid_split` 20 partial; `test_r18_r21_r23_first_replay[conflict]` conserva 12 en conflicto. Siguen decrease, split-increase, r27, r17 invalid-event y sanitized-terminal. |
| F-20 | fixed | La vista previa comprobaba el journal del origen cancelado y no fusionaba el checkpoint fijado por la intención de reconciliación | `_merge_source_checkpoint`, `_recover_interrupted_cursor`, `_apply_cursor_reconciliation` | `test_f20_active_abort_preview`: None 12 partial, 8 conserva 12 en conflicto, 20 known. Checkpoint contradiction no inventa 20; independent conserva 12; malformed None unknown. `test_f04_killed_sdk_stream[False,20,bad]` queda 12 partial, 20 partial y 12 conflicto. Sin `cursor_identity_mismatch` cuando el checkpoint autenticado es el único aporte. |
| F-16 | fixed | `restore_publication` devolvía `usage_diagnostics` y la vista previa no los aplicaba antes de una publicación posterior | `_apply_cursor_reconciliation` | `test_f16_conflict_abort_preview_keeps_established_evidence`: nonempty 12 conflicto; empty sin importe y `conflicting_cursor_usage_evidence`, con y sin hechos. Un hecho unknown no recibe 20 inventado. Siguen r26 final 30 y disjoint/multi/overlap/promotion/zero_event. |
| F-05 | fixed | `_authenticated_fact_publishers` excluía al revisor ajeno pero aceptaba sustituir otro publisher elegible | `_cursor_fact_publisher_owned` | `test_f05_substituted_logical_publisher_is_conflict` en late/equal/equal_optional/lost_reconciliation, R12 disjoint/overlap y R28 omitted: cambiar solo `publisher_attempt_id` al lógico entra en conflicto y `fit_to_publish=false`. Siguen revisor ajeno, publisher tardío legítimo, esquema 22 y worker detenido. |
| F-13 | fixed | `restore_publication` reducía una verificación fallida de candidato alternativo a observación fijada ausente | `_pinned_publication_state` | Mutar la observación/revisión del publisher seleccionado entra en conflicto con `fit_to_publish=false`, con y sin hechos, en replay True, lost_reconciliation, R28 omitted y R12 disjoint. Ausencia opcional genuina conserva 20. Siguen journal y digest de observación directa. |
| F-07 | fixed | `_load_cursor_event_parts` consumía `provenance_json.cursor_events` sin las comprobaciones de claves, agregado, acumulado y razonamiento, y `_input_payload` omitía esa dependencia | `_load_cursor_event_parts`, `_input_payload`, `_proposal_payload` | Sustituir una clave de offset o contradecir un contador de evento entra en conflicto, cambia las huellas de entrada y propuesta, y permanece invariante por lote. La ausencia histórica de `cursor_events` sigue admitida. |
| F-19 | fixed | `os.path.lexists` convertía un error de permiso o E/S en ausencia | `_preview_journal` | `test_f19_inaccessible_journal_parent_is_incomplete[False/True]`: padre sin permiso de recorrido deja `inventory_complete=false`, `fit_to_publish=false`, fitness blocked y `usage_source_read_error`. Ausencia genuina, symlink, oversized y digest siguen cubiertos. |
| F-14 | fixed | Se conserva la corrección anterior de sesión acotada y linaje reclamante | `_origin_claims`, `_apply_codex_session_deltas` | `test_f14_small_attempt_limit_does_not_load_every_attempt` sigue dejando el bootstrap reutilizado unknown con `max_attempts=1`. |

## Corrección F-04, F-05, F-13, F-14, F-16 y F-19

La corrección anterior autenticaba metadata rechazada y unía eventos
comprometidos, pero todavía perdía aportes de evento independientes
cuando faltaban los hechos Cursor, promocionaba evidencia incompleta
del primer publisher, aceptaba un publisher Cursor ajeno del mismo run,
clasificaba un journal contradictorio como identidad no verificada si
no había total original, comparaba revisiones antiguas con la
contribución final ya elegida, leía el journal sin límite ni rechazo
previo de symlink, y materializaba identidades Codex sin conservar el
linaje reclamante fuera del inventario limitado.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-04 | fixed | La reconstrucción sin hechos descartaba la unión independiente y promocionaba el primer total incompleto | `_sdk_from_authenticated_metadata`, `_enrich_cursor_from_sources`, `_apply_cursor_reconciliation` | Copia sin hechos Cursor: decrease y split-increase conservan 20 en conflicto; r27 independiente conserva 12; r17 `invalid_event` y `sanitized_reasoning` quedan partial 20 con `invalid_cursor_usage_evidence`; `contradictory` queda unknown/conflicto. El mixto under retiene 12. |
| F-05 | fixed | `_observation_publishers` incluía el publisher afirmado del hecho | carga de hechos, `_authenticated_fact_publishers` | `test_f05_unrelated_cursor_publisher_is_conflict[False/True]`: cambiar solo `publisher_attempt_id` al revisor Codex del mismo run entra en conflicto y `fit_to_publish=false`. Siguen directo, tardío, esquema 22 y worker detenido. Las consultas públicas no cambian. |
| F-13 | fixed | El journal alterado sin hechos se clasificaba `cursor_identity_unverified` si no había total original | `_preview_journal`, `_apply_journal_state`, enrich directo, recovery y reconciliación | `test_f13_journal_digest_contradiction_conflicts_without_facts[False/True]`: un espacio añadido al journal entra en conflicto con hechos y sin ellos. Ausencia genuina conserva 20. Identidad nativa reescrita sin contradicción de digest sigue unknown. |
| F-16 | fixed | El replay antiguo se comparaba con la contribución final ya seleccionada, y una publicación disjunta posterior se trataba como prefijo | `_apply_cursor_reconciliation`, `_cursor_publication_covered` | `test_f16_r26_rebuild_preview_keeps_twenty[False/True]`: inicial partial 20; `tmp_path/rebuild.db` final 30 con artefactos, solo SQLite y sin hechos, sin conflicto falso. Disjoint/overlap/multi/promotion 20 y zero_event 12 siguen pasando. |
| F-19 | fixed | `_apply_cursor_reconciliation` llamaba `journal_file.read_bytes()` antes de verificar contención y tamaño | `_preview_journal` en directo, recovery y reconciliación | `test_f19_journal_symlink_oversize_and_read_error[False/True]`: el destino enlazado no se lee; symlink conflicto; oversized y error técnico dejan `inventory_complete=false` y `fit_to_publish=false`; journal ausente conserva 20. |
| F-14 | fixed | `_origin_claims` materializaba identidades antes de acotar sesiones, y el delta descartaba reclamantes fuera de `by_attempt` | `_origin_claims`, `_apply_codex_session_deltas` | `test_f14_small_attempt_limit_does_not_load_every_attempt`: el SELECT de identidades usa `session_key IN`; con orden léxico opuesto, esquema 22 completo y `max_attempts=1` dejan el bootstrap reutilizado unknown con `codex_unverified_origin`, no 100. El truncado no es publicable. |

## Corrección F-04, F-05, F-11, F-13, F-14, F-16, F-17 y F-18

La corrección anterior autenticaba parte de los bindings y conservaba
replay tardío, pero todavía elegía metadata SDK sanitizada antes de los
flags de rechazo, comparaba el subconjunto de replay con el agregado
comprometido, aceptaba cualquier digest de 64 caracteres en esquema 22,
omitía `codex_no_session_quota`, trataba el journal de origen ausente
como conflicto de identidad en reconciliación, colapsaba originales de
sesión, materializaba todos los intentos para reclamaciones de origen y
dejaba `correctable=true` tras un intervalo rechazado.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-04 | fixed | `detect_cursor_sdk_usage` aceptaba metadata sanitizada con `usage_rejected` | `_sdk_from_authenticated_metadata`, `_enrich_cursor_from_sources` | `test_f04_rejected_direct_sdk_usage_stays_unknown`: Cursor público unknown, preview unknown con `invalid_cursor_usage_evidence`, con hechos y sin ellos. `test_f04_named_sdk_event_fixtures_through_preview` conserva 20 y conflicto. `test_f04_r17_invalid_event_preview_keeps_partial` queda partial 20. `test_f04_r28_sanitized_stream_rejection_preview` queda unknown. Siguen el conflicto mixto y el rechazo de 99 inline. |
| F-16 | fixed | El replay unía solo el subconjunto nuevo contra el agregado comprometido | `_load_cursor_event_parts`, `_apply_cursor_reconciliation` | `test_f16_committed_cursor_union_preview[disjoint/multi/overlap/promotion]` 20 y `[zero_event]` 12, con hechos, solo SQLite y sin hechos Cursor, sin conflicto falso. `test_f16_r26_rebuild_preview_keeps_twenty` conserva 20. |
| F-05 | fixed | El envelope del publisher se comparaba consigo mismo, las observaciones reconciliadas no se autenticaban y esquema 22 aceptaba cualquier digest | carga de hechos, `_fact_binding_ok` | `test_f05_reconciled_observation_and_schema22_fact_bindings` cambia solo el binding de la observación reconciliada y solo el del hecho de esquema 22: ambos conflicto, `fit_to_publish=false` y huella distinta. Siguen el worker detenido y el checkpoint. |
| F-17 | fixed | La reconstrucción no emitía `codex_no_session_quota` y el checkpoint reclamaba la sesión posterior en el primer bootstrap | `_proven_no_session_quota`, `_origin_claims` | `test_f17_no_session_quota_preview_matches_modern[False/True]` obtiene 260 y 320, con 100 y 60 posteriores. No se relaja el origen ambiguo. |
| F-13 | fixed | La ausencia del journal de origen en reconciliación se trataba como identidad inválida | `_apply_cursor_reconciliation` | `test_f13_reconciled_source_journal_absence_keeps_twenty` conserva 20 con `usage_source_absent_kept_verified`. Bytes alterados: conflicto. Siguen ausencia directa, metadata ausente y mismatch de observación. |
| F-11 | fixed | `_recompute_codex_original` colapsaba el original de sesión al último extremo | `_recompute_codex_original` | `test_f11_single_attempt_cumulative_original_is_two_hundred_ninety`: público esquema 22 y preview 290, extremo 160, corregido 190, con y sin artefactos, texto y JSON. s02 conserva 150. El ejemplo 560/240 permanece. |
| F-14 | fixed | `_origin_claims` cargaba todos los intentos antes de `max_attempts` | `_origin_claims` | `test_f14_small_attempt_limit_does_not_load_every_attempt`: límite 1 no ejecuta un SELECT no acotado de intentos, respeta el origen anterior y deja el truncado no publicable. |
| F-18 | fixed | El enrich marcaba `correctable` y la revisión rechazada no lo reiniciaba | `_apply_revision_amounts`, `_apply_selection` | `test_f18_correctable_matches_final_attribution` y D-02/origen reutilizado: hueco, discontinuidad y origen reutilizado `correctable=false`; corrección válida `true`, en texto y JSON. |

## Corrección F-01, F-03, F-04, F-05, F-11, F-12, F-13 y F-15

La corrección anterior autenticaba digest e identidad del payload, pero
no reconstruía reclamaciones de origen cuando faltaban artefactos, no
alineaba el rollout histórico con `materialize`, no aplicaba la unión
Cursor completa, no autenticaba bindings de hechos, colapsaba originales
no verificados y aceptaba `uncertain`→`cancelled` solo por el par de
estados. F-02, F-06, F-07, F-08, F-09, F-10 y F-14 se conservan.

| ID | Estado | Qué faltó antes | Ruta de producción | Evidencia |
| --- | --- | --- | --- | --- |
| F-01 | fixed | Las reclamaciones de origen dependían de reconstruir artefactos, y el sucesor reevaluado conservaba el hueco | `_origin_claims`, `_apply_codex_session_deltas`, `_apply_revision_amounts` | `test_f01_reused_origin_is_not_a_fresh_zero` deja el segundo bootstrap unknown con `codex_unverified_origin` en esquema migrado y 22, también sin artefactos del primer run. `test_f01_legacy_predecessor_reevaluates_selected_successor` obtiene 100/60/50, total 210, sin `codex_boundary_gap` en el sucesor y sin mutar la revisión almacenada. D-02 sigue en 150. |
| F-03 | fixed | El fallback de rollout limpiaba alcance no verificado y no conservaba el extremo fusionado | `_enrich_codex_from_sources`, `_agree_rollout_stdout` | `test_f03_historical_rollout_endpoints_match_accepted_attribution[categories-IMPLEMENTER]` y REVIEW conservan cache-read 25 y 10. Zero, missing y conflict quedan cubiertos. `test_f03_mixed_scope_stdout_keeps_valid_rollout_unattributed` no atribuye. Cuota solo rollout: 33. Sucesor de fallo: 210 y 200. |
| F-04 | fixed | Un `usage` inline o un total de publisher podía sustituir contadores autenticados | `_enrich_cursor_from_sources`, `_apply_cursor_reconciliation`, `_cursor_native_agrees` | `test_f04_mixed_publications_preview_keeps_established_conflict` retiene 12 y conflicto en under, mismatch, under_deadline y later_abort_deadline, con hechos y sin ellos. Compatible da 20. `test_f04_inline_usage_cannot_override_authenticated_metadata` rechaza 99 frente a 20. Replay 12→20 cuenta una vez. |
| F-05 | fixed | No se autenticaban bindings Cursor ni el objeto/identidad del checkpoint | `_fact_binding_ok`, carga de observaciones, `_load_runs` | `test_f05_cursor_binding_sha256_is_authenticated[False]` y `[True]` entran en conflicto. `test_f05_checkpoint_digest_and_identity_are_authenticated` cubre digest, `run_id` distinto, JSON inválido, `run_id` ausente y payload `null`. |
| F-11 | fixed | El original no verificado se colapsaba al último extremo y no se comparaba con la consulta pública de esquema 22 | `_recompute_codex_original`, `_amount_from_observations` | `test_f11_per_turn_original_and_corrected_are_one_hundred_fifty` y `test_f11_s02_original_stays_one_hundred_fifty_without_artifacts` conservan original 150 sin artefactos. El ejemplo acumulado sigue en 560/240. Texto y JSON distinguen original, observado, corregido y exclusiones. |
| F-12 | fixed | La excepción `uncertain`→`cancelled` se concedía por el par de estados | `_stopped_worker_transition`, `_status_compatible` | `test_f04_stopped_worker_restart[lost]` y `[fence_insert]` siguen en 140, también en copia solo SQLite. `test_f12_envelope_status_mismatch_is_not_stopped_worker[False]` y `[True]` entran en conflicto con envelope y digest de payload válidos. |
| F-13 | fixed | La verificación directa no trataba igual ausencia, integridad y error técnico, y el digest de observación se autoaceptaba | `_verify_bound_observation_files`, `_observation_artifact_digest`, enrich SDK directo | `test_f13_direct_journal_absence_and_observation_bytes` retiene 20 si solo falta el journal. Mutar la observación entra en conflicto con hechos y sin ellos. Siguen pasando observación opcional de publisher, metadata ausente y ausencia total. |
| F-15 | fixed | Un CLI sin digest autorizado se reclasificaba unknown o recibía diagnósticos SDK | `_cursor_usage_payload`, retorno temprano de candidato | `test_f04_cursor_identity_preflight_cli_jsonl_and_partial_evidence` con `events_sha256` ausente queda `unverified_candidate`, sin total corregido, con `cursor_source_digest_absent` y paridad texto/JSON. |

## Evidencia por contrato del plan

Las pruebas nuevas están en `tests/unit/scheduler/test_phase31_3_history.py`
y `tests/integration/test_phase31_3_preview.py`. Los fixtures sanitizados
están en `tests/fixtures/phase31_3_historical/`.

| ID | Rutas | Comprobación |
| --- | --- | --- |
| H-01 | `scheduler/application/usage_recalculate.py`, `cli.py` | Inventario de solo lectura, checkpoint autenticado, idle por existencia, truncado no publicable. WAL no vacío no abre la base. |
| H-02 | `scheduler/domain/usage_recalculate.py` | JSONL Codex con identidad y alcance. CLI camelCase sin total. Digest de observación SDK, no el id. CLI sin digest: candidato. |
| H-03 | `scheduler/domain/codex_usage.py` | Cadena causal, origen reutilizado, reevaluación de sucesor, replay histórico D/F. Original 150 aunque el alcance corregido no se acredite. |
| H-04 | recibo y huellas | Texto/JSON equivalentes. Técnico de publisher y fitness entran en la propuesta. |
| DUX-06/09 | `docs/referencia/dashboard.md` | Sin cambios visuales. Las lecturas públicas siguen en SQLite. |

`docs/referencia/cli.md`, `docs/operacion/estado-artefactos.md`,
`docs/operacion/respaldo-estadisticas-sqlite.md` y
`docs/referencia/dashboard.md` describen la consulta de solo lectura,
los importes separados y el prerrequisito checkpointed.

## Aislamiento y comandos

HOME y XDG temporales, SQLite de prueba, repositorios temporales, CLI y
SDK falsos. Sin instalación del paquete en producción.

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
# 188 passed in 589.67s
uv run --extra dev pytest -q tests/integration/test_phase31_2_failures.py::test_r28_valid_stream_controls tests/integration/test_phase31_2_failures.py::test_r18_r22_r24_sdk_events tests/integration/test_phase31_2_failures.py::test_r17_r18_recovered_diagnostics tests/integration/test_phase31_2_failures.py::test_r18_r21_r23_first_replay tests/integration/test_phase31_2_failures.py::test_r13_active_abort tests/integration/test_phase31_2_failures.py::test_r13_active_abort_checkpoint tests/integration/test_phase31_2_failures.py::test_f04_killed_sdk_stream tests/integration/test_phase31_2_failures.py::test_f03_f04_sdk_replay tests/integration/test_phase31_2_failures.py::test_r12_r13_publications tests/integration/test_phase31_2_failures.py::test_r27_independent_offsets tests/integration/test_phase31_2_failures.py::test_r17_first_total tests/integration/test_phase31_2_failures.py::test_r17_sanitized_terminal tests/integration/test_phase31_2_failures.py::test_r17_equal_terminal_types tests/integration/test_phase31_2_failures.py::test_r26_rebuild_revisions tests/integration/test_phase31_2_failures.py::test_r09_r13_mixed_publications tests/integration/test_phase31_2_failures.py::test_f04_stopped_worker_restart tests/integration/test_phase31_2_failures.py::test_r28_sanitized_stream_rejection tests/integration/test_phase25_6_sdk_busy.py::test_unknown_creation_status_holds_without_cancellation tests/integration/test_phase25_6_sdk_busy.py::test_resolved_pre_send_interruption_sends_one_initial_prompt tests/integration/test_phase25_6_sdk_busy.py::test_abort_after_pre_send_interruption_sends_nothing tests/integration/test_phase25_6_sdk_busy.py::test_missing_creation_proof_or_unproven_busy_keeps_the_reservation
# 222 passed in 764.07s
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py tests/integration/test_phase30_1_usage_ingestion.py::test_f02_partial_source_loss_keeps_surviving_counters_as_debt tests/integration/test_phase30_1_usage_ingestion.py::test_s02_multiple_codex_turns_are_one_attempt tests/unit/scheduler/test_phase27_2_implementer_capacity.py::test_proven_no_session_quota_gets_one_bootstrap_retry
# 137 passed in 170.09s
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
# Documentation built; avisos de páginas de incidentes fuera de nav, ya existentes
uv run python -m ruff check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
# All checks passed
uv run python -m ruff format --check src/ai_dev_loop/cli.py src/ai_dev_loop/scheduler/application/usage_recalculate.py src/ai_dev_loop/scheduler/domain/usage_recalculate.py src/ai_dev_loop/scheduler/infrastructure/sqlite_store.py tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py
# 6 files already formatted
uv run python -m mypy src
# Success: no issues found in 237 source files
```

Los recibos de producción se contrastaron sobre el punto de entrada de
vista previa, con hechos, solo SQLite y sin hechos Cursor cuando
aplicaba: deadline y R17 quedan partial 20, con
`invalid_cursor_usage_evidence` en R17; la obligación pendiente
conserva 12, 12 y 20 con `fit_to_publish=false` y el reinicio restaura
20; metadata de diagnóstico alterada entra en conflicto; quitar solo
la revisión posterior conserva 20 con hechos y el prefijo 12 sin
hechos; holds e interrupciones previas al envío quedan
`not_applicable` y el envío ambiguo `unknown`; `cursor_events` `{}` o
`null` entra en conflicto y la omisión histórica sigue ready 20.
Siguen R28 omitted/zero/extension 20 known, conflict_abort 12,
publisher sustituido, observación mutada y F-14 unknown con
`max_attempts=1`.

## Pendiente

La suite completa del repositorio queda para el gate de integración.
31.4, la publicación de cifras y cualquier ensayo sobre el ledger real
siguen fuera de esta fase. Un inventario truncado, un conflicto de
integridad o una deuda pendiente no autoriza a publicar.
