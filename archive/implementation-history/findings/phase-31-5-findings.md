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

## Corrección acotada sobre b764746 · 28/12/2026

Se ejecutó el anexo de `prompt_phase-31-5-astra-plan.txt` sin editarlo.
SHA-256 de `tests/integration/build/phase31-5/test_audit_probe.py`
`7da40259a5f4ae610473b59ae396b4a444aa29c88d97308d5d2bd5a663cd5191`.
En el checkpoint fallaron 8 casos y pasaron 5 controles. Tras la
corrección pasaron los 13 sin omisiones. Los importes son de SQLite
temporal con datos sintéticos. Un aporte desconocido sigue sin cifra.

| ID | Caso del anexo | En b764746 | Resultado corregido |
| --- | --- | --- | --- |
| F-03 | `f03-hist` | 230 | 200, tramo en disputa desconocido y sucesor 30 |
| F-03 | `f03-selected` | 230 | 200, tramo en disputa desconocido y sucesor 30 |
| F-03 | `f03-session-hist` | Control | 200, tramo en disputa desconocido y sucesor 30 |
| F-04 | `f04-single` | Control | 100 + 40 + 70 = 210 |
| F-04 | `f04-duplicate-init` | Inicial 10 | 100 + 40 + 70 = 210 |
| F-04 | `f04-duplicate-failed` | Fallo 10 | 100 + 40 + 70 = 210 |
| F-07 | `f07-low-high-hist` | Acreditaba 50 | Desconocido, sucesor 30 y linaje 130 |
| F-07 | `f07-high-low-hist` | Acreditaba 10 | Desconocido, sucesor 30 y linaje 130 |
| F-07 | `f07-cache-rich-hist` | Perdía la caché | 10 parciales con 3 de caché y linaje 140 |
| F-07 | `f07-cache-poor-hist` | Control | 10 parciales con 3 de caché y linaje 140 |
| F-28 | `f28-absent-hist` | Control | 100 + 20 parciales + 60 = 180 |
| F-28 | `f28-stdout-hist` | 170 | 100 + 20 parciales + 60 = 180 |
| F-28 | `f28-stdout-selected` | Control | 100 + 20 parciales + 60 = 180 |

### Evidencia por ruta

Las rutas de producción parten de `src/ai_dev_loop/scheduler/application/`.
Las regresiones de integración están en
`tests/integration/test_phase31_5_codex_recovery.py` y usan las
fixtures del proyecto sin depender de `AUDIT_ROOT`.

- **F-03 (R-03).** En `codex_rollout_recovery.py`, `_apply_match`
  comprueba el primer contador contra la base reconstruida antes de
  usarlo para iniciar una resta. Pasar de 170 a 150 impide acreditar
  150→180 y conserva el cierre a 180. Si la primera medición es válida
  y solo falla su último incremento, sigue disponible el tramo posterior
  independiente. `test_f03_local_rollback_cannot_overlap_predecessor`
  cruza sesión y turno con histórico y selección vigente. Los controles
  de 170 con último 50 o 30 comprueban los aportes de 10 o 40.
- **F-04 (R-01/R-03).** En `codex_rollout.py`, `_interval` conserva
  el inicio verificado al repetir un extremo. Solo una base derivada
  tras un hueco global depende del último incremento.
  `test_f04_repeated_last_preserves_task_base` contrasta la ingesta
  en SQLite con la vista ordinaria y el recálculo opcional.
- **F-07 (R-03/R-05).** En `codex_rollout.py`, `_LocalCounter`
  concilia el último incremento de cada extremo en captura y en
  `_parse_recovered_tasks`. Un duplicado posterior no resuelve un
  conflicto. `test_f07_last_usage_is_order_independent` comprueba
  ambos órdenes en la propuesta y en SQLite. Las unitarias de
  `tests/unit/scheduler/test_phase31_5_codex_recovery.py` comprueban
  también un tercer aviso, el tramo posterior, la validación contra
  el mismo intervalo y la captura tras un hueco global.
- **F-28 (R-03/R-05).** `usage_recalculate.py` transmite el estado
  de fallo del intento a `_apply_match`. Tras una tarea ajena, un
  acumulado coincidente del fallo confirma el extremo y se conserva
  la base derivada del primer incremento local. Se mantiene la regla
  del sucesor ya probado. `test_f28_foreign_model_keeps_both_local_increments`
  comprueba la cobertura parcial y el sucesor con y sin stdout.

### Validación de la corrección

Se usó la preparación aislada del anexo en cada ejecución con
`.venv`, HOME, CODEX_HOME, XDG, repositorios, artefactos y bases
temporales, y proveedores simulados. Para integración se recogieron
los IDs con `-m pytest -q -p no:cacheprovider --collect-only` y
los filtros indicados. Se distribuyeron por índice en grupos
disjuntos con raíces privadas independientes y caché Python temporal.
Los comandos equivalentes en un solo grupo son los siguientes.

```bash
probe=tests/integration/build/phase31-5/test_audit_probe.py
sha256sum "$probe"
check=(.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --basetemp="$AUDIT_ROOT/pytest")
"${check[@]}" "$probe"    # b764746
"${check[@]}" "$probe" -s
"${check[@]}" tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/unit/scheduler/test_phase31_2_evidence.py
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'local_rollback or repeated_last_preserves or last_usage_is_order_independent or f28_foreign_model'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f03 or f04 or f07 or f28 or f22 or f10_recovered_zero or f19 or f27 or reviewer_quota or r03_recovers or f24 or f21_counterless'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f07_last_usage_is_order_independent'
"${check[@]}" tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or bootstrap_zero_quota or disagreement'
"${check[@]}" tests/integration/test_phase31_2_failures.py -k '(endpoints and dup_) or (retry_gap and repeat)'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy src
```

- El arnés pasó 13/13 en las dos ejecuciones posteriores al parche,
  incluida la última tras reforzar la validación del incremento repetido.
  Se verificó de nuevo el SHA-256.
