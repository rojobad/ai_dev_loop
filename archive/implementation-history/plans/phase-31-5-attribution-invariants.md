# 31.5 · Atribución de tokens de Codex por invariantes

**Propuesta para revisión en la Beelink.** Sin autorización de ejecución ni de publicación. Complementa [31.5](phase-31-5-codex-recovery.md) y el [plan común](phase-31-token-accounting.md). Mantiene R-01 a R-05 y concreta R-03. Nombre corto sugerido para una eventual ejecución, `31.5 Atribución de Codex`.

## Objetivo

Conservar una vez cada incremento demostrable y explicar el resto. La misma evidencia autenticada, con el mismo corte y alcance, debe producir los mismos importes, categorías, cobertura y motivos en captura y recuperación. Un hueco puede impedir atribuir un tramo sin impedir medir el siguiente.

| Hallazgo de la última revisión | Resultado observado con datos sintéticos | Cierre exigido |
|---|---|---|
| F-03 · P1 | Tras un fallo intermedio sin contadores, 230 en vivo y 240 al recalcular, con cierre en 210 | 200 demostrados. Quedan 10 sin asignar |
| F-07 · P1 | Con los mismos tres avisos, cuatro órdenes admitidos y dos rechazados. ABC da 130 y ACB da 100 al recalcular | Los seis rechazan la prueba imposible y conservan 100 |
| F-04 · P2 | Una tarea vacía posterior deja 100 sin desglose en vivo y 100 con 3 de caché al recalcular | 100 con 3 de caché en ambos caminos |
| F-28 · Cerrado | Hay 30 ajenos entre dos tareas locales | Mantener 100 + 20 parciales + 60 = 180 |

## No objetivos

No maximizar el número recuperado, reconstruir por estimación, compensar huecos entre intentos ni convertir un límite superior en consumo. Tampoco ajustar el producto a cuatro trazas, forzar igualdad entre fuentes distintas o exigir que desaparezca todo desconocido.

## Alcance

La atribución se modifica en tres pasos verificables. Incluye dominio, adaptadores de captura y recálculo de Codex, pruebas permanentes y evidencia. Abarca implementer y reviewer, turnos nuevos y reanudados, fallos, reintentos y sucesores, incluidos históricos anteriores a 31.2. Mantener el resto del contrato de 31.5 y las tres decisiones aprobadas del plan común.

## Fuera de alcance

Datos, sesiones, ledger y copias reales del operador. Sin ensayo del histórico, activación operativa, despliegue, cambios de permisos o timer, proveedores reales, CLI nueva, migraciones, modificación de Cursor CLI/SDK, interfaz, YAML raíz, reglas, skills, límites de revisión o identidades. Sin preparar ni iniciar ejecuciones, alterar el run bloqueado, hacer staging manual, commits, push, PR ni merge. La publicación de prueba se limita a SQLite sintético y desechable.

## Contexto requerido

1. Contrastar [31.1](phase-31-1-codex-deltas.md), [31.2](phase-31-2-failed-usage.md), [31.3](phase-31-3-history-preview.md) y [31.4](phase-31-4-history-publication.md) con código, pruebas, esquemas y ayuda. Verificar esquema 24, ingestión de fallos, previsualización, activación atómica, restauración y compatibilidad de Cursor de `d31674d`. La instalación 31.4 carece de la recuperación experimental.
2. Referencia de trabajo observada en `codex/phase-31-5-astra-recovery`, run `ai-dev-loop-20261228T192722Z-16b16f`. HEAD `b7647460f0cf2db16beb8c4cb8331de4dac59417` contiene el trabajo de Grok. **HEAD por sí solo omite las correcciones de Astra.** El parche adicional de nueve archivos tiene SHA-256 `9b210a75cbcc397f68d2af788fb0a8104bbdec223eac40cd576ea5052c326be1` sobre `git diff --cached --binary`. Ninguna de las dos entregas de 31.5 está aceptada. Para una futura ejecución, preservar ese estado y comprobar una vez que la base autorizada contiene su contenido, incluidos esquemas y tests. La huella identifica el parche original. Basta con verificar la base una vez.
3. Leer [hallazgos previos](../findings/phase-31-5-findings.md). Verificar en la copia de trabajo `_interval`, `_parse_recovered_tasks`, `_recover_chain`, `RolloutInterval.local_increment` y los auxiliares de pruebas indicados abajo. Si falta la base o una capacidad, documentar la diferencia y detener el paso afectado. No reconstruirla desde informes ni iniciar otra ejecución para obtenerla.

