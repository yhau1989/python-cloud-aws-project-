# Arquitectura

`orderflow` es una plataforma de ingesta y procesamiento de pedidos. La misma capa
de servicio alimenta dos front doors — REST para clientes síncronos, gRPC para
tráfico interno — y tres procesos de escritura: la API, una Lambda disparada por
S3 y un job batch en Fargate.

Este documento describe **cómo está construido** y por qué. Los detalles de cada
almacén están en [data-model.md](./data-model.md), los contratos en
[api.md](./api.md) y los pipelines de datos en [pipelines.md](./pipelines.md).

---

## 1. Vista de contenedores

El sistema son seis unidades desplegables más tres almacenes gestionados.

```mermaid
flowchart TB
    subgraph Clientes
        WEB["Web / App<br/>cliente final"]
        SVC["Servicios internos<br/>fulfilment, reporting"]
        UP["Sistema upstream<br/>ERP / OMS"]
    end

    subgraph Borde
        R53["Route 53"]
        ALB["Application Load Balancer<br/>TLS, WAF, ACM"]
    end

    subgraph "Plano de aplicación (ECS Fargate)"
        API["orderflow-api<br/>FastAPI :8080<br/>REST"]
        GRPC["orderflow-grpc<br/>grpc.aio :50051<br/>interno"]
        BATCH["orderflow-aggregate<br/>job diario en Fargate"]
    end

    subgraph "Plano de datos"
        DDB[("DynamoDB<br/>orderflow-orders<br/>write of record")]
        AUR[("Aurora MySQL<br/>read model")]
        PROXY["RDS Proxy<br/>connection pooling"]
        REDIS[("ElastiCache Redis<br/>cache L2 + rate limit")]
        S3[("S3<br/>raw + aggregates")]
    end

    subgraph "Plano asíncrono"
        LAMBDA["ingest Lambda<br/>Python 3.12"]
        EB["EventBridge<br/>regla diaria"]
    end

    WEB --> R53 --> ALB --> API
    SVC -->|gRPC| GRPC
    UP -->|"PUT raw/*.jsonl"| S3

    API --> DDB
    API --> REDIS
    API --> PROXY --> AUR
    GRPC --> DDB
    GRPC --> AUR

    S3 -->|"s3:ObjectCreated"| LAMBDA
    LAMBDA --> DDB
    LAMBDA -->|"rechazos"| S3

    EB -->|"06:00 UTC"| BATCH
    BATCH --> DDB
    BATCH --> AUR
    BATCH --> S3
```

**Lectura clave:** DynamoDB es la única fuente de verdad para escrituras. Aurora es
una proyección derivada, y Redis nunca lo es. Si Redis cae, el sistema degrada; si
Aurora cae, las lecturas de reporting fallan pero las escrituras no.

---

## 2. Capas y fronteras (arquitectura hexagonal)

La regla es unidireccional: `domain` no importa nada de infraestructura, y
`services` sólo conoce *protocolos*, no adaptadores.

```mermaid
flowchart LR
    subgraph "Adaptadores de entrada"
        R1["api/routes<br/>FastAPI"]
        G1["grpc_api/servicer"]
        L1["ingest/lambda_handler"]
        B1["batch/aggregate"]
    end

    subgraph "Aplicación"
        S1["services/orders.py<br/>OrderService"]
        S2["security/tokens.py<br/>JWT + RBAC"]
    end

    subgraph "Dominio (puro)"
        D1["domain/order.py<br/>Order, OrderLine"]
        D2["domain/money.py<br/>Money"]
        D3["domain/enums.py<br/>TRANSITIONS"]
        D4["domain/ports.py<br/>Protocols"]
        D5["domain/errors.py"]
    end

    subgraph "Adaptadores de salida"
        A1["storage/dynamo.py"]
        A2["storage/mysql.py"]
        A3["storage/redis_cache.py"]
        A4["storage/memory.py"]
    end

    R1 --> S1
    G1 --> S1
    L1 --> D1
    B1 --> D1
    S1 --> D1 & D2 & D3 & D5
    S1 -.->|"depende de<br/>Protocols"| D4
    D4 -.->|"implementan"| A1 & A2 & A3 & A4
```