- Pasaron 153 unitarias. En integración de 31.5 pasaron las 17
  variantes iniciales de los cuatro casos y después 208 de 216 en la
  selección amplia. Las 8 omisiones preexistentes son combinaciones
  de `conflict_third` con razonamiento o cero en
  `test_f07_repeated_quota_keeps_merged_optional_categories`, que
  comprueba ese conflicto con caché. Al extender F-07 a la selección
  vigente pasaron sus 8 variantes, 4 de ellas adicionales.
- En integración de 31.2 pasaron 102 pruebas. Se repitieron las 10
  afectadas por la validación de duplicados y pasaron todas.
- Ruff sin incidencias, 468 archivos con formato correcto y mypy sin
  errores en 241 archivos. La suite global queda para integración.

No quedan OpenQuestions para estos cuatro defectos. Una lectura que
retrocede o un incremento contradictorio sin prueba independiente
mantienen una parte del consumo desconocida. Se conservaron los
límites del lector y la evidencia original. No se usaron datos ni
proveedores reales y no se realizaron operaciones de producción.

## Segunda corrección acotada · F-03, F-04 y F-07

Se reprodujeron los tres hallazgos sobre la primera corrección de
`b764746`. Antes de modificar producción, fallaron 21 de 26 variantes
nuevas y pasaron 5 controles. Todas usan `_run_local_steps` en
`tests/integration/test_phase31_5_codex_recovery.py`, con lanzamiento,
sucesores, vista previa y lectura de SQLite sintética. Las rutas de
producción siguientes parten de `src/ai_dev_loop/scheduler/`.

### F-03 · Retroceso y atribución final

`application/codex_rollout_recovery.py::_apply_match` ya detectaba el
retroceso, pero `_preserve_closed_endpoint` conservaba la base antigua
100 y varias mediciones como intervalo. En
`application/usage_recalculate.py::_apply_codex_session_deltas`, el
stdout coincidente y esas mediciones permitían borrar el diagnóstico
antes de atribuir sin predecesor. Así se acreditaba 180 − 100 = 80
sobre una base reconstruida de 170.

Se conserva el cierre compatible por separado y la discontinuidad
sigue vigente durante la atribución final. Un cierre inferior a lo ya
acreditado no sirve para restar en el sucesor. Para recuperar un tramo
posterior, `application/codex_rollout.py` conserva durante la lectura
los puntos numéricos distintos de la tarea, dentro del límite de
registros existente. El recálculo usa solo el tramo consecutivo que
queda por encima o al nivel de la base acreditada.

`test_f03_rollback_boundaries` comprueba estos resultados en histórico
sintético y selección vigente.

| Mediciones | stdout del fallo | Fallo | Sucesor | Linaje |
| --- | --- | --- | --- | --- |
| 150, 180 | 180 | Desconocido | 30 | 200 |
| 150, 160 | Ausente | Desconocido | Desconocido | 170 |
| 150, 180, 190 | Ausente o 190 | 10 parciales | 20 | 200 |

En el segundo caso, 160→210 solapa lo acreditado y no hay dos puntos
independientes para determinar un aporte. La última variante incluye
también stdout por turno con sucesor 20. Los controles originales de
retroceso y último uso incompatible se mantienen.

### F-04 · Cero explícito y aviso de cuota

`application/codex_rollout.py::_LocalCounter.repeat` aplicaba la
validación de un incremento positivo al tramo cero si el aviso de
cuota llegaba después de la medición. Ahora reconoce primero el
incremento arrastrado de la tarea previa. Tanto `_interval` como
`_parse_recovered_tasks` conservan el cero explícito y siguen validando
los incrementos contra tramos positivos.
`test_f04_zero_with_carried_quota` exige 100 + 0 + 110 = 210 con
ambos órdenes en captura, las dos vistas previas y SQLite.

### F-07 · Extremos equivalentes y categorías del incremento

`application/codex_rollout.py::_parse_recovered_tasks` comparaba
también el campo opcional `total_tokens`. Su ausencia separaba dos
avisos del mismo extremo y permitía acreditar 10 o 50 según el orden.
Tras validar el total declarado, basta comparar entrada y salida.
Además, la resta de dos acumulados sin caché perdía la categoría
demostrada directamente por el último incremento.
`application/codex_rollout_recovery.py` conserva el incremento único.
Para sesión, `application/usage_recalculate.py` lo transmite a
`domain/codex_usage.py::attribute` cuando corresponde a la base local
empleada. Se concilia con la diferencia del intervalo sin completar
categorías desconocidas del acumulado.

`test_f07_sparse_notices` cruza los dos órdenes, sesión y turno,
histórico y selección vigente. Ante contradicción, el aporte queda
desconocido y el linaje en 130. Con categorías compatibles se acreditan
10 parciales con 3 de caché y linaje 140. El sucesor conserva 30.

### Comandos de la segunda corrección

Cada ejecución parte del entorno privado del anexo y de la variable
`check` de la sección anterior. Para las integraciones parametrizadas
se usó `.venv/bin/python -m pytest -q -p no:cacheprovider --collect-only`
con la misma ruta y filtro. Se ejecutó `"${check[@]}" "${ids[@]}"`
con los IDs de cada grupo por índice módulo 8 (reproducción y primera
repetición), 7 (31.2) o 10 (31.5). Cada grupo tuvo directorios privados
distintos y caché de bytecode temporal. Los selectores equivalentes son
los siguientes.

```bash
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'rollback_boundaries or zero_with_carried or sparse_notices'
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/integration/build/phase31-5/test_audit_probe.py -s
"${check[@]}" tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_1_deltas.py
"${check[@]}" tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or bootstrap_zero_quota or disagreement'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f03 or f04 or f07 or f28 or f22 or f10_recovered_zero or f19 or f27 or reviewer_quota or r03_recovers or f24 or f21_counterless or f23'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy src
git diff --cached --check
git diff --check
git diff HEAD --check
```

### Resultado y límites de la segunda corrección

- F-03, F-04 y F-07 corregidos. La primera repetición pasó 26/26.
  La selección final incluyó además las dos variantes del tramo
  independiente por turno. Pasaron las 28 regresiones nuevas.
- El arnés original pasó 13/13 en aislamiento y el SHA-256 siguió
  siendo el registrado arriba. Se confirmaron los 3 casos F-03, 3
  F-04, 4 F-07 y 3 F-28 con los importes de la tabla original. F-28
  conserva los 20 parciales, los 60 del sucesor y el linaje de 180.
