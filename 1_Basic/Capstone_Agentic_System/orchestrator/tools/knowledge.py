"""search_knowledge: the runbooks and postmortems, through orchestrator/retrieval/search.py."""

from __future__ import annotations

from common import results

SOURCE = "search"
MAX_QUESTION_CHARS = 500
MAX_SECTIONS_PER_DOC = 3                      # the best-matching sections of each document


def search_knowledge(question: str) -> dict:
    """Search the runbooks (what to do) and postmortems (what happened before) for a question,
    e.g. "what does PAY-H205 mean?" or "who approves a re-route?".

    Returns the most relevant documents with the sections that matched and their relevance.
    Only current runbook versions are searched. A postmortem is history, a hint, never proof
    of today's cause. If nothing relevant is found, say the documents don't cover it.

    Args:
        question: the question in plain words; include any exact code (PAY-H205, WX-HOLD).
    """
    from orchestrator.retrieval import search

    question = " ".join(str(question or "").split())
    if not question:
        return results.error(SOURCE, "invalid_argument", "question is empty")
    if len(question) > MAX_QUESTION_CHARS:
        return results.error(SOURCE, "invalid_argument",
                             f"question is {len(question)} characters; keep it under {MAX_QUESTION_CHARS}")
    try:
        out = search.search(question)
    except Exception as exc:                     # BigQuery or the embedding call failed or timed out
        return results.error(SOURCE, "unavailable", f"document search failed ({type(exc).__name__})")

    if out["abstained"] or not out["documents"]:
        return results.no_evidence(SOURCE, "Nothing in the runbooks or postmortems is relevant enough "
                                            "to this question: say the documents don't cover it.",
                                   data={"codes": out["codes"], "degraded": out["degraded"]})

    documents = []
    for doc in out["documents"]:
        doc_type = "postmortem" if doc["doc_id"].startswith("PM-") else "runbook"
        documents.append({
            "evidence_id": results.evidence_id("DOC", doc["doc_key"]),
            "doc_key": doc["doc_key"], "doc_type": doc_type, "title": doc["title"],
            "relevance": doc["relevance"],
            "use_as": "hint, not proof" if doc_type == "postmortem" else "procedure",
            "sections": [{"section": c["section"], "text": c["text"]} for c in doc["chunks"][:MAX_SECTIONS_PER_DOC]],
        })
    data = {"question": question, "codes": out["codes"], "degraded": out["degraded"], "documents": documents}
    return results.ok("KNW", question, SOURCE, data)
