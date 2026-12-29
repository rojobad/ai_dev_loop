# Registro de incidentes

Este registro conserva incidentes observados durante la operación real de
`ai_dev_loop`. Sirve para reconocer recurrencias y decidir posteriormente si
conviene incorporar safeguards o un parche. Registrar un incidente no autoriza
ni implica implementar esas medidas.

Cada entrada debe distinguir hechos verificados, inferencias y causa pendiente;
incluir contexto, impacto, cronología, evidencia, recuperación y limitaciones.
Conserva referencias a los artefactos protegidos, no copias de transcripts,
prompts, credenciales ni IDs de sesiones de agentes.

## Incidentes registrados

| ID | Fecha | Incidente | Estado operativo | Causa inicial |
| --- | --- | --- | --- | --- |
| [INC-2026-10-06-001](2026-10-06-systemd-user-control-channel.md) | 2026-10-06 | Cursor completado; scheduler sin acceso al canal de control de `systemd --user` | Recuperado | No determinada |
| [INC-2026-10-12-001](2026-10-12-cursor-out-of-usage-unclassified.md) | 2026-10-12 | Cursor "You're out of usage" no se clasifica como límite de uso; termina en `cursor_failure` sin clasificar | Recuperado | Clasificador sin la redacción actual de Cursor |
| [INC-2026-10-12-002](2026-10-12-codex-review-json-permissions-false-tamper.md) | 2026-10-12 | JSON de revisión de Codex en 0664 reportado como `corrupt_artifacts_tampered` con hash correcto | Recuperado | Artefacto sin normalizar a 0600; permisos y alteración se confunden |
| [INC-2026-10-12-003](2026-10-12-codex-review-json-permissions-recurrence.md) | 2026-10-12 | Recurrencia de INC-2026-10-12-002 en la fase 8/17: JSON de revisión en 0664 bloqueó `--force` | Recuperado | Mismo defecto de permisos |
| [INC-2026-10-12-004](2026-10-12-cursor-resource-exhausted-unclassified.md) | 2026-10-12 | Cursor `resource_exhausted` con cuota disponible termina en `cursor_failure` sin clasificar | Recuperado | Error reintentable de Cursor no reconocido por el clasificador |
| [INC-2026-10-14-001](2026-10-14-cursor-out-of-usage-recurrence.md) | 2026-10-14 | Recurrencia de INC-2026-10-12-001 en seq Phase 27 fase 2/3: "out of usage" de Cursor termina en `cursor_failure` | Abierto (sin cuota Cursor hasta 12 nov) | Mismo clasificador sin la redacción actual |
| [INC-2026-10-14-002](2026-10-14-codex-usage-limit-resume-review-retry.md) | 2026-10-14 | Límite de uso Codex en review resume deja el run en `waiting_codex_review_retry` (manual) en vez de `waiting_codex_capacity` (auto) | Recuperado (`review retry`) | Clasificación inconsistente del límite de uso Codex |

| [INC-2026-10-15-001](2026-10-15-codex-implementer-routing-timeout-blocked.md) | 2026-10-15 | Timeout "workspace routing discovery" en bootstrap del implementer Codex bloquea fase 4/4 (`codex_implementer_failure`) sin reintento en la versión instalada | Abierto (decisión de Rodrigo) | Clasificador del implementer no trata el routing timeout como transitorio |

| [INC-2026-10-15-002](2026-10-15-active-attempt-status-and-retry-action.md) | 2026-10-15 | Intento activo muestra `preflight_complete` y recomienda retry por timeout previo; caso relacionado `cursor_ready` reportado | Abierto; corrección diferida | Proyección de actividad/acción pendiente de análisis |
| [INC-2026-10-19-001](2026-10-19-cursor-sdk-busy-first-send-ambiguous-missing.md) | 2026-10-19 | Primer `send` del Cursor SDK recibe `busy` por un run de creación y la fase queda en `cursor_sdk_ambiguous_missing` | Abierto; parche en el árbol, sin aceptación en vivo | Run `queued` de `CreateAgent` tratado como envío incierto |
| [INC-2026-10-29-001](2026-10-29-cursor-unknown-model-grok-4-7.md) | 2026-10-29 | Cursor SDK rechaza `grok-4.7` ("AI Model Not Found") a mitad del turno iter03 de seq Phase 30 fase 3/3; el sucesor de `implementer-retry --force` falla en `resume` (`invalid_request`) | Abierto (decisión de Rodrigo) | Probable inconsistencia catálogo/ejecución en Cursor; recovery reutiliza el mismo modelo |
| [INC-2026-10-30-001](2026-10-30-typer-click-exit-dashboard-summary.md) | 2026-10-30 | Grupo `integration` termina con `AttributeError` (`typer._click.exceptions` sin `Exit`) en errores de uso y `--help` (p. ej. `dashboard summary` sin `--from/--to`), ocultando la excepción original | Abierto (decisión de Rodrigo); loop no afectado | Probable incompatibilidad con typer 0.27.3; `typer>=0.12` sin cota |
| [INC-2026-12-17-001](2026-12-17-cursor-sdk-preflight-timeout.md) | 2026-12-17 | Timeout del preflight del Cursor SDK (`code: timeout`, `operation: preflight`) antes de enviar la corrección; fase 10/12 de crypto-sentinel queda `blocked` sin reintento soportado | Abierto (decisión de Rodrigo) | Probable timeout transitorio hacia api.cursor.com; `cursor-retry` solo admite `cursor_failure` |

Una recurrencia debe tener su propia entrada y enlazar los casos relacionados.
Conserva el diagnóstico original; agrega nueva evidencia identificando cuándo
se obtuvo. Los cambios de código, si se autorizan, se documentan por separado.