- Pasaron 174 unitarias y 102 integraciones de 31.2. En 31.5
  pasaron 243 de 251 seleccionadas, incluidas las 28 nuevas.
  Se mantienen las 8 omisiones preexistentes de `conflict_third`
  en `test_f07_repeated_quota_keeps_merged_optional_categories`.
- Ruff sin incidencias, 468 archivos con formato correcto y mypy
  sin errores en 241 archivos. Las tres comprobaciones del diff
  pasaron. El índice queda a cargo del orquestador.
- La suite completa queda para integración. El consumo sin límites
  independientes sigue desconocido. Se usaron exclusivamente fuentes
  sintéticas, sin operaciones sobre el histórico real. No surgieron
  OpenQuestions.

## Tercera corrección acotada · F-03, F-04 y F-07

Se reprodujeron los tres hallazgos sobre el índice de la segunda
corrección. Antes de cambiar producción fallaron 11 de las 18
variantes de reproducción y pasaron 7 controles. Se incorporaron
esas variantes y cuatro controles adicionales en
`tests/integration/test_phase31_5_codex_recovery.py`. Las rutas de
producción parten de `src/ai_dev_loop/scheduler/application/`.

### F-03 · Retroceso antes de un avance global

`codex_rollout_recovery.py::_apply_match` dependía de que
`_stdout_baseline_ready` permitiese la resta completa para recordar
el importe del predecesor. El avance global a 190 posterior al cierre
impedía reconstruir 170. En ambos casos por turno se acreditaban
40 adicionales y el linaje llegaba a 230.

Ahora se reconstruye el acumulado del predecesor autenticado para
detectar solapamientos aunque un hueco impida usarlo para la resta
completa. La validación comprende el primer punto, el cierre y los
incrementos locales. `test_f03_rollback_before_global_advance` cruza
sesión y turno con histórico sintético y selección vigente. El
intervalo 150→180 queda sin atribuir. Se conservan 100 y 70 previos
y los 20 independientes del sucesor. El linaje es 190.

### F-04 · Categorías del aviso de cuota

En `codex_rollout.py::_interval`, el primer aviso de cuota a 100 se
descartaba antes de conciliar su caché 5 con el extremo previo. La
captura perdía ese dato cuando el aviso precedía al cero explícito.
Ahora se fusionan los contadores compatibles del extremo repetido
antes de ignorar el incremento arrastrado. El aviso no añade una
medición. `test_f04_carried_quota_enriches_zero_endpoint` verifica
en ambos órdenes la captura en SQLite, las vistas previas ordinaria
y opcional y la lectura tras aplicar la propuesta sintética. El fallo
aporta cero y el sucesor 110 con 10 de caché. El linaje es 210.

### F-07 · Categorías del incremento con base conocida

En `codex_rollout_recovery.py`, la igualdad de modelos completos
descartaba el incremento directo cuando la base de sesión tenía una
categoría adicional. En turno, `_turn_rollout_amount` devolvía la
resta sin conciliarla con el incremento coincidente.
`_matching_increment` comprueba los contadores validados de entrada
y salida. En turno se fusionan las categorías compatibles. En sesión
se entrega el incremento coincidente a la atribución existente. La
categoría se conserva en el aporte y el acumulado sin caché permanece
sin esa cifra.

`test_f07_known_base_direct_cache` verifica los dos órdenes en turno,
sesión con caché inicial y sesión sin ella, con histórico y selección
vigente. El fallo aporta 10 con 3 de caché, el sucesor 100 y el linaje
210. `test_f07_known_base_rejects_unproven_cache` comprueba en ambos
alcances que un incremento de 10 no completa la caché de un aporte
de 40 y que dos cachés contradictorias dejan el aporte desconocido.

### Comandos de la tercera corrección

Se reutilizó el aislamiento del anexo, con directorios privados
nuevos para cada ejecución y proveedores simulados. El arnés usó el
archivo original. En integración se recogieron los IDs de cada filtro
con `.venv/bin/python -m pytest -q -p no:cacheprovider --collect-only`
y se ejecutaron con `"${check[@]}" "${ids[@]}"` en grupos disjuntos
por índice, con caché de bytecode temporal y HOME, CODEX_HOME, XDG y
basetemp independientes. Los cuatro filtros usaron respectivamente
7, 4, 7 y 10 grupos. Estos son los selectores equivalentes.

```bash
check=(.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --basetemp="$AUDIT_ROOT/pytest")
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'rollback_before_global or carried_quota_enriches or known_base_direct_cache'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'known_base_rejects_unproven_cache'
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/integration/build/phase31-5/test_audit_probe.py -s
"${check[@]}" tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_1_deltas.py
"${check[@]}" tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or bootstrap_zero_quota or disagreement'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f03 or f04 or f07 or f28 or f22 or f10_recovered_zero or f19 or f27 or reviewer_quota or r03_recovers or f24 or f21_counterless or f23'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy src
git diff --cached --check
git diff --check
git diff HEAD --check
```

### Resultados y límites de la tercera corrección

- F-03, F-04 y F-07 corregidos. Pasaron las 18 reproducciones y
  los 4 controles adicionales. Los 22 casos están incluidos en las
  265 pruebas aprobadas de 31.5. De las 273 seleccionadas, las 8
  omisiones preexistentes corresponden a `conflict_third` para
  razonamiento y cero en `test_f07_repeated_quota_keeps_merged_optional_categories`.
- El arnés sin cambios pasó 13/13, sin omisiones. SHA-256 verificado
  antes y después. Los tres controles originales de F-03 conservaron
  200, los tres de F-04 conservaron 210 y los cuatro de F-07 dieron
  130 ante contradicción o 140 con caché 3. Los tres de F-28
  conservaron 20 parciales, sucesor 60 y linaje 180.
- Pasaron 174 unitarias, incluidos los deltas de dominio, y 102
  integraciones de 31.2. Ruff sin incidencias, formato correcto en
  468 archivos, mypy sin errores en 241 archivos. Pasaron las tres
  comprobaciones del diff. Se dejó el índice al orquestador.
