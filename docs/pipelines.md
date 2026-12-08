# Pipelines de datos

Dos procesos escriben sin pasar por HTTP: la Lambda de ingesta (evento) y el job
batch (programado). Comparten dominio y validación, no comparten transporte.

```mermaid
flowchart LR
    subgraph "Camino de escritura"
        S3[("S3 raw/")]
        L["Lambda ingest<br/>256 MB · 300 s"]
        D1[("DynamoDB")]
        DLQ[("S3 rejects/")]
    end
    subgraph "Camino de agregación"
        EB["EventBridge 06:00 UTC"]
        B["Fargate batch<br/>hasta 2 vCPU"]
        D2[("DynamoDB")]
        A[("Aurora")]
        AG[("S3 aggregates/")]
    end

    S3 -->|"ObjectCreated"| L
    L -->|"BatchWriteItem"| D1
    L -->|"líneas inválidas"| DLQ
    EB --> B
    B -->|"Scan acotado al día"| D2
    B -->|"upsert"| A
    B -->|"summary.json"| AG
```

---

## 1. Ingesta por S3

### Disparador y formato

Un `PUT` en `raw/*.jsonl` emite `s3:ObjectCreated:*`. El archivo es NDJSON: un
objeto JSON por línea, sin array contenedor y sin coma entre registros. Es
deliberado — un `.json` con un array obliga a cargar el archivo entero para
parsearlo, y el caso de uso son ficheros de cientos de MB.

```jsonl
{"order_id":"550e8400-e29b-41d4-a716-446655440000","customer_id":"cust-1","currency":"USD","lines":[{"sku":"SKU-1","quantity":2,"unit_price":"19.99"}]}
{"order_id":"6ba7b810-9dad-11d1-80b4-00c04fd430c8","customer_id":"cust-2","lines":[{"sku":"SKU-9","quantity":1,"unit_price":"5.00"}]}
```

### Flujo completo

```mermaid
sequenceDiagram
    autonumber
    participant S3 as S3
    participant L as Lambda handler
    participant R as iter_records
    participant V as parse_order
    participant D as DynamoDB
    participant R2 as S3 rejects/

    S3->>L: evento con bucket + key
    L->>L: parsear Records[] (puede haber varios objetos)
    loop por cada objeto
        L->>S3: head_object(key)
        S3-->>L: etag, size
        L->>D: GetItem(INGEST#key#etag, ConsistentRead)
        alt marcador existe
            D-->>L: encontrado
            L->>L: skip (redelivery)
        else primera vez
            D-->>L: vacío
            L->>S3: get_object(key) → stream
            L->>R: iter_records(stream)
            loop por línea
                R->>V: parse_order(record)
                alt válido
                    V-->>R: RawOrder
                    R->>R: acumular en lote de 25
                    R->>D: BatchWriteItem (25 ítems)
                else inválido
                    V-->>R: RecordInvalid
                    R->>R: ParseReport.record_error()
                end
            end
            L->>R2: rechazos.jsonl (sólo las líneas malas)
            L->>D: PutItem marcador + ttl 90d
            L-->>S3: return {parsed, rejected}
        end
    end
```

### Tres decisiones que definen el pipeline

**1. Streaming, no carga completa.** `iter_records` recibe un `IO[bytes]` y
produce línea a línea. `boto3` devuelve el `Body` como stream. En ningún punto
hay un `read()` sin límite: meter un fichero de 300 MB en memoria dentro de una
Lambda de 256 MB es un OOM garantizado.

**2. Una línea mala no tumba el fichero.** `parse_order` lanza `RecordInvalid`
por registro; el reader lo convierte en `ParseReport.record_error()` y continúa.
Al final los rechazos van a S3. Rechazar 3 de 100 000 registros y fallar el lote
entero sería la peor respuesta posible: se pierden 99 997 buenos y el cliente
reintenta desde cero.

**3. Idempotencia por `etag`.** S3 puede entregar el mismo evento dos veces (o la
Lambda puede reintentar tras un timeout). El marcador
`INGEST#<key>#<etag>` con `ConsistentRead=true` hace que la segunda ejecución
sea un no-op. El `ttl` de 90 días evita que los marcadores crezcan sin fin.

### Límites duros

| Constante | Valor | Razón |
|---|---|---|
| `MAX_RECORD_BYTES` | 64 KiB | Un pedido real pesa < 40 KB; más es basura o ataque |
| `MAX_RECORDS` | 1 000 000 | Corta el bucle infinito por un stream corrupto |
| tamaño de lote | 25 | Máximo de `BatchWriteItem` |
| `errors[]` retenidos | 50 | El reporte va en la respuesta; no puede crecer sin límite |
| timeout Lambda | 300 s | Configurado en Terraform; el job debe caber |

### Bug corregido aquí (y por qué importa)

El handler construía el generador de ingesta **dentro** de un bucle:

```python
# antes — el generador capturaba la variable del bucle (late binding)
for record in event["Records"]:
    orders = (parse(o) for o in iter_records(open(record)))
```

Con varios objetos en un evento, todos los generadores leían el último fichero.
Es el clásico `B023` de ruff. Ahora la ejecución de cada objeto es una función
con su propio ámbito, y hay un test con dos objetos que verifica que cada uno se
procesa con su propio contenido.

