"""Tests for Spanish Snowball stemmer and improved deduplication."""

from __future__ import annotations

import unittest

from mayab_news.nlp.stemmer import (
    normalize_synonym,
    snowball_spanish_stem,
    stem_tokens,
)
from mayab_news.nlp.dedup import (
    containment_similarity,
    build_stemmed_word_shingles,
    is_near_duplicate,
)
from mayab_news.nlp.clustering import (
    build_feature_weights,
    _cosine_similarity_with_idf,
    _entity_specificity_weight,
    merge_feature_weights,
)
from mayab_news.nlp.sensitivity import evaluate_text_sensitivity_and_signals, extract_key_entities
from mayab_news.nlp.categories import classify_article_categories


class TestStemmerAndDedup(unittest.TestCase):

    def test_synonyms_and_stemmer_collisions(self):
        self.assertEqual(normalize_synonym("guiador"), "conductor")
        self.assertEqual(normalize_synonym("motociclista"), "moto")
        self.assertEqual(normalize_synonym("arrolla"), "atropella")

        stem_policia = snowball_spanish_stem("policia")
        stem_politica = snowball_spanish_stem("politica")
        self.assertNotEqual(stem_policia, stem_politica)

        stem_comision = snowball_spanish_stem("comision")
        stem_comisaria = snowball_spanish_stem("comisaria")
        self.assertNotEqual(stem_comision, stem_comisaria)

        stem_detenido = snowball_spanish_stem("detenido")
        stem_arrestado = snowball_spanish_stem("arrestado")
        self.assertTrue(len(stem_detenido) >= 3)
        self.assertTrue(len(stem_arrestado) >= 3)

        tokens = ["el", "guiador", "motociclistas", "fallecio"]
        stemmed = stem_tokens(tokens)
        self.assertEqual(len(stemmed), 4)

    def test_containment_and_dedup(self):
        sh_a = {"conductor moto", "moto accidente"}
        sh_b = {"conductor moto", "moto accidente", "hospital merida"}
        cont = containment_similarity(sh_a, sh_b)
        self.assertAlmostEqual(cont, 1.0)

        text_a = "El conductor de una motocicleta fallece tras trágico accidente en Mérida."
        text_b = "El conductor de una motocicleta fallece tras trágico accidente en Mérida."
        dup, score, h_dist = is_near_duplicate(text_a, text_b)
        self.assertTrue(dup)
        self.assertEqual(score, 1.0)

    def test_clustering_synonym_and_stem_matching(self):
        t1 = "Arrollan a guiador de moto en el periférico de Mérida"
        t2 = "Atropellan a motociclista en el periférico de Mérida"
        df = {"moto": 5, "conductor": 5, "periferico": 2, "merida": 10}
        w1_base = build_feature_weights(t1, weighted_title=False)
        w2_base = build_feature_weights(t2, weighted_title=False)
        sim_base = _cosine_similarity_with_idf(w1_base, w2_base, df, 100)

        w1_imp = build_feature_weights(t1, weighted_title=True)
        w2_imp = build_feature_weights(t2, weighted_title=True)
        sim_imp = _cosine_similarity_with_idf(w1_imp, w2_imp, df, 100)

        self.assertGreater(sim_imp, sim_base)
        self.assertGreaterEqual(sim_imp, 0.42)

    def test_entity_specificity_weighting(self):
        w_merida = _entity_specificity_weight("mun:merida", 2)
        w_num = _entity_specificity_weight("num:28", 2)
        w_acr = _entity_specificity_weight("acr:cicy", 2)
        self.assertLess(w_merida, w_num)
        self.assertLess(w_merida, w_acr)
        self.assertEqual(_entity_specificity_weight("mun:merida", 1), 1.0)

    def test_stem_aware_sensitivity_and_category(self):
        # Inflected forms matching without explicit YAML entry
        assessment = evaluate_text_sensitivity_and_signals(
            "Detuvieron a presuntos implicados en balacera",
            "Elementos policiales arrestaron a los sospechosos tras operativo."
        )
        self.assertTrue(assessment.is_sensitive)

        cat_res = classify_article_categories(
            "Gobierno anuncia nuevas inversiones para infraestructura y desarrollo",
            "Se implementarán programas sociales y de obra pública."
        )
        self.assertIn(cat_res.categoria_principal, ["politica", "economia", "sociedad"])

    def test_merge_feature_weights(self):
        ex = {"a": 1.0, "b": 2.0}
        nw = {"b": 3.0, "c": 4.0}
        merged = merge_feature_weights(ex, nw)
        self.assertIn("a", merged)
        self.assertIn("b", merged)
        self.assertIn("c", merged)


if __name__ == "__main__":
    unittest.main()
