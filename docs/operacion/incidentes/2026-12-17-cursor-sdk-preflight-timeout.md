# INC-2026-12-17-001 — Timeout del preflight del Cursor SDK bloquea la corrección sin reintento soportado

- Fecha: 2026-12-17 (20:03–20:05 BOT / 2026-12-18 00:03–00:05 UTC)
- Detectado por: Brusy (supervisión)
- Secuencia: `crypto-sentinel-seq-ac8a49eaeb54` (qfs-phase-1-routines-and-portfolios), fase 10/12 `phase-1b-2-durable-valuations`
- Run: `crypto-sentinel-6c27a2007733`: estado `blocked`, block reason `cursor_sdk_preflight_failed`, 1/7 revisiones
- Repo/rama: `~/project/crypto-sentinel`, `rjba/qfs-main`, HEAD `f639569` (checkpoint de la fase 9)
- Implementer: Cursor SDK `sdk-local` 1.0.37, `grok-4.7` (context 256k, fast=false, reasoning high); reviewer `gpt-6.3-astra` high
- Estado: Abierto (decisión de Rodrigo). Fases 1 a 9 aceptadas con riesgo residual y checkpointeadas.

## Síntoma
Tras la review 01 (13 hallazgos, 12 P1), el scheduler lanzó el turno de corrección de la iteración 02. El intento terminó con exit 1 a los ~61 s, antes de enviar el prompt. El run y la secuencia quedaron `blocked` con `cursor_sdk_preflight_failed`. El status indica "No automatic retry is available". `cursor-retry --check` responde `ineligible_block_reason` ("Block reason is not cursor_failure"), `recovery_supported=no`.

## Cronología (UTC; BOT = UTC-4)
| Hora UTC | BOT | Etapa | Evidencia |
|---|---|---|---|
| 22:36:09 | 18:36:09 | Submit de la fase 10 | `scheduler history` |
| 22:37:11–22:37:42 | 18:37:11–18:37:42 | Cursor iter01 att1, create_chat, 31 s | timeline |
| 22:38:13–23:57:57 | 18:38:13–19:57:57 | Cursor iter01 att2 completado (~80 min) | timeline |
| 23:58:59–00:03:04 | 19:58:59–20:03:04 | Codex review 01 completada: 13 hallazgos, 12 P1; pasa a `waiting_for_cursor_fix` | timeline, review JSON |
| 00:03:35 | 20:03:35 | Lanza Cursor iter02 att1 (`att-4aab2483f97035c59a31d1154e85d6ca`, corrección) | timeline |
| 00:04:36 | 20:04:36 | El proceso del intento sale con exit 1 (~61 s) | journal de la unidad, `attempts/att-4aab2483…/result.json` |
| 00:05:07 | 20:05:07 | Run `blocked` `cursor_sdk_preflight_failed`; secuencia `blocked` | `scheduler history` #21–#22 |

Salida del intento (`attempts/att-4aab2483f97035c59a31d1154e85d6ca/stdout.txt`):

```text
failure_kind: cursor_sdk_preflight_failed
sdk_failure: {"code": "timeout", "operation": "preflight"}
events_stored_bytes: 0
native_run_id: null
returncode: 1
```

No hay dispatch journal para ese intento. `sdk-envelopes.jsonl` y `stderr.txt` de la iteración 02 quedaron vacíos.

Artefactos: `~/.local/state/ai_dev_loop/artifacts/runs/cb5fe919a064be47ad3790cbac943e19612e04c6e243ffe45fe52151e67a451f/`

## RCA (Codex, solo lectura, 2026-12-17 ~20:09–20:10 BOT)
Hechos verificados:
- El fallo ocurrió en `adapter.preflight()`, que llama a `client.me` y `models.list` antes de reanudar el agente y antes de enviar el prompt (`integrations/cursor_sdk/adapter.py`). El resumen del evento es "Cursor SDK in-unit preflight failed before send intent".
- El adaptador fija `ADMINISTRATIVE_RPC_TIMEOUT_SECONDS = 60`. La duración del proceso (~61 s) coincide con ese límite.
- Después del bloqueo, `curl` a `https://api.cursor.com` desde la Beelink respondió unas veces en ~0,5 s, otras en ~8 s, y una vez agotó 25 s.

Inferencias (no demostradas):
- Causa más probable: timeout transitorio de red o del servicio de Cursor durante el preflight. No hay evidencia de credencial inválida ni de modelo desconocido: el mismo modelo completó la iteración 01 de esta fase ~6 minutos antes, y el código registrado es `timeout`, no `invalid_request`.
- No queda demostrado un bug de la integración del SDK en el preflight mismo.

Hueco de recuperación:
- Un timeout de preflight, ocurrido antes de enviar el prompt, deja el run bloqueado sin reintento automático.
- `cursor-retry` solo admite `cursor_failure`, así que este bloqueo no tiene recuperación soportada aunque el prompt de corrección no se haya enviado.

Búsqueda web: agregadores de estado registran degradaciones de Cursor en diciembre de 2026 y un incidente de errores de la API de modelos el 4 de diciembre. No apareció un reporte público que coincida con este timeout de preflight ni con la ventana de las 20:03 BOT.

Riesgo de recurrencia: abierto mientras la latencia hacia `api.cursor.com` siga siendo variable. Sin datos para estimar la frecuencia.

## Recuperación
- No se ejecutó ningún retry, abort ni cambio de estado.
- No hay comando soportado identificado para reanudar este run.
- Abortar la secuencia y crear otra, o crear un run nuevo, es decisión de Rodrigo.

## Correcciones propuestas (no aplicadas)
| Corrección | Esfuerzo |
|---|---|
| Clasificar el timeout de preflight anterior al envío como fallo transitorio reintentable | M |
| Permitir que `cursor-retry` recupere `cursor_sdk_preflight_failed` cuando no hubo send intent | M |
| Registrar latencia y operación exacta (`me` o `models.list`) del preflight | S |

## Acciones de supervisión
Solo lectura sobre el run: status, timeline, history, artefactos y `cursor-retry --check`. RCA de Codex con `codex exec --sandbox read-only` en `/tmp`. Sin retry, abort, cambios en el checkout del run, auth ni servicios.

## Relacionados
- [INC-2026-10-29-001](2026-10-29-cursor-unknown-model-grok-4-7.md): el sucesor también terminó en `cursor_sdk_preflight_failed`, pero por `invalid_request` en `resume` tras "Unknown model ID".
- [INC-2026-10-19-001](2026-10-19-cursor-sdk-busy-first-send-ambiguous-missing.md): bloqueo del Cursor SDK sin recuperación por `cursor-retry`.
