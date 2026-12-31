# Fase 31.3 — Auditoría histórica

[Plan común y decisiones](phase-31-token-accounting.md) · [Prompt](prompt_phase-31-3-history-preview.txt) · Requiere [31.2](phase-31-2-failed-usage.md) aceptada

## Objetivo

Implementar una vista previa de todo el histórico sin escrituras. Explicar por intento qué se puede corregir, qué evidencia falta y qué importes deben conservarse separados.

## No objetivos

No publicar cifras ni elevar a fuente fiable un archivo por el mero hecho de existir. No imponer que el histórico alcance una cifra predeterminada.

## Alcance

Propuesta de CLI nueva `ai_dev_loop scheduler usage-recalculate --all --check --output json` y salida text equivalente. Definir un único evaluador determinista reutilizable por la publicación. Revisar y aprobar el nombre antes del desarrollo junto al plan.

## Fuera de alcance

Sin apply, resume ni reversión en esta fase. No ampliar las capacidades de `usage-backfill --check`, que sigue sin consultar fuentes para hechos comprometidos. No incorporar automáticamente otros ledgers, backups de máquinas antiguas o runs fuera del ledger central. Ninguna operación sobre producción, llamada real a modelos, instalación, modificación de timers, retención, credenciales, Git externo o configuración del scheduler.

## Contexto requerido

Verificar D-01–04 y F-01–04. Revisar `usage_backfill.py` (selección, revisión y readiness), `token_usage_query._historical_codex_observations`, `usage_ingestion`, `readonly_protected_artifacts`, migraciones y tests 30.2. `events_path` por sí solo no satisface el requisito de digest vigente. Los intentos históricos pueden tener hechos asentados unknown o importes aparentemente completos con acumulados. La fecha del hecho puede ser posterior a la ejecución. Verificar estas dependencias en el código aceptado y los tests antes del cambio. Ante una discrepancia que altere la seguridad o el contrato, documentarla y detener solo el trabajo dependiente.

## Reglas y skills de Cursor

Aplicar íntegramente «Reglas compartidas y fuentes» del plan común, incluido AGENTS.md, las diez reglas de .cursor/rules/ y las skills de planificación, documentación y revisión allí identificadas. Leer docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md, ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. DUX-06/09, sin cambios visuales.

## Límites de arquitectura

El ledger decide qué existe. Los adaptadores de importación comprueban procedencia y extraen solo números. Las consultas públicas permanecen sobre SQLite. La comparación debe ser repetible, sin migración, creación de archivos o carpetas, cambios de permisos ni apertura del SDK. Solo el operador puede guardar la salida. No tratar el estado de materialización como prueba de exactitud contable.

## Plan de implementación

- **H-01 · Universo.** Tomar un snapshot de lectura acotado. Enumerar todos los proyectos, runs, linajes, secuencias, intentos y publishers con claves estables, incluidos los anteriores a 21 ya presentes en el ledger actual. Separar activos, no inferencia, no aplicables, desconocidos, parciales, deuda y conflictos. Tratar la ausencia de tablas en una base anterior sin crear nada e indicar el prerrequisito. Fijar el corte, revisiones y conjunto de dependencias, incluidas sesiones compartidas entre runs.
- **H-02 · Fuentes y compatibilidad.** Primero usar evidencia SQLite autenticada. Para completar límites admitir cadenas verificadas de launch/completion, outcomes, metadata, eventos protegidos o evidencia numérica local de 31.2. Comprobar íntegramente pertenencia, digest de origen autorizado y formato. Detectar el JSONL Codex histórico y el resultado Cursor CLI con `inputTokens`, `outputTokens`, `cacheReadTokens` y `cacheWriteTokens`. Solo derivar totales si el contrato de esa versión acredita la semántica de caché. No aplicar por analogía la fórmula del SDK. Sin vínculo o semántica probada, clasificar como candidato sin verificar, fuera del total y con diagnóstico. Mantener el lector de Cursor CLI puramente histórico.
- **H-03 · Propuesta.** Reproducir D y F en orden causal de sesión, no reiniciar por proyecto, lote o sucesor. Separar acumulado observado, incremento atribuible y tramo compartido imposible de distribuir. Mantener el último límite cierto para intervalos posteriores. Prohibir prorrateos o atribuir al siguiente éxito todos los fallos. Preservar cada observación original aunque la cifra efectiva disminuya. Ausencia de fuente no invalida aportes previos ya verificados. Exponer aparte la suma original, la corregida conocida, las exclusiones y sus causas.
- **H-04 · Recibo reproducible.** Emitir en modo text y JSON tipado un resumen y detalle paginado o por flujo acotado, con versión de algoritmo, huella de entradas y de propuesta, revisión base, motivos, antes/después, cobertura, exclusiones, pendientes, conflictos e indicadores de aptitud. Orden canónico, sin depender del reloj de emisión, ruta física de la copia o IDs privados. Incluir solo las huellas de prefijos usados y campos pertinentes. Permitir comparar copia y original. Una entrada modificada invalida la propuesta. No confundir desconocido honesto con conflicto de integridad. Un error de lectura o límite impide declarar completo un inventario truncado.

