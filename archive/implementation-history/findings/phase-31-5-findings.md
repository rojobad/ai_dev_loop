# 31.5 · Recuperar intervalos de Codex

28/12/2026 · Base `c450fde` en `codex/phase-31-5-grok`.
[Plan de la fase](../plans/phase-31-5-codex-recovery.md) y
[contrato común](../plans/phase-31-token-accounting.md).

## Prerrequisitos y autoridad

Se comprobó el esquema 24, la base aceptada de
[31.1](phase-31-1-findings.md), [31.2](phase-31-2-findings.md),
[31.3](phase-31-3-findings.md) y [31.4](phase-31-4-findings.md), y
que `d31674d` es ancestro de `HEAD`. El operador aprobó las
decisiones 1–3. OpenQuestions de 31.5 es `None`.

Esta fase implementa captura, recuperación explícita, atribución,
huellas y ensayo sintético. No se accedió al ledger, sesiones,
artefactos ni respaldos reales. No se instaló el driver, no se
ejecutaron proveedores reales y no se publicó el histórico de
producción. El producto no cambia permisos.

## R-01 · Captura y diagnóstico · Implementado

`anchor` guarda `usage_window_start` antes de leer el prefijo. Si el
lector falla, conserva `usage_prefix_error` acotado. Distingue
`codex_rollout_missing`, `codex_rollout_unsafe`,
`codex_rollout_budget`, `codex_rollout_corrupt` y atribución
incompleta. Un resume cerrado con stdout válido, base de respaldo y
cola malformada o incompleta conserva `usage_rollout_base` y añade
`usage_rollout_error=codex_rollout_corrupt`. Una raíz `0700`/`0600`
admite el prefijo. La réplica `0775`/`0664` deja `unsafe` y no hace
chmod. Un diagnóstico no sustituye a la evidencia ni oculta un
stdout ya válido.

Rutas: `src/ai_dev_loop/scheduler/application/codex_rollout.py`,
`src/ai_dev_loop/scheduler/application/codex_usage.py`,
`src/ai_dev_loop/scheduler/application/usage_recalculate.py`,
`src/ai_dev_loop/schemas/scheduler-codex-usage-stopped-v1.json`.

Pruebas: `tests/unit/scheduler/test_phase31_5_codex_recovery.py`
(`test_r01_*`, `test_f11_*`),
`test_r01_live_missing_source_records_diagnostic`,
`test_f11_genuine_bootstrap_malformed_rollout`,
`test_f11_genuine_resume_malformed_rollout`,
`tests/unit/scheduler/test_phase31_2_evidence.py`.

## R-02 · Recuperación explícita · Implementado

`--include-codex-rollouts` abre solo sesiones autenticadas del
ledger. Preview y publicación revalidan prefijos únicamente después
de UUID, clave opaca, rol, evidencia autorizada e identidad SQLite.
Sin esa admisión no hay apertura ni lectura de contenido, tampoco
del UUID de un checkpoint reescrito. Sin la opción no hay accesos
nuevos y el algoritmo sigue `history-recalculate-v1`. La asociación
exige identidad de tarea, modelo, predecesor causal y fronteras de
lanzamiento y cierre. Identidades stdout contradictorias quedan
descalificadas en el matcher y en la reconstrucción seleccionada
con la opción de rollouts. Las dependencias se agrupan por sesión
autenticada: un preview de tres intentos implementadores abre el
árbol un número acotado de veces, con una lectura compartida e
hashes incrementales. Un duplicado de turno se pone en cuarentena
sin detener el parseo de tareas posteriores unívocas.

Rutas: `src/ai_dev_loop/scheduler/application/codex_rollout.py`,
`src/ai_dev_loop/scheduler/application/codex_rollout_recovery.py`,
`src/ai_dev_loop/scheduler/application/usage_recalculate.py`,
`src/ai_dev_loop/scheduler/domain/usage_recalculate.py`,
`src/ai_dev_loop/cli.py`.

Pruebas: `test_r02_*` unitario e integración,
`test_r01_r02_check_without_flag_does_not_open_sessions`,
`test_f01_revalidation_requires_authenticated_identity`,
`test_f02_*`, `test_f13_*`, `test_f14_historical_cut_respects_record_budget`,
`test_f16_late_counter_outside_attempt_window_is_excluded`,
`test_f17_*`, `test_f18_preview_bounds_session_walks`,
`test_f21_*`, `test_f24_*`.

## R-03 · Atribución · Implementado

Sobre un histórico sintético anterior a 31.2, acumulados
100 → fallo → éxito 210 producen aportes 100 + 40 + 70. Un hueco o
una tarea ajena no se carga al éxito posterior: 100, fallo 140,
ajeno 180 y stdout 210 sin `token_count` local no publican 70. Un
fallo no cerrado o abortado con extremos locales 150 y 210 conserva
el parcial 60. El alcance por turno compara aportes de turno y no
mezcla acumulados de sesión 100 y 210. Varias mediciones locales
120/20 y 140/20 recuperan el incremento completo 40 y el linaje
210. Un bootstrap con stdout 100 y tarea cerrada sin contador local
conserva 100 solo si no hay actividad global positiva alrededor.
Un avance global a 130 y un fallo a 140 con `last_token_usage` 4
recuperan 4, no 10, y el sucesor 70. Tras 130, 140 sin último uso y
150 con o sin último 10 recuperan 10, el sucesor 60 y el linaje
170. Un cero medido tras 100 → 100 aparece como recuperado cero.
Cursor no cambia en las regresiones de 31.2–31.4.

