-- Drop the System Cognition tables.
--
-- The embedded long-term memory (memories, beliefs, curiosity jobs) was removed
-- from ND3X; memory now lives OUTSIDE the app behind hooks (see docs/HOOKS.md).
-- These tables are no longer read or written by any code.
--
-- RUN THE EXPORT FIRST if you want to keep the contents — this is irreversible:
--   python scripts/export_system_cognition.py --sqlite db/nd3x.dev.db -o cognition-export.json
--   python scripts/export_system_cognition.py --url "<db-url>"        -o cognition-export.json
--
-- Works as-is on SQLite and MySQL (both support DROP TABLE IF EXISTS).

DROP TABLE IF EXISTS system_memory_injections;
DROP TABLE IF EXISTS system_memories;
DROP TABLE IF EXISTS system_beliefs;
DROP TABLE IF EXISTS system_curiosity_jobs;

-- The routing slot that only existed to decide memory retrieval. The bootstrap
-- also clears this on every start (ensure_legacy_routing_slots_removed), so this
-- line is belt-and-braces for a database that never boots the new code.
DELETE FROM capability_assignments WHERE slot = 'chat.memory_decision';
