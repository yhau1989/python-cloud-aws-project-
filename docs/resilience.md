# Resiliencia y algoritmos

Cinco mecanismos sostienen el comportamiento bajo fallo. Cada uno tiene una
propiedad medible y un test que la comprueba con relojes y RNG inyectados, sin
`sleep` real.

| Mecanismo | Archivo | Propiedad que garantiza |
|---|---|---|
| Circuit breaker | `patterns/circuit_breaker.py` | Deja de llamar a un dependiente caído |
| Retry con jitter | `patterns/resilience.py` | Reintenta sin sincronizar la manada |
| Token bucket | `patterns/rate_limit.py` | Acota QPS con O(1) por clave |
| Hash ring | `patterns/structures.py` | Reasigna ~1/n de claves al cambiar nodos |
| LRU | `patterns/structures.py` | L1 acotado en memoria, O(1) por operación |

---

## 1. Circuit breaker

Tres estados. La transición `OPEN → HALF_OPEN` no ocurre en un temporizador
activo: se evalúa perezosamente en la siguiente llamada, comparando el reloj. Sin
hilo de fondo, sin `Timer`.

```mermaid
stateDiagram-v2
    [*] --> CLOSED

    CLOSED --> CLOSED: éxito<br/>failures = 0
    CLOSED --> OPEN: failures >= threshold

    OPEN --> OPEN: llamada → CircuitOpen
    OPEN --> HALF_OPEN: ahora − opened_at >= recovery_timeout

    HALF_OPEN --> CLOSED: éxito
    HALF_OPEN --> OPEN: cualquier fallo
    HALF_OPEN --> HALF_OPEN: inflight < half_open_max_calls

    note right of OPEN
        Falla rápido sin tocar
        el dependiente. Se ahorra
        el timeout de conexión.
    end note

    note right of HALF_OPEN
        Deja pasar como máximo
        half_open_max_calls
        pruebas concurrentes.
    end note
```

**Por qué el contador de half-open.** Sin límite, cuando el breaker se abre
"HALF_OPEN" y llegan 500 requests, los 500 prueban el dependiente caído a la vez
y le devuelven la carga que se quería evitar. El contador permite una o dos
pruebas y rechaza el resto con `CircuitOpen`.

**Configuración por defecto:** `failure_threshold=5`, `recovery_timeout=30 s`,
`half_open_max_calls=1`. El reloj es `time.monotonic`, no `time.time`: un salto de
NTP no debe abrir ni cerrar el breaker.

**Dónde se usa:** Redis (caché y rate limit) y DynamoDB. Si el breaker de Redis
está abierto, `RedisCache.get` devuelve `None` y la lectura cae al repositorio —
degradación, no error.

---

## 2. Retry con backoff y full jitter

```mermaid
flowchart TD
    A["intento = 1"] --> B["intentar fn()"]
    B -->|éxito| C["return"]
    B -->|"excepción en retry_on"| D{"intento == attempts?"}
    D -->|sí| E["raise RetryExhausted(attempts, last)"]
    D -->|no| F["delay = uniform(0, min(max, base·2^(n−1)))"]
    F --> G["sleep(delay)"]
    G --> H["intento += 1"]
    H --> B
```

La fórmula es **full jitter**, no igual jitter:

```
delay = random.uniform(0, min(max_delay, base_delay * 2^(attempt-1)))
```

Con igual jitter (`cap/2 + random(0, cap/2)`) cien clientes que fallan en el mismo
segundo reintentan en torno al mismo instante. Con full jitter se reparten por
todo el intervalo `[0, cap]`, que es lo que rompe el pico.

`RetryExhausted` conserva `attempts` y `last`, y se encadena con `from last` para
no perder la traza original. `on_retry` permite loguear sin acoplar la librería a
un logger concreto.

**Dónde se usa:** llamadas a DynamoDB y a Aurora. Nunca alrededor del rate
limiter — reintentar un 429 es exactamente lo contrario de lo que se quiere.

---

## 3. Token bucket

Estado por clave: `tokens` y `updated_at`. La recarga es **perezosa**: no hay
temporizador que rellene buckets; se calcula al llegar la petición.

```mermaid
flowchart TD
    A["allow(key, cost=1)"] --> B["now = clock()"]
    B --> C{"¿bucket existe?"}
    C -->|no| D["tokens = burst"]
    C -->|sí| E["tokens = min(burst,<br/>tokens + (now − ts)·rate)"]
    D --> F
    E --> F{"tokens >= cost?"}
    F -->|sí| G["tokens −= cost<br/>allowed, remaining = int(tokens)"]
    F -->|no| H["deficit = cost − tokens<br/>retry_ms = deficit/rate·1000 + 1<br/>denied"]
```

**Complejidad:** O(1) tiempo y memoria por clave, sin barrido de fondo. Un
`sweep(idle_seconds)` opcional elimina buckets que ya estarían llenos; no es
necesario para la corrección, sólo para acotar memoria con muchas claves.