Pruebas: `test_r03_recovers_failure_and_successor_increments`,
`test_r03_*`, `test_f03_*`, `test_f07_turn_cache_*`,
`test_f10_recovered_zero_keeps_measured_provenance`,
`test_f19_*`, `test_f21_*`, `test_f22_*`, `test_f23_*`, `test_f24_*`,
`test_r03_final_consecutive_failures_and_cancellation`.

## R-04 · Reproducibilidad · Implementado

La huella incluye modo, versión
`history-recalculate-codex-rollouts-v1`, cortes opacos, tamaño y
digest del prefijo histórico, límites y contadores recuperados. Un
append posterior ajeno no cambia el corte ni el digest aprobado.
Mutar, truncar o sustituir el prefijo requerido, o reescribir un
intervalo sellado dejando intacto el prefijo de lanzamiento, impide
activar hechos nuevos. El digest es estable entre páginas.
`--apply` sin la opción, con otro digest o con el algoritmo
contrario se rechaza. `--resume` de un trabajo
`history-recalculate-v1` interrumpido conserva la propuesta si la
entrada no cambia, marca conflicto si la entrada muta y reproduce
el recibo completado. `--revert` no reabre sesiones. El evaluador
v1 sin la opción no hereda la disputa de identidad stdout propia
de la recuperación con rollouts.

Rutas: `src/ai_dev_loop/scheduler/application/usage_publication.py`,
`src/ai_dev_loop/scheduler/domain/usage_publication.py`,
`src/ai_dev_loop/schemas/scheduler-usage-publication-receipt-v1.json`.

Pruebas: `test_r04_apply_resume_revert_and_prefix_conflict`,
`test_r04_prefix_mutation_blocks_activation`,
`test_r04_append_preserves_digest_and_mode_mismatch`,
`test_r04_activation_mutation_and_writer_competition`,
`test_f15_malformed_receipt_algorithm_is_bounded`,
`test_f20_unflagged_v1_resume_keeps_proposal`,
`test_f20_prechange_v1_job_survives_upgrade`,
`test_f20_unflagged_fail_after_usage_keeps_v1_digests`.

## R-05 · Evidencia y operación · Implementado

Texto y JSON muestran original, probado, recuperado, desconocidos y
motivos. Ayuda, CLI, restauración solo SQLite y lecturas del
Dashboard quedan cubiertas. Tras publicar, el sucesor lee directo
70 y el linaje 210 sin sesiones ni artefactos. Una secuencia
sintética con rollouts publica implementadores 100 y 100, revisores
33 y 33, y total de secuencia 266. La cancelación de un intento
aún sin evidencia deja clasificación `unknown`, aporte nulo y
`codex_session_unverified`. DUX-06/09 no cambian. El ensayo
documenta dos alternativas independientes de check/apply: v1 y
rollouts. Aplicar v1 cambia la selección activa y exige un preview
nuevo antes de usar un digest de rollouts.

Documentación: `docs/referencia/cli.md`,
`docs/operacion/estado-artefactos.md`,
`docs/operacion/respaldo-estadisticas-sqlite.md`,
`docs/operacion/seguridad-privacidad.md`,
`docs/referencia/dashboard.md`.

Pruebas: `test_r05_cli_json_restore_and_dashboard_reads`,
`test_r05_rollout_sequence_accounting`, `test_r04_r05_cli_flag_and_help`,
`test_f25_rehearsal_binds_private_codex_home`,
`test_f25_unflagged_and_rollout_alternatives_are_independent`.

## Correcciones F-01 a F-28

- **F-01 · Cerrado.** Preview y publicación exigen identidad
  autenticada antes de abrir sesiones.