Consecuencias prácticas:

| Regla | Dónde se aplica | Qué evita |
|---|---|---|
| `domain/` sin imports de `boto3`, `sqlalchemy`, `grpc` | `domain/*.py` | Que las reglas de negocio dependan del proveedor cloud |
| Transiciones sólo en `Order.transition_to` | `domain/order.py` | Que REST y gRPC validen distinto |
| Adaptadores detrás de `Protocol` | `domain/ports.py` | Acoplar el servicio a DynamoDB |
| Dinero sólo como `Decimal` | `domain/money.py` | Errores de coma flotante en totales |

---

## 3. Ciclo de vida de una petición REST

El orden de middlewares está fijado en `api/app.py` y es significativo: el
rate-limit corre **antes** del routing para que el tráfico no autenticado no
llegue a los handlers, y la autenticación es una *dependency*, no un middleware,
para que el permiso requerido sea visible en cada ruta.

```mermaid
sequenceDiagram
    autonumber
    participant C as Cliente
    participant A as ALB
    participant M1 as RequestContext
    participant M2 as SecurityHeaders
    participant M3 as RateLimit
    participant D as requires("orders:write")
    participant H as Handler
    participant S as OrderService
    participant DD as DynamoDB
    participant R as Redis

    C->>A: POST /v1/orders
    A->>M1: forward + x-request-id
    M1->>M1: request_id = header o uuid4().hex
    M1->>M2: start timer
    M2->>M3: (headers se añaden al final)
    M3->>R: allow(cliente_key) via Lua
    alt límite excedido
        M3-->>C: 429 {code, retry_after_ms}
    end
    M3->>D: verificar JWT
    alt token inválido
        D-->>C: 401 unauthenticated
    end
    alt sin permiso
        D-->>C: 403 permission_denied
    end
    D->>H: Principal verificado
    H->>S: create(CreateOrderCommand)
    S->>S: Order.add_line() valida SKU, cantidad, moneda
    S->>DD: put_item(ConditionExpression=attribute_not_exists(pk))
    DD-->>S: OK
    S->>R: invalidar caché (aún no existe)
    S-->>H: Order
    H-->>C: 201 + Location + x-request-id + Server-Timing
```

### Orden de middlewares (y por qué)

```mermaid
flowchart LR
    REQ["Request"] --> RC["RequestContextMiddleware<br/>id, timing, log"]
    RC --> SH["SecurityHeadersMiddleware<br/>CSP, XFO, nosniff"]
    SH --> RL["RateLimitMiddleware<br/>token bucket"]
    RL --> RT["Routing"]
    RT --> DEP["Dependencies<br/>JWT + RBAC"]
    DEP --> HND["Handler"]
    HND --> RESP["Response<br/>+ Server-Timing"]
```

Starlette ejecuta los middlewares en orden inverso al registro: el último añadido
es el más externo. `create_app` los registra en el orden inverso al deseado para
que `RequestContext` sea el primero en ver la petición y el último en tocarla al
volver.

### Envelope de error

Todas las salidas de error comparten forma, sin importar la capa que las origine:

```json
{
  "code": "conflict",
  "message": "illegal status transition",
  "details": {"current": "draft", "target": "shipped"},
  "request_id": "9f2c1a7b8e4d4c1e9a3f5b6c7d8e9f01"
}
```

`code` es un identificador estable; los adaptadores mapean excepción → HTTP y
excepción → gRPC status leyendo atributos de clase, nunca comparando strings de
mensaje (`domain/errors.py`).

