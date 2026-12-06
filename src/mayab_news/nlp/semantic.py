"""Capa semántica consultiva en CPU con ONNX Runtime (ADR-014).

Responsabilidades:
1. Bi-encoder (embeddings multilingües) para desempate controlado en `grey_zone`
   y medición de divergencia de enfoque intra-evento.
2. Cross-encoder NLI (entailment / neutral / contradiction) ejecutado únicamente
   sobre eventos con >= 2 orígenes independientes.
3. Detector determinista de choques numéricos entre titulares del mismo evento.

Invariante: Este módulo es estrictamente consultivo y degradable (graceful
fallback). Nunca altera `review_status`, `verification_state` ni `is_sensitive`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from mayab_news.nlp.sensitivity import DEFAULT_RULES_PATH, load_rules_config

DEFAULT_EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_NLI_MODEL = "MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7"
DEFAULT_NLI_ONNX_FILENAME = "onnx/model_quantized.onnx"

EmbedFn = Callable[[Sequence[str]], Sequence[Sequence[float]]]
NliFn = Callable[[str, str], dict[str, float]]


@dataclass(frozen=True, slots=True)
class SemanticConfig:
    """Parámetros declarativos cargados desde la sección `semantic` de `config/rules.yaml`."""

    enabled: bool = True
    embed_model: str = DEFAULT_EMBED_MODEL
    nli_model: str = DEFAULT_NLI_MODEL
    nli_onnx_filename: str = DEFAULT_NLI_ONNX_FILENAME
    grey_zone_confirm_threshold: float = 0.72
    below_threshold_rescue_min_tfidf: float = 0.06
    below_threshold_rescue_cosine: float = 0.65
    contradiction_moderate_threshold: float = 0.45
    contradiction_high_threshold: float = 0.70
    focus_divergence_moderate_threshold: float = 0.45
    focus_divergence_high_threshold: float = 0.55
    max_articles_per_event: int = 6
    nli_max_length: int = 256


def load_semantic_config(rules_path: Path = DEFAULT_RULES_PATH) -> SemanticConfig:
    """Carga la configuración semántica desde `config/rules.yaml`."""
    cfg = load_rules_config(rules_path)
    sec = cfg.get("semantic", {}) or {}
    return SemanticConfig(
        enabled=bool(sec.get("enabled", True)),
        embed_model=str(sec.get("embed_model", DEFAULT_EMBED_MODEL)),
        nli_model=str(sec.get("nli_model", DEFAULT_NLI_MODEL)),
        nli_onnx_filename=str(sec.get("nli_onnx_filename", DEFAULT_NLI_ONNX_FILENAME)),
        grey_zone_confirm_threshold=float(sec.get("grey_zone_confirm_threshold", 0.72)),
        below_threshold_rescue_min_tfidf=float(sec.get("below_threshold_rescue_min_tfidf", 0.06)),
        below_threshold_rescue_cosine=float(sec.get("below_threshold_rescue_cosine", 0.65)),
        contradiction_moderate_threshold=float(sec.get("contradiction_moderate_threshold", 0.45)),
        contradiction_high_threshold=float(sec.get("contradiction_high_threshold", 0.70)),
        focus_divergence_moderate_threshold=float(sec.get("focus_divergence_moderate_threshold", 0.45)),
        focus_divergence_high_threshold=float(sec.get("focus_divergence_high_threshold", 0.55)),
        max_articles_per_event=max(2, int(sec.get("max_articles_per_event", 6))),
        nli_max_length=max(64, int(sec.get("nli_max_length", 256))),
    )


@dataclass(frozen=True, slots=True)
class EventDiscrepancyResult:
    """Resultado auditable y sin caja negra del índice de discrepancias de un evento."""

    event_id: str
    input_hash: str
    embed_model: str
    nli_model: str
    status: str  # 'OK' | 'DEGRADED' | 'ERROR'
    pairs_evaluated: int
    max_contradiction_score: float
    mean_entailment_score: float
    focus_divergence: float
    numeric_mismatch_flag: bool
    numeric_diffs: list[dict[str, Any]] = field(default_factory=list)
    discrepancy_level: str = "LOW"  # 'LOW' | 'MODERATE' | 'HIGH'
    top_pair: dict[str, Any] = field(default_factory=dict)
    computed_at_utc: str = ""


class SemanticRuntime:
    """Carga perezosa (lazy) de modelos ONNX en CPU con degradación elegante si faltan extras."""

    def __init__(self, config: SemanticConfig | None = None) -> None:
        self.config = config or SemanticConfig()
        self._embedder: Any | None = None
        self._embed_failed: bool = False
        self._nli_session: Any | None = None
        self._nli_tokenizer: Any | None = None
        self._nli_id2label: dict[int, str] = {}
        self._nli_failed: bool = False

    def _ensure_embedder(self) -> Any | None:
        if not self.config.enabled or self._embed_failed or os.environ.get("MAYAB_DISABLE_SEMANTIC") == "1":
            return None
        if self._embedder is not None:
            return self._embedder
        try:
            from fastembed import TextEmbedding

            self._embedder = TextEmbedding(model_name=self.config.embed_model)
            return self._embedder
        except Exception:
            self._embed_failed = True
            return None

    def _ensure_nli(self) -> tuple[Any, Any, dict[int, str]] | None:
        if not self.config.enabled or self._nli_failed or os.environ.get("MAYAB_DISABLE_SEMANTIC") == "1":
            return None
        if self._nli_session is not None and self._nli_tokenizer is not None:
            return self._nli_session, self._nli_tokenizer, self._nli_id2label
        try:
            import onnxruntime as ort
            from huggingface_hub import hf_hub_download
            from tokenizers import Tokenizer

            model_path = hf_hub_download(
                repo_id=self.config.nli_model,
                filename=self.config.nli_onnx_filename,
            )
            tok_path = hf_hub_download(
                repo_id=self.config.nli_model,
                filename="tokenizer.json",
            )
            cfg_path = hf_hub_download(
                repo_id=self.config.nli_model,
                filename="config.json",
            )
            cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
            self._nli_id2label = {int(k): str(v).lower() for k, v in cfg["id2label"].items()}

            tokenizer = Tokenizer.from_file(tok_path)
            tokenizer.enable_truncation(max_length=self.config.nli_max_length)
            tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
            self._nli_tokenizer = tokenizer

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            self._nli_session = ort.InferenceSession(
                model_path,
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            return self._nli_session, self._nli_tokenizer, self._nli_id2label
        except Exception:
            self._nli_failed = True
            return None

    @property
    def has_embeddings(self) -> bool:
        return self._ensure_embedder() is not None

    @property
    def has_nli(self) -> bool:
        return self._ensure_nli() is not None

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]] | None:
        embedder = self._ensure_embedder()
        if embedder is None or not texts:
            return None
        return [vec.tolist() for vec in embedder.embed(list(texts))]

    def score_nli_pair(self, text_a: str, text_b: str) -> dict[str, float] | None:
        bundle = self._ensure_nli()
        if bundle is None:
            return None
        import numpy as np

        session, tokenizer, id2label = bundle
        enc = tokenizer.encode(text_a, text_b)
        inputs: dict[str, Any] = {
            "input_ids": np.array([enc.ids], dtype=np.int64),
            "attention_mask": np.array([enc.attention_mask], dtype=np.int64),
        }
        valid_names = {inp.name for inp in session.get_inputs()}
        if "token_type_ids" in valid_names:
            inputs["token_type_ids"] = np.array([enc.type_ids], dtype=np.int64)

        logits = session.run(None, inputs)[0][0]
        shifted = logits - np.max(logits)
        exp = np.exp(shifted)
        probs = exp / np.sum(exp)
        return {id2label[i]: float(probs[i]) for i in range(len(probs))}


_RUNTIME_CACHE: dict[tuple[str, str, str], SemanticRuntime] = {}


def get_shared_semantic_runtime(config: SemanticConfig | None = None) -> SemanticRuntime:
    """Devuelve un runtime compartido por proceso para evitar recargar ONNX en cada artículo."""
    cfg = config or SemanticConfig()
    key = (cfg.embed_model, cfg.nli_model, cfg.nli_onnx_filename)
    rt = _RUNTIME_CACHE.get(key)
    if rt is None:
        rt = SemanticRuntime(cfg)
        _RUNTIME_CACHE[key] = rt
    return rt


def cosine_similarity_dense(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Similitud coseno en Python puro (sin requerir numpy en tests unitarios)."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def score_headline_pair_cosine(
    text_a: str,
    text_b: str,
    *,
    runtime: SemanticRuntime | None = None,
    embed_fn: EmbedFn | None = None,
) -> float | None:
    """Calcula la similitud coseno entre dos textos; devuelve None si no hay motor disponible."""
    if embed_fn is not None:
        vecs = list(embed_fn([text_a, text_b]))
    elif runtime is not None:
        vecs = runtime.embed_texts([text_a, text_b])
    else:
        return None
    if not vecs or len(vecs) < 2:
        return None
    return round(cosine_similarity_dense(vecs[0], vecs[1]), 4)


_NUMBER_RE = re.compile(r"(?<![\w:])\d+(?:[.,]\d+)?(?![\w:])")


def extract_salient_numbers(text: str) -> set[str]:
    """Extrae cifras relevantes de un titular ignorando años calendario (1900-2099)."""
    found: set[str] = set()
    for match in _NUMBER_RE.finditer(text or ""):
        raw = match.group(0).replace(",", "")
        try:
            as_float = float(raw)
        except ValueError:
            continue
        if raw.isdigit() and len(raw) == 4 and 1900 <= int(raw) <= 2099:
            continue
        # Normaliza enteros como "3.0" -> "3" pero preserva decimales como "1.8"
        norm = str(int(as_float)) if as_float.is_integer() else raw
        found.add(norm)
    return found


def detect_numeric_mismatch(
    articles: Sequence[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]]]:
    """Detecta si pares de titulares de fuentes distintas reportan cifras discrepantes."""
    diffs: list[dict[str, Any]] = []
    for i in range(len(articles)):
        nums_a = extract_salient_numbers(str(articles[i].get("title_plain", "")))
        if not nums_a:
            continue
        for j in range(i + 1, len(articles)):
            nums_b = extract_salient_numbers(str(articles[j].get("title_plain", "")))
            if not nums_b:
                continue
            if nums_a != nums_b:
                diffs.append(
                    {
                        "source_a": str(articles[i].get("source_id", "")),
                        "numbers_a": sorted(nums_a),
                        "source_b": str(articles[j].get("source_id", "")),
                        "numbers_b": sorted(nums_b),
                    }
                )
    return bool(diffs), diffs[:5]


def compute_event_input_hash(articles: Sequence[dict[str, Any]]) -> str:
    """Hash SHA-256 determinista del conjunto de artículos evaluados para evitar recálculos."""
    canonical = sorted(
        (
            str(a.get("article_id", "")),
            str(a.get("source_id", "")),
            str(a.get("title_plain", "")),
            str(a.get("excerpt_plain", "")),
        )
        for a in articles
    )
    payload = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _select_distinct_source_articles(
    articles: Sequence[dict[str, Any]],
    max_articles: int,
) -> list[dict[str, Any]]:
    """Selecciona a lo sumo un artículo por medio fuente, acotado a `max_articles`."""
    seen_sources: set[str] = set()
    selected: list[dict[str, Any]] = []
    for art in articles:
        src = str(art.get("source_id", ""))
        if src in seen_sources:
            continue
        seen_sources.add(src)
        selected.append(art)
        if len(selected) >= max_articles:
            break
    return selected


def evaluate_event_discrepancy(
    event_id: str,
    articles: Sequence[dict[str, Any]],
    *,
    config: SemanticConfig | None = None,
    runtime: SemanticRuntime | None = None,
    embed_fn: EmbedFn | None = None,
    nli_fn: NliFn | None = None,
) -> EventDiscrepancyResult:
    """Calcula el índice transparente de discrepancias entre fuentes de un mismo evento."""
    cfg = config or SemanticConfig()
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    distinct = _select_distinct_source_articles(articles, cfg.max_articles_per_event)
    input_hash = compute_event_input_hash(distinct)

    num_flag, num_diffs = detect_numeric_mismatch(distinct)

    if len(distinct) < 2:
        return EventDiscrepancyResult(
            event_id=event_id,
            input_hash=input_hash,
            embed_model=cfg.embed_model,
            nli_model=cfg.nli_model,
            status="OK",
            pairs_evaluated=0,
            max_contradiction_score=0.0,
            mean_entailment_score=0.0,
            focus_divergence=0.0,
            numeric_mismatch_flag=num_flag,
            numeric_diffs=num_diffs,
            discrepancy_level="LOW",
            top_pair={},
            computed_at_utc=now_utc,
        )

    texts = [
        f"{str(a.get('title_plain', '')).strip()}. {str(a.get('excerpt_plain', '')).strip()}".strip(". ")
        for a in distinct
    ]

    vecs: Sequence[Sequence[float]] | None
    if embed_fn is not None:
        vecs = list(embed_fn(texts))
    elif runtime is not None:
        vecs = runtime.embed_texts(texts)
    else:
        vecs = None

    def _call_nli(ta: str, tb: str) -> dict[str, float] | None:
        if nli_fn is not None:
            return nli_fn(ta, tb)
        if runtime is not None:
            return runtime.score_nli_pair(ta, tb)
        return None

    cos_values: list[float] = []
    entail_values: list[float] = []
    max_contradiction = 0.0
    top_pair: dict[str, Any] = {}
    pairs_evaluated = 0
    nli_available = False

    for i in range(len(distinct)):
        for j in range(i + 1, len(distinct)):
            cos = (
                cosine_similarity_dense(vecs[i], vecs[j])
                if vecs is not None and len(vecs) == len(distinct)
                else None
            )
            if cos is not None:
                cos_values.append(cos)

            p_ab = _call_nli(texts[i], texts[j])
            p_ba = _call_nli(texts[j], texts[i])
            if p_ab is not None and p_ba is not None:
                nli_available = True
                pairs_evaluated += 1
                contra = max(
                    float(p_ab.get("contradiction", 0.0)),
                    float(p_ba.get("contradiction", 0.0)),
                )
                entail = (
                    float(p_ab.get("entailment", 0.0)) + float(p_ba.get("entailment", 0.0))
                ) / 2.0
                neutral = (
                    float(p_ab.get("neutral", 0.0)) + float(p_ba.get("neutral", 0.0))
                ) / 2.0
                entail_values.append(entail)

                if contra >= max_contradiction:
                    max_contradiction = contra
                    top_pair = {
                        "article_a_id": str(distinct[i].get("article_id", "")),
                        "source_a": str(distinct[i].get("source_id", "")),
                        "title_a": str(distinct[i].get("title_plain", "")),
                        "article_b_id": str(distinct[j].get("article_id", "")),
                        "source_b": str(distinct[j].get("source_id", "")),
                        "title_b": str(distinct[j].get("title_plain", "")),
                        "contradiction": round(contra, 4),
                        "entailment": round(entail, 4),
                        "neutral": round(neutral, 4),
                        "cosine_similarity": round(cos, 4) if cos is not None else None,
                    }

    focus_divergence = (
        max(0.0, min(2.0, 1.0 - (sum(cos_values) / len(cos_values))))
        if cos_values
        else 0.0
    )
    mean_entailment = (
        sum(entail_values) / len(entail_values) if entail_values else 0.0
    )

    if not nli_available and not cos_values:
        status = "DEGRADED"
    elif not nli_available:
        status = "DEGRADED"
    else:
        status = "OK"

    if max_contradiction >= cfg.contradiction_high_threshold:
        level = "HIGH"
    elif (
        max_contradiction >= cfg.contradiction_moderate_threshold
        or focus_divergence >= cfg.focus_divergence_high_threshold
        or (focus_divergence >= cfg.focus_divergence_moderate_threshold and num_flag)
    ):
        level = "MODERATE"
    else:
        level = "LOW"

    return EventDiscrepancyResult(
        event_id=event_id,
        input_hash=input_hash,
        embed_model=cfg.embed_model,
        nli_model=cfg.nli_model,
        status=status,
        pairs_evaluated=pairs_evaluated,
        max_contradiction_score=round(max(0.0, min(1.0, max_contradiction)), 4),
        mean_entailment_score=round(max(0.0, min(1.0, mean_entailment)), 4),
        focus_divergence=round(focus_divergence, 4),
        numeric_mismatch_flag=num_flag,
        numeric_diffs=num_diffs,
        discrepancy_level=level,
        top_pair=top_pair,
        computed_at_utc=now_utc,
    )


def persist_event_discrepancy(
    conn: sqlite3.Connection,
    result: EventDiscrepancyResult,
) -> bool:
    """Persiste el resultado en `event_semantic_discrepancies` (idempotente por input_hash)."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO event_semantic_discrepancies (
            event_id, input_hash, embed_model, nli_model, status,
            pairs_evaluated, max_contradiction_score, mean_entailment_score,
            focus_divergence, numeric_mismatch_flag, numeric_diffs_json,
            discrepancy_level, top_pair_json, computed_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            result.event_id,
            result.input_hash,
            result.embed_model,
            result.nli_model,
            result.status,
            result.pairs_evaluated,
            result.max_contradiction_score,
            result.mean_entailment_score,
            result.focus_divergence,
            1 if result.numeric_mismatch_flag else 0,
            json.dumps(result.numeric_diffs, ensure_ascii=False),
            result.discrepancy_level,
            json.dumps(result.top_pair, ensure_ascii=False),
            result.computed_at_utc,
        ),
    )
    return cur.rowcount > 0


