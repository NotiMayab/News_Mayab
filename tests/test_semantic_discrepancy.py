"""Pruebas deterministas de la capa semántica ONNX y el índice de discrepancias (ADR-014)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mayab_news.db.migrations import apply_migrations, connect_db
from mayab_news.nlp.clustering import (
    EventCandidate,
    build_feature_weights,
    match_article_to_event,
)
from mayab_news.nlp.semantic import (
    SemanticConfig,
    detect_numeric_mismatch,
    evaluate_event_discrepancy,
    extract_salient_numbers,
    get_latest_event_discrepancy,
    refresh_event_semantic_discrepancy,
)

ROOT_DIR = Path(__file__).resolve().parents[1]


class TestSemanticDiscrepancyAndRescue(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "state.sqlite"
        self.conn = connect_db(self.db_path)
        apply_migrations(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _seed_two_origin_event(self, event_id: str = "evt_20261206_test0001") -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO ownership_groups (ownership_group_id, display_name, group_type, transparency_notes)
                VALUES
                    ('grp_a', 'Grupo A', 'INDEPENDENT_OUTLET', 'Nota A'),
                    ('grp_b', 'Grupo B', 'INDEPENDENT_OUTLET', 'Nota B')
                """
            )
            self.conn.execute(
                """
                INSERT INTO media_sources (
                    source_id, name, rss_url, website_url, source_type,
                    ownership_group_id, editorial_stance_note, geographic_scope, fetch_mode, is_active
                ) VALUES
                    ('src_a', 'Medio A', 'https://a.example/rss', 'https://a.example', 'INDEPENDENT_MEDIA', 'grp_a', 'Indep', 'YUCATAN', 'ci_and_local', 1),
                    ('src_b', 'Medio B', 'https://b.example/rss', 'https://b.example', 'INDEPENDENT_MEDIA', 'grp_b', 'Indep', 'YUCATAN', 'ci_and_local', 1)
                """
            )
            self.conn.execute(
                """
                INSERT INTO events (
                    event_id, slug, canonical_headline, topic_category, geographic_scope,
                    first_seen_at_utc, last_updated_at_utc, is_sensitive,
                    sensitivity_reasons_json, verification_state, review_status,
                    review_priority, independent_origins_count, media_count,
                    clustering_confidence, tfidf_terms_json, key_entities_json,
                    rule_engine_version
                ) VALUES (
                    ?, '2026-12-06-alcalde-tarifa',
                    'Alcalde confirma aumento de 12 pesos en tarifa de transporte',
                    'INFRAESTRUCTURA_TRANSPORTE', 'YUCATAN',
                    '2026-12-06T01:00:00Z', '2026-12-06T02:00:00Z', 0,
                    '[]', 'CONFIRMED', 'AUTO_PUBLISHED',
                    3, 2, 2, 0.90, '{}', '[]', 'v1.0.0'
                )
                """,
                (event_id,),
            )
            self.conn.execute(
                """
                INSERT INTO articles (
                    article_id, source_id, event_id, canonical_url, url_hash,
                    title_plain, excerpt_plain, published_at_utc, ingested_at_utc,
                    simhash_hex, similarity_to_event, match_diagnostics_json
                ) VALUES
                    (
                        'art_a', 'src_a', ?, 'https://a.example/1',
                        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                        'Alcalde confirma aumento de 12 pesos en tarifa de transporte en 2026',
                        'El edil aseguro que el ajuste entra en vigor el lunes.',
                        '2026-12-06T01:00:00Z', '2026-12-06T01:05:00Z',
                        '0000000000000001', 1.0, '{}'
                    ),
                    (
                        'art_b', 'src_b', ?, 'https://b.example/2',
                        'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
                        'Alcalde niega aumento de 15 pesos en tarifa de transporte en 2026',
                        'El ayuntamiento desmintio cualquier incremento tarifario.',
                        '2026-12-06T01:30:00Z', '2026-12-06T01:35:00Z',
                        '0000000000000002', 0.85, '{}'
                    )
                """,
                (event_id, event_id),
            )

    def test_extract_salient_numbers_ignores_years_and_detects_mismatch(self) -> None:
        self.assertEqual(extract_salient_numbers("En 2026 reportan 3 heridos y 1.8 millones"), {"3", "1.8"})
        flag, diffs = detect_numeric_mismatch(
            [
                {"source_id": "src_a", "title_plain": "Reportan 3 heridos en choque en 2026"},
                {"source_id": "src_b", "title_plain": "Reportan 7 heridos en choque en 2026"},
            ]
        )
        self.assertTrue(flag)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["numbers_a"], ["3"])
        self.assertEqual(diffs[0]["numbers_b"], ["7"])

    def test_high_contradiction_with_similar_embeddings_and_consultative_invariant(self) -> None:
        event_id = "evt_20261206_test0001"
        self._seed_two_origin_event(event_id)

        # Embeddings casi idénticos (misma temática), pero NLI detecta contradicción fuerte.
        fake_embed = lambda texts: [[1.0, 0.0, 0.0] for _ in texts]
        fake_nli = lambda a, b: {"entailment": 0.04, "neutral": 0.08, "contradiction": 0.88}

        with self.conn:
            res1 = refresh_event_semantic_discrepancy(
                self.conn,
                event_id,
                embed_fn=fake_embed,
                nli_fn=fake_nli,
            )
        self.assertIsNotNone(res1)
        assert res1 is not None
        self.assertEqual(res1.status, "OK")
        self.assertEqual(res1.discrepancy_level, "HIGH")
        self.assertAlmostEqual(res1.max_contradiction_score, 0.88, places=3)
        self.assertAlmostEqual(res1.focus_divergence, 0.0, places=3)
        self.assertTrue(res1.numeric_mismatch_flag)
        self.assertEqual(res1.top_pair["source_a"], "src_a")
        self.assertEqual(res1.top_pair["source_b"], "src_b")

        # Invariante ADR-014: la tabla `events` NO debe haber sido alterada.
        ev_row = self.conn.execute(
            "SELECT verification_state, review_status, is_sensitive FROM events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        self.assertEqual(ev_row["verification_state"], "CONFIRMED")
        self.assertEqual(ev_row["review_status"], "AUTO_PUBLISHED")
        self.assertEqual(ev_row["is_sensitive"], 0)

        # Idempotencia por input_hash: segunda llamada sin cambios no recalcula.
        res2 = refresh_event_semantic_discrepancy(
            self.conn,
            event_id,
            embed_fn=fake_embed,
            nli_fn=fake_nli,
        )
        self.assertIsNone(res2)

        stored = get_latest_event_discrepancy(self.conn, event_id)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["discrepancy_level"], "HIGH")

        # Verificar salida en `./bin/revisar show`
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT_DIR / "src")
        proc = subprocess.run(
            [sys.executable, str(ROOT_DIR / "bin" / "revisar"), "--db", str(self.db_path), "show", event_id],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertIn("ÍNDICE DE DISCREPANCIAS SEMÁNTICAS", proc.stdout)
        self.assertIn("Nivel: HIGH (OK)", proc.stdout)
        self.assertIn("Choques numéricos detectados:", proc.stdout)

    def test_focus_divergence_without_contradiction_is_moderate(self) -> None:
        articles = [
            {"article_id": "a1", "source_id": "s1", "title_plain": "Descuentos en Umán por Buen Fin", "excerpt_plain": ""},
            {"article_id": "a2", "source_id": "s2", "title_plain": "Profeco vigila precios antes del Buen Fin", "excerpt_plain": ""},
        ]
        # Coseno = 0.30 -> focus_divergence = 0.70 (>= 0.55 => MODERATE)
        fake_embed = lambda texts: [[1.0, 0.0], [0.3, 0.953939]]
        fake_nli = lambda a, b: {"entailment": 0.10, "neutral": 0.85, "contradiction": 0.05}

        res = evaluate_event_discrepancy(
            "evt_focus",
            articles,
            config=SemanticConfig(),
            embed_fn=fake_embed,
            nli_fn=fake_nli,
        )
        self.assertEqual(res.status, "OK")
        self.assertEqual(res.discrepancy_level, "MODERATE")
        self.assertGreater(res.focus_divergence, 0.65)
        self.assertLess(res.max_contradiction_score, 0.10)

    def test_degraded_fallback_when_no_models_available(self) -> None:
        articles = [
            {"article_id": "a1", "source_id": "s1", "title_plain": "Reportan 4 lesionados", "excerpt_plain": ""},
            {"article_id": "a2", "source_id": "s2", "title_plain": "Reportan 9 lesionados", "excerpt_plain": ""},
        ]
        res = evaluate_event_discrepancy("evt_deg", articles, runtime=None)
        self.assertEqual(res.status, "DEGRADED")
        self.assertEqual(res.pairs_evaluated, 0)
        self.assertTrue(res.numeric_mismatch_flag)

    def test_clustering_semantic_rescue_and_municipality_guard(self) -> None:
        cand_weights = build_feature_weights(
            "Choque de dos trenes de alta velocidad en España deja víctimas",
            "Autoridades investigan las causas del siniestro ferroviario.",
            weighted_title=True,
        )
        candidate = EventCandidate(
            event_id="evt_trenes",
            canonical_headline="Choque de dos trenes de alta velocidad en España deja víctimas",
            geographic_scope="WORLD",
            last_updated_at_utc="2026-12-06T01:00:00Z",
            term_weights=cand_weights,
            key_entities=[],
            clustering_confidence=0.95,
            first_seen_at_utc="2026-12-06T01:00:00Z",
        )
        art_title = "España identifica a 12 extranjeros muertos en accidente ferroviario"
        art_weights = build_feature_weights(art_title, "", weighted_title=True)

        # Sin scorer semántico queda below_threshold
        res_plain = match_article_to_event(
            article_weights=art_weights,
            article_entities=[],
            article_published_utc="2026-12-06T02:00:00Z",
            article_scope="WORLD",
            candidates=[candidate],
            article_title=art_title,
            weighted_title=True,
        )
        self.assertIsNone(res_plain.matched_event_id)

        # Con scorer semántico alto (>= 0.65) entra rescatado en grey_zone
        res_sem = match_article_to_event(
            article_weights=art_weights,
            article_entities=[],
            article_published_utc="2026-12-06T02:00:00Z",
            article_scope="WORLD",
            candidates=[candidate],
            article_title=art_title,
            weighted_title=True,
            semantic_scorer=lambda a, b: 0.78,
        )
        self.assertEqual(res_sem.matched_event_id, "evt_trenes")
        self.assertTrue(res_sem.in_gray_zone)
        self.assertEqual(res_sem.diagnostics.rejected_reason, "grey_zone")
        self.assertEqual(res_sem.diagnostics.components.get("coseno_semantico"), 0.78)

        # Guardia de municipio: aunque el scorer semántico dé 0.99, nunca une municipios distintos
        cand_mun = EventCandidate(
            event_id="evt_merida",
            canonical_headline="Accidente vehicular en Mérida deja tráfico detenido",
            geographic_scope="YUCATAN",
            last_updated_at_utc="2026-12-06T01:00:00Z",
            term_weights=build_feature_weights("Accidente vehicular en Mérida deja tráfico detenido", "", weighted_title=True),
            key_entities=["mun:merida"],
            clustering_confidence=0.95,
            first_seen_at_utc="2026-12-06T01:00:00Z",
        )
        art_progreso = "Accidente vehicular en Progreso deja tráfico detenido"
        res_mun = match_article_to_event(
            article_weights=build_feature_weights(art_progreso, "", weighted_title=True),
            article_entities=["mun:progreso"],
            article_published_utc="2026-12-06T02:00:00Z",
            article_scope="YUCATAN",
            candidates=[cand_mun],
            article_title=art_progreso,
            weighted_title=True,
            scoped_municipality_penalty=True,
            semantic_scorer=lambda a, b: 0.99,
        )
        self.assertIsNone(res_mun.matched_event_id)
        self.assertEqual(res_mun.diagnostics.rejected_reason, "municipality_mismatch")


if __name__ == "__main__":
    unittest.main()