## Reglas y skills de Cursor

Seguir `AGENTS.md` y las diez reglas `.cursor/rules/ai-dev-loop-*.mdc` de governance, orchestrator-contracts, state-and-schema-contracts, loop-and-resume-contracts, abort-contracts, codex-review-contracts, global-integrations-contracts, docs-acceptance-contracts, dashboard-contracts y dashboard-refinements-contracts. Usar `.agents/skills/create-cursor-plan/SKILL.md` para planificación, `.agents/skills/ai-dev-loop-docs-acceptance-governance/SKILL.md` para evidencia y `.agents/skills/review-staged-ai-dev-loop-execution/SKILL.md` para la revisión independiente de staging. No existe `.cursor/skills/`.

Leer en `docs/referencia/` los documentos `cli.md`, `configuracion.md`, `dashboard.md` y `dashboard-ux.md`. En `docs/operacion/` leer `estado-artefactos.md`, `seguridad-privacidad.md` y `respaldo-estadisticas-sqlite.md`. Conservar cohorte, DUX-06/09 y lecturas compartidas.

## Invariantes de aceptación

Sea `C=(I,O)` el contador acumulado de entrada y salida. El importe es `I+O`. Lecturas de caché `R`, escrituras `W` y razonamiento `Q` son subconjuntos. `?` indica falta de evidencia. Un intento parcial aporta solo su parte demostrada.

| ID | Regla observable |
|---|---|
| I-01 · Identidad | Solo comparar dentro de la cadena causal autenticada, con sesión, rol, modelo, tarea, intento, alcance y origen verificables. Un acumulado de sesión se diferencia. Los eventos independientes de turno se suman una vez. Dos importes iguales de turnos distintos siguen siendo dos. Una marca de tiempo por sí sola nunca vincula tareas. |
| I-02 · Conservación | Una contribución efectiva por intento, sin solapamientos entre stdout, rollout, reintentos ni linaje. En cada prefijo con origen y extremos comparables, lo atribuido por componente cabe en el avance acumulado. Conservar el mínimo acumulado ya demostrado a través de cualquier número de huecos. No recortar a posteriori un exceso hasta hacerlo cuadrar. |
| I-03 · Continuidad | Separar lo atribuible del cierre útil para la siguiente resta. Un hueco impide cruzarlo con una resta global. Un cierre inferior al mínimo no sirve de base. Un cierre posterior compatible y autenticado puede restablecer la continuidad sin acreditar el tramo dudoso. Preservar los sufijos locales independientes. |
| I-04 · Repetición | Para avisos de la misma tarea y el mismo punto acumulado, combinar evidencia es conmutativo, asociativo e idempotente. Omitir una categoría no borra otra probada. Un conflicto entre últimos incrementos impide elegir uno por orden de llegada. Solo se permutan avisos equivalentes en posición causal. |
| I-05 · Factibilidad | Todo incremento local debe caber en el extremo absoluto y también en la diferencia cuando sea conocida. Comprobar componentes, categorías y complementos. Exigir `0 ≤ R+W ≤ I` y `0 ≤ Q ≤ O` tanto en importes como en diferencias demostradas. Una categoría inicial desconocida impide calcular su diferencia, pero nunca permite 3 lecturas locales dentro de 2 acumuladas. Un conflicto entre incrementos conserva las restricciones de ambos. |
| I-06 · Cierre y cobertura | Congelar el resultado de la tarea objetivo antes de reiniciar el estado de lectura. Una cola vacía no cambia importe, caché ni cobertura. Distinguir cero medido, cantidad parcial y desconocido. `last_token_usage` describe una parte. Solo enriquece el importe entero si se demuestra que coincide con él. |
| I-07 · Reproducción | Con evidencia y alcance idénticos, conservar por intento y agregado importes, categorías, diagnóstico y cobertura. Una lectura adicional solo justifica diferencias trazables. Repetir una ingestión o un trabajo no duplica hechos. Conservar originales y permitir restaurar la consulta solo desde SQLite. |

