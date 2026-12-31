# 31.5 · Atribución de tokens de Codex por invariantes

29/12/2026 · Base `335df85b6e8658c30967769fbf82b0bdea0810ba` en
`codex/phase-31-5-grok180`.
[Plan de la fase](../plans/phase-31-5-attribution-invariants.md) y
[contrato común](../plans/phase-31-token-accounting.md).
Los [hallazgos de recuperación 31.5](phase-31-5-findings.md) quedan como
evidencia previa; este archivo recoge solo la atribución por invariantes.

## Prerrequisitos y autoridad

Se comprobó una vez el esquema 24, la base aceptada de
[31.1](phase-31-1-findings.md), [31.2](phase-31-2-findings.md),
[31.3](phase-31-3-findings.md) y [31.4](phase-31-4-findings.md), y
que `d31674d` es ancestro de `HEAD`. OpenQuestions del plan es `None`.
Existen `_interval`, `_parse_recovered_tasks`, `_recover_chain`,
`RolloutInterval.local_increment` y los auxiliares de prueba citados.

`HEAD` coincidió con la base autorizada. No se reaplicó
`pending.patch`. Los oráculos externos no se relajaron ni se añadieron
al staging. No se accedió al ledger, sesiones, artefactos ni respaldos
reales. No se instaló el driver, no se ejecutaron proveedores reales, no
se publicó el histórico de producción, no hubo staging manual ni
commits.

## Reproducción inicial

Tras aplicar el parche original, el oráculo externo de 38 vectores dejó
4 fallos y 34 aciertos. El recálculo ya devolvía el oráculo. La captura
en vivo no:

| Caso | Esperado por intento | Observado en vivo antes de publicar |
|---|---|---|
| `G1-turn-actual-k0` | `[100,70,?,30]`, linaje 200 | `[100,70,?,?]`, linaje 170 |
| `G1-turn-actual-k1` | `[100,70,?,?,30]`, linaje 200 | `[100,70,?,30,?]`, linaje 200 |
| `G1-turn-actual-k2` | `[100,70,?,?,?,30]` | `[100,70,?,?,30,?]` |
| `G1-turn-actual-k5` | `[100,70,?×5,?,30]` | `[100,70,?×5,30,?]` |

## Corrección de esta revisión · F-29, F-30, F-31, F-35, F-39, F-42, F-43, F-44, F-45, F-46

Cada hallazgo abierto se reprodujo con una aserción permanente antes de
cambiar producción. F-32, F-33, F-34, F-36, F-37, F-38, F-40 y F-41
permanecen cerrados. F-39 en su forma de un solo retroceso interno
sigue cerrado; la variante de dos sufijos disjuntos queda bloqueada.

### F-30 · Caché de cadena tras rollback · Corregido

La corrección anterior indexaba la caché por la ruta del ledger y
validaba revisiones seleccionadas. Eso no cubría un predecesor ausente.
Con `_f30_items`, publicar 1, publicar 3 antes de 2, revertir la
transacción o el savepoint que contenía 3, y publicar 2 en una
conexión nueva, dejaba `KeyError('2')` en cada reintento. El estado
cacheado conservaba 3 como revisión seleccionada aunque 2 no existiera,
y reutilizaba estado no confirmado.

Ahora un predecesor ausente no se retiene como revisión seleccionada.
Un rollback, un savepoint revertido o un cambio de selección invalidan
el estado que ya no describe el ledger. La reconstrucción de prueba usa
`_state_after(conn, attempt_id, {})` y no calienta la caché bajo
prueba. La ingestión tardía confirmada, la propagación a través de
huecos sin cambio, las conexiones distintas, los cambios de selección
y el replay idempotente se conservan.

Rutas: `_PATH_CACHES`, `_cached_state`, `_remember_selection`,
`_state_after`, `state_after`, `floor_before_attempt`.

Pruebas: `test_f30_rollback_then_late_publish_does_not_raise`,
`test_f30_savepoint_rollback_then_late_publish_does_not_raise`,
`test_f30_separate_transactions_keep_late_floor`,
`test_f30_savepoint_rollback_discards_cached_floor`,
`test_f30_late_floor_propagates_across_unchanged_gaps`,
`test_f30_late_and_causal_orders_select_identical_rows`.

Antes: `KeyError('2')` tras rollback o savepoint. Después: publicar 2
reconstruye suelo 170; la caché coincide con la reconstrucción
independiente.

### F-35 · Validación de caché sin barrido del ledger · Corregido

La métrica anterior contaba solo `SELECT a.revision_id`. En
transacciones `begin_immediate` distintas, las filas reales de revisión
activa y predecesor de frontera eran 512, 2048 y 8192 para 16, 32 y 64
publicaciones causales. Cada acierto de caché recorría la cadena
completa o el ledger.

Ahora la validación usa consultas puntuales. Un acierto comprueba la
revisión del intento y la de su predecesor. Un cambio de predecesor
invalida a los descendientes. No se confía en una entrada obsoleta.
Las filas de validación medidas son 139, 283 y 571. Una historia
ajena no multiplica esas lecturas. Se conservan rollback, propagación
tardía, el control de 1024 intentos y el replay.

Rutas: `_selected_revision_id`, `_cached_state`, `_invalidate_cached`,
`_state_after`, `publish`.

Pruebas: `test_f35_validation_rows_are_linear_across_transactions`,
`test_f35_unrelated_history_does_not_multiply_validation`,
`test_f35_per_transaction_causal_publication_is_linear`,
`test_f35_sqlite_late_publish_successor_queries_are_linear`,
`test_f35_sqlite_long_chain_does_not_recurse`.

Antes: 512 / 2048 / 8192 filas de validación. Después: 139 / 283 / 571.

### F-29 · Factibilidad acumulada contra cada frontera intermedia · Corregido

