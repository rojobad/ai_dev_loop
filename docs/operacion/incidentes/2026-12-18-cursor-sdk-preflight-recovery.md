# Recuperación manual de timeout de preflight SDK sin envío

## Caso y corrección

La fase 10 de `crypto-sentinel-seq-ac8a49eaeb54` quedó bloqueada en el run
`crypto-sentinel-6c27a2007733` con `cursor_sdk_preflight_failed`. La primera
revisión había terminado y la corrección de iteración 2 falló con
`sdk_failure.code=timeout` y `operation=preflight`, antes del envío.

`cursor-retry --check` y `--force` ahora admiten este caso acotado cuando se
puede autenticar la ausencia de envío y reconstruir el checkpoint completo.
La [referencia CLI](../../referencia/cli.md#scheduler-cursor-retry) describe las
condiciones y los rechazos. La prueba local tiene un schema propio; no se
inventa una reconciliación nativa. La publicación usa el sucesor SDK existente,
con adopción por la secuencia en el mismo ordinal y auditoría
`recovery_reason=preflight_unsent`.

## Validación del incidente

Se respaldó SQLite mediante una conexión readonly y se copiaron los artefactos
del run y los metadatos Git a un directorio temporal privado. La prueba del CLI
trabajó sobre otra copia desechable del respaldo. La lectura del índice se
redirigió a la copia Git; no se ejecutaron comandos Git en el checkout vivo.

Resultados:

- `scheduler cursor-retry <run-id> --check --output json` devolvió
  `authenticated_cursor_sdk_preflight_unsent`, `recovery_supported=true`.
- `--force` publicó un sucesor `waiting_for_cursor_fix`, iteración 2 y una
  revisión completada. Conservó la configuración congelada, conversación SDK,
  reviewer y artefactos autenticados de corrección.
- La secuencia copiada quedó `ActiveSequenceState` en ordinal 10, apuntando al
  sucesor. El origen permaneció bloqueado.
- El patch copiado coincidió byte por byte con el índice copiado: 23 archivos,
  3921 inserciones y 28 eliminaciones; SHA-256 `66032d4b…`.
- Quedó un único efecto de corrección pendiente. Repetir `--force` reutilizó
  el mismo sucesor. No se ejecutaron ticks ni agentes en la copia del incidente.

La prueba reproducible `test_incident_snapshot_cli_check_and_force` se habilita
con `AI_DEV_LOOP_PREFLIGHT_SNAPSHOT` apuntando al respaldo privado. Requiere
`snapshot-info.json`, `baseline-engine.sqlite3`, `artifacts/` y `repository/.git`;
crea su propia copia del ledger y artefactos. Sin ese respaldo se omite.

Las pruebas con SDK/Codex falsos verifican envío único, continuidad del reviewer,
adopción, checkpoint y avance a la siguiente fase, además de los rechazos por
journal presente, captura no vacía, identidad nativa, fallo distinto, proceso no
terminado, abort, efectos pendientes, patch diferente y artefactos ausentes.
La selección de regresión cubre los flujos existentes `cursor_failure` y SDK.
La suite completa del repositorio queda para el gate de integración/pipeline.

## Operación pendiente

Esta validación no instaló código, no modificó el ledger ni el checkout objetivo
vivos y no cambió servicios, dashboard o timer. El run real sigue bloqueado.
Después del merge, con la herramienta sin runs activos, corresponde construir e
instalar el wheel según la [guía de instalación](../../guia/instalacion.md),
ejecutar `--check`, aplicar `--force` si resulta elegible y verificar el sucesor
y la secuencia activa. La ejecución real de las fases 11 y 12 queda pendiente
de esa operación manual.