- La suite global queda para integración. La validación usó datos
  sintéticos y SQLite temporal. El consumo sin límites demostrables
  sigue desconocido. No se ensayó el histórico real ni se realizaron
  operaciones de producción. Sin OpenQuestions.

## Cuarta corrección acotada · F-07 por turno

Antes del cambio fallaron las 12 combinaciones de
`test_f07_turn_duplicate_cache_on_demonstrated_amount`. Las cuatro
con stdout completo impedían publicar. Las ocho parciales mostraban
10 tokens con caché desconocida. Pasaron los dos controles de
`test_f07_turn_stdout_smaller_than_session_jump` antes y después.

En `src/ai_dev_loop/scheduler/application/codex_rollout_recovery.py`
la corrección anterior fusionaba el último incremento con la resta
completa cuando ambos cubrían el mismo tramo. Para un turno menor que
el salto de sesión, `_turn_rollout_amount` todavía exigía igualdad de
todos los campos con stdout. La caché 3 hacía fallar esa comparación
y se intentaba conciliar 40 con 10. Tras un hueco se devolvía la
resta de `_demonstrated_local_increment` sin enriquecerla. Tras un
retroceso, `_apply_match` devolvía directamente la resta del sufijo.

Ahora `_turn_rollout_amount` determina primero el aporte demostrado,
incluido el sufijo que `_apply_match` delimitó para evitar solapamiento.
`_matching_increment` exige las mismas entradas y salidas y
`merge_snapshot` valida las categorías opcionales. Así se conserva
la evidencia directa sin imputar su caché a un tramo mayor ni
completar acumulados desconocidos. La rama de sesión sigue intacta.

Las 12 combinaciones pasan con histórico sintético y selección vigente,
en ambos órdenes del par de avisos. Las pruebas de integración verifican
por separado la vista previa y la lectura de SQLite temporal.

| Evidencia por turno | Aporte del fallo | Caché | Sucesor | Linaje |
| --- | ---: | ---: | ---: | ---: |
| Stdout 10 y salto de 100 a 140 | 10 completo | 3 | 70 | 180 |
| Predecesor sin contadores y tramo 170→180 | 10 parcial | 3 | 30 | 140 |
| Retroceso a 150, límite 170 y sufijo 170→180 | 10 parcial | 3 | 30 | 210 |

El aviso único sin caché mantiene 180. Si stdout demuestra caché 4
y el incremento indica 3, se conserva `codex_rollout_conflict` y la
propuesta queda inhabilitada.

### Validación de la cuarta corrección

Se usó el entorno privado del plan en cada ejecución, con proveedores
simulados y cachés de Ruff y mypy en `$AUDIT_ROOT`. El arnés original
se ejecutó en un proceso con `PYTHONDONTWRITEBYTECODE=1`. Para las
integraciones permanentes se recogieron los identificadores con
`.venv/bin/python -m pytest -q -p no:cacheprovider --collect-only`
y cada proceso recibió `ids[i::n]` con su propio HOME, CODEX_HOME,
XDG y basetemp y bytecode en `$AUDIT_ROOT/pycache`. Se usaron 6 y 2
grupos antes del cambio, 7 para repetir los dos filtros juntos y
10, 4 y 1 para las tres selecciones restantes, respectivamente.
Los comandos con los selectores completos son los siguientes.

```bash
check=(.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --basetemp="$AUDIT_ROOT/pytest")
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f07_turn_duplicate_cache'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f07_turn_stdout_smaller'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f07_turn_duplicate_cache or f07_turn_stdout_smaller'
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/integration/build/phase31-5/test_audit_probe.py -s
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_1_deltas.py
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f03 or f04 or f07 or f28 or f22 or f10_recovered_zero or f19 or f27 or reviewer_quota or r03_recovers or f24 or f21_counterless or f23'
"${check[@]}" tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or bootstrap_zero_quota or disagreement'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f02_out_of_window_task or f06_selected_conflict'
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/mypy src
git diff --cached --check
git diff --check
git diff HEAD --check
```

### Resultados y límites de la cuarta corrección

- F-07 corregido. Pasaron las 14 regresiones nuevas. El arnés
  original sin editar pasó 13/13 en 280,48 s sin omisiones. Antes
  y después coincidió el SHA-256 del anexo
  `7da40259a5f4ae610473b59ae396b4a444aa29c88d97308d5d2bd5a663cd5191`.
  Se reprodujo la columna «Resultado corregido» de la tabla por caso
  de la primera corrección sobre b764746.
- F-03 pasó 3/3 con linaje 200 y sucesor 30. F-04 pasó 3/3 con
  100 + 40 + 70 = 210. F-07 pasó 4/4 con sucesor 30 y linaje 130
  por contradicción o 140 con caché 3. F-28 pasó 3/3 con 20
  parciales, sucesor 60 y linaje 180.
- Pasaron 174 unitarias y los cinco controles adicionales de ventana
  temporal y conflicto de selección. Ruff y formato correctos en
  468 archivos. Tras explicitar que el aporte puede estar ausente,
  mypy pasó en 241 archivos.
- En la selección principal de 31.5 pasaron 279 de 287, incluidas
  las 14 nuevas. Las ocho omisiones preexistentes son variantes de
  `conflict_third` que la prueba limita a caché. Con los cinco
  controles adicionales pasaron 284 integraciones de 31.5. En 31.2
  pasaron las 102 seleccionadas. Las tres comprobaciones del diff
  pasaron. El orquestador conserva el control del índice.
- Sin OpenQuestions. El consumo sin evidencia suficiente permanece
  desconocido. La suite global queda para integración. Las pruebas
  se limitaron a datos sintéticos y SQLite temporal, sin leer ni
  publicar histórico real.

## Quinta corrección acotada · F-07 por turno

La cuarta corrección permitía sustituir el salto de sesión por stdout
cuando el último incremento coincidía en entradas y salidas. Omitía
comprobar los consumos anteriores del mismo turno. Con 110 y 140, la
diferencia de 30 ya excede los 10 declarados. Con 130 y 140, la
diferencia de 10 se suma al primer incremento demostrado de 30.