La corrección anterior revalidaba fronteras comparables intermedias,
pero sumaba desde el origen y comprobaba tramos sueltos. Desde
`100[20]`, los checkpoints `120[23]/10`, `130/10[3]`, `140/10[3]`,
`150/10` y stdout `150[27]` dejan cuatro lecturas después de 23.
Los dos incrementos locales posteriores exigen seis. Vivo, vista
previa ordinaria, recuperación explícita, recuperación histórica y
SQLite sintético aceptaban `[100,50,60]`. El mismo rango con stdout
`150[29]` debe conservar `[100,50,60]`.

Sumar desde el origen veía 7 lecturas disponibles entre 20 y 27, y
cada tramo aislado cabía. Ninguna de esas dos cuentas exigía que los
dos incrementos posteriores cupieran juntos en las 4 lecturas que
quedan tras la frontera medida 23. Ahora la reducción incremental
acumula los mínimos pendientes y los contrasta con cada frontera
medida comparable. El extremo imposible y la resta del sucesor no
soportado se rechazan. Escritura, razonamiento y complemento usan la
misma reducción.

Rutas: `revalidate_spans`, `_check_pending_against_frontier`,
`revalidate_enriched_point`, `capture()`, `_apply_match`.

Pruebas: `test_f29_later_disjoint_reads_exceed_intermediate_frontier`,
`test_f29_later_disjoint_reads_keep_compatible_twenty_nine`,
`test_f29_later_disjoint_category_frontiers_reject_impossible_growth`,
`test_f29_later_disjoint_recovery_rejects_unsupported_successor`,
`test_f29_later_disjoint_reads_match_live_and_recovery`,
`test_f29_later_disjoint_reads_keep_twenty_nine_control`.

Antes: `[100,50,60]` con stdout `150[27]`. Después: vivo y
recuperación `[100, None, None]`, linaje 100; diagnóstico de captura
`codex_rollout_conflict`. El control `150[29]` conserva
`[100,50,60]`, linaje 210.

### F-31 · Cotas arrastradas más incrementos locales posteriores · Corregido

La corrección anterior exigía factibilidad conjunta de las cotas
retenidas, pero no combinaba una cota inferior arrastrada con un
incremento local posterior independiente. Desde 100 entradas y 90
lecturas, 120 con caché desconocida y 130 con 40 escrituras y local
`10[3]`, al menos 93 lecturas más 40 escrituras no caben. El mismo
prefijo con 92 lecturas en 130 tampoco cabe. Ambos acreditaban
`[100,20,10]`. El control de 37 escrituras debe conservar 10. Las
cotas inferiores siguen distintas de una observación exacta: no se
escriben sobre la base ni el extremo del recibo.

Ahora `_raise_bounds` suma el incremento local pendiente a la cota
arrastrada cuando la categoría del punto sigue desconocida. Un punto
medido sustituye la cota por la observación. El suelo entra como cota
inferior, no como origen exacto. Captura actual, recuperación
histórica y el prefijo disperso rechazan el cierre no soportado.

Rutas: `_raise_bounds`, `revalidate_spans`, `joint_cache_fits`,
`capture()`, `_apply_match`.

Pruebas: `test_f31_carried_reads_plus_local_increment_joint_fit`,
`test_f31_carried_reads_plus_local_increment_match_live_and_recovery`,
`test_f31_sparse_prefix_carries_read_bound_into_later_origin`,
`test_f31_recovery_rejects_carried_reads_plus_local_increment`,
`test_f31_sparse_cache_growth_keeps_final_ten_capture`.

Antes: `[100,20,10]` con 40 escrituras o 92 lecturas. Después: vivo,
vista previa ordinaria y recuperación `[100,20,None]`. El control de
37 escrituras conserva `[100,20,10]`. Captura unitaria: 40 escrituras
→ `codex_rollout_conflict`; 92 lecturas →
`codex_rollout_attribution_gap`; 37 escrituras → intervalo 100→130.

### F-42 · Continuidad de un turno con cero medido · Corregido

La corrección anterior reutilizaba el cierre reconstruido del
predecesor, pero trataba la igualdad numérica con una medición de
prefijo como prueba de origen obsoleto. Con `FAKE_CODEX_PER_TURN=1`,
stdout `[100,0,None,70]`, totales `[100,100,140,210]`, contadores
omitidos en el primer fallo y pasos `130/30` luego `140/10` en el
índice 2, vivo y vista previa ordinaria acreditaban `[100,0,10,70]`
mientras la recuperación explícita y SQLite acreditaban
`[100,0,40,70]`.

Un cero medido conserva los mismos totales que el origen y sigue
siendo un cierre comparable completo. La igualdad numérica no
descarta ese origen. El predecesor cerrado sin rollout ni
`fallback_task` aporta `stdout_close`, que el primer prefijo sin
contador puede heredar una sola vez. El control de un token, los
controles de sesión y la exclusión de un hueco real se conservan.

Rutas: `capture()`, `_interval`, `floor_before_attempt`,
`reusable_close`, `token_usage_capture.capture_codex_usage_safely`.

Pruebas: `test_f42_measured_zero_keeps_complete_origin`,
`test_f42_one_token_turn_keeps_complete_origin`,
`test_f42_unmeasured_gap_does_not_reuse_complete_origin`,
`test_f42_measured_zero_live_matches_recovery`,
`test_f42_floor_alone_is_not_a_complete_origin`.

Antes: vivo `[100,0,10,70]`; recuperación `[100,0,40,70]`. Después:
vivo, vista previa ordinaria, recuperación y SQLite
`[100,0,40,70]`. El hueco posterior a un cero medido no reutiliza el
origen 100 para acreditar 40.

### F-46 · Un turno medido no restaura un `turn_sum` incompleto · Corregido