## Límites de arquitectura

- La autoridad reside en `engine.sqlite3` y artefactos protegidos. La capa de aplicación autentica y acota prefijos. Mantener lector por descriptor, límites de tiempo, tamaño, registros y profundidad, propiedad, permisos y rechazo de enlaces. Conservar diagnósticos acotados sin identificadores privados, conversaciones, rutas, credenciales ni texto de errores. Ni la consulta normal ni el recálculo sin `--include-codex-rollouts` abren sesiones.
- El dominio recibe números, identidades opacas, alcance y pruebas de continuidad. Ningún acceso a archivos, red, reloj, SQLite o proveedor. Conservar los formatos v1 de `scheduler-codex-usage-boundary` y `scheduler-codex-usage-stopped`. Leer registros antiguos sin `local_increment`. Mantener validación y serialización vigentes, omitir el campo sin valor y no inferir cero de ausencia o nulo. Sin conversiones permisivas ni campos persistentes nuevos.
- Mantener la semántica de `codex-delta-v1`, `history-recalculate-v1` y recibos existentes. `history-recalculate-codex-rollouts-v1` corresponde al trabajo de 31.5 aún sin desplegar. Comprobar compatibilidad de huellas y replay antes de reutilizar un resultado. Si se necesita reinterpretar un recibo, migrar o cambiar una versión pública, parar esa parte para decidirlo explícitamente.
- Conservar el protocolo de 31.3 y 31.4. En pruebas, verificar selección y digest esperado antes de activar una revisión completa. Ante interrupción conservar trabajo, reservas y versión anterior hasta reconciliar. Reanudar el mismo trabajo y corte. Ante evidencia alterada, registrar conflicto sin activar y exigir nueva vista previa. Abortar sin exponer parciales. Tras resolución, finalizar y liberar según el protocolo existente. La reversión preserva originales y escrituras posteriores.

## Plan de implementación

### 1. Fijar los resultados antes de cambiar el algoritmo · I-01 a I-07

Añadir primero las pruebas de la matriz. Registrar el fallo inicial de cada familia abierta contra la referencia de Astra y la protección positiva de F-28. Si no se reproduce, comprobar alcance, cronología, fixture y base antes de editar producción. Separar en el informe un cambio real del defecto y una prueba incapaz de observarlo.

### 2. Compartir la decisión de atribución · I-01 a I-06

Propuesta dentro de `src/ai_dev_loop/scheduler/`. Extraer una función pura en `domain/codex_attribution.py` o en `domain/codex_usage.py`. Reutilizar `difference`, `merge_snapshot`, `reconcile_complete_turn_amount` y `attribute` donde cumplan el contrato. Los dos lectores conservan sus responsabilidades de autenticación y corte.

| Estado mínimo por cadena | Cuándo cambia | Para qué sirve |
|---|---|---|
| Mínimo ya demostrado por componente | Al admitir aportes disjuntos o un límite comparable más fuerte. No sumar otra vez un acumulado que ya incluye los aportes | Rechazar tramos solapados incluso después de varios intentos vacíos |
| Último cierre reutilizable y continuidad | Al cerrar una tarea autenticada con extremo compatible. Una discontinuidad suspende la resta hasta el siguiente cierre válido | Calcular el siguiente delta sin cargarle el hueco |
| Evidencia del punto actual | Al recibir otro aviso del mismo punto. Retener el extremo enriquecido, el último incremento compatible o el conflicto y las restricciones de todos los candidatos | Resolver una sola vez, independientemente del orden |
| Resultado cerrado del objetivo | Al terminar su tarea, antes de limpiar el lector | Preservar cantidad, categorías, cobertura, motivo y cierre aunque haya más tareas |