| Excepción | `code` | HTTP | gRPC |
|---|---|---|---|
| `ValidationError` | `validation_error` | 422 | `INVALID_ARGUMENT` |
| `NotFoundError` | `not_found` | 404 | `NOT_FOUND` |
| `ConflictError` | `conflict` | 409 | `ABORTED` |
| `AuthError` | `unauthenticated` | 401 | `UNAUTHENTICATED` |
| `PermissionDenied` | `permission_denied` | 403 | `PERMISSION_DENIED` |
| `RateLimited` | `rate_limited` | 429 | `RESOURCE_EXHAUSTED` |
| `DependencyError` | `dependency_unavailable` | 503 | `UNAVAILABLE` |

---

## 4. Máquina de estados del pedido

Cinco estados, seis transiciones legales. Todo lo demás se rechaza con
`ConflictError` (409 / `ABORTED`), incluyendo el estado actual en `details` para
que el cliente pueda corregir sin adivinar.

```mermaid
stateDiagram-v2
    [*] --> DRAFT: create()

    DRAFT --> PLACED: place()
    DRAFT --> CANCELLED: cancel(reason)

    PLACED --> RESERVED: reserve()<br/>(interno)
    PLACED --> CANCELLED: cancel(reason)

    RESERVED --> SHIPPED: ship(carrier, tracking)
    RESERVED --> CANCELLED: cancel(reason)

    SHIPPED --> [*]
    CANCELLED --> [*]

    note right of DRAFT
        Sólo en DRAFT se pueden
        añadir líneas. add_line()
        lanza ConflictError fuera.
    end note

    note right of SHIPPED
        Estado terminal:
        TRANSITIONS[SHIPPED] = ∅
    end note
```

Reglas que viven en el dominio y no en los adaptadores:

- `place()` sobre un pedido sin líneas → `ConflictError("cannot place an empty order")`.
- `add_line()` fuera de `DRAFT` → `ConflictError`.
- Máximo 200 líneas por pedido y cantidad entre 1 y 10 000 por línea.
- `total` se **calcula**, nunca se almacena como estado mutable autoritativo: se
  deriva de `lines` y se persiste sólo como lectura desnormalizada.

`RESERVED` no tiene endpoint público: lo alcanza el servicio de fulfilment. La API
expone `place`, `cancel` y `ship`; el `ship` desde `DRAFT` devuelve 409, que es lo
que prueba `tests/integration/test_api.py::TestOrderLifecycle`.

---

## 5. Flujo de escritura y consistencia

La frontera transaccional es **un agregado por llamada**. El orden importa:

```mermaid
flowchart TD
    A["OrderService._transition()"] --> B["repo.get(id)"]
    B --> C["order.transition_to(target)<br/>valida TRANSITIONS"]
    C --> D{"¿repo tiene<br/>update_status?"}
    D -->|DynamoDB| E["UpdateItem condicional<br/>ConditionExpression: #s = :old"]
    D -->|memoria| F["save(expected_version)"]
    E --> G{"ConditionalCheckFailed?"}
    G -->|sí| H["ConflictError 409"]
    G -->|no| I["invalidar caché"]
    F --> I
    I --> J["proyectar a Aurora<br/>upsert"]
    J --> K["publicar evento"]
    K --> L["return order"]
```

**Por qué este orden:** la escritura en DynamoDB va primero. Si la proyección a
Aurora falla, el dato autoritativo ya está a salvo y el job batch reconcilia
(`reconcile_projection`). Si DynamoDB falla, no queda nada a medias. Lo único que
no es transaccional es el evento, que se publica después del commit y por tanto
puede perderse si el proceso muere entre D y K — decisión consciente: se prefiere
un pedido correcto sin evento que un evento de un pedido inexistente.

### Locking optimista en DynamoDB

No hay locks pesimistas. El `version` vive en el ítem y se incrementa con cada
transición:

```
UpdateItem:
  Key: {pk: "ORDER#<id>", sk: "META"}
  UpdateExpression: "SET #s = :new, updated_at = :ts, #v = #v + :one"
  ConditionExpression: "#s = :old"
```

