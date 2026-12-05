-- Phase 2: AI assistant runtime state.
BEGIN;

-- Exact transcript (Anthropic content blocks incl. thinking signatures) encrypted at rest with
-- AES-256-GCM in the app. Needed because thinking blocks must be replayed byte-for-byte unchanged.
-- `content` keeps the PII-redacted copy used for audit / debugging.
ALTER TABLE ai_messages ADD COLUMN content_enc bytea;
ALTER TABLE ai_messages ADD CONSTRAINT ai_messages_role_chk CHECK (role IN ('user', 'assistant', 'event'));
CREATE INDEX ai_messages_session_idx ON ai_messages (retailer_id, session_id, id);

ALTER TABLE ai_sessions
  ADD COLUMN pending_enc   bytea,                          -- tool results awaiting a follow-up answer
  ADD COLUMN constraints   jsonb NOT NULL DEFAULT '{}',    -- staff-assist: allergens / diet entered by staff
  ADD COLUMN last_proposal jsonb,                          -- server-hydrated proposal (no PII)
  ADD COLUMN turns         smallint NOT NULL DEFAULT 0,
  ADD CONSTRAINT ai_sessions_followups_cap CHECK (followups_asked BETWEEN 0 AND 4);
CREATE INDEX ai_sessions_shopper_idx ON ai_sessions (retailer_id, shopper_id, created_at DESC);

COMMIT;
