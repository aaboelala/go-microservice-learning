-- Migration: Create outbox_events table for Transactional Outbox Pattern
-- Version: 000002_up

CREATE TABLE IF NOT EXISTS outbox_events (
    id BIGSERIAL PRIMARY KEY,
    event_id VARCHAR(64) NOT NULL UNIQUE,
    event_type VARCHAR(128) NOT NULL,
    exchange VARCHAR(128) NOT NULL DEFAULT 'order.events',
    routing_key VARCHAR(128) NOT NULL,
    payload BYTEA NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 5,
    next_retry_at TIMESTAMP WITH TIME ZONE,
    last_error TEXT,
    claimed_at TIMESTAMP WITH TIME ZONE,
    claimed_by VARCHAR(128),
    published_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL
);

-- Index for efficient background polling of ready/pending and expired claims
CREATE INDEX IF NOT EXISTS idx_outbox_claim ON outbox_events(status, next_retry_at, claimed_at);
CREATE INDEX IF NOT EXISTS idx_outbox_event_id ON outbox_events(event_id);
