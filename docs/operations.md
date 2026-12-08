# Operación

Topología real desplegada por Terraform, cómo se levanta en local, qué se rompe
y qué hacer cuando se rompe. Este documento describe el estado **actual** del
código, incluidas las partes que aún no existen.

---

## 1. Topología AWS

```mermaid
flowchart TB
    subgraph "Internet"
        U["Clientes"]
    end

    subgraph "VPC 10.40.0.0/16"
        subgraph "Subredes públicas"
            ALB["ALB<br/>HTTPS 443 · ACM"]
            NAT["NAT Gateway"]
        end

        subgraph "Subredes privadas"
            subgraph "ECS Fargate"
                API["api task<br/>ARM64 · 8080"]
                BAT["batch task<br/>efímero"]
            end
            LAM["Lambda ingest"]
            RED["ElastiCache Redis<br/>TLS · 1 nodo"]
            PROXY["RDS Proxy"]
            AUR["Aurora Serverless v2<br/>min/max ACU"]
        end

        DDB["DynamoDB<br/>orderflow-orders"]
        S3I[("S3 ingest")]
        S3L[("S3 ALB logs")]
        SM["Secrets Manager<br/>JWT"]
        CW["CloudWatch Logs<br/>4 grupos"]
    end

    U -->|443| ALB
    ALB -->|8080| API
    API --> RED
    API --> PROXY --> AUR
    API --> DDB
    API --> SM
    API --> CW
    S3I -->|"notificación"| LAM
    LAM --> DDB
    EB["EventBridge"] --> BAT
    BAT --> DDB
    BAT --> AUR
```

### Recursos y su función

| Recurso | Nombre | Notas |
|---|---|---|
| VPC | `10.40.0.0/16` | 3 AZs, públicas + privadas |
| ALB | `${name}-api` | TLS con ACM, logs a S3 |
| ECS cluster | `${name}` | Fargate, ARM64 |
| ECS service | `api` | `desired_count` por variable, sin autoscaling |
| Task def | `api` | 8080, non-root, rootfs read-only, `capabilities.drop=ALL` |
| Task def | `batch` | efímero, lanzado por EventBridge |
| DynamoDB | `orderflow-orders` | PITR, SSE-KMS, PAY_PER_REQUEST |
| Aurora | `${name}` | Serverless v2 |
| RDS Proxy | `${name}-aurora` | Pooling; el `db_url` vive aquí |
| ElastiCache | `${name}` | Redis con TLS (`rediss://`) |
| Lambda | `ingest` | Python 3.12, disparada por S3 |
| Secrets | `${name}/jwt` | Secreto HS256, rotado por `random_password` |
| KMS | `${name}-data`, `logs` | Cifrado de datos y logs |

### Zonas de seguridad

- El ALB es lo único con IP pública. Las tareas viven en subredes privadas sin
  `assign_public_ip`; salen por NAT.
- S3 de ingesta: bloqueo público total + política que sólo permite `s3:PutObject`
  al rol de escritura y `GetObject` a la Lambda.
- La tarea de API corre como no-root con `readonlyRootFilesystem` y sin
  capabilities: un RCE no puede escribir en disco ni escalar privilegios.

---

## 2. Contenedor

Un solo `Dockerfile`, multi-stage, ARM64 (`linux/arm64`), que sirve los tres roles
cambiando el `CMD`:

```mermaid
flowchart LR
    B["builder<br/>python:3.12-slim<br/>pip install ."] --> R["runtime<br/>python:3.12-slim<br/>usuario no-root"]
    R --> A["CMD orderflow-api<br/>uvicorn :8080"]
    R --> G["CMD orderflow-grpc<br/>:50051"]
    R --> B2["CMD orderflow-aggregate"]
    R --> L["handler ingest"]
```

`docker-compose.yml` levanta el stack local completo: `api`, `mysql:8`,
`redis:7`, `dynamodb-local`, y un `bootstrap` que crea la tabla y aplica el
esquema. El `Makefile` envuelve los comandos (`make up`, `make test`, `make lint`).

---

## 3. SLOs y qué se mide

| Señal | Objetivo | Dónde se ve |
|---|---|---|
| Disponibilidad API | 99.9% mensual | ALB `HTTPCode_Target_5XX_Count` |
| Latencia p50 | < 30 ms | `Server-Timing: app;dur=` |
| Latencia p99 | < 250 ms | `Server-Timing` |
| Errores de cliente | < 5% | ALB 4XX |
| Ingesta: registros rechazados | < 0.1% | `ParseReport` en la respuesta |
| Batch: completado antes de 06:30 UTC | 100% | EventBridge + CloudWatch |
| Caché hit ratio L1 | > 60% | `LRUCache.hit_ratio` |

### Lo que hoy no existe

Documentado a propósito para que no se asuma:

- **No hay autoscaling.** `api_desired_count` es fijo. Para producción real hace
  falta target tracking sobre CPU o `ALBRequestCountPerTarget`.
- **No hay alarmas de CloudWatch.** Los log groups existen; los `aws_cloudwatch_metric_alarm`
  no. Es el primer hueco a cerrar antes de un go-live.
- **gRPC no está desplegado.** El binario `orderflow-grpc` existe, está testeado y
  comparte imagen, pero no hay task definition ni service de ECS para él. Se
  desplegaría como otro service sobre la misma imagen, en subredes privadas, sin
  ALB (los clientes son internos).
- **Un solo nodo Redis.** Sin réplica ni failover automático. El sistema degrada
  correctamente (ver §5), pero no hay HA.

---

## 4. Arranque local

