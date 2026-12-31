# Fase 31.4 — Publicación y restauración

[Plan común y decisiones](phase-31-token-accounting.md) · [Prompt](prompt_phase-31-4-history-publication.txt) · Requiere [31.3](phase-31-3-history-preview.md) aceptada

## Objetivo

Implementar y ensayar en aislamiento la publicación histórica por versiones, con reanudación, vuelta atrás y restauración de solo SQLite. Entregar el procedimiento de mantenimiento para la Beelink.

## No objetivos

El resultado de este run es un paquete verificable y un procedimiento. La ejecución del recálculo real sigue siendo una operación posterior del operador.

## Alcance

Ampliar el comando propuesto `scheduler usage-recalculate` con modos exclusivos `--all --apply --expected-digest SHA256`, `--resume JOB_ID` y `--revert REVISION --expected-digest SHA256`. Definir límites positivos congelados de lote y trabajo, códigos de salida y recibos text/JSON. La reversión requiere la huella vigente de la publicación que se quiere retirar. Documentar ayuda y errores. Mantener `--check` de 31.3.

## Fuera de alcance

Sin comandos de copia destructiva, borrado, instalación ni acceso automático a respaldos externos. No sustituir Git ni el control de operación del scheduler. Ninguna operación sobre producción, llamada real a modelos, instalación, modificación de timers, retención, credenciales, Git externo o configuración del scheduler.

## Contexto requerido

Verificar las tres fases previas, el esquema efectivo, transacciones de `sqlite_store`, migraciones, revisiones de `usage_backfill`, la lectura de `TokenUsageReadService` y pruebas de restore 30.3. Leer el procedimiento común y `docs/operacion/respaldo-estadisticas-sqlite.md`. Comprobar el comportamiento del binario antiguo ante user_version superior. Verificar estas dependencias en el código aceptado y los tests antes del cambio. Ante una discrepancia que altere la seguridad o el contrato, documentarla y detener solo el trabajo dependiente.

## Reglas y skills de Cursor

Aplicar íntegramente «Reglas compartidas y fuentes» del plan común, incluido AGENTS.md, las diez reglas de .cursor/rules/ y las skills de planificación, documentación y revisión allí identificadas. Leer docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md, ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. DUX-06/09, sin cambios visuales.

## Límites de arquitectura

Versiones inmutables. Un trabajo candidato nunca es fuente pública. La lectura toma una selección coherente dentro del mismo snapshot SQLite. La clave de publicación incluye el conjunto de intentos y sus dependencias, no la posición física del ledger. El control de progreso estadístico no concede permiso de ejecución, Git, recuperación, cambio de timer o eliminación.

## Plan de implementación

- **P-01 · Preparación.** Antes de escribir, comprobar versión compatible, autorización explícita del modo, propuesta de H-04, corte completo, revisión vigente y ausencia de conflictos o actividad incompatible. Si hace falta una migración de esquema, ensayarla previamente y mantenerla separada de la comprobación de solo lectura. Guardar un trabajo con huellas, alcance, límites, versión de algoritmo, revisión base y progreso. Un mismo pedido repetido no multiplica efectos. No persistir textos sensibles. Validar enteros estrictos, modos incompatibles, IDs y digests.
- **P-02 · Construcción.** Generar candidatos por lotes usando el mismo evaluador que el ensayo. Guardar evidencia compacta, índice de revisión por intento y checkpoint en una transacción por lote. Revalidar entradas y límites entre lotes. Interrupción o cancelación deja el trabajo inactivo o reanudable y el original consultable. Un solo escritor por trabajo, con relevo verificable tras caída. Reanudar solo la propuesta original. Al cambiar una fuente o dependencia, registrar conflicto y exigir propuesta nueva.
- **P-03 · Publicación.** Antes de activar verificar exhaustividad, sumas, categorías, cobertura, integridad de observaciones, versión base, ausencia de cambios y equivalencia con la huella aprobada. Comprobarlo también en la frontera transaccional frente a ingesta concurrente. Cambiar la selección activa y emitir recibo durable en una única transacción. Después de una caída, comprobar la revisión efectiva antes de reintentar. Lectores simultáneos observan íntegra la versión anterior o la nueva. Conservar todos los hechos, eventos y payloads previos. El nuevo trabajo posterior al corte sigue visible y separado.
- **P-04 · Vuelta atrás.** Restablecer explícitamente la selección previa para el alcance publicado, con comparación de revisión y auditoría. Conservar versiones publicadas y datos posteriores. Si aparecieron descendientes dependientes, no hacer una reversión parcial incoherente. Bloquearla con diagnóstico y producir un nuevo ensayo que preserve los posteriores. Rechazar objetivo obsoleto o ajeno. Validar el primer paso desde la lectura histórica y el segundo entre revisiones corregidas.
- **P-05 · Aceptación y documentación.** Ensayar todo en raíces aisladas, backup SQLite consistente y restauración de solo engine.sqlite3 con paquete base sin SDK, artefactos ni credenciales. Verificar CLI de uso directo, secuencia, inspect, Dashboard, categorías y cobertura, sin reabrir fuentes. Añadir a MkDocs el procedimiento común actualizado con comandos reales, verificación de integridad, ventana, inventario, contraste de cortes, aprobación independiente, manejo de WAL, fallo, rollback y límites. Los comandos no incluyen instalación automática ni borrado.

