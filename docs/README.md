# Documentación

`orderflow` es un backend de ingesta y procesamiento de pedidos: dos front doors
(REST público, gRPC interno) sobre una misma capa de servicio, con DynamoDB como
fuente de verdad, un read model en Aurora MySQL y un pipeline S3 → Lambda → job
batch para los datos masivos.

Estos documentos explican **cómo funciona y por qué está hecho así**, no sólo qué
archivos existen.

| Documento | Qué responde |
|---|---|
| [architecture.md](./architecture.md) | Cómo encajan las piezas: capas, ciclo de una petición, máquina de estados, consistencia |
| [data-model.md](./data-model.md) | Cómo se guardan los datos: tabla única de DynamoDB, esquema de Aurora, dinero, TTLs |
| [api.md](./api.md) | Contratos REST y gRPC, validaciones, roles, códigos de error |
| [pipelines.md](./pipelines.md) | Ingesta por S3 y agregación diaria: streaming, idempotencia, límites |
| [resilience.md](./resilience.md) | Circuit breaker, retry con jitter, token bucket, hash ring, LRU |
| [operations.md](./operations.md) | Topología AWS, modos de fallo, runbook, y lo que todavía no existe |

## Recorrido sugerido

Si vienes de cero, este orden da el contexto en el que cada pieza tiene sentido:

1. **[Architecture §1](./architecture.md#1-vista-de-contenedores)** — el dibujo grande.
   Seis unidades desplegables, tres almacenes, y la regla de qué es fuente de
   verdad.
2. **[Architecture §4](./architecture.md#4-máquina-de-estados-del-pedido)** — el
   dominio. Cinco estados, seis transiciones; todo lo demás es un 409.
3. **[Data model §1](./data-model.md#1-dynamodb-una-sola-tabla)** — por qué una sola
   tabla y no una por entidad.
4. **[Pipelines](./pipelines.md)** — el camino de los datos masivos, que es donde
   están los límites duros y los bugs que se corrigieron.
5. **[Resilience](./resilience.md)** — qué pasa cuando algo se cae, y cómo está
   probado sin `sleep` reales.
6. **[Operations §5](./operations.md#5-modos-de-fallo)** — la tabla de fallos y su
   efecto observable.

## Convención de los diagramas

Todos son [Mermaid](https://mermaid.js.org/) y se renderizan en GitHub, GitLab y
en la mayoría de editores. En VS Code: extensión *Markdown Preview Mermaid
Support*. Si un diagrama no se ve, el problema es el render del cliente, no el
documento — el código está en el bloque ```mermaid.

## Cómo mantener estos documentos

La regla es que un cambio de comportamiento obliga a tocar el documento en el
mismo commit. En concreto:

| Si cambias… | Actualiza |
|---|---|
| Una transición de estado | `architecture.md` §4 y `api.md` §2 |
| Una ruta o RPC | `api.md` §2 / §3 |
| Un atributo de DynamoDB o una tabla de Aurora | `data-model.md` |
| Un límite de ingesta o de batch | `pipelines.md` §4 |
| Un umbral de breaker/retry/rate limit | `resilience.md` |
| Un recurso de Terraform | `operations.md` §1 |

Los números de este documento son los del código, no aspiraciones: si
`failure_threshold` cambia en `patterns/circuit_breaker.py`, aquí también.