**Inmunidad al reloj de pared.** Todo se basa en `time.monotonic`. Si el reloj
retrocede, `elapsed = max(0, now − ts)` evita tokens negativos — que es el bug que
hace que un rate limiter se bloquee para siempre tras un salto de NTP.

**Distribuido vs local.** En producción la decisión la toma un script Lua en Redis
(una sola ida y vuelta, atómica entre instancias). El `TokenBucketLimiter` en
proceso es el fallback y el modo local. `FixedWindowCounter` existe sólo para el
caso en que Redis no está disponible; es menos preciso en los bordes de ventana,
por eso no es el predeterminado.

```mermaid
flowchart LR
    A["RateLimitMiddleware"] --> B{"¿limiter?"}
    B -->|Redis| C["Lua EVAL<br/>atómico"]
    B -->|local| D["TokenBucketLimiter<br/>en proceso"]
    C -->|"Redis caído"| D
    D --> E["RateLimitDecision<br/>allowed, remaining, retry_after_ms"]
```

---

## 4. Consistent hash ring

Sirve para elegir shard de Redis (y, en el batch, el reductor de un día).

```mermaid
flowchart LR
    K["clave"] --> H["blake2b 64 bits"]
    H --> P["punto en el anillo"]
    P --> B["bisect_left"]
    B --> N["primer nodo ≥ punto<br/>(wrap a 0 si es el final)"]
```

Propiedades:

- **150 vnodes por nodo.** Con un solo punto por nodo, la distribución es
  brutalmente desigual. Con 150 réplicas, la desviación baja lo suficiente para
  que un shard no reciba el doble que otro.
- **Reorder acotado.** Añadir un nodo mueve ~`1/(n+1)` de las claves, no todas.
  Es la razón de usar un anillo en vez de `hash(key) % n`, donde cambiar `n`
  remapea casi todo.
- **`bisect.insort` sobre lista ordenada.** Lookup O(log n) y eliminación O(log n)
  con `bisect_left`; el anillo se reconstruye sólo al añadir/quitar nodos.

`distribution(keys)` devuelve el reparto real, y el test comprueba que ningún nodo
recibe más del doble de la media — el criterio práctico de un anillo sano.

---

## 5. LRU como L1

`OrderedDict` con `move_to_end` en hit y `popitem(last=False)` al exceder la
capacidad. Todas las operaciones son O(1) amortizado.

```mermaid
flowchart LR
    A["get(k)"] --> B{"¿está?"}
    B -->|no| C["misses += 1"] --> R["None"]
    B -->|sí| D["move_to_end(k)<br/>hits += 1"] --> E["valor"]
    F["put(k,v)"] --> G["si existe: move_to_end"]
    G --> H["asignar"]
    H --> I{"len > capacity?"}
    I -->|sí| J["popitem(last=False)"]
```

`hit_ratio` está expuesta para exponerla como métrica; sin ella no hay forma de
saber si el L1 aporta algo o sólo añade memoria.

---

## 6. Cómo se combinan

En una lectura real, la pila de resiliencia se recorre en este orden:

```mermaid
flowchart TD
    A["lectura de pedido"] --> B["L1 LRU"]
    B -->|miss| C["Circuit breaker (Redis)"]
    C -->|open| D["degradación:<br/>ir al repositorio"]
    C -->|closed| E["RetryPolicy + Redis GET"]
    E -->|falla tras N| F["abrir breaker"]
    E -->|éxito| G["calentar L1"]
    D --> H["DynamoDB: RetryPolicy + breaker"]
    H --> I["éxito"]
```

Y en una escritura:

```mermaid
flowchart LR
    A["transición"] --> B["DynamoDB UpdateItem"]
    B -->|ConditionalCheckFailed| C["ConflictError 409<br/>(no reintentar)"]
    B -->|"throttle / timeout"| D["RetryPolicy"]
    D -->|agotado| E["DependencyError 503"]
    B -->|ok| F["invalidar L1 + Redis"]
```

La distinción crítica: **un conflicto no se reintenta**. `ConditionalCheckFailed`
es una respuesta correcta del sistema, no un fallo transitorio; reintentarlo
escribiría el estado equivocado. Por eso `ConflictError` no está en
`retry_on` de ninguna política.

---

## 7. Pruebas de estos mecanismos

Todos los relojes y RNG son parámetros, así que los tests son deterministas y
rápidos:

| Test | Qué fija |
|---|---|
| `test_circuit_breaker` | Abre tras N fallos, se cierra tras éxito en half-open, respeta el límite de half-open |
| `test_retry` | `RetryExhausted` con `attempts` correcto; `delay_for` respeta el cap |
| `test_rate_limit` | Refill tras avanzar el reloj falso; `retry_after_ms` coherente |
| `test_hash_ring` | Añadir nodo mueve < 50% de claves; distribución sin nodo dominante |
| `test_lru` | Expulsa el menos usado; `hit_ratio` correcto |
