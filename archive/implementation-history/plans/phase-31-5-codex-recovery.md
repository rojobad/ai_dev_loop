# Fase 31.5 — Recuperar intervalos de Codex

[Plan común](phase-31-token-accounting.md) · [Prompt](prompt_phase-31-5-codex-recovery.txt) · Requiere [31.4](phase-31-4-history-publication.md) aceptada

## Objetivo

Atribuir una sola vez el consumo demostrable de Codex que falta en intentos fallidos y en los éxitos que los siguen, incluidos los intentos antiguos que no guardaban los dos extremos. Poder explicar cada hueco restante sin perder los hechos originales. El operador ha aprobado las tres decisiones de diseño del plan común. El ensayo y la publicación del histórico real se autorizan por separado.

## No objetivos

La entrega es código probado, documentación y evidencia sintética. No es preciso cerrar todos los huecos para aprobar. Es obligatorio recuperar los casos demostrables de las pruebas. La falta de pruebas de atribución no equivale a cero.

## Alcance

- Captura de Codex para implementer y reviewer, arranque, resume, reintento, fallo, cancelación y sucesores. Conservar la identidad exacta de sesión y de tarea.
- Extender la operación administrativa existente con `scheduler usage-recalculate --all --check --include-codex-rollouts`. La misma opción explícita en `--all --apply --expected-digest SHA256` liga la aprobación a esa propuesta. `--resume JOB_ID` conserva la selección congelada. La reversión conserva su interfaz y no requiere reabrir sesiones. Sin la opción, mantener la vista previa anterior y cero accesos nuevos a sesiones.
- Conservar la contabilidad validada de Cursor CLI y SDK, la compatibilidad con SDK actualizado y las consultas desde SQLite. Incluir ayuda, esquema de salida si procede, diagnósticos y guía de operación.

## Fuera de alcance

Sin acceso a producción ni a sesiones, credenciales, artefactos o backups reales del operador. No cambiar permisos ni relajar comprobaciones de propiedad o integridad. Sin lectura de bases de Codex, exploración de conversaciones no vinculadas, proveedores reales, nuevo servicio, cambios de timer, instalación, retención, YAML raíz, reglas, skills o diseño visual. Sin staging manual, commit, push, PR o merge. El scheduler gestiona staging y revisión.

## Contexto requerido

Verificar en el checkout la base aceptada de [31.1](phase-31-1-codex-deltas.md), [31.2](phase-31-2-failed-usage.md), [31.3](phase-31-3-history-preview.md) y 31.4, con esquema 24, así como la compatibilidad de Cursor de `d31674d`. Contrastar código, ayuda, esquemas y pruebas. Si falta una dependencia o contradice la seguridad acordada, aportar evidencia y detener el trabajo dependiente.

La ventana auditada del 15 al 22 de diciembre de 2026, con corte a las 18:47:39 UTC−4, orienta la prueba posterior. En 216 intentos de 40 sesiones de Codex, 183 tenían 415.949.522 tokens atribuibles. Quedaban 18 fallos con 36.385.406 y 15 éxitos posteriores con 60.384.682. La diferencia a contrastar es 96.770.088, para un total de referencia de 512.719.610. Un fallo tuvo incremento cero y el último sumó 2.069.078. No fijar estos números en código, extrapolarlos a todo el ledger ni sumarlos a acumulados que ya contienen esos fallos.

En 31.4 solo el primero de ocho intentos de revisión conservó `usage_window_start`. En la Beelink se observaron raíz y subdirectorios de Codex con modo 0775, archivos 0664 y umask 0002. El lector restringe la raíz y rechaza escritura de grupo. Una excepción en `anchor` puede volver antes de guardar el inicio del intervalo. Reproducir con árboles temporales y verificar cada causa por separado. Registrar una hora por sí sola no autentica el límite.

## Reglas y skills de Cursor

Leer `AGENTS.md`, el apartado «Reglas compartidas y fuentes» del plan común y las diez reglas `.cursor/rules/ai-dev-loop-*.mdc` de governance, orchestrator-contracts, state-and-schema-contracts, loop-and-resume-contracts, abort-contracts, codex-review-contracts, global-integrations-contracts, docs-acceptance-contracts, dashboard-contracts y dashboard-refinements-contracts. Aplicar `.agents/skills/create-cursor-plan/SKILL.md`, `.agents/skills/ai-dev-loop-docs-acceptance-governance/SKILL.md` y, para el reviewer independiente, `.agents/skills/review-staged-ai-dev-loop-execution/SKILL.md`.

Leer `docs/referencia/cli.md`, `docs/referencia/configuracion.md`, `docs/referencia/dashboard.md`, `docs/referencia/dashboard-ux.md`, `docs/operacion/estado-artefactos.md`, `docs/operacion/seguridad-privacidad.md` y `docs/operacion/respaldo-estadisticas-sqlite.md`. Respetar DUX-06/09, la cohorte y las consultas existentes.

