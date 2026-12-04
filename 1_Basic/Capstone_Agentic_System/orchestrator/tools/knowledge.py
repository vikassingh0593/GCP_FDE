"""search_knowledge: the runbooks and postmortems, through orchestrator/retrieval/search.py."""

from __future__ import annotations

from common import results


def search_knowledge(question: str) -> dict:
    """Search the runbooks (what to do) and postmortems (what happened before) for a question,
    e.g. "what does PAY-H205 mean?" or "who approves a re-route?".

    Returns the most relevant documents with the sections that matched and their relevance.
    Only current runbook versions are searched. A postmortem is history, a hint, never proof
    of today's cause. If nothing relevant is found, say the documents don't cover it.

    Args:
        question: the question in plain words; include any exact code (PAY-H205, WX-HOLD).
    """
    # a. empty or very long question -> invalid_argument (cap the length, e.g. 500 characters)
    # b. out = search.search(question); any exception -> results.error("search", "unavailable", ...)
    # c. out["abstained"] or no documents -> results.no_evidence("search", "Nothing relevant ...")
    # d. for each document: an evidence ID per document version, e.g.
    #    results.evidence_id("DOC", doc["doc_key"]) -> "EV-DOC-RB-PAY-004@v2-…"; its doc_type,
    #    title, relevance, and the matched sections' text (the model cites the ID)
    # e. results.ok("KNW", question, "search", {"documents": [...], "codes": ..., "degraded": ...})