## Criterios de prueba

Crear `tests/integration/test_phase31_4_publication.py` y `tests/integration/test_phase31_4_restore.py`. Fijar datos esperados desde los vectores de prueba, no desde el evaluador bajo prueba.

- **P-01/02.** Pruebas CLI con huella incorrecta, activo, faltante, job repetido y resume con parámetros cambiados. Interrumpir antes y después de commit de lote y entre intentos de la misma sesión. Simular competencia por el mismo trabajo. No dejar filas públicas parciales ni trabajos irrecuperables.
- **P-03.** Con barreras deterministas intercalar ingestión, cambio de observación o nueva revisión mientras se calcula. La publicación obsoleta falla. Lectores antes/durante/después verifican 470 o 210 para el ejemplo de 31.1, sin estados intermedios. Caída después de activar y antes de devolver el recibo, seguida de reintento, produce una publicación.
- **P-04.** Revertir, repetir, volver a aplicar con nueva huella válida e insertar actividad posterior independiente y dependiente. Comprobar que no se pierde y que la dependencia conflictiva detiene la reversión. Comparar digests de datos originales, reservas, estados, artefactos y tablas ajenas. Los originales siguen accesibles.
- **P-05.** Restaurar una instantánea con trabajo a medias y otra publicada. Comprobar con el paquete instalado en entorno temporal que no se necesitan archivos de proveedor para leer, que el progreso incompleto no se activa y que consultas mantienen los mismos resultados salvo metadatos volátiles. Probar recuperación sin acceso a producción y ausencia de cambios durante las lecturas.

## Validación

En aislamiento, añadir los archivos de prueba nuevos indicados, ejecutar y registrar los resultados. Adaptar rutas solo si cambiaron, conservando cobertura.

```bash
uv run --extra dev pytest -q tests/integration/test_phase31_4_publication.py tests/integration/test_phase31_4_restore.py tests/integration/test_phase31_3_preview.py
uv run --extra dev pytest -q tests/integration/test_phase30_3_database_only_restore.py tests/integration/test_phase30_3_installed_statistics.py tests/integration/test_phase30_2_database_statistics.py tests/integration/test_phase29_1_token_queries.py
uv run --extra dev mkdocs build --strict --site-dir "$(mktemp -d)"
```

Documentar los cambios en CLI, estado o estadísticas donde apliquen. Adjuntar evidencia por contrato en `archive/implementation-history/findings/phase-31-4-findings.md`. Distinguir ejecutado, fallido y pendiente. Falta de comportamiento o test obligatorio implica fase incompleta. La suite global corresponde al gate posterior de integración.

## Riesgos y recuperación

El mayor riesgo es restaurar un backup viejo encima de ejecuciones nuevas. Priorizar el cambio reversible de selección. Si se perdió el paquete o la compatibilidad de esquema, conservar el estado actual, reconstruir en otra raíz y exigir decisión operativa antes de sustituir datos. La vuelta atrás estadística no deshace migraciones de esquema.

## OpenQuestions

Tras la aprobación de las decisiones del plan común, ninguna adicional para esta fase. Hasta entonces, bloquear las acciones dependientes. La aprobación de implementación sigue separada del permiso de mantenimiento.

## Prompt de entrega

Copia del archivo asociado para conservar el encargo aunque Git ignore los prompts locales.

```text
Implementa solo 31.4 según archive/implementation-history/plans/phase-31-4-history-publication.md y su contrato compartido phase-31-token-accounting.md. Implementar y ensayar en aislamiento la publicación histórica por versiones, con reanudación, vuelta atrás y restauración de solo SQLite. Entregar el procedimiento de mantenimiento para la Beelink.

Verifica prerrequisitos y OpenQuestions antes del trabajo dependiente. Sigue AGENTS.md, las reglas y skills del plan, docs/referencia/dashboard-ux.md, docs/referencia/dashboard.md y las reglas ai-dev-loop-dashboard-contracts.mdc y ai-dev-loop-dashboard-refinements-contracts.mdc. Conserva identidad, artefactos y hechos anteriores. No actúes en producción, no instales el driver ni ejecutes proveedores reales. Añade las pruebas automáticas indicadas y ejecuta los contratos y regresiones afectados en aislamiento. Reserva la suite completa para integración. Informa por ID rutas reales, pruebas, comandos exactos, resultados y pendientes. No amplíes permisos Git.
```