Antes del cambio, las ocho combinaciones con stdout 10 y duplicados
en 140 mostraron 10 conocidos con caché 3 y permitieron aplicar un
linaje de 180 en SQLite temporal. Pasaron los ocho controles con
stdout 40 y los ocho sin último incremento en 140.

En `src/ai_dev_loop/scheduler/application/codex_rollout_recovery.py`,
`_turn_rollout_amount` ahora concilia stdout con el tramo que acredita
`_demonstrated_local_increment` antes de aceptar el importe menor.
`reconcile_complete_turn_amount` rechaza una prueba local que excede
el turno. Tanto `_apply_match` como `_reconcile_proven` convierten esa
incompatibilidad en `codex_rollout_conflict`. La caché del incremento
final sigue limitada al aporte que coincide en entradas y salidas.

En `tests/integration/test_phase31_5_codex_recovery.py`,
`test_f07_turn_last_cannot_hide_local_span` comprueba los dos puntos
iniciales, ambos órdenes del par final y el control sin último
incremento, con histórico sintético y selección vigente. Pasaron las
24 combinaciones. Las 12 con stdout 10 impiden publicar. Las 12 con
stdout 40 conservan 40 sin caché atribuida, sucesor 70 y linaje 210
en SQLite temporal. La vista previa verifica por separado el aporte,
su categoría y el sucesor. Pasaron también los 14 casos de la cuarta
corrección, incluido el punto único con 10, caché 3 y linaje 180.

### Validación de la quinta corrección

Se usó el entorno privado del plan con proveedores simulados y las
cachés de Ruff y mypy en `$AUDIT_ROOT`. El arnés se ejecutó sin
cambios, en un proceso. Para las integraciones permanentes se usó
el reparto por identificador de la cuarta corrección. Antes del
cambio se ejecutaron las 16 combinaciones con duplicados en ocho
grupos con `-s` para comprobar el linaje sintético y luego los ocho
controles sin último incremento en otros ocho grupos. Tras el cambio
se usaron 9, 9, 4 y 2 grupos en el orden de los filtros siguientes.

```bash
check=(.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --basetemp="$AUDIT_ROOT/pytest")
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f07_turn_last_cannot_hide_local_span or f07_turn_duplicate_cache or f07_turn_stdout_smaller'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k '(f19 or f03 or f04 or f07 or f28 or f02_out_of_window_task or f06_selected_conflict) and not (f07_turn_last_cannot_hide_local_span or f07_turn_duplicate_cache or f07_turn_stdout_smaller)'
"${check[@]}" tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or stdout_gap or endpoints or fallback_successor or retry_gap or disagreement'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f27 or f22'
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/integration/build/phase31-5/test_audit_probe.py -s
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_1_deltas.py
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/mypy src
git diff --cached --check
git diff --check
git diff HEAD --check
```

### Resultados y límites de la quinta corrección

- F-07 corregido. El arnés original pasó 13/13 en 249,97 s sin
  omisiones. El SHA-256 antes y después fue
  `7da40259a5f4ae610473b59ae396b4a444aa29c88d97308d5d2bd5a663cd5191`.
  Se confirmaron los 13 importes de la tabla por caso sobre b764746.
- F-03 pasó 3/3 con el tramo disputado excluido, sucesor 30 y
  linaje 200. F-04 pasó 3/3 con 100 + 40 + 70 = 210. F-07 pasó
  4/4 con sucesor 30 y linaje 130 ante contradicción o 140 con
  caché 3. F-28 pasó 3/3 con 20 parciales, sucesor 60 y linaje 180.
- Pasaron 174 unitarias, Ruff y formato en 468 archivos y mypy
  en 241 archivos.
- En 31.5 pasaron 293 integraciones de 301 seleccionadas. Fueron
  38 de las dos últimas correcciones, 227 de las otras 235 de la
  selección principal y 28 de F-22 y F-27. Pasaron los 27 casos de
  F-19, incluidas las pruebas parciales y las mediciones múltiples.
  Las ocho omisiones preexistentes corresponden a `conflict_third`
  en categorías distintas de caché. En 31.2 pasaron 83/83.
- Pasaron las tres verificaciones del diff. El índice queda a cargo
  del orquestador. Sin OpenQuestions. El ensayo se limitó a datos
  sintéticos y SQLite temporal. El salto de sesión que carece de
  evidencia local suficiente sigue sin atribuirse al turno. La
  suite global queda para integración.

## Sexta corrección acotada · F-07 y enriquecimiento del acumulado

Se reprodujo la diferencia en captura y en `freeze_authenticated_rollout`.
La base era 100 con caché 20. En 180, A indicaba incremento 10 con
caché 3, B indicaba 50 y C indicaba 50 y añadía la caché acumulada.
Con caché 22, A-B-C y B-A-C aceptaban el intervalo aunque la caché
solo había avanzado 2. Los otros cuatro órdenes detectaban el hueco.
Con caché 23 pasaban los seis controles. En el scheduler, A-B-C con
22 daba 210 en vivo y en la vista ordinaria y 130 con recuperación.
C-B-A daba 100 en las tres rutas. Con predecesor sin contadores se
reprodujo 130 frente a 100 tanto en histórico como en selección vigente.

La corrección anterior del parser borraba `last` al encontrar el primer
conflicto y luego solo validaba cada incremento nuevo. Cuando llegaba
una categoría acumulada ya no se podía contrastar con los anteriores.
En `src/ai_dev_loop/scheduler/application/codex_rollout.py`,
`_LocalCounter.repeat` conserva ahora hasta siete límites por punto de
medición. Para cada categoría conocida y su complemento guarda el
máximo exigido por un incremento, incluido el mínimo de entradas sin
lectura ni escritura de caché cuando constan ambas. Cada límite se
comprueba solo cuando el tramo permite calcularlo. Se mantienen las
restas validadas y el conflicto permanece activo. Los límites nunca
se usan como un incremento atribuible. La captura en `_interval` y
la recuperación en `_parse_recovered_tasks` comparten esta validación.

### Regresiones permanentes