La condición es sobre el **estado anterior**, no sobre la versión del cliente:
detecta la carrera que importa (dos transiciones simultáneas sobre el mismo
pedido) sin exigir que el cliente haga read-modify-write. Dos requests que
intentan `place` a la vez: el segundo recibe `ConditionalCheckFailed` y se
traduce a 409.

---

## 6. Flujo de lectura con caché de dos niveles

```mermaid
flowchart TD
    A["GET /v1/orders/{id}"] --> B["OrderService.get()"]
    B --> C{"¿reader configurado?"}
    C -->|no| DD["repo.get(id)"]
    C -->|sí| L1{"L1: LRUCache<br/>in-process"}
    L1 -->|hit| RET["Order.from_record"]
    L1 -->|miss| CB{"circuit breaker<br/>redis"}
    CB -->|open| MISS["degradar: devolver None"]
    CB -->|closed| L2["Redis GET order:v1:&lt;id&gt;"]
    L2 -->|hit| WARM["calentar L1"] --> RET
    L2 -->|miss| DD2["repo.get(id)"] --> SET["Redis SETEX ttl"]
    SET --> RET
    MISS --> DD
    DD --> RET2["Order"]
```

Invariante: **el caché nunca decide**. Un miss total va al repositorio; un Redis
caído devuelve `None` y cae al repositorio. `OrderService._transition` invalida la
clave después de escribir, así que una lectura nunca sirve estado previo a una
transición confirmada.

El valor cacheado es JSON de `Order.to_record()` — la misma forma que el ítem de
DynamoDB — así que hay una sola serialización que mantener.

---

## 7. Composición (composition root)

Un único punto construye el grafo de objetos, y la variante se elige por entorno:

```mermaid
flowchart LR
    subgraph "ORDERFLOW_ENV=local|test"
        L["build_local()"]
        L --> L1["InMemoryOrderRepository"]
        L --> L2["InMemoryCache"]
        L --> L3["TokenBucketLimiter"]
        L --> L4["InMemoryStatsRepository"]
        L --> L5["LogPublisher"]
    end

    subgraph "ORDERFLOW_ENV=staging|production"
        P["build_container() con AWS"]
        P --> P1["DynamoOrderRepository<br/>+ CircuitBreaker + RetryPolicy"]
        P --> P2["MysqlOrderProjection<br/>+ RDS Proxy"]
        P --> P3["RedisCache + RedisRateLimiter"]
        P --> P4["CachedOrderReader"]
    end
```

`Container.close()` libera el engine de SQLAlchemy y el cliente Redis; en local es
un no-op. `iter_container()` es el contexto que garantiza el cierre.

---

## 8. Decisiones que se ven raras y no lo son

**`DELETE /v1/orders/{id}` devuelve 404 a propósito.** No es un TODO: borrar
pedidos rompe la auditoría. El endpoint existe para devolver un mensaje que
apunta a `POST /cancel`, y está fuera del OpenAPI (`include_in_schema=False`)
porque no es parte del contrato.

**`GetDailyStats` y `WatchOrders` no tienen equivalente REST.** El streaming y
las estadísticas agregadas son consumo interno (fulfilment, dashboards); exponerlos
por HTTP añadiría superficie pública sin un consumidor que la justifique.

**El interceptor gRPC no inyecta el principal.** `grpc.aio.ServicerContext` no
permite añadir atributos, así que la autenticación es un decorador
(`@authenticated("orders:read")`) que lee `invocation_metadata` y pasa el
`Principal` como último argumento. Es la razón por la que las firmas del servicer
tienen un parámetro más que el proto.

**El `Scan` del batch no usa un índice.** El lado de escritura está particionado
por `order_id`, así que no existe un índice por día. En lugar de añadir un GSI
que encarecería cada escritura, el job escanea pero **restringido a un día**, lo
que acota el coste y hace que un re-run sea barato.
