-- OrderFlow read model (Aurora MySQL 8.0)
--
-- The write-of-record is DynamoDB. This schema exists so reporting queries do not
-- need table scans, and so the batch job has somewhere to accumulate.

CREATE TABLE IF NOT EXISTS orders (
    order_id      CHAR(36)      NOT NULL,
    customer_id   VARCHAR(64)   NOT NULL,
    status        VARCHAR(16)   NOT NULL,
    currency      CHAR(3)       NOT NULL,
    total_amount  DECIMAL(18,2) NOT NULL,
    lines_json    TEXT          NOT NULL,
    version       INT UNSIGNED  NOT NULL,
    created_at    DATETIME(6)   NOT NULL,
    updated_at    DATETIME(6)   NOT NULL,
    PRIMARY KEY (order_id),
    KEY ix_orders_customer_status (customer_id, status),
    KEY ix_orders_status_created (status, created_at),
    KEY ix_orders_updated (updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS order_daily_stats (
    stat_day      DATE          NOT NULL,
    currency      CHAR(3)       NOT NULL,
    orders_count  INT UNSIGNED  NOT NULL DEFAULT 0,
    revenue       DECIMAL(18,2) NOT NULL DEFAULT 0,
    PRIMARY KEY (stat_day, currency)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Orders per status per day. The dashboard reads this instead of counting rows in
-- ``orders``; that table grows without bound and the count would get slower every
-- month for a number that never changes once the day is closed.
CREATE TABLE IF NOT EXISTS order_daily_status (
    stat_day  DATE        NOT NULL,
    status    VARCHAR(16) NOT NULL,
    orders    INT UNSIGNED NOT NULL DEFAULT 0,
    PRIMARY KEY (stat_day, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Units sold per SKU per day. Kept separate from order_daily_stats because the
-- dashboard reads the two at different granularities and a single wide table
-- would make the revenue query scan far more rows than it needs.
CREATE TABLE IF NOT EXISTS order_daily_skus (
    stat_day  DATE         NOT NULL,
    sku       VARCHAR(64)  NOT NULL,
    units     INT UNSIGNED NOT NULL DEFAULT 0,
    PRIMARY KEY (stat_day, sku),
    KEY ix_sku_units (stat_day, units DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Append-only audit trail. Rows are never updated; retention is handled by a
-- scheduled DELETE that also writes an attestation row.
CREATE TABLE IF NOT EXISTS order_audit (
    id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    order_id    CHAR(36)        NOT NULL,
    actor       VARCHAR(128)    NOT NULL,
    action      VARCHAR(32)     NOT NULL,
    from_status VARCHAR(16)     NULL,
    to_status   VARCHAR(16)     NULL,
    request_id  VARCHAR(64)     NULL,
    occurred_at DATETIME(6)     NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (id),
    KEY ix_audit_order (order_id, occurred_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
