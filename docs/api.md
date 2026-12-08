# Contratos de API

Dos superficies sobre la misma capa de servicio:

- **REST** — clientes externos y el frontend. Síncrono, JSON, autenticación por JWT.
- **gRPC** — servicios internos (fulfilment, reporting). Incluye streaming y
  lecturas en lote.

Ninguna regla de negocio vive aquí: ambas delegan en `OrderService`. Si una
transición cambia, cambia en un solo sitio y los dos contratos la reflejan.

---

## 1. Autenticación y autorización

```mermaid
sequenceDiagram
    autonumber
    participant C as Cliente
    participant IdP as IdP / POST /v1/auth/token
    participant API as API
    participant MW as requires(permiso)

    C->>IdP: credenciales
    IdP-->>C: JWT HS256 {sub, role, scope, exp, aud, iss}
    C->>API: Authorization: Bearer <jwt>
    API->>MW: verify() + require()
    Note over MW: verifica firma, exp, nbf,<br/>aud, iss y que scope ⊆ ROLE_PERMISSIONS[role]
    alt válido y con permiso
        MW-->>C: 200
    else token inválido o expirado
        MW-->>C: 401 unauthenticated
    else autenticado sin permiso
        MW-->>C: 403 permission_denied
    end
```

El JWT no se confía ciegamente: `TokenService.verify` recalcula el conjunto de
scopes efectivo como `stated ∩ ROLE_PERMISSIONS[role]` y **rechaza el token si no
coinciden**. Así alguien que firme un token con `orders:admin` y `role=viewer` no
consigue nada — se rechaza en lugar de degradarse silenciosamente.

### Matriz de roles

| Permiso | `viewer` | `operator` | `admin` |
|---|:---:|:---:|:---:|
| `orders:read` | ✓ | ✓ | ✓ |
| `orders:write` | | ✓ | ✓ |
| `orders:transition` | | ✓ | ✓ |
| `orders:admin` | | | ✓ |

### Endpoint de emisión de tokens (sólo no-producción)

`POST /v1/auth/token` con `{subject, role, api_key}`. Devuelve 403 si
`settings.is_production`. Existe para que `/docs` sea usable en local sin un IdP.
El `api_key` se compara con `hmac.compare_digest`, no con `==`.

---

## 2. REST

Base: `/v1`. Formato: JSON UTF-8. Autorización en cada ruta vía
`Depends(requires(...))`, visible en el código de la ruta y en el OpenAPI.

```mermaid
flowchart LR
    subgraph "Pedidos"
        R1["POST /v1/orders<br/>orders:write"]
        R2["GET /v1/orders/{id}<br/>orders:read"]
        R3["GET /v1/orders?customer_id=<br/>orders:read"]
        R4["POST /v1/orders/{id}/place<br/>orders:transition"]
        R5["POST /v1/orders/{id}/cancel<br/>orders:transition"]
        R6["POST /v1/orders/{id}/ship<br/>orders:transition"]
    end
    subgraph "Operación"
        R7["GET /health<br/>público"]
        R8["GET /health/live<br/>público"]
        R9["GET /health/ready<br/>público"]
        R10["GET /v1/stats/orders<br/>orders:read"]
    end
    subgraph "Auth"
        R11["POST /v1/auth/token<br/>no-producción"]
    end
```

### `POST /v1/orders`

```http
POST /v1/orders
Authorization: Bearer <jwt>
Content-Type: application/json

{
  "customer_id": "cust-42",
  "currency": "USD",
  "lines": [
    {"sku": "SKU-1", "quantity": 2, "unit_price": "19.99"},
    {"sku": "SKU-2", "quantity": 1, "unit_price": "5.50"}
  ]
}
```

`201 Created` con cabecera `Location: /v1/orders/<uuid>`:

```json
{
  "order_id": "5b0f1c1e-...",
  "customer_id": "cust-42",
  "status": "draft",
  "currency": "USD",
  "total_amount": "45.48",
  "lines": [
    {"sku": "SKU-1", "quantity": 2, "unit_price": "19.99", "currency": "USD"},
    {"sku": "SKU-2", "quantity": 1, "unit_price": "5.50", "currency": "USD"}
  ],
  "version": 0,
  "created_at": "2026-12-08T10:00:00Z",
  "updated_at": "2026-12-08T10:00:00Z"
}
```

