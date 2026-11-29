# Plantillas de WhatsApp (Meta): contrato Core ↔ Gateway, `whatsapp-templates-v1`

**Estado:** aprobado por el owner e implementado en el Gateway (S2, 2026-11-29), probado con respuestas de Meta
simuladas (`gateway/tests/test_whatsapp_templates.py`). Sin prueba contra Meta real todavía.
Diseño de origen: Botly `docs/SEGUIMIENTO_DISENO_TECNICO.md` §3.4. El lado de Core lo implementa S3.

El Gateway no guarda plantillas: Meta es la fuente de verdad y Core lleva su tabla `whatsapp_templates`.
El Gateway valida, traduce y habla con Meta usando el `waba_id` y el token guardados para el canal.

## 0. Identidad del canal y autenticación (igual que el envío canónico)

- `{channelId}` es el UUID del canal en Core (el mismo `channel.id` del mensaje canónico).
- Credencial: la API key de la instancia del canal (la que Core ya usa en `POST /v1/outbound/messages`),
  en `Authorization: Bearer <key>` o `x-api-key`. Determina la instancia; si la conexión tiene
  `core_channel.channelId`, tiene que coincidir con `{channelId}` (si no, `409 channel_connection_mismatch`).
- También se acepta la API key general del Gateway, sólo si `{channelId}` está ligado a exactamente una
  conexión (si no, `409 channel_binding_missing`).
- Header obligatorio: `X-Botly-Contract-Version: whatsapp-templates-v1` (si falta o difiere: `400`).
- Sólo conexiones `meta/whatsapp`. Evolution o Instagram: `422 provider_not_supported`.
- Las plantillas son de la WABA: dos canales sobre la misma WABA ven y comparten las mismas plantillas.
- **Una WABA, un cliente** (decisión del owner, 2026-11-29). Un cliente puede tener varios números de la misma
  WABA, pero una WABA no puede quedar en conexiones de dos clientes:
  - Alta por Embedded Signup (`POST /meta/signup/complete`) o alta manual de Cloud (`POST /instances/`) con una
    WABA que ya tiene una conexión registrada de otro cliente: `409 waba_already_linked`, antes de llamar a Meta.
    El mensaje no dice de qué cliente es. Reconectar la misma instancia está permitido mientras la WABA no esté compartida.
  - Conexiones que ya estaban en ese caso: las rutas de plantillas responden `409 waba_shared_across_clients` y
    los eventos de plantilla de esa WABA no se reenvían a nadie, hasta que un operador lo resuelva. Mientras
    tanto, cualquier alta o reconexión sobre esa WABA también recibe `409 waba_already_linked`. El Gateway no
    resuelve este caso solo: lo resuelve un operador, dejando la WABA en conexiones de un único cliente
    (decisión del owner, 2026-11-29: hoy no hay WABAs compartidas).
  - Las credenciales que quedaron de una conexión borrada no cuentan. Sí cuentan una conexión legacy sin registro
    (para el cliente de migración) y un alta de Meta en curso (`onboarding`/`provisioning`) de otro cliente que ya
    declaró esa WABA.
  - El chequeo se repite justo antes de guardar las credenciales; no hay un bloqueo atómico entre dos altas
    simultáneas.

## 1. Forma de error (todas las rutas nuevas y los errores nuevos de envío)

```json
{"detail": {"code": "template_paused", "message": "texto para logs, en español",
            "providerErrorCode": 132015, "providerErrorSubcode": null, "providerMessage": "..."}}
```

`provider*` sólo aparecen si el error vino de Meta. `providerMessage` es el `error_user_msg` o `message`
de Meta (sin tokens), útil para mostrar el motivo de un rechazo al crear.

| HTTP | `code` | Cuándo |
|---|---|---|
| 400 | `unsupported_contract_version` | Falta o difiere el header de versión |
| 401/403 | — | Credencial ausente o inválida (middleware actual) |
| 404 | `connection_not_found` | La instancia autenticada no existe |
| 409 | `channel_connection_mismatch` · `channel_binding_missing` | Igual que el envío canónico |
| 422 | `provider_not_supported` | El canal no es WhatsApp de Meta |
| 422 | `provider_credentials_missing` | El canal no tiene `waba_id` o token guardado (reconectar) |
| 422 | `provider_auth_invalid` | Meta rechazó el token (error 190) (reconectar) |
| 422 | `provider_permission_missing` | Falta `whatsapp_business_management` (errores 10 / 200) |
| 422 | `template_invalid` | Validación local del Gateway (ver §2) |
| 422 | `template_rejected_by_provider` | Meta rechazó la creación (contenido, formato, ejemplos) |
| 409 | `template_already_exists` | Ya existe ese nombre + idioma en la WABA |
| 409 | `waba_shared_across_clients` | La WABA del canal está en conexiones de más de un cliente (ver §0) |
| 404 | `template_not_found` | Consulta o borrado de una plantilla inexistente |
| 429 | `provider_rate_limited` | Errores 4, 80007, 130429 |
| 502/504 | `provider_unavailable` | Meta 5xx, timeout o transporte |