```text
para cada intento de la cadena autenticada en orden causal
    agrupar avisos del mismo punto de la tarea sin cruzar otros avances ni cierres
    combinar campos compatibles y conservar restricciones incluso si hay conflicto
    validar cada punto contra el extremo absoluto y el tramo comparable
    elegir tramos locales no solapados y reconciliarlos con stdout según su alcance
    emitir una sola contribución con cobertura, diagnóstico y posible cierre
    actualizar el mínimo demostrado y la continuidad por separado
```

- En `application/codex_rollout.py`, compartir la reducción de avisos entre `_interval` y `_parse_recovered_tasks`. Revalidar también al enriquecer el extremo desde stdout. Si dos últimos importes difieren, descartar su uso como importe único. Si alguna restricción hace imposible el extremo, impedir además su uso como base. Conservar el turno completo demostrado por otra fuente cuando sea compatible con la parte local. Tratar aparte el aviso de cuota heredado sin avance. Congelar el objetivo y continuar las verificaciones de integridad del lector.
- En `application/codex_rollout_recovery.py`, pasar el estado a lo largo de `_recover_chain` y `_apply_match` incluso cuando falte medición. Sustituir la dependencia exclusiva del predecesor inmediato y las consultas repetidas a `_session_cumulative_through` por el estado acumulado. Tras retroceder de 170 a 150, el salto hasta 180 sigue cruzando el límite. El tramo posterior 180→190 sí se puede demostrar por separado. Ante una discontinuidad no rebajar el mínimo ya probado por un intento intermedio vacío.
- Usar la misma decisión en `application/codex_usage.py::materialize`, la propagación `infrastructure/codex_usage.py::_propagate` y `application/usage_recalculate.py` (`_apply_codex_rollout_recovery`, `_apply_codex_session_deltas`). Comprobar los llamadores antes de cambiarlos. Eliminar las ramas sustituidas. Evitar una segunda corrección al final, los recorridos de todos los prefijos por intento y el almacenamiento ilimitado de avisos. Probar el coste con contadores de visitas sobre entradas sintéticas, sin umbrales de reloj.

### 3. Probar el recorrido completo · I-01 a I-07

Pasar por lanzamiento simulado, captura, ingesta, vista previa normal y explícita, activación sintética y consulta de SQLite. Comparar cada intento antes del total. Comprobar también `scheduler usage`, linaje y los datos compartidos con Dashboard. Verificar replay y restauración sin sesiones. Mantener documentados los límites de la recuperación de 31.5. Recoger resultados nuevos por separado de los [hallazgos anteriores](../findings/phase-31-5-findings.md).

## Criterios de prueba

Crear `tests/unit/scheduler/test_phase31_5_attribution_invariants.py` y `tests/integration/test_phase31_5_attribution_invariants.py`. Usar `pytest.mark.parametrize`, IDs estables de familia y variante, `itertools.permutations` y productos finitos. Usar valores esperados calculados a mano. Evitar importar el evaluador para construir el resultado esperado. Los parámetros representan datos de entrada, nunca un estado de atribución ya resuelto.

### Matriz de aceptación

`n[r]` representa `n` tokens de entrada, 0 de salida y `r` lecturas de caché. Sin corchetes, la caché es desconocida. `x/y` es acumulado y último incremento del mismo aviso. Cada fila especifica un control observable además del total.