Con stdout de turno `[100,None,40,None,30]`, totales
`[100,110,150,180,210]`, `_extend_fake(skip=(1,2))` y pasos `170/10`
luego `180/10` en el índice 3, vivo, recuperación y publicación
producían `[100,None,40,40,30]`, también en recuperación histórica.
El cálculo independiente deja el turno no medido fuera de la
corrección posterior. Los dos últimos incrementos de 10 demuestran
20 locales, con base local 160. El sucesor conserva 30. Suministrar
el turno ausente 10 produce `[100,10,40,30,30]`.

Un turno independiente medido no puede devolver un `turn_sum`
incompleto como origen exacto tras un hueco real. El suelo
demostrado se conserva aparte de la continuidad completa de sesión.
La captura cronometrada establece la base local desde el primer
último incremento solo cuando esa base avanza más allá del suelo y
el registro no pertenece al prefijo. La recuperación usa
`_demonstrated_local_increment` tras el hueco.

Rutas: `ChainState.note_close`, `observe_chain_point`,
`_note_chain_state`, `_turn_rollout_amount`, `_interval`.

Pruebas: `test_f46_unmeasured_turn_is_not_charged_to_later_correction`,
`test_f46_missing_turn_supplied_keeps_complete_thirty`,
`test_f46_recovery_keeps_only_final_local_increment_after_gap`.

Antes: `[100,None,40,40,30]`. Después: vivo, recuperación histórica
y publicación `[100,None,40,20,30]`. Con el turno 10 suministrado:
`[100,10,40,30,30]`.

### F-45 · Frontera comparable tras un retroceso · Corregido

Independiente de F-39. Tras 100, los pasos `140/40`, `120/10`,
`150/10`, `160/10` y sucesor 210 producían `[100,None,None]`,
linaje 100. El incremento válido `100→140` de 40 se contrastaba
contra la frontera de retroceso 120. El control con primer último
incremento 10 ya conservaba `[100,10,50]`, linaje 160.

Ahora solo se validan rangos comparables. Un retroceso reinicia el
rango pendiente y conserva el suelo demostrado. El sufijo final
independiente permanece. Captura actual, ambas vistas previas,
recuperación histórica y SQLite sintético coinciden.

Rutas: `revalidate_spans`, `_comparable_advance`, `capture()`,
`_apply_match`.

Pruebas: `test_f45_rollback_does_not_test_earlier_span_against_later_frontier`,
`test_f45_last_ten_control_keeps_independent_suffix`,
`test_f45_rollback_keeps_independent_suffix`.

Antes: `[100,None,None]`, linaje 100, con primer último 40. Después:
`[100,10,50]`, linaje 160, igual que el control de primer último 10.
Captura unitaria: base 150, fin 160, importe 10.

### F-43 · Reducción incremental acotada · Corregido

La captura de avisos crecientes válidos con último incremento 1 hacía
120, 816, 5984 y 152096 llamadas a `_span_fits_frontier` con 8, 16,
32 y 96 avisos. El recorrido era cúbico. La validación final corría
después del control de plazo existente.

Ahora captura y recuperación comparten una reducción incremental de
restricciones comparables. El dominio no consulta reloj ni E/S; la
aplicación pasa `visit=lambda: _check(deadline)` y traduce
`TimeoutError` a `codex_rollout_budget`. La recuperación omite una
segunda `revalidate_spans` cuando `revalidate_enriched_point` ya
comprobó los tramos. Los contadores de visita son deterministas. No
hay umbral de reloj. Se conservan F-29, F-45 y los controles de
repetición.

Visitas observadas en captura de producción: 9, 17, 33 y 97.

Rutas: `revalidate_spans`, `reset_constraint_visits`,
`constraint_visits`, `capture()`, `_apply_match`.

Pruebas: `test_f43_increasing_notices_use_linear_constraint_visits`,
`test_f43_final_validation_honors_processing_budget`,
`test_f43_originless_span_keeps_measured_cache_complements`.

Antes: 120 / 816 / 5984 / 152096. Después: 9 / 17 / 33 / 97. Un
`TimeoutError` en la revalidación final publica
`codex_rollout_budget`.

### F-44 · Lectura autenticada del ledger · Corregido

`_ledger_path` aceptaba el único `*.sqlite3` del directorio y seguía
un enlace a un respaldo sintético fuera del padre de artefactos,
devolviendo suelos 100 y 120. Ahora la lectura se ata al ledger
autenticado: `engine.sqlite3` bajo la raíz de estado, o `--db-path`
suministrado por el lanzamiento de confianza. No se siguen enlaces
ni se descubren candidatos ajenos. La lectura es de solo lectura y
no migra. Un ledger personalizado sigue admitido cuando el
lanzamiento lo nombra. El suelo y el origen devueltos alimentan la
captura congelada.

Rutas: `_ledger_path`, `_authenticated_ledger`, `_published_floor`,
`capture_codex_usage_safely`, `attempt_service` (`--db-path`),
`codex_attempt_runner`, `codex_implementer_attempt_runner`.

Pruebas: `test_f44_unrelated_and_linked_ledgers_do_not_supply_floors`,
`test_f44_explicit_default_and_custom_bindings_return_floor_and_origin`,
`test_f44_stale_backup_and_unavailable_authority_are_rejected`,
`test_f44_live_capture_uses_authenticated_predecessor_floor`.

Antes: un `backup.sqlite3` ajeno o un `engine.sqlite3` enlazado
devolvían 100 o 120. Después: esos casos no aportan suelo ni origen.
El enlace predeterminado devuelve suelo y origen 100; el ledger
personalizado solo los devuelve con `db_path` explícito, suelo y
origen 120. En vivo, la corrección ve suelo y origen 100 y acredita
40.