## Límites de arquitectura

Seguir en `src/ai_dev_loop/scheduler/application/` las rutas de producción de `attempt_service.py`, `codex_rollout.py`, `codex_usage.py`, `token_usage_capture.py`, `usage_ingestion.py`, `usage_recalculate.py`, `usage_publication.py` y `token_usage_query.py`. Reutilizar la atribución de dominio y la infraestructura de evidencia y SQLite. Mantener las consultas ajenas al sistema de archivos del proveedor. Guardar únicamente valores numéricos, clasificación, identificadores opacos y evidencia mínima de límites y huellas. No persistir ni mostrar líneas, conversaciones, prompts, IDs de sesión, rutas privadas, variables de entorno ni excepciones sensibles.

## Plan de implementación

- **R-01 · Captura y diagnóstico.** Congelar la ventana de lanzamiento antes de una salida temprana cuando sea posible y conservar el diagnóstico acotado si no se puede obtener un prefijo seguro. Distinguir fuente ausente, permisos inseguros, exceso de límites, corrupción y atribución incompleta. No alterar éxito, identidad, recuperación ni el uso ya demostrado por otras fuentes. Probar con una raíz privada admitida y con la réplica insegura de la Beelink. Documentar cómo evaluar y corregir permisos por decisión del operador, sin modificación automática.
- **R-02 · Recuperación explícita.** Partir exclusivamente de sesiones autenticadas que figuran en el ledger y sus artefactos autorizados. En ausencia de `usage_prefix` o marca de inicio de 31.2, exigir identidad exacta, rol, modelo y cadena de intentos consistentes, con fronteras inequívocas de tarea, lanzamiento, cierre y contadores. Combinar esa evidencia con la intención y el resultado congelados. Nunca emparejar solo por hora, proximidad, nombre o posición. Reutilizar la lectura local confinada por descriptor, propiedad, permisos, unicidad, tipo, profundidad, bytes, entradas, registros y tiempo. Evitar recorridos repetidos sin límite por intento. No seguir enlaces ni aceptar rutas arbitrarias.
- **R-03 · Atribución.** Reconciliar `event_msg/token_count` y `info.total_token_usage` con los contadores por turno, stdout, prefijos y observaciones ya verificadas. No sumar `last_token_usage` al acumulado. Deducir solo diferencias no negativas demostradas entre extremos de la misma cadena, también para el fallo final, varios fallos y cambios de run. Conservar categorías disjuntas, caché, razonamiento y cero explícito. La repetición de un evento o de una captura no duplica el consumo. Ante ambigüedad, actividad ajena, retroceso, intervalos solapados o discrepancia, conservar hechos y excluir la parte no demostrable. Retomar la resta entre los siguientes extremos ciertos sin cargar el hueco al éxito posterior.
- **R-04 · Reproducibilidad.** Extender las huellas de 31.3 y 31.4 con el modo, versión de algoritmo, dependencias opacas, tamaño y digest del prefijo exacto utilizado, límites y contadores. Fijar el corte para que un append posterior ajeno no se atribuya al pasado. Revalidar las dependencias al construir, reanudar y en la frontera de activación. Truncado, sustitución, alteración o desaparición de evidencia requerida impiden activar y producen el conflicto durable correspondiente. Preservar lectura y replay de recibos anteriores, versiones, reintento idempotente, reversión y restauración sin fuentes. Mantener separado el original. Ningún resultado parcial es público.
- **R-05 · Evidencia y operación.** Mostrar en texto y JSON el original, el incremento ya probado, el recuperado, los desconocidos y los motivos, sin duplicar aportes. Mantener la paginación y la cobertura por intento, rol, modelo, run, linaje y secuencia. Documentar CLI, límites, derechos necesarios, verificación en copia aislada, conservación de fuentes y restauración SQLite. Reservar el ensayo real y la aprobación de una propuesta concreta para el operador después de la integración.

## Criterios de prueba

Añadir `tests/unit/scheduler/test_phase31_5_codex_recovery.py` y `tests/integration/test_phase31_5_codex_recovery.py`. Usar HOME, XDG, CODEX_HOME, repos y SQLite temporales, sesiones y procesos simulados. Probar el camino real de lanzamiento, ingesta, CLI y consultas con resultados esperados independientes del evaluador.