- **F-02 · Corregido.** La corrección anterior descalificaba
  identidades stdout contradictorias, pero `_apply_match` seguía
  usando `task.base` del parser cuando no había una tarea
  predecesora autenticada. Con `FAKE_CODEX_PER_TURN=1`, stdout
  `[100,null,70]`, `LOCAL_COUNTERS [70,140,210]` y un bootstrap
  cuyo `turn_context` usa otro modelo, el fallo y el sucesor usan
  el modelo esperado. El seleccionado publicaba `[100,70,70]` y
  linaje 240; el histórico reclamaba el 70 del fallo. Un
  predecesor rechazado ya no aporta base: `_surrounding_gap`
  trata el intento anterior no asociado como hueco, y
  `_reconcile_proven` exige el mismo modelo antes de ligar un
  turno explícito. El bootstrap 100 y el sucesor 70 se conservan;
  el fallo no publica 70. Preview, publicación y SQLite, con y
  sin IDs explícitos, histórico y seleccionado:
  `test_f02_wrong_model_bootstrap_cannot_authorize_failure_seventy`,
  `test_f02_contradictory_stdout_does_not_implicit_match`,
  `test_f02_selected_ambiguous_successor_does_not_publish_seventy`.
  Exigir el mismo modelo no bastaba: `_reconcile_proven` ligaba
  todavía una tarea cuyo `turn_id` coincidía aunque `_match_task`
  la hubiera rechazado por ventana, y `usage_recalculate`
  fusionaba esos contadores con el stdout independiente. Con
  `FAKE_CODEX_PER_TURN=1`, `EXPLICIT_TURN=1`, stdout
  `[100,null,70]` sin caché, `LOCAL_COUNTERS` con caché 5/20/30 y
  `ROLLOUT_TIMESTAMP=2025-01-01T00:00:00+00:00` anterior a todas
  las ventanas, el bootstrap publicaba caché 5 pese a
  `codex_rollout_unverified`. Si solo el bootstrap quedaba fuera
  de ventana, ese extremo rechazado servía de base de caché
  posterior. La asociación completa se exige ahora también en
  `_reconcile_proven`; una tarea rechazada no entra en `matched`
  ni en la resta siguiente. El stdout 100 se conserva con caché
  desconocida. Preview, publicación y SQLite, histórico y
  seleccionado:
  `test_f02_out_of_window_task_cannot_enrich_stdout_cache`.
- **F-03 · Corregido.** La corrección anterior evitaba el 80
  reclamado tras un predecesor sin contador, pero el retorno
  temprano `stale_counterless` en `_apply_match` descartaba las
  mediciones locales independientes y el extremo cierto siguiente.
  Con acumulados `[100,140,180,210]`, `NO_TARGET=1`,
  `RETRY_PREFIX=1`, `success,fail,fail,success` y stdout
  `[100,null,null,30]`, el segundo fallo tiene 150 y 180 locales.
  El histórico de sesión publicaba solo 100. Ahora un predecesor
  sin base de confianza no autoriza la resta completa; el
  incremento local 30 queda parcial, el sucesor 30 y el linaje
  160. El mismo 30 se conserva con stdout de sesión
  `[100,null,null,210]`. Sin `RETRY_PREFIX`, el 180 cerrado sigue
  siendo la base del 30 final y el linaje es 130. Se conserva el
  40 autenticado y no aparece un 80 no soportado. La corrección
  siguiente reconstruía el predecesor con stdout 90, pero si
  `_compatible_session_baseline` fallaba volvía a la base
  obsoleta del parser. Con `FAKE_CODEX_PER_TURN=1`,
  `EXPLICIT_TURN=1`, `NO_TARGET=1`, acumulados
  `[100,140,180,210]`, stdout `[100,90,null,30]`,
  `success,fail_after_usage,fail,success` y dos sucesores
  forzados, el predecesor reconstruido 190 contradice 180 y el
  segundo fallo publicaba 80 con linaje 300. Un predecesor
  reconstruido incompatible ya no autoriza esa base: el fallo
  queda desconocido con `codex_counter_discontinuity`, el
  sucesor 30 y el linaje 220. Se conservan el 40 compatible
  `[100,40,null,30]`, los incrementos locales independientes y
  el hueco sin prueba local. Preview, publicación y SQLite,
  histórico y seleccionado:
  `test_f03_retry_prefix_keeps_local_thirty`,
  `test_f03_closed_counterless_successor_baseline_publishes_130`,
  `test_f03_counterless_authenticated_forty_advances_next_baseline`,
  `test_f03_unproven_counterless_failure_does_not_claim_eighty`,
  `test_f03_counterless_predecessor_does_not_double_credit_forty`,
  `test_f03_second_counterless_failure_cannot_claim_eighty`,
  `test_f03_unmeasured_foreign_before_counted_bootstrap`,
  `test_f03_counterless_foreign_keeps_local_twenty`,
  `test_f03_unmeasured_foreign_before_counted_bootstrap_excludes_hundred`,
  `test_f03_counterless_foreign_local_twenty_publishes_190`,
  `test_f03_counted_endpoint_is_not_local_increment`,
  `test_f03_counterless_foreign_excludes_unproven_failure`,
  `test_f03_counterless_foreign_before_single_successor_measurement`,
  `test_f03_incompatible_reconstructed_predecessor_does_not_publish_eighty`,
  `test_f03_incompatible_reconstructed_predecessor_does_not_claim_eighty`.
  La corrección del predecesor 190 frente a 180 seguía aceptando
  el último uso contra la base antigua del parser. Con
  `EXPLICIT_TURN=1`, `NO_TARGET=1`,
  `success,fail_after_usage,fail,success`, acumulados
  `[100,140,180,210]`, stdout de turno `[100,40,null,30]` o de
  sesión `[100,140,null,210]`, y `last_token_usage=50` solo en el
  segundo fallo a 180, el parser aceptaba 50 contra la base 100 y
  la recuperación sustituía la base por 140, publicando un 40
  completo contradictorio. `_apply_match` revalida ahora el
  último uso contra el predecesor reconstruido. El 50 disputado
  queda fuera con diagnóstico acotado; el sucesor 30 y el linaje
  170 se conservan en ambos alcances, histórico y seleccionado.
  El 190 frente a 180 sigue excluido:
  `test_f03_reconstructed_baseline_revalidates_last_usage_fifty`,
  `test_f03_incompatible_reconstructed_predecessor_does_not_publish_eighty`.
  Revalidar solo el último `last_local` omitía la primera
  medición cuando una posterior lo sustituía. Con
  `LOCAL_STEPS_BY_COUNTER` 170/último 50 y 180/último 10, la
  base reconstruida 140 no admite el 50 en 170. Las cuatro
  combinaciones de alcance e histórico/seleccionado publicaban
  el 40 completo contradictorio. La primera medición y su
  último uso se contrastan ahora con el predecesor
  reconstruido. El tramo no soportado se excluye; el 10
  independiente 170→180 y el sucesor 30 se conservan, linaje
  180. Con último uso inicial 30, el 40 completo permanece y
  el linaje es 210. Siguen el 50 de medición única y el 190
  frente a 180:
  `test_f03_first_local_last_usage_revalidates_reconstructed_base`.