### F-39 · Dos sufijos disjuntos tras retrocesos internos · Bloqueado

Los casos de un solo retroceso siguen cerrados: con 160,
`[100,10,50]`; sin 160, `[100,None,60]`; linaje 160.

La variante pedida usa `_run_local_steps` con totales
`[100,170,210,240]`, stdout de sesión `[100,170,None,240]` o de
turno `[100,70,None,30]`, contadores omitidos en el primer fallo y
pasos en el índice 2 `150/10 → 180/10 → 190/10 → 160/10 → 200/10 →
210/10`. Captura de sesión y de turno, vista previa ordinaria y
recuperación histórica explícita publican `[100,70,10,30]`, linaje
210. Los tramos disjuntos `180→190` y `200→210` demuestran 10 cada
uno. El oráculo pedido es `[100,70,20,30]`, parcial 20 y linaje 220,
sin cargar ningún intervalo que cruce.

`independent_suffix` recorre los checkpoints desde el final y se
detiene en el primer punto incompatible con el suelo. Tras el
retroceso `190→160`, el único sufijo que queda entero por encima
del suelo es `200→210`. La captura congela base 200, fin 210,
importe 10.

`RolloutInterval.check` exige que el importe autenticado sea
`difference(end, base)`. Acreditar 20 con base 200 y fin 210 no
pasa esa validación. Acreditar 20 con base 180 y fin 210 cargaría
el cruce `190→160→200`. Fabricar una base, reinterpretar el recibo
v1, añadir un campo persistente o debilitar la conservación quedan
fuera de esta corrección.

Decisión necesaria: autorizar un campo persistente de segmentos
demostrados, o reinterpretar el importe del recibo para que deje
de ser `end - base`. Hasta entonces, el parcial publicado sigue
siendo 10. No se cambió producción para esta variante.

Prueba conservada: `test_f39_internal_rollback_keeps_independent_suffix`.

### Controles cerrados que se conservan

- F-32: ambos órdenes de retroceso conservan `[100,70,?,30]` y 200.
  La base local tras un hueco no se inventa al recorrer el prefijo
  autenticado del sucesor.
- F-33: turno `[100,70,10,20]`, linaje 200.
- F-34: S1 `[100,20,60]`.
- F-36: reviewer `[33,0,None]`.
- F-37: v1 `[100,None,None]`.
- F-38: las exclusiones del predecesor siguen autoritativas.
- F-40: la mutación de `turn-2` afirma el cambio de identidad; el
  replay conserva revisión e importe 10.
- F-41: el conflicto de categorías en el mismo punto es independiente
  del orden.
- F-28: `[100,20,60]`, también en recuperación histórica.
- F-02 / r15: un inicio ausente abierto sigue en
  `codex_rollout_attribution_gap`; el cierre verificado se conserva.

## I-01 · Identidad · Implementado

Solo se comparan cadenas causales autenticadas. Un stdout de sesión y
uno de turno siguen siendo alcances distintos cuando ambos tienen
observaciones. El almacenamiento de sesión derivado solo del rollout no
impone alcance de stdout. Un predecesor cerrado de ese tipo no bloquea
un sucesor de turno con stdout completo. Un predecesor abierto sí
conserva `codex_scope_changed`. Dos turnos independientes de 10 siguen
sumando 20. Cambiar sesión, rol o modelo no mezcla cadenas. Una tarea
ajena con identidad contradictoria no delimita el objetivo. La captura
lee el suelo solo del ledger autenticado del lanzamiento.

Rutas: `src/ai_dev_loop/scheduler/domain/codex_attribution.py`,
`src/ai_dev_loop/scheduler/domain/codex_usage.py`,
`application/codex_rollout.py`, `application/token_usage_capture.py`.

Pruebas: `test_s2_identity_mismatch_does_not_mix_chains`,
`test_rollout_only_session_does_not_override_turn_stdout_scope`,
`test_g3_repeated_event_does_not_double_count`,
`test_f19_partial_rollout_does_not_conflict_complete_turn_stdout`,
`test_f34_foreign_identity_mismatch_is_ambiguous`,
`test_f38_session_mismatch_cannot_authorize_later_delta`,
`test_f44_live_capture_uses_authenticated_predecessor_floor`.

## I-02 · Conservación · Implementado con limitación F-39

Cada intento aporta una sola contribución. El mínimo demostrado se
conserva a través de huecos y de un retroceso interno. En G1, 100 y 70
elevan el suelo comparable a 170; 150 cruza ese suelo y 180 no. En
F-39 de un solo retroceso no se recorta un exceso a posteriori ni se
estima el tramo que cruza. V1 no acredita 60 tras `100→80→140`.
Los dos sufijos disjuntos de la variante F-39 abierta no caben en el
recibo v1 actual; ver el bloqueo. Un turno no medido no se carga a la
corrección posterior.

Rutas: `ChainState`, `observe_chain_point`,
`internal_crossing_floor`, `independent_suffix`,
`infrastructure/codex_usage.py` (`_state_after`),
`application/usage_recalculate.py` (`_draft_chain_floor`).

Pruebas: `test_g1_floor_survives_unmeasured_attempts`,
`test_g1_turn_amounts_raise_session_comparable_floor`,
`test_g1_unmeasured_gap_keeps_two_hundred`,
`test_f37_v1_rollback_does_not_credit_sixty`,
`test_f39_internal_rollback_keeps_independent_suffix`,
`test_f46_unmeasured_turn_is_not_charged_to_later_correction`,
vectores G1.

## I-03 · Continuidad · Implementado