def get_latest_event_discrepancy(
    conn: sqlite3.Connection,
    event_id: str,
) -> dict[str, Any] | None:
    """Obtiene el último registro consultivo de discrepancia semántica para un evento."""
    try:
        row = conn.execute(
            """
            SELECT event_id, input_hash, embed_model, nli_model, status,
                   pairs_evaluated, max_contradiction_score, mean_entailment_score,
                   focus_divergence, numeric_mismatch_flag, numeric_diffs_json,
                   discrepancy_level, top_pair_json, computed_at_utc
            FROM event_semantic_discrepancies
            WHERE event_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (event_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return {
        "event_id": str(row["event_id"]),
        "input_hash": str(row["input_hash"]),
        "embed_model": str(row["embed_model"]),
        "nli_model": str(row["nli_model"]),
        "status": str(row["status"]),
        "pairs_evaluated": int(row["pairs_evaluated"]),
        "max_contradiction_score": float(row["max_contradiction_score"]),
        "mean_entailment_score": float(row["mean_entailment_score"]),
        "focus_divergence": float(row["focus_divergence"]),
        "numeric_mismatch_flag": bool(row["numeric_mismatch_flag"]),
        "numeric_diffs": json.loads(row["numeric_diffs_json"] or "[]"),
        "discrepancy_level": str(row["discrepancy_level"]),
        "top_pair": json.loads(row["top_pair_json"] or "{}"),
        "computed_at_utc": str(row["computed_at_utc"]),
    }


def refresh_event_semantic_discrepancy(
    conn: sqlite3.Connection,
    event_id: str,
    *,
    rules_path: Path = DEFAULT_RULES_PATH,
    runtime: SemanticRuntime | None = None,
    embed_fn: EmbedFn | None = None,
    nli_fn: NliFn | None = None,
) -> EventDiscrepancyResult | None:
    """Recalcula y persiste la discrepancia solo si el evento tiene >=2 orígenes y cambió su hash."""
    cfg = load_semantic_config(rules_path)
    if not cfg.enabled:
        return None

    ev_row = conn.execute(
        "SELECT independent_origins_count FROM events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if ev_row is None or int(ev_row["independent_origins_count"]) < 2:
        return None

    art_rows = conn.execute(
        """
        SELECT article_id, source_id, title_plain, excerpt_plain
        FROM articles
        WHERE event_id = ?
        ORDER BY published_at_utc ASC, article_id ASC
        """,
        (event_id,),
    ).fetchall()
    articles = [dict(r) for r in art_rows]
    distinct = _select_distinct_source_articles(articles, cfg.max_articles_per_event)
    if len(distinct) < 2:
        return None

    input_hash = compute_event_input_hash(distinct)
    existing = conn.execute(
        """
        SELECT 1 FROM event_semantic_discrepancies
        WHERE event_id = ? AND input_hash = ? AND embed_model = ? AND nli_model = ?
        LIMIT 1
        """,
        (event_id, input_hash, cfg.embed_model, cfg.nli_model),
    ).fetchone()
    if existing is not None:
        return None

    active_runtime = runtime
    if active_runtime is None and embed_fn is None and nli_fn is None:
        active_runtime = get_shared_semantic_runtime(cfg)

    result = evaluate_event_discrepancy(
        event_id,
        distinct,
        config=cfg,
        runtime=active_runtime,
        embed_fn=embed_fn,
        nli_fn=nli_fn,
    )
    persist_event_discrepancy(conn, result)
    return result
