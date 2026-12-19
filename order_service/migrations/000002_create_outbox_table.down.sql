-- Migration: Drop outbox_events table
-- Version: 000002_down

DROP TABLE IF EXISTS outbox_events;