- **F-04 · Corregido.** Tras un global 130, un fallo con un solo
  acumulado 140 sin último uso y la misma notificación duplicada,
  incluida la marca de tiempo, el camino de turno trataba el
  segundo registro como medición y recuperaba cero parcial. El
  camino de sesión dejaba el aporte desconocido. El parseo de
  recuperación y la captura seleccionada ignoran ahora una
  repetición de los mismos totales sin último uso cuando ya hay
  una medición. Ambos alcances dejan el fallo desconocido, el
  sucesor 70 y el linaje 170. Un cero explícito con último 0
  sigue recuperable. El duplicado se emite durante el intento
  para no reescribir prefijos seleccionados:
  `test_f04_duplicate_notification_is_not_local_zero`,
  `test_f04_explicit_zero_last_usage_remains_recoverable`.
- **F-05 · Cerrado.** `_zero()` solo contiene categorías nativas de
  Codex.
- **F-06 · Cerrado.** El conflicto y el prefijo congelado
  contradictorio se aplican antes de reutilizar la revisión
  seleccionada.
- **F-07 · Corregido.** La corrección anterior reconciliaba
  extremos de sesión con `merge_snapshot`, pero el camino de turno
  ya demostrado seguía comparando solo input/output/total. Un
  bootstrap con stdout de turno input/total 100 y caché 20 frente
  a rollout input/total 100 y caché 10 publicaba caché 20 sin
  conflicto. Si stdout omitía la caché, se descartaba la caché 10
  compatible del rollout. La reconciliación de turno usa ahora
  validación y fusión por categoría, sin mezclar acumulados de
  sesión con aportes de turno. El conflicto excluye; la omisión
  conserva caché 10 en preview, publicación y restauración solo
  SQLite. El atajo `same_totals` de F-04 omitía después esa
  reconciliación: con stdout de turno `[100,null,70]`, caché
  inicial 5, acumulados 140 y 210, y dos mediciones 140 sin
  último uso, la primera omitía la caché y la segunda aportaba
  20. El 40 recuperado perdía la caché 15. Si la primera traía
  caché 10 y la segunda 20, se publicaba la caché 5 disputada.
  El parseo fusiona ahora las categorías opcionales compatibles
  antes de ignorar la repetición, y rechaza el conflicto. Una
  notificación equivalente no cuenta como medición nueva. El
  razonamiento compatible conserva 6 y el cero explícito de
  caché permanece 0. Se conservan el duplicado de F-04 y el
  cero medido:
  `test_f07_turn_cache_conflict_and_compatible_merge`,
  `test_f07_turn_cache_preview_publication_and_restore`,
  `test_f07_duplicate_optional_categories_merge_or_conflict`,
  `test_f07_duplicate_optional_categories_merge_before_skip`,
  `test_f07_duplicate_optional_categories_reject_conflict`.
  La fusión de categorías omitía todavía la repetición de cuota
  que reenviaba el último uso positivo. Desde 100/caché 5, el
  fallo emite 140/último 40 y luego 140/caché 20/último 40. El
  parseo de recuperación y la captura seleccionada conservan
  ahora el extremo fusionado antes de ignorar esa repetición.
  El fallo recupera 40 con caché 15; una tercera notificación
  140/caché 10 sin último uso no asigna caché 5 al fallo ni
  caché 10 al sucesor. La repetición no incrementa el recuento
  de mediciones, no crea un cero falso y no borra un conflicto.
  Se cubren alcance de turno y de sesión, caché, razonamiento y
  cero explícito:
  `test_f07_repeated_quota_keeps_merged_optional_categories`.
  Fusionar el extremo repetido no actualizaba la base local
  derivada. Con `NO_TARGET=1`, el segundo fallo emite 180 sin
  caché y último 10/caché 3, y después 180/caché 23 con el
  mismo último uso. El orden original publicaba 10 parcial con
  caché desconocida; el orden inverso publicaba caché 3. Tras
  enriquecer el primer extremo se recalcula ahora la base
  local, de modo que ambos órdenes conservan 10 parcial y
  caché 3 una sola vez. La repetición no crea una medición
  nueva. Se cubren ambos alcances, histórico y seleccionado,
  razonamiento, cero explícito y duplicados en conflicto:
  `test_f07_duplicate_optional_categories_are_order_independent`.
