# Fase 31.2 — Consumo de fallos

[Plan común y decisiones](phase-31-token-accounting.md) · [Prompt](prompt_phase-31-2-failed-usage.txt) · Requiere [31.1](phase-31-1-codex-deltas.md) aceptada

## Objetivo

Capturar el uso verificable de fallos, cancelaciones y timeouts de Codex y Cursor. Evitar que el reintento vuelva a contar lo recuperado. Mantener desconocido el consumo que carece de prueba.

## No objetivos

No estimar tokens por duración, mensajes o tamaño de texto. No convertir cada fallo en consumo cero ni prometer que todos los proveedores entregarán cifras.

## Alcance

Cerrar el circuito desde runners y conciliación hasta la contribución de 31.1 y sus consultas. Añadir un adaptador numérico local para Codex y reutilizar la captura y conciliación SDK de Cursor.

## Fuera de alcance

Sin cambios de política de cuotas, timeouts, reintentos, clasificación de errores, reservas, limpieza ni hooks. Sin un nuevo comando público. Ninguna operación sobre producción, llamada real a modelos, instalación, modificación de timers, retención, credenciales, Git externo o configuración del scheduler.

## Contexto requerido

Verificar D-01–04 y el camino real de `attempt_service`, `tick`, `abort`, `cursor_sdk_reconciliation`, `cursor_sdk_no_progress`, recuperación de implementer y reviewer, runners y `usage_ingestion`. Inspeccionar `capture_cursor_usage_evidence_safely`, `capture_codex_usage_safely` y tests de ingesta 30.1. En el formato reciente `turn.started` no identifica por sí solo el turno. El rollout local contiene `task_started`, `token_count` y límites de tarea. `task_complete` puede aparecer incluso en un fallo. Verificar estas dependencias en el código aceptado y los tests antes del cambio. Ante una discrepancia que altere la seguridad o el contrato, documentarla y detener solo el trabajo dependiente.

## Reglas y skills de Cursor

Aplicar íntegramente «Reglas compartidas y fuentes» del plan común, incluido AGENTS.md, las diez reglas de .cursor/rules/ y las skills de planificación, documentación y revisión allí identificadas. Leer docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md, ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. DUX-06/09, sin cambios visuales.

## Límites de arquitectura

Fuentes locales no confiables. Vincularlas solo a una identidad ya autenticada. Resolver el origen bajo la raíz privada válida del proveedor, sin seguir enlaces fuera de ella ni leer bases Codex. Limitar tamaño, tiempo, prefijo estable y registros. Procesar en memoria solo la lista permitida de identificadores técnicos, límites y contadores. No copiar conversaciones ni contenido de herramientas. Guardar bajo protección únicamente evidencia numérica mínima, procedencia, límites y hashes. Nunca usar un digest recién calculado para inventar un vínculo de propiedad.

## Plan de implementación

- **F-01 · Codex.** Integrar en ambos runners y en la liquidación posterior si el proceso terminó antes de publicar. Verificar sesión exacta, intento, modelo cuando conste, atribución del turno, ventanas de ejecución y orden sin solapes. Usar límites previos y posteriores verificables del mismo turno. Aceptar solo correspondencia única. Validar prefijos y extensión posterior del archivo. No buscar por texto, directorio de trabajo, proximidad horaria sola ni sesión más reciente.
- **F-02 · Contadores.** Procesar `event_msg/token_count` con `info.total_token_usage`, contrastar `last_token_usage` cuando exista sin sumar ambos ni repetir actualizaciones de cuota con el mismo acumulado. Excluir registros globales, ajenos o de otra tarea. Cruzar con `turn.completed.usage` si existe. Computar intervalos disjuntos. Ante límites incompletos conservar solo el mínimo demostrable como partial. Sin valor, unknown. Cero requiere evidencia positiva de cero. El estado del agente y la cobertura de tokens son independientes.
- **F-03 · Cursor.** Reconciliar stream y resultado nativo del mismo agent/run del SDK con identidad, journal y publisher autenticados. Un resultado acumulado y sus partes aportan una vez. Si el terminal falta, conservar eventos de uso completos y distintos como partial. Reconciliar evidencia tardía sin sumar el mismo tramo dos veces. Un envío acreditado sin uso queda unknown. Un preflight probado sin envío queda not_applicable. Conservar la distinción entre turno lógico, sucesor de inferencia y worker de lectura. No consultar el SDK en lecturas públicas.
- **F-04 · Interrupción.** Cubrir cierre normal y por error, espera de capacidad, fallo de filtro del proveedor, timeout, abort, conciliación y crash entre publicación e ingesta. Al finalizar el proceso y con autoridad válida, materializar aunque falte la salida final. Reintentar la deuda estadística de manera acotada sin invocar agentes. Si la propiedad es incierta, respetar el hold normal. Sin evidencia suficiente, conservar diagnóstico tipado y el original. No impedir el flujo de recuperación ni alterar la retención para capturar tokens.