## 2. Crear: `POST /v2/channels/{channelId}/templates`

```json
{
  "name": "botly_fu_7f3a2c",
  "language": "es_AR",
  "category": "UTILITY",
  "body": {"text": "Hola {{1}}, te recordamos tu control del {{2}}.", "examples": ["Ana", "15/12"]},
  "footer": "Respondé BAJA para no recibir más mensajes.",
  "buttons": [{"type": "quick_reply", "text": "Sí"}, {"type": "quick_reply", "text": "Dar de baja"}]
}
```

Validación local (`422 template_invalid`, sin llamar a Meta):

- `name`: `^[a-z0-9_]{1,512}$`. `language`: `^[a-z]{2,3}(_[A-Z]{2})?$`.
- `category`: `UTILITY` o `MARKETING` (autenticación queda fuera de v1).
- `body.text`: 1–1024 caracteres; variables sólo `{{1}}…{{n}}`, consecutivas desde 1;
  `body.examples` tiene exactamente `n` textos no vacíos (Meta exige ejemplos).
- `footer`: opcional, ≤ 60 caracteres, sin variables. `buttons`: opcional, ≤ 10, sólo `quick_reply`,
  `text` 1–25 caracteres. Sin encabezado ni medios en v1.

El Gateway llama `POST /{waba_id}/message_templates` con `parameter_format: "positional"` y los
componentes `BODY` (con `example.body_text`), `FOOTER` y `BUTTONS`.

Respuesta `201`:

```json
{"template": {
  "id": "1234567890", "name": "botly_fu_7f3a2c", "language": "es_AR",
  "status": "pending", "category": "utility", "rejectedReason": null,
  "body": {"text": "Hola {{1}}, ..."}, "footer": "Respondé BAJA ...",
  "buttons": [{"type": "quick_reply", "text": "Sí"}, {"type": "quick_reply", "text": "Dar de baja"}]
}}
```

`category` es la que **asignó Meta** (puede diferir de la pedida). Si el nombre e idioma ya existen,
`409 template_already_exists`: Core consulta con GET y se sincroniza (reintento idempotente).

**Vista de plantilla** (la misma en las tres rutas): `status` en minúsculas, uno de `pending`, `approved`,
`rejected`, `paused`, `disabled`, `in_appeal`, `pending_deletion`, `deleted`, `limit_exceeded`,
`unknown`. `REINSTATED` de Meta se informa como `approved`; cualquier otro valor (por ejemplo `FLAGGED`) como
`unknown`. `category`: `utility`, `marketing`, `authentication` o `null`. `rejectedReason`: el motivo de
Meta (`INVALID_FORMAT`, `PROMOTIONAL`, …) o `null`.

## 3. Consultar

- **Todas:** `GET /v2/channels/{channelId}/templates?status=&name=&limit=&after=`
  (`limit` 1–100, por defecto 50; `after` es el cursor de Meta).
  `200 {"templates": [<vista>...], "nextCursor": "..." | null}`.
- **Una:** `GET /v2/channels/{channelId}/templates/{name}?language=es_AR`
  (`language` obligatorio). `200 {"template": <vista>}` o `404 template_not_found`.

## 4. Borrar: `DELETE /v2/channels/{channelId}/templates/{name}`

- Sin parámetros, Meta borra **todos los idiomas** de ese nombre.
- `?templateId=<id>` borra sólo esa versión (Meta `hsm_id`).
- `200 {"deleted": true, "name": "...", "templateId": "..." | null}` o `404 template_not_found` (el Gateway
  traduce así el error 100 de Meta en el borrado).
- Meta no deja reutilizar el nombre borrado por 30 días: Core genera un nombre nuevo.

## 5. Enviar: tipo nuevo `template` en el mensaje canónico (`POST /v1/outbound/messages`)

```json
{
  "channel": {"id": "<uuid>", "type": "whatsapp", "provider": "evolution"},
  "recipient": {"externalId": "5491122334455"},
  "message": {
    "kind": "template",
    "template": {
      "name": "botly_fu_7f3a2c",
      "language": "es_AR",
      "parameters": ["Ana", "15/12"],
      "buttons": [{"index": 0, "payload": "fu:8f2c:yes"}, {"index": 1, "payload": "optout"}]
    }
  },
  "idempotencyKey": "followup:...:step:...:1"
}
```

- `message.template` es obligatorio con `kind: "template"` y prohibido en los demás. Con `template` no se
  aceptan `content`, `attachments`, `replyTo`, `reaction`, `location` ni `contacts`.