- **F-08 · Cerrado.** El corte histórico se fija por `completed_at`
  y se revalida en preview, reanudación y activación.
- **F-09 · Cerrado.** Apply, trabajo, versión y recibo exigen el
  mismo algoritmo. El replay v1 histórico sigue siendo válido.
- **F-10 · Cerrado.** Un cero medido tras 100 → 100 aparece como
  recuperado cero.
- **F-11 · Cerrado.** El resume malformado conserva la base y
  `codex_rollout_corrupt`.
- **F-12 · Cerrado.** La secuencia sintética publica 100/100 y
  33/33 y lee total 266.
- **F-13 · Cerrado.** `_task_associates` no muta el diagnóstico del
  candidato rechazado.
- **F-14 · Cerrado.** `_historical_cut` respeta bytes, registros,
  línea y tiempo.
- **F-15 · Cerrado.** Un `algorithm_version` lista u objeto produce
  corrupción o conflicto acotado.
- **F-16 · Cerrado.** Cada contador recuperado queda ligado a
  `[launch, completed]`.
- **F-17 · Corregido.** La corrección anterior seguía invalidando
  toda la sesión cuando fallaba un prefijo de lanzamiento, y la
  revalidación histórica no veía el intervalo sellado si la captura
  no había quedado dentro de la ventana del worker. Cadena anclada
  100, fallo 140, fallo 180 y éxito 210: reescribir solo la tercera
  medición a 185 conserva 100 y 40, rechaza el 45 y el 30
  dependiente, y no publica hechos nuevos. `_session_prefix_conflicts`
  marca solo el intento cuyo prefijo falló; la revalidación agrupa
  lanzamiento, intervalo y prior por sesión autenticada. Caminos
  seleccionado e histórico:
  `test_f17_launch_prefix_conflict_is_per_attempt`,
  `test_f17_rewriting_later_failure_keeps_first_forty`.
- **F-18 · Cerrado.** Las lecturas de prefijo quedan acotadas por
  sesión autenticada.
- **F-19 · Corregido.** La corrección anterior recuperaba el 40
  de una medición única limpia, pero la resta de turno completo
  no exigía un predecesor cerrado y continuo. Con
  `OPEN_FAILURE=1`, acumulados `[100,140,180,210]` y stdout
  `[100,null,null,30]`, el primer fallo queda abierto en 140 y el
  segundo tiene 150 y 180. El turno publicaba 40 completo y
  linaje 210; la sesión conservaba 30 parcial y linaje 200. La
  decisión de base fiable es ahora la misma en ambos alcances:
  un predecesor abierto solo autoriza el incremento local 30
  parcial. El linaje queda 200. Se conservan el 140/último 10 y
  el mixto que recuperan 40. Preview, publicación y SQLite,
  histórico y seleccionado:
  `test_f19_open_predecessor_blocks_whole_turn_forty`,
  `test_f19_single_measurement_last_ten_keeps_forty`,
  `test_f19_single_measurement_keeps_whole_task_forty`,
  `test_f19_mixed_last_usage_keeps_predecessor_forty`,
  `test_f19_mixed_last_usage_publishes_210`,
  `test_f19_turn_amount_keeps_whole_task_increment`,
  `test_f19_multi_measurement_turn_recovers_forty`,
  `test_f19_multi_measurement_without_last_uses_baseline`,
  `test_f19_disputed_turn_rollout_does_not_publish_215`,
  `test_f19_turn_scope_does_not_merge_session_cumulatives`.
  La corrección del predecesor abierto seguía fusionando una
  diferencia parcial del rollout con el stdout completo de
  turno como si cubrieran el mismo intervalo. Con
  `FAKE_CODEX_PER_TURN=1`, `EXPLICIT_TURN=1`, acumulados
  `[100,140,210]`, stdout `[100,null,70]`,
  `success,fail,success`, `NO_TARGET=1` y `RETRY_PREFIX=1`, y
  también con `OPEN_FAILURE=1`, el sucesor solo demuestra 150
  a 210 locales mientras stdout autentica 70. Ambos caminos
  con opción publicaban `codex_rollout_conflict`. Un hueco
  ahora conserva el 70 completo sin sumar el 60 solapado. Una
  diferencia continua 65 frente a stdout 70 sigue en
  conflicto, igual que una prueba parcial mayor que el aporte
  completo. El preview sin opción conserva 70 en el histórico
  y en el seleccionado con `RETRY_PREFIX`; el seleccionado
  abierto deja el original 70 y el tratamiento v1 de
  `codex_scope_changed`. Se cubren stdout ausente y el turno
  limpio:
  `test_f19_partial_rollout_does_not_conflict_complete_turn_stdout`,
  `test_f19_partial_rollout_keeps_complete_turn_stdout`,
  `test_f19_partial_proof_exceeding_complete_stdout_conflicts`,
  `test_f19_turn_stdout_conflicts_with_rollout_difference`.
  Conservar el 70 completo seguía exigiendo que las categorías
  opcionales coincidieran. Con `NO_TARGET=1`, `RETRY_PREFIX=1`,
  stdout de turno 70 y caché 15, prefijo local 150/caché 10 y
  extremo 210/caché 20, el 60 local con caché 10 es un
  subconjunto compatible del 70. El preview con opción
  publicaba `codex_rollout_conflict`.
  `reconcile_complete_turn_amount` conserva ahora el turno
  completo y sus categorías una sola vez cuando el residual
  aritmético es válido. Un intervalo equivalente en conflicto y
  una prueba parcial mayor siguen rechazados. Linaje 170,
  categorías SQLite y el mismo caso de razonamiento, histórico
  y seleccionado:
  `test_f19_partial_cache_subset_keeps_complete_turn_seventy`.
