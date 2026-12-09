"""Freeze the existing knowledge collection for a local quality run, without re-embedding."""
import hashlib
import json

FIELDS = ["id", "dense", "text", "question", "answer", "section_path", "content_type", "category"]


def snapshot():
    from app.kb import milvus_client
    client = milvus_client.get_client()
    iterator = client.query_iterator(collection_name="knowledge", batch_size=128, output_fields=FIELDS,
                                     consistency_level="Strong")
    rows = []
    try:
        while batch := iterator.next():
            rows.extend({k: row[k] for k in FIELDS} for row in batch)
    finally:
        iterator.close()
    if not rows:
        raise ValueError("source collection knowledge is empty")
    digest = hashlib.sha256()
    rows.sort(key=lambda r: r["id"])
    for row in rows:
        row["dense"] = [float(x) for x in row["dense"]]
        digest.update(json.dumps(row, sort_keys=True, ensure_ascii=False).encode() + b"\n")
    version = digest.hexdigest()
    collection = "quality_" + version[:20]
    milvus_client.ensure_collection(client, collection)
    for i in range(0, len(rows), 128):
        milvus_client.upsert_vectors(client, rows[i:i + 128], collection)
    milvus_client.flush(client, collection)
    if milvus_client.count(client, collection) != len(rows):
        raise ValueError("snapshot count mismatch")
    print(json.dumps({"snapshot": version, "collection": collection}, indent=2))


if __name__ == "__main__":
    snapshot()