Validaciones que devuelven 422 antes de tocar el almacén:

| Campo | Regla | Motivo |
|---|---|---|
| `customer_id` | 1–64, normalizado (NFC, sin control chars, espacios colapsados) | Evita claves duplicadas por Unicode |
| `sku` | `^[A-Z0-9][A-Z0-9\-]{1,63}$` | Un SKU en minúsculas es otro SKU |
| `quantity` | `1..10_000` | Acota el tamaño del ítem en DynamoDB |
| `unit_price` | `Decimal > 0`, 2 decimales | **`float` en el JSON se rechaza** |
| `lines` | máx. 200 | Límite de 400 KB por ítem en DynamoDB |
| campos extra | `extra="forbid"` | Un typo no se ignora en silencio |

### `GET /v1/orders?customer_id=…&limit=…`

`limit` entre 1 y 200 (422 fuera de rango). Devuelve el sobre con metadatos:

```json
{
  "data": [ /* OrderResponse[] */ ],
  "meta": {"count": 3, "limit": 50, "next_cursor": null}
}
```

Lee de Aurora si la proyección está configurada — es la consulta para la que
existe el read model. En local (sin proyección) cae al repositorio.

### Transiciones

`place`, `cancel` y `ship` comparten forma: devuelven el `OrderResponse`
actualizado, o un error tipado.

```mermaid
sequenceDiagram
    participant C as Cliente
    participant API as API
    participant S as OrderService
    participant D as DynamoDB

    C->>API: POST /v1/orders/{id}/ship {carrier, tracking_code}
    API->>S: ship(id, carrier, tracking_code)
    S->>D: GetItem
    D-->>S: Order(status=draft)
    S->>S: transition_to(SHIPPED)
    Note over S: TRANSITIONS[draft] no contiene<br/>SHIPPED → ConflictError
    S-->>API: ConflictError(current=draft, target=shipped)
    API-->>C: 409 {"code":"conflict","details":{...}}
```

`cancel` acepta cuerpo opcional `{"reason": "..."}` (máx. 280 chars); sin cuerpo
funciona igual.

### `GET /v1/stats/orders?since_days=N`

`since_days` entre 1 y 365. Devuelve `{since_days, by_status, total_orders}`.
En producción lo responde `count_by_status` sobre el índice
`ix_orders_status_created`.

### Salud

| Ruta | Uso | Respuesta |
|---|---|---|
| `/health` | liveness + estado de dependencias | `{status, version, checks}` |
| `/health/live` | sonda de contenedor | `{"status":"ok"}` |
| `/health/ready` | tráfico del ALB | 503 si el almacén de pedidos no responde |

`/health` y `/health/live` están **exentos** del rate limit; si el rate limiter
estuviera caído, la sonda también fallaría y el orquestador reiniciaría un
contenedor sano.

### Lo que la API no hace

- **No borra.** `DELETE /v1/orders/{id}` devuelve 404 con un mensaje que apunta a
  `POST /cancel`, y está fuera del OpenAPI. Borrar rompería la auditoría.
- **No expone `RESERVED`.** Ese estado lo produce el servicio de fulfilment.
- **No devuelve campos internos.** `OrderResponse.from_domain` es explícito:
  `pk`, `sk`, `gsi1pk`, `gsi1sk` y `source` no pueden filtrarse aunque el dominio
  crezca (hay un test que lo comprueba).

---

## 3. gRPC

Contrato en `proto/orderflow/v1/orders.proto`. Pensado para comunicación interna:
menos overhead por llamada, streaming y lectura en lote.

```mermaid
flowchart TB
    subgraph "OrderService"
        M1["GetOrder<br/>unary"]
        M2["BatchGetOrders<br/>unary"]
        M3["WatchOrders<br/>server-streaming"]
        M4["GetDailyStats<br/>unary"]
    end
    M1 --> S["OrderService"]
    M2 --> S
    M3 --> S
    M4 --> ST["StatsRepository"]
```