- **F-20 · Corregido.** La corrección anterior aisló la identidad
  stdout, pero la disputa de contadores inválidos y la
  reconstrucción de fronteras en `_apply_codex_session_deltas`
  seguían aplicándose al v1 sin la opción. Un bootstrap
  seleccionado real con `fail_after_usage`, stdout descendente 150
  a 100 y rollout 100 cambiaba ambos digest v1 sobre evidencia
  seleccionada intacta. El camino sin `--include-codex-rollouts`
  conserva el tratamiento de `c450fde`; el trabajo interrumpido
  previo reanuda y reproduce sin cambios. Una mutación real sigue
  en conflicto. El rechazo con opción de F-23 y el fixture
  histórico de identidad de turno se conservan:
  `test_f20_unflagged_fail_after_usage_keeps_v1_digests`,
  `test_f20_unflagged_v1_resume_keeps_proposal`,
  `test_f20_prechange_v1_job_survives_upgrade`.
- **F-21 · Corregido.** La corrección anterior dejaba el sucesor
  70 cuando el bootstrap de sesión no tenía contador, pero
  `_session_cumulative_through` devolvía `None` si cualquier
  intento anterior carecía de extremo completo. Un acumulado de
  sesión posterior autenticado no podía reiniciar la resta. Con
  `_simulate_pre_31_2`, `NO_TARGET=1`, `NO_SUCCESSOR_COUNTERS=1`,
  `success,fail,fail_after_usage,success` y stdout de sesión
  `[100,null,180,210]`, el preview sin opción conservaba el
  sucesor 30 y la recuperación con opción publicaba 100 con
  `codex_counter_discontinuity`. Un hueco antiguo ahora anula el
  acumulado reconstruido; un extremo de sesión completo posterior
  reinicia la resta. Los dos aportes medios quedan desconocidos,
  el sucesor 30 y el linaje 130. La reconstrucción por aportes de
  turno sigue exigiendo continuidad. Preview y publicación,
  histórico y seleccionado sin marca:
  `test_f21_later_session_cumulative_restarts_after_gap`,
  `test_f21_counterless_session_stdout_supersedes_stale_parser_base`,
  `test_f21_counterless_session_predecessor_keeps_successor_seventy`,
  `test_f21_zero_quota_before_counterless_bootstrap_keeps_chain`,
  `test_f21_counterless_bootstrap_stdout_is_next_baseline`,
  `test_f21_clean_counterless_bootstrap_recovers_chain`,
  `test_f21_outside_task_last_usage_marks_trailing_gap`,
  `test_f21_positive_global_activity_blocks_counterless_bootstrap`,
  `test_f21_foreign_before_counterless_bootstrap`,
  `test_f21_trailing_activity_blocks_counterless_bootstrap`.
- **F-22 · Corregido.** La corrección anterior no reescribía un
  cierre contado por actividad global posterior, pero la
  recuperación seguía marcando `complete=False` cuando
  `trailing_gap` aparecía en una tarea ya contada y cerrada. Con
  stdout de sesión `[100,null,210]`, acumulados `[100,140,210]`,
  `GLOBAL_BEFORE_FAILURE=1` y `FAILURE_LOCAL_STEPS` con total 140
  y último 10, el histórico con opción degradaba el 100 inicial
  conocido a parcial, también en el desglose SQLite. Un cierre
  contado conserva ahora su completitud demostrada. El inicial
  queda 100 completo, el fallo 10 parcial, el sucesor 70 y el
  linaje 180 en ambos caminos. Un cierre sin contador sigue
  contaminado por actividad posterior. Preview, publicación y
  SQLite:
  `test_f22_later_global_keeps_initial_complete`,
  `test_f22_trailing_global_keeps_closed_failure_forty`,
  `test_f22_trailing_global_keeps_failure_forty`,
  `test_f22_first_local_baseline_is_not_latest_last`,
  `test_f22_global_gap_keeps_later_local_ten`,
  `test_f22_two_local_increments_keep_fourteen`,
  `test_f22_closed_endpoint_allows_later_subtraction`.