- **R-01.** Ambos roles y primer intento frente a resume, modos 0700/0600 y 0775/0664, prefijo ilegible o parcial, límites agotados y stdout válido. Sin chmod del producto ni filtraciones. Un diagnóstico no sustituye a la evidencia.
- **R-02.** Recuperación positiva de un histórico anterior a 31.2 sin prefijo ni marca privada pero con asociación de tarea inequívoca. Sin la opción no se abre el árbol. Probar sesión, rol o modelo ajeno, tarea intercalada, vínculos ambiguos, archivo duplicado, enlace simbólico, hardlink, fuente cambiada y marcador malformado. Acreditar ausencia de accesos al contenido de sesiones ajenas y de texto sensible en salidas y hechos.
- **R-03.** Acumulados 100 → fallo 140 → éxito 210 producen aportes 100 + 40 + 70 y total 210. Probar fallo final, cero medido, cuota, cancelación, fallos consecutivos, eventos repetidos, cambio de run en la misma sesión, hueco y recuperación ulterior, categorías opcionales y conflicto con hechos existentes. Conservar el consumo Cursor sin cambios.
- **R-04.** Ejecutar en aislamiento check, apply, interrupción, resume, repetición y reversión. Verificar digest determinista entre páginas y lotes, rechazo de otra opción o digest, append posterior, mutación de prefijo antes de activar y carrera con otro escritor. Ninguna publicación parcial ni pérdida de originales o aportes posteriores. Verificar compatibilidad con trabajos y recibos previos.
- **R-05.** Probar ayuda, códigos de salida, texto y JSON, uso directo y de secuencia, linaje, cobertura y lecturas compartidas con el Dashboard. Restaurar solo SQLite sin SDK, sesiones ni artefactos y contrastar importes, categorías y estado activo. Verificar que el ensayo no migra ni modifica las fuentes.

## Validación

Ejecutar en aislamiento los contratos nuevos y las regresiones afectadas. Ajustar rutas solo si cambiaron, manteniendo la cobertura.

```bash
export TMPDIR=/tmp TMP=/tmp TEMP=/tmp
uv run --extra dev python -m pytest -q tests/unit/scheduler/test_phase31_5_codex_recovery.py tests/integration/test_phase31_5_codex_recovery.py
uv run --extra dev python -m pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/unit/scheduler/test_phase31_2_evidence.py tests/unit/scheduler/test_phase31_3_history.py
uv run --extra dev python -m pytest -q tests/integration/test_phase31_2_failures.py -k 'failure_and_successor or reviewer_quota or stdout_gap or endpoints or fallback_successor or reasoning_delta'
uv run --extra dev python -m pytest -q tests/integration/test_phase31_3_preview.py -k 'h01 or h02 or h03 or h04 or rollout or boundary or prefix or identity or fingerprint'
uv run --extra dev python -m pytest -q tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py
uv run --extra dev ruff check .
uv run --extra dev ruff format --check .
uv run --extra dev mypy src
uv run --extra dev python -m build --outdir "$(mktemp -d)"
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Tras correcciones repetir las pruebas fallidas y afectadas. Reservar la suite global para integración. Registrar por ID en `archive/implementation-history/findings/phase-31-5-findings.md` rutas reales, tests, comandos, resultados exactos, límites, riesgos y pendientes. Un contrato obligatorio sin comportamiento o sin su prueba continúa pendiente.

## Riesgos y recuperación

Si no es posible confiar en los permisos o en la identidad, explicar la exclusión y conservar los originales. Si el corte cambia, exigir un ensayo nuevo. Tras una activación sintética fallida, comprobar el recibo y la selección antes de reintentar. Revertir por versión y preservar las escrituras posteriores. No restaurar físicamente sobre un estado más reciente. Una autorización para implementar no permite publicar el histórico.

## OpenQuestions

None.

## Prompt de entrega

Copia exacta del prompt local que Git ignora.

```text
Implementa solo la fase 31.5 del plan archive/implementation-history/plans/phase-31-5-codex-recovery.md. El operador aprobó las tres decisiones de diseño de phase-31-token-accounting.md. Recupera únicamente incrementos de Codex demostrables, también en fallos y sucesores. Extiende la vista previa y la publicación versionada para ensayarlas exclusivamente con datos sintéticos. Conserva los originales y los controles de privacidad. No publiques el histórico real.

Verifica los prerrequisitos y detente ante OpenQuestions antes de cualquier cambio dependiente. Sigue AGENTS.md, las diez reglas de .cursor/rules/ y las skills de planificación, documentación y revisión enumeradas en el plan, docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md y ambas reglas del Dashboard. No cambies permisos, configuración, servicios ni instalaciones. No uses sesiones reales, proveedores reales ni el ledger del operador. Sin acciones Git manuales. Añade y ejecuta las pruebas automatizadas por contrato, con regresiones afectadas y la suite global reservada a integración. Entrega para R-01 a R-05 las rutas reales, pruebas, comandos, resultados exactos y pendientes.
```