El mínimo demostrado y el cierre reutilizable se actualizan por
separado. Un cierre inferior al mínimo no sirve de base. Tras 150→180,
el 180 cerrado puede servir al sucesor sin acreditar el tramo dudoso.
S1 deja fuera los 30 ajenos y conserva 20 parciales + 60, también en
vivo. Un hueco global en el prefijo no se arrastra al sucesor cuando
una tarea histórica posterior ya cerró con contador. Un suelo
demostrado no sustituye un origen completo. Un cero medido conserva
continuidad. Un `turn_sum` incompleto tras un hueco no restaura un
origen exacto.

Pruebas: `test_g2_close_below_floor_is_not_reusable`,
`test_s1_foreign_span_keeps_local_twenty`,
`test_s1_foreign_thirty_stays_out`,
`test_f34_live_s1_keeps_local_twenty`,
`test_f31_g1_successor_stdout_uses_disputed_close`,
`test_f42_floor_alone_is_not_a_complete_origin`,
`test_f42_measured_zero_live_matches_recovery`,
`test_f46_recovery_keeps_only_final_local_increment_after_gap`,
`test_r25_retry_gap[global_close]`,
vectores S1.

## I-04 · Repetición · Implementado

Los avisos del mismo punto se combinan con `PointEvidence`, con
independencia del orden. Un conflicto entre últimos incrementos no elige
uno por llegada. Un conflicto de categorías absolutas en el mismo punto
se resuelve antes de clasificar un retroceso. Omitir una categoría o
`total_tokens` no crea un punto nuevo. P1 rechaza las seis
permutaciones y conserva 100.

Pruebas: `test_p1_impossible_cache_is_order_independent`,
`test_p1_six_orders_keep_one_hundred`,
`test_p3_compatible_notices_enrich_only_matching_span`,
`test_i04_distinct_tasks_are_not_permutation_equivalent`,
`test_f32_rollback_order_keeps_live_successor`,
`test_f41_same_point_category_conflict_is_order_independent`,
`test_f07_omitted_total_same_point_keeps_close`,
vectores P1.

## I-05 · Factibilidad · Implementado

Cada incremento local debe caber en el extremo absoluto y en el tramo
conocido. Se exigen `0 ≤ R+W ≤ I` y `0 ≤ Q ≤ O`. Un conflicto conserva
las restricciones de ambos avisos. Caché 22 rechaza; 23 deja el extremo
válido con últimos 10 y 50 en conflicto. Nunca se aceptan 3 lecturas
locales contra 2 acumuladas. Una cota inferior de caché no se trata
como instantánea exacta cuando el punto intermedio omite la categoría.
Las cotas de complemento sobreviven a una observación dispersa. Las
cotas retenidas de lectura y escritura deben caber juntas, también
cuando una cota arrastrada se combina con un incremento local
posterior. El enriquecimiento de stdout revalida esas restricciones
contra cada frontera medida comparable. Solo se contrastan rangos
comparables tras un retroceso.

Pruebas: `test_p2_joint_endpoint_constraints`,
`test_p3_endpoint_cache_cannot_accept_larger_local_read`,
`test_i05_category_complements`,
`test_i05_input_rollback_is_not_offset_by_output`,
`test_f29_historical_stdout_cache_rejects_larger_local_read`,
`test_f29_later_disjoint_reads_match_live_and_recovery`,
`test_f29_intermediate_frontiers_keep_span_constraints`,
`test_f31_carried_reads_plus_local_increment_match_live_and_recovery`,
`test_f31_sparse_cache_growth_keeps_one_thirty`,
`test_f31_impossible_complement_growth_is_rejected`,
`test_f31_joint_cache_feasibility_rejects_retained_bounds`,
`test_f45_rollback_keeps_independent_suffix`.

## I-06 · Cierre y cobertura · Implementado

La tarea objetivo se congela antes de limpiar el lector. Una cola vacía
no cambia importe, caché ni cobertura. T1 deja `100[3]` en vivo, vista
previa y SQLite. Cero medido y desconocido siguen distintos.
`last_token_usage` solo enriquece el importe entero cuando coincide con
él. El hueco de reviewer distingue 33, cero medido y desconocido. Un
inicio ausente abierto sigue en `codex_rollout_attribution_gap`; un
cierre verificado con turno identificado sigue anclando 210. Un
intervalo ya congelado no se sustituye por una relectura mutable.

Rutas: `application/codex_rollout.py::_interval` (`frozen_target`),
`_parse_recovered_tasks`, `application/codex_usage.py`.

Pruebas: `test_t1_empty_tail_freezes_closed_target`,
`test_t1_empty_tail_keeps_live_cache`,
`test_t2_duplicate_notices_do_not_shrink_demonstrated_amount`,
`test_f36_reviewer_gap_and_repeat_are_exact`,
`test_r15_only_a_verified_close_survives_a_missing_start`,
`test_f02_missing_task_boundary_only_uses_in_task_increments`,
`test_f40_materialize_keeps_frozen_worker_interval`,
vectores T1.

## I-07 · Reproducción · Implementado con limitación F-39

Con la misma evidencia, captura y recuperación coinciden por intento.
G1 exige igualdad exacta de 200, no un techo ≤210. El valor en vivo se
comprueba antes de la publicación sintética, también con `k=0`. F-33
de turno y F-39 de un solo retroceso coinciden en vivo, vista previa y
SQLite. F-41, F-42, F-45 y F-46 coinciden en captura y recuperación.
Replay no duplica hechos. La consulta sin `--include-codex-rollouts`
no abre sesiones. Restaurar y consultar SQLite conserva los importes
publicados. Un recapture que solo demuestra un hueco de cobertura no
se reclasifica como conflicto de integridad. La variante F-39 de dos
sufijos disjuntos sigue publicando el sufijo final 10.

Tras la corrección, los 38 vectores coinciden:

