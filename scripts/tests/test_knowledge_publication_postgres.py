"""Publication regressions against an explicitly isolated PostgreSQL database."""

import asyncio
import gzip
import json
import os
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from card_platform.knowledge_repository import KnowledgeRepository

from test_knowledge_intake_gate import fixture, publisher, reseal, save


@pytest.fixture
def publication(tmp_path, monkeypatch):
    dsn = os.environ.get("KNOWLEDGE_PUBLICATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires isolated KNOWLEDGE_PUBLICATION_TEST_DATABASE_URL")
    schema = "knowledge_publish_" + uuid4().hex
    test_dsn = make_conninfo(dsn, options=f"-c search_path={schema},public", application_name=schema)
    monkeypatch.setenv("DATABASE_URL", test_dsn)

    root = tmp_path / "batch"
    ledger, bundle = fixture(root)
    baseline = json.loads((root / "audit/baseline.json").read_text())
    refs = []
    for product in baseline["products"]:
        attrs = product["attributes"]
        source_key = attrs["source_key"]
        content = gzip.compress(json.dumps([]).encode(), mtime=0)
        checksum = sha256(content).hexdigest()
        artifact = {"source_key": source_key, "path": checksum + ".json.gz", "checksum": checksum}
        artifact_path = tmp_path / "official-checklists/artifacts" / artifact["path"]
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_bytes(content)
        refs.append(artifact)
        attrs.update(manufacturer="Topps", season_start=2025, official_artifact=artifact)
        product.update(entity_type="product", canonical_name="Product " + source_key, id=str(uuid4()))
        save(root, f"release/{source_key}.json", {
            "batch_key": "test-" + source_key,
            "manifest_version": 1,
            "required_regressions": [],
            "coverage": [],
            "sources": [{
                "key": source_key, "title": product["canonical_name"],
                "url": f"https://example.org/{source_key}", "publisher": "Topps",
                "source_type": "official_checklist", "retrieved_at": "2026-01-01T00:00:00Z",
            }],
            "entities": [{
                "key": source_key, "entity_type": "product", "canonical_name": product["canonical_name"],
                "source_key": source_key, "review_status": "approved",
                "attributes": {**attrs, "test_published_attribute": source_key},
            }],
        })
    ledger["baseline_capture"] = save(root, "audit/baseline.json", baseline)
    bundle.update(official_artifacts=refs, expected_previous_revision=1, image_assets=0, vector_records=0)
    reseal(root, ledger, bundle)
    save(root, "release/bundle.json", bundle)
    actor_id = uuid4()
    snapshot = {"version": 1, "entities": baseline["products"], "relations": [], "official_artifacts": refs}
    migrations = Path(__file__).resolve().parents[2] / "db/migrations"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            with psycopg.connect(test_dsn, autocommit=True) as connection:
                connection.execute("CREATE TABLE app_user(id uuid PRIMARY KEY)")
                for migration in ("0015_card_knowledge_base.sql", "0016_knowledge_graph_batches.sql"):
                    connection.execute((migrations / migration).read_text())
                connection.execute("CREATE TABLE market_comp(id uuid PRIMARY KEY, listing_title text)")
                connection.execute("""
                    CREATE TABLE card_definition(id uuid PRIMARY KEY, insert_name text, parallel_name text, card_number text)
                """)
                connection.execute("CREATE TABLE collection_item(id uuid PRIMARY KEY, card_definition_id uuid)")
                connection.execute("INSERT INTO app_user(id) VALUES (%s)", (actor_id,))
                workspace_id = connection.execute("SELECT id FROM knowledge_workspace").fetchone()[0]
                connection.execute(
                    "INSERT INTO knowledge_member(workspace_id,user_id,role) VALUES (%s,%s,'admin')",
                    (workspace_id, actor_id),
                )
                initial_id = connection.execute("""
                    INSERT INTO knowledge_version(workspace_id,version_number,snapshot,checksum,published_by)
                    VALUES (%s,1,%s,%s,%s) RETURNING id
                """, (workspace_id, Jsonb(snapshot), baseline["checksum"], actor_id)).fetchone()[0]
                connection.execute("UPDATE knowledge_workspace SET published_version_id=%s", (initial_id,))
            yield root, test_dsn, actor_id, initial_id, schema
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