- **F-23 · Corregido.** La corrección anterior no trataba
  `codex_invalid_counters` como diagnóstico descalificante en la
  publicación seleccionada con rollouts. Un bootstrap fallido real
  con `fail_after_usage`, stdout descendente 150 a 100 y rollout
  100 dejaba el preview sin opción en desconocido y la publicación
  con opción en 100. El conjunto rechazado y el disputado incluyen
  ahora `codex_invalid_counters`. El camino seleccionado no degrada
  el esquema ni borra hechos o selecciones comprometidas; el
  importe queda fuera de los totales activos y de la base del
  sucesor. La recuperación ordinaria sin stdout sigue disponible.
  `test_f23_invalid_counters_are_not_recovered`,
  `test_f23_selected_invalid_counters_block_rollout_publication`,
  `test_f23_discontinuity_and_mixed_scope_block_recovery`.
- **F-24 · Corregido.** La corrección anterior ponía en
  cuarentena el turno duplicado y conservaba una tarea posterior
  independiente, pero no invalidaba la base acumulada obsoleta
  cuando los IDs duplicados pertenecían a tareas ajenas
  intercaladas. Conocido 100, ID ajeno duplicado hasta 130 y 135,
  fallo local acumulado 140 sin último uso y sucesor 210 publicaba
  un 10 no soportado y linaje 180. El duplicado ahora invalida
  `current`, marca el tramo ambiguo y no reconstruye la base desde
  el último uso. El fallo queda fuera, el extremo cierto y el 70
  posterior publican 170. Se conserva la diferencia local
  independiente 190 a 210 tras IDs duplicados del fallo del
  scheduler:
  `test_f24_duplicate_foreign_ids_invalidate_stale_baseline`,
  `test_f24_duplicate_foreign_ids_publish_170`,
  `test_f24_duplicate_turn_keeps_later_independent_task`,
  `test_f24_duplicate_turn_keeps_later_independent_twenty`.
- **F-26 · Corregido.** `test_f20_unflagged_v1_resume_keeps_proposal`
  mutaba `next(rglob('stdout.txt'))`, que en la corrida combinada
  podía elegir un artefacto copiado del sucesor que no era
  dependencia autenticada de la propuesta. El resume no
  conflictuaba. La mutación resuelve ahora el stdout de un intento
  implementador concreto desde los metadatos del ledger, comprueba
  que el JSONL de eventos es dependencia de `source_digests` y
  entonces altera ese stdout. Resume sin mutación, replay
  completado y conflicto durable se repitieron en corridas
  aisladas y combinadas.
- **F-25 · Corregido.** La receta de `CODEX_HOME` sintético privado
  se conserva. `docs/operacion/respaldo-estadisticas-sqlite.md`
  presenta ahora el check/apply sin opción y con
  `--include-codex-rollouts` como alternativas explícitas. Aplicar
  v1 primero cambia la selección activa e invalida un digest de
  rollouts obtenido antes; un cambio de selección exige un preview
  nuevo. Cada alternativa se verifica por separado sobre una copia
  sintética:
  `test_f25_rehearsal_binds_private_codex_home`,
  `test_f25_unflagged_and_rollout_alternatives_are_independent`.
- **F-27 · Corregido.** La corrección anterior dejó parciales el
  10 y el 20 locales, pero la excepción `turn_gap` de dominio
  permitía que un extremo acumulado conservado se convirtiera en
  aporte de turno. Con `FAKE_CODEX_PER_TURN=1`, acumulados
  `[100,140,210]`, stdout `[100,null,70]`,
  `GLOBAL_BEFORE_FAILURE=1` sin último uso, y por separado
  `COUNTERLESS_FOREIGN_BEFORE=1`, ambos caminos publicaban 310:
  el 140 de sesión se atribuía como turno parcial. Un extremo
  almacenado ya no autoriza un aporte. El cierre conserva el
  acumulado solo como frontera; el turno queda sin extremo. El
  inicial es 100, el fallo desconocido, el sucesor 70 y el
  linaje 170. El 10 y el 20 locales siguen parciales con
  diagnóstico acotado. Preview, publicación y lectura solo
  SQLite, histórico y seleccionado:
  `test_f27_stored_cumulative_is_not_a_turn_contribution`,
  `test_f03_counterless_foreign_local_twenty_publishes_190`,
  `test_f27_counterless_foreign_local_twenty_stays_partial`,
  `test_f27_global_gap_local_ten_stays_partial`,
  `test_f27_complete_clean_turn_stays_known`.