## Criterios de prueba

Añadir `tests/unit/scheduler/test_phase31_2_evidence.py` y `tests/integration/test_phase31_2_failures.py` con workers y SDK falsos, reloj y barreras deterministas.

- **F-01/02.** Éxito a 100, fallo hasta 140 y reintento a 210 dan 100, 40 y 70. Dos fallos consecutivos y un último fallo sin reintento siguen visibles. Probar ambos roles, cuota, filtro, evento repetido, último contador sin cambio, cero probado, sin contador, prefijo truncado, extensión entre lecturas, mismatch de sesión, tareas simultáneas, enlace externo, JSON malformado y presupuesto agotado. Afirmar redacción con valores señuelo.
- **F-03.** Stream 12 + 8 y final 20 dan 20. Stream parcial 12 seguido por evidencia completa 20 da 20 al final. Probar `resource_exhausted`, cancelación con actividad sin usage, preflight sin envío y dos publicaciones de una conciliación. Ninguna de ellas inventa tokens.
- **F-04.** Matar el worker simulado antes del resultado, conciliar después de reiniciar, repetir el tick y comprobar por CLI y SQLite el total, el mismo estado operativo y el número exacto de invocaciones. Forzar fallo transitorio de escritura sin perder el contador previo. Verificar que el SDK falso no recibe envíos por una recuperación puramente contable.

## Validación

En aislamiento, añadir los archivos de prueba nuevos indicados, ejecutar y registrar los resultados. Adaptar rutas solo si cambiaron, conservando cobertura.

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_2_evidence.py tests/integration/test_phase31_2_failures.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase25_4_token_usage.py tests/integration/test_phase25_8_sdk_no_progress.py tests/unit/scheduler/test_phase27_2_implementer_capacity.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Documentar los cambios en CLI, estado o estadísticas donde apliquen. Adjuntar evidencia por contrato en `archive/implementation-history/findings/phase-31-2-findings.md`. Distinguir ejecutado, fallido y pendiente. Falta de comportamiento o test obligatorio implica fase incompleta. La suite global corresponde al gate posterior de integración.

## Riesgos y recuperación

Si un formato cambia o ya no hay sesión local, mantener los incrementos independientes verificables y marcar el resto. No reutilizar el último éxito como límite del intento siguiente si en medio hubo consumo no atribuido. Una publicación tardía debe recalcular los intervalos afectados como unidad.

## OpenQuestions

Tras la aprobación de las decisiones del plan común, ninguna adicional para esta fase. Hasta entonces, bloquear las acciones dependientes. La aprobación de implementación sigue separada del permiso de mantenimiento.

## Prompt de entrega

Copia del archivo asociado para conservar el encargo aunque Git ignore los prompts locales.

```text
Implementa solo 31.2 según archive/implementation-history/plans/phase-31-2-failed-usage.md y su contrato compartido phase-31-token-accounting.md. Capturar el uso verificable de fallos, cancelaciones y timeouts de Codex y Cursor. Evitar que el reintento vuelva a contar lo recuperado. Mantener desconocido el consumo que carece de prueba.

Verifica prerrequisitos y OpenQuestions antes del trabajo dependiente. Sigue AGENTS.md, las reglas y skills del plan, docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md y las reglas ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. Conserva identidad, artefactos y hechos anteriores. No actúes en producción, no instales el driver ni ejecutes proveedores reales. Añade las pruebas automáticas indicadas y ejecuta los contratos y regresiones afectados en aislamiento. Reserva la suite completa para integración. Informa por ID rutas reales, pruebas, comandos exactos, resultados y pendientes. No amplíes permisos Git.
```
