# Fase 31.1 — Codex por intento

[Plan común y decisiones](phase-31-token-accounting.md) · [Prompt](prompt_phase-31-1-codex-deltas.txt) · Primera fase

## Objetivo

Corregir el doble conteo de Codex para reviewer e implementer. Atribuir el incremento de cada intento a su sesión exacta y demostrarlo en CLI, API y Dashboard.

## No objetivos

No reconstruir todo el histórico, extraer rollouts de fallos ni rediseñar los gráficos.

## Alcance

Nuevos intentos y sucesores, esquema aditivo, lecturas públicas coherentes, compatibilidad de bases y fixtures anteriores. No añadir comandos operativos en esta fase.

## Fuera de alcance

No reescribir hechos v1 ni alterar la semántica de los turnos independientes de Cursor. No aplicar recálculos históricos. Ninguna operación sobre producción, llamada real a modelos, instalación, modificación de timers, retención, credenciales, Git externo o configuración del scheduler.

## Contexto requerido

Revisar `scheduler/{codex_attempt_runner,codex_implementer_attempt_runner}.py`, `application/{token_usage_capture,usage_ingestion,token_usage_query}.py`, `domain/{token_usage,usage_facts}.py`, `infrastructure/sqlite_store.py` y migraciones 21/22. Contrastar con tests 25.4, 29.1 y 30.1–3. `capture_codex_usage_safely` acepta `turn.completed`. `_aggregate_scope` suma las observaciones. El Dashboard usa `collect_direct` y valida literalmente `provider-usage-v1` en Python y TypeScript. Verificar estas dependencias en el código aceptado y los tests antes del cambio. Ante una discrepancia que altere la seguridad o el contrato, documentarla y detener solo el trabajo dependiente.

## Reglas y skills de Cursor

Aplicar íntegramente «Reglas compartidas y fuentes» del plan común, incluido AGENTS.md, las diez reglas de .cursor/rules/ y las skills de planificación, documentación y revisión allí identificadas. Leer docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md, ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. DUX-06/09, sin cambios visuales.

## Límites de arquitectura

El dominio calcula vectores sin I/O. La infraestructura autentica, conserva y versiona. Separar contador nativo acumulado, contribución incremental y normalización de categorías. Mantener el literal v1 de normalización cuando no cambia su fórmula. Versionar la atribución por separado, sin romper consumidores ni falsificar la procedencia. Nunca usar el ID del run como sustituto de sesión.

## Plan de implementación

- **D-01 · Identidad y orden.** En los dos runners, vincular sesión autenticada, rol, intento lógico, dispatch, fence, ordinal y digest del origen. Persistir una clave opaca estable, sin IDs de sesión en salidas. Ordenar por continuidad causal del proveedor y del scheduler, incluso entre sucesores. Exigir origen fresco probado para partir de cero. Una réplica de publicación conserva la misma identidad. Un reintento de inferencia es otro intento.
- **D-02 · Aritmética.** Para formatos acumulativos verificados, restar por campo el último límite anterior verificable al actual. Usar el anterior incluso fuera del filtro. Calcular input + output una vez. Caché y razonamiento son subconjuntos. Conservar null si falta el subtipo. Rechazar negativos, coerción de strings, booleanos, categorías contradictorias y desbordamientos. Si hay un hueco intermedio no asignar toda la diferencia al siguiente éxito. Marcar el tramo ambiguo y reanudar la medición desde el próximo límite cierto. Un descenso, cambio de semántica o sesión ajena requiere diagnóstico, nunca reinicio implícito. Distinguir explícitamente formatos por turno de los acumulativos. No inferirlos por crecimiento.
- **D-03 · Persistencia.** Añadir la siguiente migración libre, modelos tipados e índices para límites, contribuciones inmutables y selección de revisión. Guardar versión, vínculo a hecho y observaciones originales, fuentes, predecesor, cobertura y diagnóstico. Registrar desde `settle_ingested_attempt_usage` con transacción, replay y deuda estadística idempotentes. Conservar las tablas originales y su validación. Si un cierre posterior permite resolver un tramo, sustituir su proyección completa atómicamente sin escribir sobre el original.
- **D-04 · Lectura.** Consumir una sola contribución efectiva por intento tanto en `TokenUsageReadService` como en `SqliteDirectUsageReader`, inspect e informes. Mantener directos, linaje, secuencia, modelo, rol, etapa, categorías nativas incrementales y hojas disjuntas. Los registros previos a la activación conservan su lectura histórica identificada como tal. En modo corregido los tramos sin verificar quedan fuera de la suma con cobertura incompleta y original consultable en auditoría. No mezclar silenciosamente v1 acumulada y cifras corregidas. Bases viejas mantienen su lector de solo lectura. Una consulta moderna nunca abre archivos, migra ni repara.