| Familia e invariantes | Datos y ejes de parametrización | Oráculo independiente |
|---|---|---|
| G1 · F-03 · I-01/02/03/07 | `k ∈ {0,1,2,5}` intentos extra sin medición entre el fallo acreditado y el disputado. stdout sesión `[100,170,?×k,?,210]` o turno `[100,70,?×k,?,30]`. Disputado `150/10 → 180/10`. Actual e histórico | `[100,70,?×k,?,30]`, total 200. El disputado sigue desconocido por discontinuidad. El 180 sirve al sucesor. Quedan 10 sin atribuir |
| G2 · F-03 · I-02/03 | Mismo prefijo 170 y stdout acumulado. Cierre tras `150→160` o tarea ajena 130 seguida de 150, frente a `150→180→190` con últimos de 10. Sucesor acumulado 210 | Cierres inferiores, fallo y sucesor desconocidos, total 170. Con sufijo, fallo parcial 10 y sucesor 20, total 200 |
| G3 · I-01/02/06 | Cadena continua `100→140→210`, reingesta, dos turnos independientes de 10, mismo evento repetido, cero explícito frente a ausencia sin otras pruebas | `[100,40,70]`, total 210 aun al repetir. Dos turnos dan 20 y una repetición da 10. Cero medido conserva procedencia. Ausencia sigue desconocida |
| P1 · F-07 · I-04/05/07 | Base 100 sin caché, hueco, `A=180/10[3]`, `B=180/50`, `C=180[2]/10`, sucesor 210. Las seis permutaciones y variantes con duplicado. Sin otra prueba del sucesor | `codex_rollout_attribution_gap`, solo la tarea previa admitida al congelar. Recálculo `[100,?,?,?]`, total 100 en los seis órdenes. Nunca derivar 30 de un extremo imposible |
| P2 · F-07 · I-04/05 | Base `100[20]`. A y B como en P1, `C=180[r]/50` para `r ∈ {22,23}`. Seis órdenes. Repetir con categorías de lectura y escritura separadas, razonamiento y complementos | 22 permite solo 2 y se rechaza, total 100. Con 23 el extremo es válido, los últimos 10 y 50 siguen en conflicto. Sin hueco y con extremos completos en vivo, `100+80+30=210`. Con recuperación parcial del fixture existente, `100+?+30=130` |
| P3 · I-04/05/06 | Dos avisos `110[8]/10[3]` y `110[8]/10` en ambos órdenes desde 100. Cambiar 110 a 140. Control adverso con extremo 110 y caché 2 aportada por stdout frente a 3 locales | Para 110, `10[3]`. Para 140, 40 sin asignar 3 al tramo entero. En ambos, linaje 210. En el adverso nunca aceptar 3 contra 2 |
| T1 · F-04 · I-04/06/07 | Objetivo `100/100[3]` y `100/100`, stdout 100, ambos órdenes, con una o dos copias del aviso sin desglose y `0,1,3` tareas vacías posteriores dentro del corte | Fila inicial `100[3]` en vivo, vista previa con la misma prueba y SQLite. Ninguna tarea vacía aporta tokens. Si ninguno de los dos avisos trae caché, conservar 100 con caché desconocida |
| T2 · F-04 · I-02/06 | `100/10` inicial y `140/10` en fallo, duplicar ninguno, uno u otro. Sucesor 210. Combinar aviso heredado y cero medido en ambos órdenes | `[100,40,70]`. Nunca reducir 100 o 40 a 10. En el caso de avance cero conservar el cero medido sin cargar el aviso heredado |
| S1 · F-28 · I-01/02/03/07 | 100, tarea ajena 130, fallo `140/10 → 150/10`, stdout ausente o acumulado 150, sucesor 210. Actual e histórico | `[100,20,60]`, 20 parciales y total 180. Los 30 ajenos quedan fuera aun si stdout coincide |
| S2 · I-01/07 | Cambiar identidad, rol, modelo o prefijo. Repetir con fuente válida, append posterior al corte, replay, interrupción y restauración | No mezclar cadenas. Conflicto ante alteración de dependencia requerida. El append ajeno no cambia la propuesta congelada. Mismos importes tras replay y restauración. Sin acceso adicional sin opción explícita |

### Cómo ejercitar las rutas reales

