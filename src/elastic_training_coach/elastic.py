"""Thin Elasticsearch wrapper for bulk upserts, partial updates, and lookups."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from elasticsearch import Elasticsearch
from elasticsearch.helpers import bulk

from elastic_training_coach.config import Settings


@dataclass(frozen=True)
class IndexedDoc:
    index: str
    doc_id: str
    document: dict[str, Any]


class DocumentStore(Protocol):
    def bulk_upsert(
        self,
        docs: Iterable[IndexedDoc],
        *,
        refresh: bool = False,
        pipeline: str | None = None,
    ) -> int: ...
    def update_document(self, index: str, doc_id: str, fields: dict[str, Any]) -> None: ...
    def delete_document(self, index: str, doc_id: str) -> bool: ...
    def delete_by_workout_id(
        self, index: str, workout_id: str, *, source: str | None = None
    ) -> int: ...
    def delete_by_plan_id(self, index: str, plan_id: str) -> int: ...
    def search_lifting_workouts(
        self, index: str, *, start_iso: str, end_iso: str
    ) -> list[dict[str, Any]]: ...


class ElasticStore:
    """Handles idempotent bulk indexing, partial updates, and queries."""

    def __init__(self, client: Elasticsearch) -> None:
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings) -> ElasticStore:
        endpoints, api_key = settings.require_elasticsearch()
        client = Elasticsearch(hosts=endpoints, api_key=api_key)
        return cls(client)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ElasticStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def bulk_upsert(
        self,
        docs: Iterable[IndexedDoc],
        *,
        refresh: bool = False,
        pipeline: str | None = None,
    ) -> int:
        actions = []
        for item in docs:
            action: dict[str, Any] = {
                "_op_type": "index",
                "_index": item.index,
                "_id": item.doc_id,
                "_source": item.document,
            }
            if pipeline:
                action["pipeline"] = pipeline
            actions.append(action)
        if not actions:
            return 0
        success, _ = bulk(
            self._client,
            actions,
            refresh="wait_for" if refresh else False,
            raise_on_error=True,
        )
        return int(success)

    def bulk_update(
        self,
        index: str,
        updates: Iterable[tuple[str, dict[str, Any]]],
        *,
        refresh: bool = False,
    ) -> int:
        actions = [
            {
                "_op_type": "update",
                "_index": index,
                "_id": doc_id,
                "doc": fields,
            }
            for doc_id, fields in updates
        ]
        if not actions:
            return 0
        success, _ = bulk(
            self._client,
            actions,
            refresh="wait_for" if refresh else False,
            raise_on_error=True,
        )
        return int(success)

    def update_document(self, index: str, doc_id: str, fields: dict[str, Any]) -> None:
        self._client.update(index=index, id=doc_id, doc=fields, refresh="wait_for")

    def delete_document(self, index: str, doc_id: str) -> bool:
        response = self._client.options(ignore_status=[404]).delete(
            index=index,
            id=doc_id,
        )
        return response.get("result") == "deleted"

    def delete_by_workout_id(
        self, index: str, workout_id: str, *, source: str | None = None
    ) -> int:
        return self.delete_by_workout_ids(index, [workout_id], source=source)

    def delete_by_workout_ids(
        self,
        index: str,
        workout_ids: Iterable[str],
        *,
        source: str | None = None,
        batch_size: int = 500,
    ) -> int:
        ids = [str(wid) for wid in workout_ids if wid]
        if not ids:
            return 0
        total_deleted = 0
        for i in range(0, len(ids), batch_size):
            batch = ids[i : i + batch_size]
            filters: list[dict[str, Any]] = [{"terms": {"workout_id": batch}}]
            if source is not None:
                filters.append({"term": {"source": source}})
            response = self._client.options(ignore_status=[404]).delete_by_query(
                index=index,
                query={"bool": {"filter": filters}},
                conflicts="proceed",
                refresh=True,
            )
            total_deleted += int(response.get("deleted", 0))
        return total_deleted

    def delete_by_plan_id(self, index: str, plan_id: str) -> int:
        response = self._client.options(ignore_status=[404]).delete_by_query(
            index=index,
            query={"term": {"plan_id": plan_id}},
            conflicts="proceed",
            refresh=True,
        )
        return int(response.get("deleted", 0))

    def search_lifting_workouts(
        self, index: str, *, start_iso: str, end_iso: str
    ) -> list[dict[str, Any]]:
        """Fetch lifting-app workout summaries from `training-activities` for HR matching."""
        response = self._client.options(ignore_status=[404]).search(
            index=index,
            size=10000,
            source_includes=[
                "source",
                "activity_id",
                "start_time_utc",
                "end_time_utc",
                "activity_name",
            ],
            query={
                "bool": {
                    "filter": [
                        {"term": {"is_strength_activity": True}},
                        {"exists": {"field": "total_sets"}},
                        {
                            "range": {
                                "start_time_utc": {
                                    "gte": start_iso,
                                    "lte": end_iso,
                                }
                            }
                        },
                    ]
                }
            },
        )
        hits = response.get("hits", {}).get("hits", [])
        results: list[dict[str, Any]] = []
        for hit in hits:
            if "_source" in hit:
                item = dict(hit["_source"])
                item["_id"] = hit["_id"]
                results.append(item)
        return results

    def search_all_docs(
        self,
        index: str,
        *,
        query: dict[str, Any] | None = None,
        source_includes: list[str] | None = None,
        size: int = 10000,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Fetch documents matching `query` (up to `size`) as `(doc_id, _source)` pairs."""
        response = self._client.options(ignore_status=[404]).search(
            index=index,
            size=size,
            source_includes=source_includes,
            query=query or {"match_all": {}},
        )
        hits = response.get("hits", {}).get("hits", [])
        return [(str(hit["_id"]), dict(hit["_source"])) for hit in hits if "_source" in hit]