```bash
cp .env.example .env           # ORDERFLOW_JWT_SECRET es obligatorio
make install                   # venv + deps
make compose-up                # mysql + redis + localstack
mysql -h 127.0.0.1 -u orderflow -p orderflow < infra/sql/schema.sql
make run                       # http://127.0.0.1:8000/docs
make grpc                      # :50051
```

Sin Docker se puede correr con almacenes en memoria:

```bash
ORDERFLOW_ENV=local ORDERFLOW_JWT_SECRET=$(openssl rand -hex 32) \
  .venv/bin/uvicorn orderflow.api.app:create_app --factory --reload --port 8000
```

`ORDERFLOW_ENV=local` selecciona `build_local()`: repos en memoria, sin AWS.

---

## 5. Modos de fallo

Cada fila es un escenario probado o razonado, con su comportamiento observable.

```mermaid
flowchart TD
    A["Fallo"] --> B{"¿cuál?"}
    B -->|Redis| C["breaker abre<br/>caché y límite → local"]
    B -->|Aurora| D["lecturas de lista<br/>y stats fallan 503"]
    B -->|DynamoDB| E["todo falla 503<br/>no hay fuente de verdad"]
    B -->|Lambda| F["S3 reintenta<br/>sin marcador → reprocesa"]

    C --> C1["Escrituras siguen OK<br/>Latencia de lectura sube"]
    D --> D1["Escrituras siguen OK<br/>proyección se reconcilia luego"]
    E --> E1["Degradación total"]
    F --> F1["Idempotencia protege"]
```

| Fallo | Efecto en la API | Recuperación |
|---|---|---|
| Redis caído | Rate limit pasa a local por instancia (límite efectivo ×N); caché se salta | Automática al volver; breaker cierra tras éxito |
| Aurora caído | `GET /v1/orders?customer_id=` y `/v1/stats` → 503; escrituras OK | `reconcile_projection` rellena el hueco |
| DynamoDB caído | Todo → 503 | No hay degradación posible; es la fuente de verdad |
| JWT secret rotado sin desplegar | Todos los tokens → 401 | Redeploy de la task con el secreto nuevo |
| Lambda timeout | S3 reintenta; sin marcador reprocesa el objeto | Idempotente, no duplica |
| Batch falla | Datos del día faltan en Aurora | Re-ejecutar `run(day)` — es idempotente |

### El caso Redis en detalle

```mermaid
sequenceDiagram
    participant API
    participant CB as CircuitBreaker(redis)
    participant R as Redis
    participant L as TokenBucketLimiter local
    participant D as DynamoDB

    R--xCB: timeout
    CB->>CB: failures++
    Note over CB: tras 5 fallos → OPEN
    API->>CB: allow(key)
    CB-->>API: CircuitOpen (rápido)
    API->>L: fallback local
    L-->>API: decisión
    Note over API: el límite ahora es por-instancia,<br/>no global
```

Consecuencia honesta: durante una caída de Redis, el límite global de 50 rps pasa
a ser 50 rps **por tarea**. Con 4 tareas son 200 rps efectivos. Es peor que el
límite global, pero mejor que rechazar todo el tráfico.

---

## 6. Runbook

**La API devuelve 503 en todo.**
1. `GET /health` → mira `checks`: dice qué dependencia falla.
2. Si `orders` está mal: revisa DynamoDB (capacidad, throttling, permisos del rol).
3. Si es Aurora: el proxy no resuelve o el secreto cambió. Revisa
   `${name}-aurora` y el `db_url` en Secrets Manager.

**Latencia alta sin errores.**
1. `Server-Timing` en la respuesta separa tiempo de app.
2. Si sube con Redis sano: probablemente misses de caché. Mira `hit_ratio`.
3. Si el breaker de Redis está abierto, cada lectura va a DynamoDB.

**S3 acumula objetos sin procesar.**
1. `aws logs tail /aws/lambda/${name}-ingest`.
2. Si hay `record limit exceeded`: el fichero supera 1M de líneas. Pártelo.
3. Si hay timeouts: sube `timeout` o reduce el tamaño de los ficheros.

**El batch no escribió los agregados.**
1. Mira la ejecución de EventBridge y el log del task.
2. Re-lanza manualmente: `orderflow-aggregate --day 2026-12-07`.
3. Verifica `order_daily_stats` para ese día — el upsert es aditivo, así que
   re-ejecutar dos veces sin limpiar **duplica**. Ver la nota siguiente.

> **Ojo con el upsert aditivo.** `orders_count = orders_count + VALUES(...)`
> significa que re-ejecutar el batch para un día ya procesado suma de nuevo. El
> job está diseñado para correr una vez por día. Si hace falta recalcular, hay que
> borrar primero las filas de ese día. Es una limitación conocida, no un bug
> oculto: una versión futura debería hacer `REPLACE` por día o registrar un
> `batch_run` con el día ya aplicado.

**Token inválido en todos los clientes.**
`iss`/`aud` deben coincidir con `orderflow`/`orderflow-api`. Un token de otro
servicio se rechaza a propósito.

---

## 7. Verificación

```bash
.venv/bin/pytest -q                                     # 247 tests
.venv/bin/pytest --cov=orderflow --cov-report=term-missing --cov-fail-under=80
.venv/bin/ruff check src tests scripts
.venv/bin/ruff format --check src tests scripts
```

Terraform: `terraform init && terraform validate && terraform plan` (requiere
credenciales y estado remoto). **No se ha ejecutado `validate` en este entorno** —
no hay Terraform instalado — así que las referencias se revisaron a mano, no con
el validador.