- **F-28 · Corregido.** Tras un predecesor sin contador, la
  atribución de sesión exigía `first_local` y descartaba el
  último incremento local de una medición única. Con
  `EXPLICIT_TURN=1`, `NO_TARGET=1`, `LAST_USAGE=10`, acumulados
  `[100,140,180,210]`, `success,fail,fail,success` y stdout de
  sesión `[100,null,null,210]`, el segundo fallo tiene un solo
  180 con último 10. Histórico y seleccionado publicaban linaje
  130, mientras la cadena de turno `[100,null,null,30]`
  publicaba 10 parcial y linaje 140. Un cierre tras hueco con
  base local 170 y extremo 180 aporta ahora el 10 parcial; el
  30 final se conserva en ambos alcances y el linaje es 140.
  Sin último uso y sin otra medición local independiente, el
  aporte sigue desconocido y el linaje 130. Un extremo
  acumulado conservado o una notificación de cuota repetida no
  reciben esa autoridad. Preview, publicación y SQLite:
  `test_f28_session_keeps_local_last_after_counterless_predecessor`,
  `test_f28_session_last_increment_after_counterless_predecessor`.
  Conservar el último 10 de una medición única seguía
  sustituyendo una base local demostrada por `first_local`.
  Con `EXPLICIT_TURN=1`, `NO_TARGET=1`,
  `success,fail,fail,success`, acumulados `[100,140,180,210]` y
  dos mediciones 170/último 10 y 180/último 10 en el segundo
  fallo, la primera prueba una base local 160. La publicación
  de sesión usaba `first_local=170` y publicaba 10 parcial con
  linaje 140. Ambos alcances conservan ahora el 20 parcial y el
  sucesor 30, linaje 150. Una sola medición 180/último 10 en un
  segundo fallo abierto conserva el 10 parcial; el extremo
  abierto no autoriza la resta completa del sucesor de sesión.
  Sin prueba local y con cuota repetida, el aporte sigue
  excluido:
  `test_f28_two_local_measurements_keep_partial_twenty`,
  `test_f28_open_second_failure_keeps_partial_ten`.
  Conservar la base local exigía todavía un cierre. Con
  `OPEN_SECOND=1` y las dos mediciones 170/último 10 y
  180/último 10, la sesión retenía solo 10. El uso local
  demostrado se conserva ahora aunque la tarea siga abierta;
  ambos alcances publican 20 parcial. El extremo abierto no
  autoriza la resta completa del sucesor de sesión. Con
  `FOREIGN_MODEL=1`, tarea ajena a 130 y fallo 140/último 10
  luego 150/último 10, la sesión publicaba 10 parcial y linaje
  170, mientras el turno publicaba 20 y linaje 180. Un fallo
  sin stdout conserva ahora ambos incrementos locales
  autenticados, excluye el consumo ajeno y deja el sucesor 60,
  linaje 180. Un sucesor ya probado sigue usando el tramo
  interno tras la tarea ajena. Sin prueba local y con ajeno
  sin contador, el aporte sigue excluido:
  `test_f28_open_two_measurements_keep_partial_twenty`,
  `test_f28_foreign_model_keeps_both_local_increments`.

## Validación

```bash
export TMPDIR=/tmp TMP=/tmp TEMP=/tmp
uv run --extra dev python -m pytest -q tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/integration/test_phase31_5_codex_recovery.py
# 337 passed, 8 skipped
uv run --extra dev python -m pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_3_history.py
# 90 passed
uv run --extra dev python -m pytest -q tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap'
# 89 passed, 327 deselected
uv run --extra dev python -m pytest -q tests/integration/test_phase31_3_preview.py -k 'h01 or h02 or h03 or h04 or rollout or boundary or prefix or identity or fingerprint'
# 31 passed, 249 deselected
uv run --extra dev python -m pytest -q tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py
# 55 passed
uv run --extra dev ruff check .
# All checks passed
uv run --extra dev ruff format --check .
# 468 files already formatted
uv run --extra dev mypy src
# Success: no issues found in 241 source files
uv run --extra dev python -m build --outdir "$(mktemp -d)"
# Successfully built ai_dev_loop-0.1.0.tar.gz and ai_dev_loop-0.1.0-py3-none-any.whl
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
# Documentation built
```

La suite global queda para integración. No se ejecutaron modelos
reales, el ledger del operador, instalaciones ni cambios de
timer/permisos.

## Límites y pendientes

El ensayo real, la corrección de permisos en la Beelink y la
aprobación de una propuesta concreta quedan para el operador
después de la integración. Un hueco sin asociación inequívoca sigue
desconocido; la falta de prueba no equivale a cero. Las consultas
públicas siguen siendo solo SQLite. La cancelación observada ocurre
antes de autenticar la sesión del intento, por lo que ese aporte
permanece desconocido. Un histórico sin prefijos sellados no puede
demostrar por hash que una medición posterior al lanzamiento fue
reescrita; en ese caso la recuperación usa la evidencia viva
admitida y las fronteras de tarea. Reescribir un prefijo
seleccionado después de la captura sigue en conflicto; el
duplicado de F-04 se emite durante el intento para conservar esa
evidencia.