### Modo "handler sin AWS"

`lambda_handler` acepta un `deps` inyectable. En tests se pasa un fake de boto3
sin parchear globales; en producción se construye con la sesión real. Esto es lo
que permite tener cobertura real del handler (que antes era 0%) sin `moto` para
la parte de Lambda.

---

## 2. Agregación diaria (batch)

### Forma del job

```
scan (paginado) → map (agregados por día) → combine
→ summary.json a S3 + upsert de las filas de Aurora
```

El job es **re-ejecutable para un día concreto**: `run(day=date(2026,12,7))`
recalcula ese día y hace upsert. No borra antes de escribir, porque los upserts
son incrementales — lo que obliga a que el cálculo sea idempotente por día, y lo
es: el agregado de un día depende sólo de los pedidos de ese día.

### Por qué no un GSI

El acceso es "todos los pedidos creados el día D". No existe índice por día y no
se añade uno: un GSI más encarece **cada escritura** de la API para servir a un
job que corre una vez al día. El `Scan` con `FilterExpression` sobre `created_at`
(Between de dos ISO-strings) es más barato en total, porque las escrituras son
muchas más que las agregaciones.

El filtro se hace en el servidor (`FilterExpression`), no en Python, así que no se
transfiere lo que no sirve. Lo que sí se transfiere es lo leído antes de filtrar —
DynamoDB cobra por ítem examinado — y de ahí la restricción a un día: acota los
ítems examinados a los de esa ventana.

```mermaid
flowchart TD
    A["run(day)"] --> B["paginate(scan_day)"]
    B --> C{"LastEvaluatedKey?"}
    C -->|sí| B
    C -->|no| D["orders del día"]
    D --> E["map: agrupar por (currency)"]
    D --> F["map: contar por status"]
    D --> G["map: contar unidades por SKU"]
    E --> H["DailyAggregate"]
    F --> H
    G --> H
    H --> I["stats.add_daily_stats(day, currency, n, revenue)"]
    H --> J["stats.record_status_counts(day, {status: n})"]
    H --> K["stats.record_sku_sales(day, {sku: units})"]
    H --> L["S3 aggregates/days/2026-12-07/summary.json"]
```

### Qué produce

```
aggregates/days/2026-12-07/summary.json
{
  "day": "2026-12-07",
  "orders": 1420,
  "by_currency": {"USD": {"orders": 1200, "revenue": "48210.55"},
                  "EUR": {"orders": 220,  "revenue": "9014.10"}},
  "by_status": {"placed": 900, "shipped": 500, "cancelled": 20},
  "top_skus": [{"sku": "SKU-1", "units": 812}, ...]
}
```

Y las filas correspondientes en `order_daily_stats`, `order_daily_status` y
`order_daily_skus`.

### Bugs corregidos en esta ruta

Estos eran reales y silenciosos — de los que no rompen un test si el test está
mal escrito:

1. **`flush()` perdía los SKU y escribía `orders_count=0`.** El acumulador tenía
   los datos en memoria y el flush sólo escribía la parte de moneda. Un día
   entero de datos de SKU se descartaba. Ahora flush emite las tres escrituras y
   hay un test que compara el agregado esperado contra el repositorio.
2. **SKUs repetidos por moneda.** Al agrupar por moneda, el mismo SKU aparecía
   una vez por cada divisa. El contador de unidades debe ser global por día, no
   por divisa: ahora se agrega en un `Counter` externo al bucle de moneda.
3. **`stats.add_revenue(...)` no existía.** El batch llamaba a un método del
   puerto que ninguna implementación tenía. Se alineó el puerto con
   `add_daily_stats` / `record_sku_sales` / `record_status_counts`, y ahora los
   tres métodos están en el `Protocol`, así que un adaptador incompleto falla en
   tipado, no en producción a las 6 de la mañana.

---

## 3. Reconciliación

```mermaid
flowchart LR
    A["reconcile_projection(ids)"] --> B["DynamoDB: BatchGet"]
    B --> C["Aurora: SELECT ... WHERE order_id IN"]
    C --> D["diff"]
    D -->|"en DDB, no en Aurora"| E["project(order)"]
    D -->|"en ambos"| F["skip"]
    E --> G["(ok, failed)"]
```

Devuelve la tupla `(sincronizados, fallidos)` en vez de lanzar: el operador
necesita saber cuántos fallaron, y un fallo parcial no debe abortar el resto.

---

## 4. Límites operativos del pipeline

| Recurso | Límite | Qué pasa al alcanzarlo |
|---|---|---|
| Registros por fichero | 1 000 000 | Se corta y se reporta `record limit exceeded` |
| Bytes por registro | 64 KiB | Se rechaza esa línea |
| Escrituras por lote | 25 | Se envía y se abre lote nuevo |
| Timeout Lambda | 300 s | El evento se reintenta; el marcador aún no existe → reprocesa |
| Retención de marcadores | 90 días | Después, un evento viejo podría reprocesar (asumido) |
| Días por ejecución batch | 1 | El job procesa un día; el operador elige cuál |
