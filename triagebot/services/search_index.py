"""Local vector index of Jira issues (Chroma), used to find possible duplicates by meaning.

Run `python scripts/rebuild_index.py` to rebuild the index from Jira.
"""

import logging

import chromadb
from chromadb.config import Settings

from triagebot import config
from triagebot.services import jira_client

logger = logging.getLogger(__name__)

COLLECTION_NAME = "jira_issues"


def _collection():
    """Open the Chroma collection of Jira issues (created on first use), using cosine distance."""
    client = chromadb.PersistentClient(
        path=config.CHROMA_PATH,
        settings=Settings(anonymized_telemetry=False),  # don't send usage statistics to Chroma
    )
    # No embedding function is given, so Chroma uses its default local model (all-MiniLM-L6-v2).
    return client.get_or_create_collection(
        name=COLLECTION_NAME,
        configuration={"hnsw": {"space": "cosine"}},
    )


def _document(summary, description):
    """Build the text that gets turned into an embedding for one issue."""
    return f"{summary}\n{description}"


def add_issue(key, summary, description, status):
    """Add one issue to the index, or update it if that key is already there."""
    _collection().upsert(
        ids=[key],
        documents=[_document(summary, description)],
        metadatas=[{"summary": summary, "description": description, "status": status}],
    )
    logger.info("Indexed %s", key)


def sync_from_jira():
    """Rebuild the index from every issue in the Jira project and return how many were indexed."""
    # Fetch first: if Jira fails, we stop here and the old index is left untouched.
    issues = jira_client.get_all_issues()

    collection = _collection()
    # Empty the index, so issues that were deleted in Jira don't stay in it.
    old_ids = collection.get(include=[])["ids"]
    if old_ids:
        collection.delete(ids=old_ids)

    if not issues:
        return 0
    ids, documents, metadatas = [], [], []
    for issue in issues:
        ids.append(issue["key"])
        documents.append(_document(issue["summary"], issue["description"]))
        metadatas.append({"summary": issue["summary"], "description": issue["description"], "status": issue["status"]})
    collection.add(ids=ids, documents=documents, metadatas=metadatas)
    return len(issues)


def search_similar(text, k=5):
    """Return up to k indexed issues closest in meaning to the text, closest first."""
    collection = _collection()
    count = collection.count()
    if count == 0:
        return []  # empty index: nothing to compare against
    result = collection.query(
        query_texts=[text],
        n_results=min(k, count),
        include=["metadatas", "distances"],
    )
    # Chroma answers several query texts at once and returns one list per text.
    # We sent a single text, so everything we need is at index [0].
    matches = []
    for key, metadata, distance in zip(result["ids"][0], result["metadatas"][0], result["distances"][0]):
        matches.append({
            "key": key,
            "summary": metadata["summary"],
            "description": metadata["description"],
            "status": metadata["status"],
            "distance": distance,  # cosine distance: lower means more similar
        })
    return matches
