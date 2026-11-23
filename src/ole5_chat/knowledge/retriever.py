"""Knowledge search over RAGent2, ported from the support agent's retriever: one find() per question, which rephrases, searches and grades each passage DIRECT or INFERENTIAL. Read-only; never raises."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any

from openinference.instrumentation import suppress_tracing

from ole5_chat.config import get_settings
from ole5_chat.knowledge.contracts import Evidence, Retrieval, Verdict
from ole5_chat.knowledge.qdrant_login import SessionLogin

log = logging.getLogger(__name__)

UNRELIABLE_STOPS = {"timeout", "error", "model_failed"}


class KnowledgeUnavailable(RuntimeError):
    """RAGent2 is not installed or not configured."""


def qdrant_client() -> Any:
    from qdrant_client import QdrantClient

    s = get_settings()
    qdrant_key = s.qdrant_api_key.get_secret_value() if s.qdrant_api_key else ""
    extra = {"auth": SessionLogin(s.qdrant_session_cookie)} if s.qdrant_login_email else {}
    return QdrantClient(url=s.qdrant_url, api_key=qdrant_key or None, timeout=int(s.qdrant_timeout), **extra)


class NoRerank:
    """Stands in for ragent2's cross-encoder. Ragent.retriever reads Ragent.reranker, which would download and load BAAI/bge-reranker-v2-m3 even when find(use_reranker=False); passing this keeps the model out entirely."""

    def score(self, query: str, candidates: Any) -> list:
        return list(candidates)


@lru_cache(maxsize=1)
def ragent() -> Any:
    s = get_settings()
    if not s.groq_api_key or not s.groq_api_key.get_secret_value():
        raise KnowledgeUnavailable("GROQ_API_KEY is not set")
    try:
        from ragent2 import Ragent
        from ragent2.config import Settings as RagSettings
    except ImportError as exc:
        raise KnowledgeUnavailable("ragent2 is not installed in this environment") from exc
    qdrant_key = s.qdrant_api_key.get_secret_value() if s.qdrant_api_key else ""
    voice = s.kb_retrieval_mode == "agentic_fast"
    return Ragent(client=qdrant_client(), reranker=NoRerank(), settings=RagSettings(
        groq_api_key=s.groq_api_key.get_secret_value(),
        groq_api_base=s.groq_api_base,
        answer_model=s.groq_model,
        qdrant_url=s.qdrant_url,
        qdrant_api_key=qdrant_key or None,
        embedding_service_url=s.embedding_service_url,
        embedding_service_timeout=s.kb_embed_timeout,
        candidate_pool_size=s.voice_kb_candidate_pool if voice else s.kb_candidate_pool,
        hybrid_prefetch_limit=(
            s.voice_kb_hybrid_prefetch_limit if voice else s.kb_candidate_pool
        ),
        top_k=s.voice_kb_top_k if voice else s.kb_top_k,
        tool_call_repair_attempts=(
            s.voice_kb_tool_repair_attempts if voice else s.kb_tool_repair_attempts
        ),
        max_search_rounds=s.voice_kb_max_rounds if voice else s.kb_max_rounds,
        grading_max_concurrency=s.voice_kb_grading_concurrency if voice else s.kb_grading_concurrency,
        find_timeout_seconds=s.voice_kb_find_timeout if voice else s.kb_find_timeout,
        search_passages_call_limit=(
            s.voice_kb_search_passages_call_limit if voice else 3
        ),
        search_agent_call_limit=(
            s.voice_kb_search_agent_call_limit if voice else 6
        ),
        find_model_attempts=(s.voice_kb_find_model_attempts if voice else 3),
        find_model_output_repairs=(
            s.voice_kb_find_model_output_repairs if voice else 1
        ),
    ))


@lru_cache(maxsize=8)
def tenant(name: str) -> Any:
    return ragent().tenant(name)


def reset() -> None:
    """Rebuild cached RAGent2 objects after a search setting changes."""
    tenant.cache_clear()
    ragent.cache_clear()


def warm(tenants: list[str]) -> None:
    rag = ragent()
    for part in ("client", "embedder", "retriever", "find_model"):
        getattr(rag, part)
    for name in tenants:
        tenant(name)


def _to_evidence(chunk: Any) -> Evidence:
    meta = getattr(chunk, "metadata", None) or {}
    return Evidence(
        text=getattr(chunk, "text", "") or "",
        document=getattr(chunk, "document_name", None) or meta.get("document_name") or "unknown",
        section=meta.get("section"),
        source_file=meta.get("source_file"),
        relation=(getattr(chunk, "relation", None) or "UNKNOWN").upper(),
        score=int(getattr(chunk, "score", 0) or 0),
        reason=getattr(chunk, "reason", "") or "",
        chunk_index=meta.get("chunk_index"),
    )


def _verdict(evidence: list[Evidence]) -> Verdict:
    if any(e.relation == "DIRECT" for e in evidence):
        return Verdict.ANSWERABLE
    return Verdict.PARTIAL if evidence else Verdict.NOT_IN_KB


TRANSIENT = ("tool_use_failed", "Failed to parse tool call arguments", "ReadTimeout", "Read timed out")