| Familia | Vivo actual | Vista previa y SQLite | Linaje |
|---|---|---|---|
| G1 sesión/turno, `k∈{0,1,2,5}`, actual | `[100,70,?×k,?,30]` | igual | 200 |
| G1 pre-31.2 | no aplica | `[100,70,?×k,?,30]` | 200 |
| P1 seis órdenes | `[100,?,?,?]` | igual | 100 |
| T1 | fila inicial `[100,3]` | fila inicial `[100,3]` | ver omisiones |
| S1 actual | `[100,20,60]` | `[100,20,60]` | 180 |
| S1 pre-31.2 | no aplica | `[100,20,60]` | 180 |

Pruebas permanentes: `tests/unit/scheduler/test_phase31_5_attribution_invariants.py`,
`tests/integration/test_phase31_5_attribution_invariants.py`.
Oráculos externos no versionados: `tests/integration/build/phase31-5/`.

## R-01 a R-05 · Conservados

La captura sigue autenticando prefijos y diagnósticos acotados. La
recuperación explícita sigue exigiendo `--include-codex-rollouts`.
`history-recalculate-v1` no abre sesiones. La publicación de prueba se
limitó a SQLite sintético. Identidad, privacidad, compatibilidad de
huellas y replay de 31.3/31.4 se revalidaron con la selección del plan.
No se reinterpretó un recibo ni se cambió una versión pública.

## Validación

Entorno: `TMPDIR=/tmp TMP=/tmp TEMP=/tmp`, repositorios, HOME, XDG,
`CODEX_HOME` y SQLite desechables, proveedores falsos.

```bash
uv run --extra dev python -m pytest -q -rs tests/unit/scheduler/test_phase31_5_attribution_invariants.py
# 172 passed

uv run --extra dev python -m pytest -q -rs tests/integration/test_phase31_5_attribution_invariants.py
# 100 passed

uv run --extra dev python -m pytest -q -rs tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/integration/test_phase31_5_codex_recovery.py
# 574 passed, 8 skipped

uv run --extra dev python -m pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_3_history.py
# 90 passed

uv run --extra dev python -m pytest -q tests/integration/test_phase31_1_usage.py -k 'failure_gap or stderr_only'
# 2 passed, 34 deselected

uv run --extra dev python -m pytest -q tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta or retry_gap or sdk_replay'
# 94 passed, 322 deselected

uv run --extra dev python -m pytest -q tests/integration/test_phase31_3_preview.py -k 'h01 or h02 or h03 or h04 or rollout or boundary or prefix or identity or fingerprint or sdk_replay'
# 33 passed, 247 deselected

uv run --extra dev python -m pytest -q tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py
# 55 passed

uv run --extra dev ruff check .
uv run --extra dev ruff format --check .
uv run --extra dev mypy src
uv run --extra dev python -m build --outdir "$(mktemp -d)"
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
# ruff, formato, mypy, sdist/wheel y MkDocs estricto correctos
```

Huellas de referencia comprobadas antes de usarlas:

```text
7da40259a5f4ae610473b59ae396b4a444aa29c88d97308d5d2bd5a663cd5191  test_audit_probe.py
e1f916340614bdcccfd0db70a85c6e7c253b2dc203b75f53f6ede4559914c072  test_contrast.py
```

```bash
# CHECKROOT/AUDIT_ROOT temporales, HOME/XDG/CODEX_HOME desechables
.venv/bin/python -m pytest -q -s --basetemp="$root/pytest" \
  tests/integration/build/phase31-5/test_attribution_vectors.py \
  tests/integration/build/phase31-5/test_audit_probe.py \
  tests/integration/build/phase31-5/test_contrast.py
# 63 passed
```

G1 en vivo, antes de publicar, tras la corrección:

- `G1-session-actual-k0`: `[100, 70, null, 30]`, linaje 200
- `G1-turn-actual-k0`: `[100, 70, null, 30]`, linaje 200
- `G1-turn-actual-k1`: `[100, 70, null, null, 30]`, linaje 200
- `S1-actual-absent` y `S1-actual-150`: `[100, 20, 60]`, linaje 180

F-28 histórico: parcial 20, linaje 180.
F-33 turno: `[100, 70, 10, 20]`, linaje 200.
F-39 con 160: `[100, 10, 50]`; sin 160: `[100, None, 60]`; linaje 160.
F-39 dos sufijos disjuntos: observado `[100, 70, 10, 30]`, linaje 210.
F-29 `150[27]`: `[100, None, None]`, linaje 100.
F-29 `150[29]`: `[100, 50, 60]`, linaje 210.
F-31 40 escrituras o 92 lecturas: `[100, 20, None]`.
F-31 37 escrituras: `[100, 20, 10]`.
F-42 cero medido: `[100, 0, 40, 70]`.
F-45 primer último 40 o 10: `[100, 10, 50]`, linaje 160.
F-46 hueco: `[100, None, 40, 20, 30]`; turno 10 suministrado:
`[100, 10, 40, 30, 30]`.
F-37 v1: `[100, None, None]`.
F-07 conflicto de sesión: linaje 130.
F-35 filas de validación: 139 / 283 / 571.
F-43 visitas: 9 / 17 / 33 / 97.

## Omisiones y pendientes

- No se ejecutó la suite global del repositorio; corresponde al gate de
  integración.
- No se ensayó el histórico real ni se publicó producción.
- Los 38 vectores y los dos archivos de referencia no se añadieron al
  staging.
- En T1 con cola vacía, el oráculo exige la fila inicial `100[3]`. El
  linaje en vivo de esos casos queda en 170 hasta la recuperación; no
  forma parte de ese oráculo de fila inicial.
- Un origen de rollout incompatible con el extremo de sesión, como un
  cierre 180 con salida 20 seguido de un sucesor sintético 210 con
  salida 0, permanece desconocido por discontinuidad. No se acredita
  ese sucesor.