- **Unitarias.** Cubrir todos los ejes de cada fila aplicable sin cruzar familias enteras. Para P1 añadir repeticiones de A, B y C, distintas particiones de la combinación y enriquecimiento tardío. Comparar decisión, diagnóstico y cierre. En P2 conservar `test_f07_joint_cache_constraints` y `test_f07_enriched_endpoint_rechecks_conflicting_increments`. Probar además `I=10, R=6, W=4/5` y `O=4, Q=4/5`, válidos con 4 e imposibles con 5. Repetir con `I=10, O=5 → I=9, O=7`. Un retroceso de entrada no se compensa con más salida aunque suba el total. Para G1 verificar cada prefijo. Para I-04 comprobar que cambiar el orden de dos tareas distintas queda fuera de la equivalencia.
- **Integración.** Reutilizar en `tests/integration/test_phase31_5_codex_recovery.py` los auxiliares `_run_local_steps`, `_drive_forced_successors`, `_simulate_pre_31_2`, `_preview_rollouts`, `_publish_rollouts` y `_lineage_total`. Extender solo la generación de eventos sintéticos donde falten secuencias largas o colas vacías. Usar también `test_phase31_3_preview.py::_preview`. Pasar G1 con k=0 y 1 en ambos alcances y épocas, P1 en los seis órdenes, T1 en ambos órdenes sin cola y con cola, más los controles positivos y negativos de cada familia. En G1 con k=1 reproducir `NO_TARGET` y `NO_SUCCESSOR_COUNTERS` con totales del simulador `[100,120,145,180,210]` y pasos explícitos en la posición 3. Para T1 partir de `EMPTY_TASK`. Cubrir al menos un hueco y una repetición en reviewer además de implementer. No sustituir el código que decide el resultado por un mock.
- **Regresiones.** Mantener los trece casos de auditoría y los doce contrastes como referencia externa reproducible. Incorporar sus observaciones a pruebas permanentes, incluidas aserciones directas para ABC y ACB, que el contraste de integración solo imprime. Exigir igualdad exacta de 200 en G1. El límite ≤210 por sí solo admite pérdida de consumo. Mantener casos de permisos, ausencia de prefijo, truncamiento de stdout frente a solo stderr, éxito, fallo, cuota, cancelación, reintento, Cursor, CLI, digest, carrera y restauración. Verificar que los saltos de pruebas parametrizadas previas no dejen combinaciones obligatorias sin cubrir.

## Validación

**Instrucciones para una implementación posterior.** Solo en checkout aislado, con repositorios, HOME, XDG, CODEX_HOME y SQLite desechables, reloj controlado, herramientas y agentes falsos, sin credenciales ni red de proveedores. Desde la raíz con entorno de desarrollo aprovisionado. Ejecutar primero las familias afectadas. Al cerrar, cubrir esta selección y las obligaciones originales de R-01 a R-05.