async def wait_for_publisher_lock(dsn, app_name, publishing):
    async with await psycopg.AsyncConnection.connect(
        make_conninfo(dsn, application_name=app_name + "_watch"), autocommit=True,
    ) as watcher:
        async with asyncio.timeout(8):
            while True:
                waiting = await watcher.execute("""
                    SELECT 1 FROM pg_stat_activity WHERE application_name=%s AND wait_event_type='Lock'
                """, (app_name,))
                if await waiting.fetchone():
                    return
                if publishing.done():
                    publishing.result()
                    pytest.fail("publisher did not wait for the competing transaction")
                await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_publication_rejects_manual_revision_committed_while_publisher_waits(publication):
    root, dsn, actor_id, initial_id, app_name = publication
    module = publisher()
    repo = KnowledgeRepository()
    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as editor:
        workspace = await repo.workspace(editor)
        await repo.create_entity(editor, workspace, actor_id, {
            "entity_type": "product", "canonical_name": "Manual draft",
        }, None)

        publishing = asyncio.create_task(module.publish(root, apply=True))
        try:
            await wait_for_publisher_lock(dsn, app_name, publishing)
            await editor.commit()
            with pytest.raises(ValueError, match="revision"):
                await publishing
        finally:
            if not publishing.done():
                publishing.cancel()
                await asyncio.gather(publishing, return_exceptions=True)

    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as reader:
        current = await repo.workspace(reader)
        assert current["revision"] == 2
        assert current["published_version_id"] == initial_id
        rows = await reader.execute("SELECT canonical_name,review_status FROM knowledge_entity")
        assert await rows.fetchall() == [{"canonical_name": "Manual draft", "review_status": "draft"}]


@pytest.mark.asyncio
async def test_manual_review_holding_product_lock_can_commit_before_publication_cas(publication):
    root, dsn, actor_id, initial_id, app_name = publication
    module = publisher()
    repo = KnowledgeRepository()
    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as editor:
        workspace = await repo.workspace(editor)
        product = json.loads((root / "audit/baseline.json").read_text())["products"][0]
        await editor.execute("""
            INSERT INTO knowledge_entity(id,workspace_id,entity_type,canonical_name,normalized_name,
                                         attributes,source,review_status,created_by)
            VALUES (%s,%s,'product','Product a','product a',%s,%s,'approved',%s)
        """, (product["id"], workspace["id"], Jsonb(product["attributes"]),
              Jsonb({"source_key": "a"}), actor_id))
        await editor.commit()

        await editor.execute("SELECT id FROM knowledge_entity WHERE id=%s FOR UPDATE", (product["id"],))
        publishing = asyncio.create_task(module.publish(root, apply=True))
        try:
            await wait_for_publisher_lock(dsn, app_name, publishing)
            await editor.execute("SET LOCAL lock_timeout = '500ms'")
            await repo.review(editor, workspace, actor_id, "entity", product["id"], "rejected", None)
            await editor.commit()
            with pytest.raises(ValueError, match="revision"):
                await publishing
        finally:
            if not publishing.done():
                publishing.cancel()
                await asyncio.gather(publishing, return_exceptions=True)

    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as reader:
        current = await repo.workspace(reader)
        assert current["revision"] == 2
        assert current["published_version_id"] == initial_id
        rows = await reader.execute("SELECT canonical_name,review_status,attributes FROM knowledge_entity")
        assert await rows.fetchall() == [{
            "canonical_name": "Product a", "review_status": "rejected", "attributes": product["attributes"],
        }]
        batches = await reader.execute("SELECT count(*) AS n FROM knowledge_import_batch")
        assert (await batches.fetchone())["n"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True], ids=["superseded", "rolled_back"])
async def test_publication_replay_reports_historical_result_without_republishing(publication, rollback):
    root, dsn, actor_id, initial_id, _ = publication
    module = publisher()
    repo = KnowledgeRepository()
    published = await module.publish(root, apply=True)
    assert published["status"] == "published" and published["version"] == 2
    current_replay = await module.publish(root, apply=True)
    assert current_replay["status"] == "already_published"

    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as connection:
        workspace = await repo.workspace(connection)
        published_id = workspace["published_version_id"]
        if rollback:
            newer = await repo.rollback(connection, workspace, actor_id, initial_id, workspace["revision"], None)
        else:
            newer = await repo.publish(connection, workspace, actor_id, workspace["revision"], "later version", None)
        await connection.commit()
        count = await connection.execute("SELECT count(*) AS n FROM knowledge_version")
        original_count = (await count.fetchone())["n"]

    historical = await module.publish(root, apply=True)
    assert historical["status"] == "previously_published"
    assert historical["is_current"] is False
    assert historical["version_id"] == str(published_id)
    assert historical["current_version_id"] == str(newer["id"])

    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as reader:
        assert (await repo.workspace(reader))["published_version_id"] == newer["id"]
        count = await reader.execute("SELECT count(*) AS n FROM knowledge_version")
        assert (await count.fetchone())["n"] == original_count
