-- Add agent_type column to agent_registry
-- Run against existing environments: docker exec infra-postgres-1 psql -U maestro -d maestro -f /docker-entrypoint-initdb.d/migrations/001_agent_type.sql

ALTER TABLE agent_registry
  ADD COLUMN IF NOT EXISTS agent_type TEXT NOT NULL DEFAULT 'runner'
  CHECK (agent_type IN ('runner', 'sub_agent'));

-- This migration originally also seeded a sub-agent row for the pre-pivot
-- product. That seed is gone: Maestro creates an agent per Module at onboarding
-- (DESIGN.md §5), so there is no bootstrap agent to insert here.