En `tests/unit/scheduler/test_phase31_5_codex_recovery.py`,
`test_f07_enriched_endpoint_rechecks_conflicting_increments` verifica
los seis órdenes para cada valor de caché. Con 22, las dos rutas
devuelven `codex_rollout_attribution_gap`. Con 23 se conserva un punto
válido y queda excluido el incremento contradictorio.
`test_f07_late_categories_after_conflict` comprueba diez combinaciones
de lectura, escritura, razonamiento y cantidades restantes cuando el
aviso detallado llega después del conflicto.

La regresión homónima de `tests/integration/test_phase31_5_codex_recovery.py`
pasó las 12 combinaciones de A-B-C y C-B-A. Las vistas previas
permitieron aplicar las propuestas sintéticas con estos resultados.
Un importe desconocido queda excluido de la suma.

| Caché en 180 | Ruta | Corrección | Sucesor | Linaje |
| --- | --- | ---: | ---: | ---: |
| 22 | Captura, vista ordinaria y recuperación con o sin predecesor sin contadores | Desconocida | Desconocido | 100 |
| 23 | SQLite en vivo y vista ordinaria con base acreditada | 80 | 30 | 210 |
| 23 | Recuperación opcional con base acreditada | Desconocida | 30 | 130 |
| 23 | Recuperación con predecesor sin contadores, histórico y selección vigente | Desconocida | 30 | 130 |

La captura con base acreditada y caché compatible demuestra el tramo
completo por resta. El recálculo opcional conserva la exclusión del
incremento en disputa y usa el cierre válido para el sucesor.

### Validación de la sexta corrección

Se usó el entorno aislado del plan con proveedores simulados, SQLite
temporal y cachés de Ruff y mypy en `$AUDIT_ROOT`. El arnés original
se ejecutó en un único proceso. Para las integraciones permanentes se
usó el reparto de identificadores de la cuarta corrección, con 6, 10
y 4 grupos respectivamente. Antes del cambio se ejecutaron los dos
primeros filtros, con `-s` en integración para registrar los importes.
Fallaron 2/12 unitarias y 3/12 integraciones. Tras el cambio pasaron
ambos filtros. Los comandos con los selectores completos fueron los
siguientes.

```bash
check=(.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --basetemp="$AUDIT_ROOT/pytest")
"${check[@]}" tests/unit/scheduler/test_phase31_5_codex_recovery.py -k 'f07_enriched_endpoint'
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k 'f07_enriched_endpoint'
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/integration/build/phase31-5/test_audit_probe.py -s
sha256sum tests/integration/build/phase31-5/test_audit_probe.py
"${check[@]}" tests/integration/test_phase31_5_codex_recovery.py -k '(f03 or f04 or f07 or f28 or f19 or f22 or f27 or f10_recovered_zero or reviewer_quota or f21_counterless) and not f07_enriched_endpoint'
"${check[@]}" tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or bootstrap_zero_quota or disagreement'
"${check[@]}" tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_1_deltas.py
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/mypy src
git diff --cached --check
git diff --check
git diff HEAD --check
```

Se contrastaron además los límites de categorías con `difference`
en memoria sobre 4.940 pares sintéticos válidos de tramo e incremento.
Se enumeraron lectura, escritura y razonamiento ausentes o entre cero
y el máximo, respetando el límite conjunto de caché. Con entradas y
salidas de 3 en el tramo y 2 en el incremento, ambas comprobaciones
coincidieron en 1.946 aceptaciones y 2.994 rechazos.

```bash
.venv/bin/python - <<'PY'
from itertools import product
from ai_dev_loop.scheduler.application.codex_rollout import _category_counts
from ai_dev_loop.scheduler.domain.codex_usage import difference
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage

def samples(n):
    for read, write, reason in product([None, *range(n + 1)], repeat=3):
        if (read or 0) + (write or 0) <= n:
            yield ProviderNativeUsage(input_tokens=n, output_tokens=n,
                cached_input_tokens=read, cache_write_input_tokens=write,
                reasoning_output_tokens=reason)
passed = rejected = 0
for span, last in product(samples(3), samples(2)):
    have, need = _category_counts(span), _category_counts(last)
    fits = all(have[key] >= need[key] for key in have.keys() & need.keys())
    try:
        difference(span, last)
    except ValueError:
        assert not fits, (span, last)
        rejected += 1
    else:
        assert fits, (span, last)
        passed += 1
print(passed, rejected, passed + rejected)
PY
```

### Resultados y límites de la sexta corrección

- F-07 corregido. El arnés original pasó 13/13 en 264,74 s sin
  omisiones. Antes y después se verificó el SHA-256 del anexo
  `7da40259a5f4ae610473b59ae396b4a444aa29c88d97308d5d2bd5a663cd5191`.
  Coincidieron los 13 resultados de la tabla por caso sobre b764746.
- F-03 pasó 3/3 con linaje 200 y sucesor 30. F-04 pasó 3/3 con
  100 + 40 + 70 = 210. F-07 pasó 4/4 con sucesor 30 y linaje 130
  ante contradicción o 140 con caché 3. F-28 pasó 3/3 con 20
  parciales, sucesor 60 y linaje 180.
- Pasaron 196 unitarias, incluidas las 22 nuevas. Ruff y formato
  correctos en 468 archivos. Mypy pasó en 241 archivos.

## Corrección posterior a la recuperación de 31.5 · F-03, F-07 y F-04

Se conservó el trabajo recibido en el índice sobre `b764746`. El parche
de recuperación permaneció intacto y no se volvió a aplicar. SHA-256
`737b0964483fc7193b43ade47eaa379453994cb9b6611c1c53b89e67f8d72310`.

### Reproducción y causa

Antes de cambiar producción fallaron 18 de las 44 integraciones nuevas.
Las otras 26 sirvieron como controles positivos. Se usaron las fixtures
de 31.5 con `_run_local_steps`, proveedores simulados y SQLite temporal.

- **F-03.** Los dos retornos tempranos por hueco global o tarea ajena
  guardaban el cierre sin calcular antes el acumulado autenticado.
  En los cuatro casos con tarea ajena, el cierre 150 por debajo de 170
  autorizaba 60 para el sucesor y dejaba 230 en vista previa y SQLite.
  Ocurría con aviso único y sin último incremento, y también con dos
  incrementos contradictorios de 10 y 20, en histórico y selección vigente.