- `parameters`: textos del cuerpo en orden (`{{1}}`, `{{2}}`…), 0–20, cada uno 1–1024 caracteres.
- `buttons`: opcional; `index` 0–9 sin repetir, `payload` 1–256. Es lo que vuelve en el webhook de entrada
  cuando el contacto toca el botón (sin payload, Meta devuelve el texto del botón). El toque llega a Core como hoy llega la
  respuesta a un botón interactivo: `messageType: "interactive_reply"`, con el `payload` en el `id` de
  `nativeFlowResponseMessage.paramsJson` (`{"id": payload, "title": texto}`) y el texto del botón como texto.
- Sólo canales `meta/whatsapp`; Evolution o Instagram: `422 provider_not_supported`. No se acepta en
  canonical-v2 (que hoy es sólo grupos de Evolution).
- Respuesta `202` idéntica a la actual (`status`, `providerMessageId`, `idempotencyKey`, `trace`,
  `provider`). Misma idempotencia que el resto de los envíos.

Errores de Meta traducidos (`detail.code`, con `providerErrorCode`); aplican a cualquier envío por Meta:

| Meta | HTTP | `code` |
|---|---|---|
| 132000 | 422 | `template_parameter_mismatch` (cantidad de parámetros) |
| 132001 | 422 | `template_not_found` (nombre o idioma inexistente, o no aprobada) |
| 132005 | 422 | `template_text_too_long` |
| 132007 | 422 | `template_policy_violation` |
| 132012 | 422 | `template_parameter_format` |
| 132015 | 422 | `template_paused` |
| 132016 | 422 | `template_disabled` |
| 131047 | 422 | `reengagement_required` (pasaron más de 24 h; aplica a texto libre) |
| 190 / 10 / 200 / 4 / 80007 / 130429 | ver §1 | `provider_auth_invalid` / `provider_permission_missing` / `provider_rate_limited` |
| otro | el actual | `provider_delivery_failed` (como hoy, más `providerErrorCode`) |

Estos mismos códigos pueden llegar **después**, en el estado `failed` de un mensaje: eso ya viaja hoy en el
evento `message_status` (`errors[].code`), sin cambios.

## 6. Webhook de estado Gateway → Core

El Gateway procesa en `/webhooks/meta` los campos `message_template_status_update` y
`template_category_update`. Como no traen `phone_number_id`, resuelve **todos** los canales cuya WABA
(`entry.id`) coincide, y entrega un evento por canal por el **mismo camino que los mensajes**: los webhooks
configurados de esa instancia (misma URL, autenticación, filtros y reintentos que hoy).

```json
{
  "id": "tpl_<sha256 de [waba_id, campo, template_id, idioma, valor, entry.time]>",
  "type": "event",
  "subtype": "template_status",
  "messageType": "status",
  "eventType": "whatsapp.template.status_updated",
  "category": "business_event",
  "instance": "<instancia del canal>",
  "provider": "meta",
  "timestamp": 1764432000000,
  "template": {
    "id": "1234567890", "name": "botly_fu_7f3a2c", "language": "es_AR",
    "status": "rejected", "reason": "INVALID_FORMAT",
    "otherInfo": {"title": "...", "description": "..."}
  }
}
```

Cambio de categoría: `subtype: "template_category"`, `eventType: "whatsapp.template.category_updated"` y
`template: {id, name, language, previousCategory: "utility", newCategory: "marketing"}`.

- `status`/categorías normalizados como en §2. `reason`, `otherInfo`: `null` si Meta no los manda.
- `id` es estable: Core deduplica por `id` (Meta reentrega webhooks).
- `messageType: "status"` está a propósito: un Core sin S3 lo descarta como evento de estado
  (`evolution/normalizer.py`, `_IGNORED_STATUS_EVENT_TOKENS`), así que se puede desplegar el Gateway antes.
  S3 tiene que reconocer `subtype` **antes** de ese filtro.
- La entrega es la del pipeline actual (reintentos en memoria, no durable): Core mantiene el respaldo de
  `template.sync` con `GET` cada 15 min para las que siguen `pending`.
- Sólo se entrega a conexiones registradas de Meta/WhatsApp; las credenciales que quedaron de una conexión
  borrada no reciben eventos. Una WABA sin canales se cuenta como `unmapped` y no se reenvía.
- Si una WABA aparece en conexiones de más de un cliente, no se entrega a ninguna (ver §0) y se registra el
  evento de auditoría `meta_template_waba_shared_by_clients`.

## 7. Requisito de configuración en Meta (owner)

Los campos del webhook de WhatsApp se activan **a nivel de la app** (App Dashboard → WhatsApp →
Configuración → campos del webhook), no por WABA. Hay que tildar `message_template_status_update` y
`template_category_update` en la app de producción. El Gateway no modifica la configuración de la app.