def _short(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _find(name: str, question: str):
    """Run find(), retrying only configured transient failures."""
    settings = get_settings()
    retries = (
        settings.voice_kb_find_retries
        if settings.kb_retrieval_mode == "agentic_fast"
        else settings.kb_find_retries
    )
    for attempt in range(retries + 1):
        try:
            with suppress_tracing():
                return tenant(name).find(question, use_reranker=False)
        except Exception as exc:
            if attempt == retries or not any(mark in str(exc) for mark in TRANSIENT):
                raise
            log.warning("kb  tenant=%s attempt=%d rejected tool call, trying again: %s", name, attempt + 1,
                        _short(str(exc)))


def retrieve(question: str, tenant_name: str) -> Retrieval:
    started = time.perf_counter()
    try:
        result = _find(tenant_name, question)
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        log.exception("ERROR kb  tenant=%s retrieval failed after ms=%d", tenant_name, elapsed)
        return Retrieval(query=question, verdict=Verdict.NOT_IN_KB, elapsed_ms=elapsed,
                         error=f"{type(exc).__name__}: {exc}")

    elapsed = int((time.perf_counter() - started) * 1000)
    evidence = [_to_evidence(c) for c in (getattr(result, "chunks", None) or ())]
    diagnostics = getattr(result, "diagnostics", None)
    retrieval = Retrieval(
        query=question,
        verdict=_verdict(evidence),
        evidence=evidence,
        queries_tried=list(getattr(diagnostics, "queries_tried", ()) or ()),
        stop_reason=getattr(diagnostics, "stop_reason", None),
        warnings=list(getattr(result, "warnings", ()) or ()),
        elapsed_ms=elapsed,
    )

    returned = {e.document for e in evidence}
    seen: dict[str, str] = {}
    for t in getattr(diagnostics, "trace", ()) or ():
        name = getattr(t, "document_name", None)
        if not name or getattr(t, "returned", False) or name in returned:
            continue
        seen[name] = getattr(t, "relation", None) or "ungraded"
    retrieval.considered = sorted(f"{n} ({r.lower()})" for n, r in seen.items())

    if not evidence and (retrieval.stop_reason in UNRELIABLE_STOPS or retrieval.warnings):
        retrieval.error = f"retrieval incomplete: {retrieval.stop_reason}"
        log.error("ERROR kb  incomplete retrieval stop=%s warnings=%s query=%r", retrieval.stop_reason,
                  retrieval.warnings, question[:80])

    log.info("kb  tenant=%s verdict=%s chunks=%d direct=%d ms=%d stop=%s queries_tried=%s",
             tenant_name, retrieval.verdict.value, len(evidence), len(retrieval.direct), elapsed,
             retrieval.stop_reason, retrieval.queries_tried)
    return retrieval


# The relations find() returns. A passage graded CONTEXT or IGNORE is dropped, as find() drops it.
KEPT_RELATIONS = {"DIRECT", "INFERENTIAL"}


def _grade(question: str, passage: Any) -> str:
    """RAGent2's own per-passage grading call, the one find() makes (ragent2.agent.grading.grade_chunk and _ask): the
    same prompt, request text, schema and call settings, graded against the customer's message as written."""
    from ragent2.agent.grading import grading_guidance
    from ragent2.agent.schemas import ChunkEvaluation
    from ragent2.llm.client import invoke_structured

    settings = ragent().settings
    request = f"QUESTION:\n{question}\n\nPASSAGE from {passage.document_name or 'unknown document'}:\n{passage.text}"
    evaluation = invoke_structured(
        ChunkEvaluation,
        [{"role": "system", "content": grading_guidance()}, {"role": "user", "content": request}],
        model=settings.answer_model,
        settings=settings,
        temperature=0.0,
        max_tokens=settings.metadata_max_output_tokens,
        timeout=settings.answer_timeout,
        max_attempts=settings.find_model_attempts,
        max_output_repairs=settings.find_model_output_repairs,
    )
    return evaluation.relation


def retrieve_direct(question: str, tenant_name: str) -> Retrieval:
    """One raw RAGent2 search() call, then each passage graded by RAGent2's own grading call, in parallel as find()
    grades them (grading_max_concurrency at a time). No query rewriting and no further search rounds: the customer's
    message as written is both the search query and the question the passages are graded against.

    A DIRECT passage makes the result answerable; only INFERENTIAL passages make it partial; none, not in the
    knowledge base. The Search node turns that into answered, partial or no answer as before.
    """
    started = time.perf_counter()
    try:
        with suppress_tracing():
            passages = tenant(tenant_name).search(question, use_reranker=False)
            workers = min(ragent().settings.grading_max_concurrency, len(passages)) or 1
            with ThreadPoolExecutor(max_workers=workers) as pool:
                relations = list(pool.map(lambda passage: _grade(question, passage), passages))
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        log.exception("ERROR kb  tenant=%s direct retrieval failed after ms=%d", tenant_name, elapsed)
        return Retrieval(query=question, verdict=Verdict.NOT_IN_KB, elapsed_ms=elapsed,
                         error=f"{type(exc).__name__}: {exc}")

    evidence: list[Evidence] = []
    for passage, relation in zip(passages, relations):
        if relation in KEPT_RELATIONS:
            item = _to_evidence(passage)
            item.relation = relation
            evidence.append(item)
    # No DIRECT passage: the result stands as partial or not in the knowledge base. A find() fallback could go here
    # later, at the cost of find()'s time on every miss:
    #     if not any(e.relation == "DIRECT" for e in evidence):
    #         return retrieve(question, tenant_name)
    elapsed = int((time.perf_counter() - started) * 1000)
    retrieval = Retrieval(query=question, verdict=_verdict(evidence), evidence=evidence,
                          queries_tried=[question], elapsed_ms=elapsed,
                          stop_reason="direct_search")
    log.info("kb  tenant=%s mode=direct verdict=%s searched=%d direct=%d inferential=%d ms=%d", tenant_name,
             retrieval.verdict.value, len(passages), relations.count("DIRECT"), relations.count("INFERENTIAL"),
             elapsed)
    return retrieval