- **F-07.** Después del conflicto se conservaban límites individuales,
  pero se perdía la relación entre lectura y escritura de caché del mismo
  incremento. Fallaron 4 de 12 unitarias y 12 de 36 integraciones conjuntas.
  Con escritura final 45, solo ABC y BAC detectaban el exceso. ACB, BCA,
  CAB y CBA aceptaban el cierre. La captura y la congelación coincidían en
  el error. Con escritura final 42 pasaban todos los órdenes.
- **F-04.** La corrección previa conservaba la base 100 ante duplicados
  pero la resta de los extremos perdía la caché del incremento directo.
  En ambos órdenes, la captura en vivo perdía la caché 3 del aporte 10,
  mientras que la recuperación opcional la conservaba. Los dos controles
  de aporte 40 con último incremento 10 ya pasaban.

### Cambios y cobertura permanente

**F-03.** En `scheduler/application/codex_rollout_recovery.py`,
`_apply_match` verifica el límite inferior reconstruido antes de todas las
llamadas a `_preserve_closed_endpoint`. Un cierre por debajo del límite
mantiene la discontinuidad. El siguiente punto que lo supera puede abrir
una nueva resta, pero no acredita el tramo que cruza el retroceso.
`test_f03_foreign_close_below_floor` cubre el cierre en 150 después de
la tarea ajena de 130 y la variante con avance global a 140 y cierre en
160. Ambos conservan 100 + 70 y dejan desconocidos el fallo posterior
y el salto a 210.

**F-07.** En `scheduler/application/codex_rollout.py`, `_LocalCounter`
registra desde el primer aviso los mínimos de lectura y escritura
complementarias para iguales entradas y salidas, con razonamiento igual
o ausente. Los mínimos permiten comprobar el máximo exigido fuera de
caché sin recorrer de nuevo los avisos ni conservar sus cuerpos. Cada
aviso actualiza y comprueba las restricciones frente al mismo tramo,
incluso después de una contradicción. Cada fusión se vuelve a validar.
El conflicto sigue impidiendo atribuir el incremento. Se conservan los
límites de registros, bytes y tiempo del lector.

En `test_f07_joint_cache_constraints`, el tramo de 80 aumenta la lectura
en 40 y la escritura en 35 o 32. Los dos avisos de 10 acreditan juntos
una lectura y una escritura. Requieren ocho entradas fuera de caché.
Cinco son insuficientes y ocho son compatibles.
`test_f07_merged_cache_must_fit_existing_span` comprueba la fusión cuando
el tramo ya incluía ambas categorías. La integración
`test_f07_enriched_endpoint_rechecks_conflicting_increments` cubre los
seis órdenes para cada uno de los cuatro extremos y las tres rutas.

**F-04.** `_interval` guarda `local_increment` en `RolloutInterval` solo
cuando coincide en entradas y salidas y completa la evidencia. Se
verifican el extremo final y la resta. `scheduler/domain/codex_usage.py`
valida el intervalo y `attribute` enriquece únicamente el aporte de
igual tamaño tras resolver la base efectiva. Los dos esquemas v1 de
límite y corte de worker incorporan el campo opcional, omitido cuando
falta para conservar la representación previa. No cambian los acumulados
ni el esquema SQLite. `test_f04_direct_increment_preserves_original_endpoints`
comprueba lectura anterior, base y extremo sin caché y rechazo de evidencia
incompatible. Durante la corrección fallaron sus dos órdenes al añadir
el control de caché directa 3 con extremo 2. Se corrigió esa validación.
`test_f04_live_direct_cache` contrasta SQLite en vivo, las dos vistas
previas y SQLite tras el recálculo sintético.

### Comandos de validación

Desde la raíz, con la `.venv` existente y sin instalación. Se usó
`env -i`, `PATH="$PWD/.venv/bin:/usr/bin:/bin"`,
`PYTHONPATH="$PWD/src:$PWD"`, `LANG=C.UTF-8` y raíces privadas
desechables bajo `/tmp`. Cada proceso de pruebas tuvo sus propios HOME,
CODEX_HOME, XDG_CONFIG_HOME, XDG_STATE_HOME, XDG_DATA_HOME,
XDG_CACHE_HOME, TMPDIR, TEMP, TMP y directorio de pytest.
Las cachés de bytecode, mypy y Ruff quedaron fuera del repositorio.
El arnés original se ejecutó sin bytecode en un único proceso y se repitió
después de la comprobación adicional de F-04. Las pruebas permanentes
no usan AUDIT_ROOT.

```bash
check=(.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short)
sha256sum archive/implementation-history/plans/prompt_phase-31-5-astra-snapshot.txt tests/integration/build/phase31-5/test_audit_probe.py
(
  export AUDIT_ROOT="$ROOT" PYTHONDONTWRITEBYTECODE=1
  unset PYTHONPYCACHEPREFIX
  "${check[@]}" -s -vv --basetemp="$AUDIT_ROOT/pytest" tests/integration/build/phase31-5/test_audit_probe.py
)
"${check[@]}" --basetemp="$ROOT/pytest" tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_1_deltas.py
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/mypy src
git diff --check
git diff --cached --check
git diff HEAD --check
```