```bash
export TMPDIR=/tmp TMP=/tmp TEMP=/tmp
uv run --extra dev python -m pytest -q -rs tests/unit/scheduler/test_phase31_5_attribution_invariants.py tests/integration/test_phase31_5_attribution_invariants.py
uv run --extra dev python -m pytest -q -rs tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/integration/test_phase31_5_codex_recovery.py
uv run --extra dev python -m pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_3_history.py
uv run --extra dev python -m pytest -q tests/integration/test_phase31_1_usage.py -k 'failure_gap or stderr_only'
uv run --extra dev python -m pytest -q tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or sdk_replay'
uv run --extra dev python -m pytest -q tests/integration/test_phase31_3_preview.py -k 'h01 or h02 or h03 or h04 or rollout or boundary or prefix or identity or fingerprint or sdk_replay'
uv run --extra dev python -m pytest -q tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py
uv run --extra dev ruff check .
uv run --extra dev ruff format --check .
uv run --extra dev mypy src
uv run --extra dev python -m build --outdir "$(mktemp -d)"
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Para el contraste independiente se adjuntan estos dos archivos sin modificar. El entorno futuro debe proporcionar las copias verificadas bajo `tests/integration/build/phase31-5/` en la copia desechable. No están versionadas. No buscar fuentes en directorios privados. Comprobar las huellas SHA-256 antes de usarlos.

```text
7da40259a5f4ae610473b59ae396b4a444aa29c88d97308d5d2bd5a663cd5191  test_audit_probe.py
e1f916340614bdcccfd0db70a85c6e7c253b2dc203b75f53f6ede4559914c072  test_contrast.py
```

```bash
(
  set -eu
  root="$(mktemp -d)"
  export AUDIT_ROOT="$root" CHECKROOT="$root" HOME="$root/home" CODEX_HOME="$root/codex"
  export XDG_STATE_HOME="$root/state" XDG_CONFIG_HOME="$root/config" XDG_DATA_HOME="$root/data" XDG_CACHE_HOME="$root/cache"
  mkdir -p "$HOME" "$CODEX_HOME" "$XDG_STATE_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME"
  export PYTHONPATH="$PWD/src:$PWD"
  .venv/bin/python -m pytest -q -s --basetemp="$root/pytest" tests/integration/build/phase31-5/test_audit_probe.py tests/integration/build/phase31-5/test_contrast.py
)
```

Registrar en `archive/implementation-history/findings/phase-31-5-attribution-invariants-findings.md` cada ID, caso, ruta, valor esperado y observado antes y después, comandos, resultados, fallos, omisiones y pendientes. Si falta una referencia externa, declarar ese contraste pendiente y continuar las pruebas permanentes. Tras corrección repetir fallos y regresiones afectadas. La suite global corresponde a integración antes de instalar. El número de pruebas verdes por sí solo no acredita los contratos.

## Riesgos y recuperación

- El principal riesgo de una regla conservadora es borrar importes válidos. G2, G3, P2, P3 y S1 exigen conservarlos. El riesgo opuesto es reutilizar un cierre incompatible. G1 y P1 deben fallar si se elimina la protección correspondiente.
- En revisión, asociar cada objeción a I-01…07 o R-01…05, con entrada mínima, alcance, recorrido, esperado, observado e impacto. Incorporar una variante de la misma causa a la familia existente. Un defecto reproducible o un riesgo concreto de integridad sigue bloqueando. Separar mejoras ajenas al contrato. No reabrir por preferencias de estructura ni cerrar por agotamiento de iteraciones.
- Conservar el punto de comparación y los originales. Si una parte queda incompleta, describir el contraejemplo y el último resultado seguro. No extender, reintentar, instalar ni publicar automáticamente. Cualquier ensayo con el histórico real y su posterior publicación requieren decisiones independientes del operador.

## OpenQuestions

None.

## Prompt de entrega

Copia literal del archivo `prompt_phase-31-5-attribution-invariants.txt`, que Git ignora por convención. El texto solo es aplicable después de autorizar la ejecución.

```text
Implementa exclusivamente archive/implementation-history/plans/phase-31-5-attribution-invariants.md. Sigue AGENTS.md, las diez reglas .cursor/rules/ai-dev-loop-*.mdc y las skills create-cursor-plan, ai-dev-loop-docs-acceptance-governance y review-staged-ai-dev-loop-execution en sus respectivos roles. Respeta los documentos, límites y contratos R-01 a R-05 citados. Verifica una vez los prerrequisitos de cada paso. Si falta alguno o surge una OpenQuestion, documenta la evidencia y detén el paso dependiente sin improvisar.

Primero reproduce F-03, F-07 y F-04 con los oráculos parametrizados y blinda F-28. Unifica la decisión de dominio para captura y recuperación. Separa la cantidad demostrada, el límite ya contabilizado y el cierre reutilizable. Conserva restricciones aunque haya avisos incompatibles y congela cada tarea cerrada. Evita parches por combinación. Mantén identidad, privacidad, compatibilidad y replay.

Usa solo fixtures, proveedores simulados y SQLite temporal. Sin datos reales, publicación operativa, instalación, otro run, staging manual ni commits. Ejecuta la validación focalizada y entrega evidencia por I-01 a I-07 con rutas reales, casos, comandos, resultados, omisiones y bloqueos. En revisión, vincula cada objeción a una regla y una reproducción o a un riesgo concreto de integridad. No declares cubierto un contrato pendiente.
```