- Los incrementos que cruzan un suelo o un retroceso interno siguen
  desconocidos. No se estiman.
- F-39 de dos sufijos disjuntos permanece bloqueado: acreditar 20
  exige un campo persistente nuevo o reinterpretar el recibo v1.
- La revisión independiente de staging no forma parte de esta entrega
  de corrección.
- No se declara cubierto ningún contrato pendiente.

## Archivos de esta continuación

Modificados o añadidos respecto de la base:

- `src/ai_dev_loop/scheduler/domain/codex_attribution.py`
- `src/ai_dev_loop/scheduler/domain/codex_usage.py`
- `src/ai_dev_loop/scheduler/application/codex_rollout.py`
- `src/ai_dev_loop/scheduler/application/codex_rollout_recovery.py`
- `src/ai_dev_loop/scheduler/application/codex_usage.py`
- `src/ai_dev_loop/scheduler/application/token_usage_capture.py`
- `src/ai_dev_loop/scheduler/application/usage_ingestion.py`
- `src/ai_dev_loop/scheduler/application/usage_recalculate.py`
- `src/ai_dev_loop/scheduler/application/attempt_service.py`
- `src/ai_dev_loop/scheduler/codex_attempt_runner.py`
- `src/ai_dev_loop/scheduler/codex_implementer_attempt_runner.py`
- `src/ai_dev_loop/scheduler/infrastructure/codex_usage.py`
- `tests/unit/scheduler/test_phase31_5_attribution_invariants.py`
- `tests/integration/test_phase31_5_attribution_invariants.py`
- `archive/implementation-history/findings/phase-31-5-attribution-invariants-findings.md`

## Corrección directa tras la sexta revisión

La entrega del implementador se conservó en el índice. Esta sección recoge
las comprobaciones posteriores y actualiza los resultados de F-29, F-30,
F-31 y F-44. Incluye la suite global que antes figuraba como pendiente. La base
sigue siendo `335df85`. Se validó en la Beelink con proveedores simulados,
directorios temporales y datos sintéticos. El esquema sigue en la versión 24.
El run se mantuvo sin cambios y el histórico quedó sin publicar.

En la primera corrección se añadieron 21 casos parametrizados. Sobre el
parche del implementador fallaron 15 y pasaron los 6 controles positivos. Con la corrección pasaron
los 21. Las 309 pruebas unitarias de los dos módulos de 31.5 también
pasaron e incluyen los 9 casos nuevos de SQLite.

| Hallazgo y prueba permanente | Resultado anterior | Comportamiento comprobado |
|---|---|---|
| F-29 · `test_f29_each_checkpoint_owns_only_subsequent_reads` | Se acreditaban 50 y 60 con 27 lecturas finales o con un complemento insuficiente. | Desde 23 lecturas, dos avances de 3 exigen 29. Los finales incompatibles de 27 y 44 lecturas quedan en `[100, ?, ?]`. Los controles 29 y 39 conservan `[100, 50, 60]`. |
| F-30 · `test_f30_distant_change_invalidates_warm_chain` | Se acreditaban 30 tras una escritura externa y se perdían 30 tras deshacerla. | Un antecedente confirmado en 170 impide restar desde 150. Si se revierte la escritura por transacción o savepoint se conservan 30. La reconstrucción en frío da el mismo resultado. |
| F-31 · `test_f31_sparse_categories_use_each_increment_once` | Se aceptaban 92 lecturas pese al mínimo de 93. Con dos incrementos de 3 se rechazaban 44 escrituras compatibles. | En vivo y en recuperación histórica, 92 se rechaza y 93 conserva 10. Con 140 entradas, 96 lecturas mínimas permiten 44 escrituras y se conservan 20. Con 45 queda desconocido. |
| F-44 · `test_f44_literal_database_path_is_always_read_only` | Con caracteres de URI se leía otra base, se perdía el valor o se creaba un archivo truncado. | Con `#`, `?` y `%23`, exista o no un vecino, se lee 120 de la base elegida. El contenido original no cambia ni se crea el vecino. |

En `codex_attribution.revalidate_spans` cada avance aporta una vez los
mínimos de categorías y complementos. Se comprueba su compatibilidad
antes de incorporar la nueva medida exacta. El cierre enriquecido con
stdout no añade otro avance. En `infrastructure.codex_usage` se limita
la reutilización entre escrituras a un prefijo de contadores cerrados de
sesión. Se comprueban el final del registro de revisiones, la selección
activa y la ausencia del antecedente pendiente cuando corresponda.
Las cadenas con huecos mutables se reconstruyen desde SQLite. En
`token_usage_capture._published_floor` la ruta validada se convierte en
URI con `Path.as_uri()` antes de aplicar `mode=ro`.

### Regresiones detectadas en la integración

La primera tanda se interrumpió al confirmar dos regresiones de 31.5
en las pruebas existentes de 31.2. Se compararon tres ejemplos idénticos
en la base, el parche original y la corrección. Los tres pasaron en la
base, los tres fallaron con el parche original y volvieron a pasar con
la corrección. Se conservaron las expectativas de 31.2.

- `test_r01_r20_launch_evidence[bootstrap_implicit-IMPLEMENTER]` recibía
  `[100, 40]` en lugar de `[100, ?]`. Si falta el identificador de turno,
  `codex_rollout._interval` conserva como mínimo el cierre acreditado
  solo por stdout. En `codex_usage.materialize`, volver a localizar la
  tarea en el rollout no basta para completar un intervalo que quedó
  incompleto con un hueco en el prefijo.
- `test_r01_after_close[foreign-True-IMPLEMENTER]` recibía `[140]` en
  lugar de `[?]` e `intermediate-False-REVIEW` recibía `[100, 40]` en
  lugar de `[100, ?]`. Una tarea sin medición local ya no absorbe un
  avance global posterior al cierre al restaurar el estado congelado.

