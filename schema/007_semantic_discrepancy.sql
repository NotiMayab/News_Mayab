-- =============================================================================
-- News_Mayab — Migración 007: Índice Transparente de Discrepancias Semánticas
-- =============================================================================
-- Invariante (ADR-003 / ADR-013 / ADR-014): Esta tabla es estrictamente
-- consultiva y vive aislada. Ningún cálculo neuronal altera automáticamente
-- review_status, verification_state ni is_sensitive en `events`.

CREATE TABLE IF NOT EXISTS event_semantic_discrepancies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL REFERENCES events(event_id) ON UPDATE CASCADE ON DELETE CASCADE,
    input_hash TEXT NOT NULL CHECK (length(input_hash) = 64),
    embed_model TEXT NOT NULL CHECK (length(trim(embed_model)) > 0),
    nli_model TEXT NOT NULL CHECK (length(trim(nli_model)) > 0),
    status TEXT NOT NULL CHECK (status IN ('OK', 'DEGRADED', 'ERROR')),
    pairs_evaluated INTEGER NOT NULL DEFAULT 0 CHECK (pairs_evaluated >= 0),
    max_contradiction_score REAL NOT NULL DEFAULT 0.0 CHECK (max_contradiction_score >= 0.0 AND max_contradiction_score <= 1.0),
    mean_entailment_score REAL NOT NULL DEFAULT 0.0 CHECK (mean_entailment_score >= 0.0 AND mean_entailment_score <= 1.0),
    focus_divergence REAL NOT NULL DEFAULT 0.0 CHECK (focus_divergence >= 0.0 AND focus_divergence <= 2.0),
    numeric_mismatch_flag INTEGER NOT NULL DEFAULT 0 CHECK (numeric_mismatch_flag IN (0, 1)),
    numeric_diffs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(numeric_diffs_json)),
    discrepancy_level TEXT NOT NULL CHECK (discrepancy_level IN ('LOW', 'MODERATE', 'HIGH')),
    top_pair_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(top_pair_json)),
    computed_at_utc TEXT NOT NULL,
    UNIQUE (event_id, input_hash, embed_model, nli_model)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_sem_disc_event
    ON event_semantic_discrepancies(event_id, computed_at_utc DESC);

CREATE INDEX IF NOT EXISTS idx_sem_disc_level
    ON event_semantic_discrepancies(discrepancy_level, max_contradiction_score DESC);