## Criterios de prueba

Añadir `tests/unit/scheduler/test_phase31_3_history.py`, `tests/integration/test_phase31_3_preview.py` y fixtures sanitizados de formatos históricos acreditados, sin copiar prompts ni sesiones.

- **H-01.** Base histórica compatible, schema 22 con hechos previos, schema nuevo y directorio inexistente. Comparar bytes lógicos, archivos, permisos y versión antes/después. Incluir un run sin intento, un activo y conciliación sin duplicar. No crear progreso ni migrar al consultar.
- **H-02.** Reproducir los dos formatos observados en los 485 candidatos Codex y los 429 de Cursor CLI con muestras mínimas. No codificar esas cantidades en producción. Comparar evidencia suficiente, digest ausente, digest incorrecto, archivo no contenido, contador sin semántica conocida, copia sin fuentes y formato nuevo. Un hash fabricado a posteriori no puede admitir el caso negativo.
- **H-03.** Dos runs de una sesión a ambos lados de un lote, dos modelos, fallo intermedio y sucesor. Verificar cifras esperadas independientes, subtotales y clasificación exhaustiva. Conservar un tramo ambiguo excluido sin borrar la lectura original.
- **H-04.** Repetir desde raíz distinta y con distinto tamaño de lote. Obtener las mismas huellas semánticas y totales. Cambiar una dependencia y comprobar la invalidación. Probar salida redaccionada, errores, truncamiento y límites. Mantener invariantes del backfill previo.

## Validación

En aislamiento, añadir los archivos de prueba nuevos indicados, ejecutar y registrar los resultados. Adaptar rutas solo si cambiaron, conservando cobertura.

```bash
uv run --extra dev pytest -q tests/unit/scheduler/test_phase31_3_history.py tests/integration/test_phase31_3_preview.py tests/integration/test_phase31_2_failures.py
uv run --extra dev pytest -q tests/unit/scheduler/test_phase30_2_usage_backfill.py tests/integration/test_phase30_2_usage_backfill.py tests/unit/integration_api/test_phase25_4_historical_usage.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Documentar los cambios en CLI, estado o estadísticas donde apliquen. Adjuntar evidencia por contrato en `archive/implementation-history/findings/phase-31-3-findings.md`. Distinguir ejecutado, fallido y pendiente. Falta de comportamiento o test obligatorio implica fase incompleta. La suite global corresponde al gate posterior de integración.

## Riesgos y recuperación

Es posible que falten rollouts antiguos o no exista autenticación de archivos anteriores. El criterio de éxito es justificar la clasificación completa del inventario. No rebajar validaciones para reproducir las cifras de diciembre. Una propuesta incompleta por error técnico no se puede publicar.

## OpenQuestions

Tras la aprobación de las decisiones del plan común, ninguna adicional para esta fase. Hasta entonces, bloquear las acciones dependientes. La aprobación de implementación sigue separada del permiso de mantenimiento.

## Prompt de entrega

Copia del archivo asociado para conservar el encargo aunque Git ignore los prompts locales.

```text
Implementa solo 31.3 según archive/implementation-history/plans/phase-31-3-history-preview.md y su contrato compartido phase-31-token-accounting.md. Implementar una vista previa de todo el histórico sin escrituras. Explicar por intento qué se puede corregir, qué evidencia falta y qué importes deben conservarse separados.

Verifica prerrequisitos y OpenQuestions antes del trabajo dependiente. Sigue AGENTS.md, las reglas y skills del plan, docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md y las reglas ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. Conserva identidad, artefactos y hechos anteriores. No actúes en producción, no instales el driver ni ejecutes proveedores reales. Añade las pruebas automáticas indicadas y ejecuta los contratos y regresiones afectados en aislamiento. Reserva la suite completa para integración. Informa por ID rutas reales, pruebas, comandos exactos, resultados y pendientes. No amplíes permisos Git.
```