En la siguiente pasada, dos órdenes de avisos en F-07 revelaron una
regresión de la corrección de F-31. Con 160 entradas, 20 salidas y 4
tokens de razonamiento, el siguiente contador de 210 entradas y 0
salidas pertenece a otro tramo. Volver a imponer el mínimo anterior de
4 impedía recuperar la contribución previa de 10 con 1 de razonamiento.
El cierre solo recupera el mínimo previo si avanzan los contadores
comparables. La cadena comprueba la continuidad por separado.
Se añadieron `test_f31_reasoning_floor_stops_at_output_reset` y
`test_f31_reasoning_floor_still_applies_to_comparable_output`. Antes
del ajuste fallaba el primer caso y pasaba el segundo. Después pasan los
dos y las ocho variantes de F-07 con razonamiento.

### Integración en la Beelink

Se comparó el parche original de 15 archivos con la copia de la sexta
revisión. Su SHA-256 fue
`ef952c7bc7d3946ae9e3efd2ce9e4c6b602b1b61631ff978ee4c6ca45a1990b8`.
El código y las pruebas se comprobaron en copias separadas de la base.
Se usaron Python 3.11, el extra de desarrollo y el SDK de Cursor 1.7.0.
La primera copia necesitó los objetos Git para extraer los escritores
históricos y los paquetes locales para la instalación sin conexión.

Comandos principales en los entornos desechables

```bash
uv sync --offline --frozen --extra dev --extra cursor-sdk --python 3.11
python -m pytest -p no:cacheprovider --collect-only -q
python -m pytest -p no:cacheprovider -q -rfEs --tb=short --durations=10
ruff check .
ruff format --check .
mypy src
mkdocs build --strict --site-dir "$destino"
python -m build --outdir "$paquetes"
(cd dashboard-web && npm ci --offline --no-audit --no-fund)
(cd dashboard-web && npm run typecheck && npm test -- --run --maxWorkers=2)
(cd dashboard-web && npm run build && npm run e2e)
```

- Se distribuyeron los 3.915 identificadores de pytest de la pasada
  completa en diez grupos sin solapamiento. Hubo 3.896 aprobaciones,
  9 fallos y 10 omisiones. Tras el ajuste del reinicio se repitieron
  los fallos y las pruebas afectadas. Los dos casos unitarios nuevos
  elevaron la colección a 3.917. Se verificó por identificador que el
  único cambio en la colección eran esos dos casos.
- Las 311 unitarias de 31.5 pasaron. De 115 casos de integración
  seleccionados después del último ajuste, 111 pasaron y 4 se
  omitieron por diseño. Los dos órdenes de F-07 ya pasan.
- Seis fallos de plazos o contención del SDK, capacidad y SQLite
  pasaron al repetirlos con menos carga. El servidor de prueba
  heredaba `SIGINT` ignorada al arrancar en segundo plano. Pasó al
  ejecutarlo con las señales normales. El caso que necesitaba un
  directorio ajeno a Git pasó en `/var/tmp`. En esta máquina,
  `/tmp` pertenece a un repositorio. No se cambiaron los límites ni
  las aserciones.
- El recuento consolidado por identificador fue de **3.908 aprobadas,
  9 omitidas y 0 fallos pendientes**. Incluye 2.067 unitarias y 1.841
  de integración aprobadas. Ocho variantes de F-07 se omiten
  explícitamente porque la tercera notificación en conflicto se prueba
  con caché. La otra omisión requiere una instantánea privada del
  incidente de preflight del SDK que no se suministró.
- Los tres archivos independientes se ejecutaron mediante
  `python -m pytest -q -s` con raíces privadas de prueba. Pasaron
  los 38 vectores de atribución, 13 casos de auditoría y 12 de
  contraste. Se comprobaron las huellas de las referencias y se
  verificaron los importes de los vectores contra el oráculo original.
- Ruff pasó en los 471 archivos comprobados y mypy en 242 archivos
  fuente. Pasaron MkDocs estricto, la construcción de sdist y wheel,
  la validación de dependencias y las comprobaciones sin conexión en
  una instalación temporal de Python 3.12 con JSONL y SQLite.
- El Dashboard pasó la comprobación de tipos, las 104 pruebas de
  Vitest y la compilación. Los archivos generados coincidieron con
  los versionados. C266-3 agotó una espera y en otra ejecución mostró
  una edad distinta de la última lectura. Pasó aislada y la última
  ejecución completa de Playwright pasó las 21 pruebas sin cambios
  en el Dashboard.

### Alcance pendiente

En una reproducción adicional de nueve variantes de la revisión 6, ajena
a la suite permanente y al contraste de 63 casos, pasaron siete. F-45
con retroceso interno conservó `[100, 10, 50]` en ambas variantes.
Persisten dos discrepancias conocidas fuera de los cuatro cambios pedidos.

- F-39 deja 10 de los 20 tokens esperados cuando hay dos sufijos disjuntos.
  El resultado fue `[100, 70, 10, 30]` tanto en vivo como al recalcular.
- F-42 atribuye 20 en vivo frente a 30 al recalcular tras dos huecos
  consecutivos en modo por turno. El resultado sintético persistido
  coincide con el recálculo.
- F-35 conserva el coste de reconstruir la cadena cuando cada lectura se
  hace en un proceso nuevo. En 64 lecturas sucesivas en frío hubo 4.480
  consultas SQL acumuladas. La prueba verifica los importes y no impone
  un umbral temporal.

El scheduler sigue con seis revisiones de Astra. Esta verificación cubre
la corrección manual. La instalación en la Beelink y la publicación del
histórico real quedan pendientes de una decisión independiente.