Selectores finales y reparto de integraciones en diez grupos disjuntos.
Se usó `ROOT` distinto para cada lote y `d` distinto para cada grupo.
El bloque de ejecución de cada grupo se lanzó en un proceso aislado
para cada índice `i` de 0 a 9.

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --collect-only tests/integration/test_phase31_5_codex_recovery.py -k 'f03 or f04 or f07 or f28 or f19 or f22 or f27 or f10_recovered_zero or reviewer_quota or f21_counterless or r03_recovers or r03_final or f21_zero_quota' | grep '^tests/.*::' > "$ROOT/i5"
.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --collect-only tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or bootstrap_zero_quota or disagreement' | grep '^tests/.*::' > "$ROOT/i2"
grep -E 'foreign_close_below_floor|live_direct_cache|enriched_endpoint' "$ROOT/i5" > "$ROOT/ids"
grep -vE 'foreign_close_below_floor|live_direct_cache|enriched_endpoint' "$ROOT/i5" >> "$ROOT/ids"
cat "$ROOT/i2" >> "$ROOT/ids"
mapfile -t ids < <(sed -n "$((i+1))~10p" "$ROOT/ids")
.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short -vv --basetemp="$d/pytest" -rs "${ids[@]}"
```

Para reproducir antes del cambio se usó la misma recogida y reparto con
`-k 'foreign_close_below_floor or live_direct_cache or (enriched_endpoint and (45 or 42))'`
en integración de 31.5 y `-k joint_cache_constraints` en unitarias de 31.5.
Pasaron las 56 integraciones de la primera repetición con
`-k 'foreign_close_below_floor or live_direct_cache or (enriched_endpoint)'`.
Después se amplió la parametrización a los seis órdenes también para
22 y 23 y a los cierres por hueco global. El control unitario adicional
de F-04 se reprodujo con `-k direct_increment_preserves`.

Los cuatro controles globales añadidos inicialmente después de la primera
repetición fallaron también por separado con
`-k 'foreign_close_below_floor and global'`. El aviso global caía justo
después de la tarea sin contador. En esa posición marca actividad
posterior y el acumulado 170 deja de ser una base probada. Para comprobar
un hueco global con 170 ya acreditados se situó el avance tras la tarea
ajena, sin cambiar las cifras esperadas ni la lógica de producción.
Se repitieron los ocho casos, incluidos los cuatro originales con tarea
ajena, en cuatro grupos de dos. Pasaron los ocho.

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --collect-only tests/integration/test_phase31_5_codex_recovery.py -k 'foreign_close_below_floor' | grep '^tests/.*::' > "$ROOT/ids"
mapfile -t ids < <(sed -n "$((i+1))~4p" "$ROOT/ids")
.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short -vv --basetemp="$d/pytest" -rs "${ids[@]}"
.venv/bin/python -m pytest -q -p no:cacheprovider --tb=short --basetemp="$ROOT/pytest" tests/integration/test_phase31_5_codex_recovery.py tests/integration/test_phase31_2_failures.py -k 'f18_preview_bounds or f20_unflagged_v1_resume or (stopped_worker_restart and (frozen or timeout))'
```

### Evidencia final por hallazgo

- **F-03 corregido.** Las ocho combinaciones de retroceso conservaron
  170 en vista previa y SQLite. El importe del sucesor quedó desconocido.
  En el arnés, el cierre posterior de 180 sí permite probar los 30 del
  sucesor. Los tres casos dieron 200.
- **F-07 corregido.** Pasaron las 72 integraciones de tres avisos.
  Los seis órdenes dieron los mismos importes en cada ruta. El conflicto
  entre últimos incrementos impide elegir 10 o 50. Con extremos compatibles,
  la captura y vista ordinaria acreditan 80 por diferencia entre 100 y
  180. La recuperación opcional excluye el incremento disputado y usa
  el cierre válido para acreditar los 30 del sucesor.

| Caché acumulada en 180 | Linaje en vivo y vista ordinaria | Linaje con recálculo opcional en las tres rutas |
| --- | ---: | ---: |
| Lectura 22 | 100 | 100 |
| Lectura 23 | 210 | 130 |
| Lectura 60 y escritura 45 | 100 | 100 |
| Lectura 60 y escritura 42 | 210 | 130 |

- **F-04 corregido.** Ambos órdenes conservaron 10 con caché 3 en
  captura, vista ordinaria, vista opcional y SQLite tras el recálculo.
  El sucesor aportó 100. En ambos controles de 40 se mantuvo la caché
  desconocida y el sucesor aportó 70. Los cuatro linajes dieron 210.
- **F-28 sin cambios.** Los tres controles del arnés conservaron 20
  parciales, 60 del sucesor y linaje 180.

El arnés coincidió con el anexo antes y después. SHA-256
`7da40259a5f4ae610473b59ae396b4a444aa29c88d97308d5d2bd5a663cd5191`.
Pasaron 13/13 en ambas ejecuciones, sin omisiones, en 189,40 s y
232,05 s respectivamente. Los importes de la última ejecución fueron
los siguientes. Un valor desconocido se excluye de la suma.

| Casos del arnés | Aporte examinado | Sucesor | Linaje SQLite |
| --- | --- | ---: | ---: |
| f03-hist, f03-selected, f03-session-hist | Desconocido | 30 | 200 |
| f04-single, f04-duplicate-init, f04-duplicate-failed | Inicial 100 y corrección 40 | 70 | 210 |
| f07-low-high-hist, f07-high-low-hist | Desconocido | 30 | 130 |
| f07-cache-rich-hist, f07-cache-poor-hist | 10 con caché 3 | 30 | 140 |
| f28-absent-hist, f28-stdout-hist, f28-stdout-selected | 20 parciales | 60 | 180 |

### Balance de validación

- 212 unitarias aprobadas, incluidas las de cuotas, límites de categorías,
  intervalos, congelación y compatibilidad de ambos esquemas v1.
- El lote de 491 integraciones terminó con 479 aprobadas, 8 omisiones
  existentes y los 4 fallos de preparación del control global señalados
  arriba. Los cuatro IDs fallidos coinciden exactamente con los cuatro
  controles globales aprobados en la repetición de 8/8. Por ID, tras la
  repetición, pasaron 381 de 31.5 y 102 de 31.2. Los ocho `skip`
  preexistentes son de `conflict_third` para razonamiento y cero en
  `test_f07_repeated_quota_keeps_merged_optional_categories`.
- Otras cuatro integraciones aprobadas verificaron los límites de lecturas,
  la reanudación de la propuesta v1 y el corte de workers detenidos.
  Ningún fallo pendiente en la selección. La suite global queda para
  la puerta de integración.
- Ruff sin incidencias, formato conforme en 468 archivos y mypy sin errores
  en 241 archivos. Pasaron las tres comprobaciones de espacios del diff.
- Solo se usaron datos sintéticos. Sin proveedores ni histórico reales,
  publicación operativa, instalación, cambio de permisos del entorno ni
  acciones manuales sobre el índice o el historial Git.