## Criterios de prueba

Crear `tests/unit/scheduler/test_phase31_1_deltas.py` y `tests/integration/test_phase31_1_usage.py`. Usar sesiones sintéticas en ambos runners y una base histórica real de prueba.

- **D-01/02.** Acumulados 100, 160, 210 producen 100, 60, 50 y total 210, nunca 470. Verificar cada categoría con valores independientes. Cruzar sucesor con el último intento, sesión distinta, misma iteración, varios eventos, duplicado, cero real, caída, contador opcional ausente y hueco de fallo sin límites.
- **D-03.** Forzar crash antes de commit y antes de ack, doble publicación, orden invertido, pérdida de artefacto posterior, observación dañada y conflicto de digest. Probar migración sin modificación del payload v1, reanudación sin doble inserción y restauración de solo SQLite.
- **D-04.** En el ejemplo anterior seleccionar solo el run sucesor con el tercer intento y esperar 50. En linaje esperar 210. Probar cohorte, secuencia, dos roles, mezcla de histórico, filtro de modelo, categorías, Cursor sin cambios, respuesta sin IDs privados y apertura de fuentes prohibida. Verificar que el Dashboard mantiene sus límites y el contrato API.

## Validación

En aislamiento, añadir los archivos de prueba nuevos indicados, ejecutar y registrar los resultados. Adaptar rutas solo si cambiaron, conservando cobertura.

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_1_deltas.py tests/integration/test_phase31_1_usage.py
uv run --extra dev pytest -q tests/integration/test_phase30_1_usage_ingestion.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py tests/unit/dashboard/test_token_usage.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Documentar los cambios en CLI, estado o estadísticas donde apliquen. Adjuntar evidencia por contrato en `archive/implementation-history/findings/phase-31-1-findings.md`. Distinguir ejecutado, fallido y pendiente. Falta de comportamiento o test obligatorio implica fase incompleta. La suite global corresponde al gate posterior de integración.

## Riesgos y recuperación

El acumulado de una sesión puede incorporar trabajo anterior al run. Ante límites incompatibles conservar el original y el diagnóstico. Reintentar únicamente la materialización estadística. No disparar ejecución, retener indebidamente un run ni cambiar el resultado de una revisión por una incidencia contable.

## OpenQuestions

Tras la aprobación de las decisiones del plan común, ninguna adicional para esta fase. Hasta entonces, bloquear las acciones dependientes. La aprobación de implementación sigue separada del permiso de mantenimiento.

## Prompt de entrega

Copia del archivo asociado para conservar el encargo aunque Git ignore los prompts locales.

```text
Implementa solo 31.1 según archive/implementation-history/plans/phase-31-1-codex-deltas.md y su contrato compartido phase-31-token-accounting.md. Corregir el doble conteo de Codex para reviewer e implementer. Atribuir el incremento de cada intento a su sesión exacta y demostrarlo en CLI, API y Dashboard.

Verifica prerrequisitos y OpenQuestions antes del trabajo dependiente. Sigue AGENTS.md, las reglas y skills del plan, docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md y las reglas ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. Conserva identidad, artefactos y hechos anteriores. No actúes en producción, no instales el driver ni ejecutes proveedores reales. Añade las pruebas automáticas indicadas y ejecuta los contratos y regresiones afectados en aislamiento. Reserva la suite completa para integración. Informa por ID rutas reales, pruebas, comandos exactos, resultados y pendientes. No amplíes permisos Git.
```