### Firma y autenticación

Todas las RPC exigen `authorization: Bearer <jwt>` en metadata y un permiso
declarado por decorador:

```python
@authenticated("orders:read")
async def GetOrder(
    self,
    request: GetOrderRequest,
    context: grpc.aio.ServicerContext,
    principal: Principal,   # inyectado por el decorador
) -> OrderProto:
    ...
```

El parámetro `principal` **no está en el proto**: lo añade el decorador. Es la
consecuencia de que `grpc.aio.ServicerContext` no permita inyectar atributos, así
que la alternativa es pasar el principal como argumento.

```mermaid
sequenceDiagram
    participant C as Cliente gRPC
    participant I1 as ErrorMappingInterceptor
    participant D as @authenticated
    participant S as Servicer

    C->>I1: GetOrder(order_id) + metadata
    I1->>D: context
    D->>D: bearer_from(context.invocation_metadata())
    D->>D: tokens.verify() → Principal
    D->>D: principal.require("orders:read")
    alt falta metadata
        D-->>C: UNAUTHENTICATED
    end
    D->>S: (request, context, principal)
    S-->>I1: OrderProto
    I1-->>C: respuesta
```

### Reglas por RPC

**`BatchGetOrders`** — límite doble: `page_size` por defecto 200, y
`len(order_ids) <= page_size`. No existe página implícita; si pides 500 ids sin
subir `page_size`, es `INVALID_ARGUMENT`. Los ids inexistentes **no** son error:
van en `missing_ids`. Es lo correcto para un consumidor que reconcilia.

**`WatchOrders`** — server-streaming. Filtra por `customer_id` (obligatorio) y
opcionalmente por `since_status`. Deduplica con `{order_id}:{status}` para no
repetir eventos si el pedido vuelve a aparecer entre polls. Termina cuando el
contexto deja de estar activo (el cliente cerró) — condición que se prueba con un
contexto falso que se apaga tras N iteraciones.

**`GetDailyStats`** — valida la fecha como ISO-8601 (`%Y-%m-%d`) y responde con
`orders_by_status` y `revenue_by_currency`. El importe sale formateado con
`format(value, "f")` para que un `Decimal('1E+2')` no llegue como notación
científica a un cliente que espera `"100.00"`.

### Mapeo de estados

`_STATUS_TO_PROTO` y `_PROTO_TO_STATUS` se construyen del mismo diccionario y hay
un test que verifica que son biyección. Un `OrderStatus` nuevo sin entrada en el
mapa rompe el test en vez de producir un `KeyError` en producción.

### Códigos

| Situación | gRPC status |
|---|---|
| UUID mal formado | `INVALID_ARGUMENT` |
| Pedido inexistente | `NOT_FOUND` |
| Transición ilegal / conflicto | `ABORTED` |
| Sin token | `UNAUTHENTICATED` |
| Sin permiso | `PERMISSION_DENIED` |
| `stats` no configurado | `UNAVAILABLE` |
| cualquier otra excepción | `INTERNAL` |

El mapeo ocurre en `ErrorMappingInterceptor`, leyendo `exc.grpc_code`, no el
mensaje.

---

## 4. Convenciones comunes

**`x-request-id`.** Se acepta del cliente o se genera (`uuid4().hex`). Se devuelve
en la cabecera de toda respuesta, incluidos los errores, y aparece en cada línea de
log. Un 500 siempre se puede correlacionar con su traza.

**`Server-Timing`.** `app;dur=<ms>` en cada respuesta: permite medir la latencia
del servidor sin instrumentar el cliente.

**Idempotencia.** Sólo la ingesta por S3 es idempotente de forma explícita (por
marcador `etag`). Los `POST` de la API no lo son a propósito: crear dos pedidos
iguales es un caso real, y el cliente que quiera evitar duplicados debe usar su
propia clave. Esta es una decisión, no un olvido.

**Versionado.** La ruta lleva `/v1`. `order:v1:` en Redis permite cambiar la forma
serializada sin invalidar el caché existente.
