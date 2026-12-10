"""Engine construction is lazy (SQLAlchemy doesn't connect at create_engine()
time), so a postgres DSN can be exercised without a live server."""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import command

from impostarr.config import Settings
from impostarr.db import _alembic_config, init_db, make_engine, resolve_dsn


def test_make_engine_postgres_dsn_resolves_dialect_without_connecting():
    engine = make_engine("postgresql+psycopg://user:pass@localhost:5432/impostarr")

    assert engine.dialect.name == "postgresql"
    assert engine.dialect.driver == "psycopg"


def test_fresh_db_migrates_to_head_with_sync_and_dupe_columns(tmp_path):
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)

    insp = sa.inspect(engine)
    instance_cols = {c["name"] for c in insp.get_columns("instances")}
    verdict_cols = {c["name"] for c in insp.get_columns("verdicts")}
    assert {"last_polled_at", "last_backfilled_at"} <= instance_cols
    assert "dupe_info" in verdict_cols


def test_fresh_db_migrates_to_head_with_apply_at_column(tmp_path):
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)

    verdict_cols = {c["name"] for c in sa.inspect(engine).get_columns("verdicts")}
    assert "apply_at" in verdict_cols


def test_fresh_db_migrates_to_head_with_court_node_report_columns(tmp_path):
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)

    insp = sa.inspect(engine)
    plugin_result_cols = {c["name"] for c in insp.get_columns("plugin_results")}
    assert {
        "node_path", "node_config_fingerprint", "node_label", "parent_path",
        "duration_s", "tokens_in", "tokens_out", "cost", "provider", "model",
    } <= plugin_result_cols


def test_downgrade_then_upgrade_round_trip_preserves_head_columns(tmp_path):
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    # -7 from head (maparr ids -> phash numbering_source -> verdict
    # ruling -> court node reports -> verdict apply_at -> trash_items ->
    # sync timestamps/dupe info) lands on the initial schema revision.
    command.downgrade(cfg, "-8")
    insp = sa.inspect(engine)
    instance_cols = {c["name"] for c in insp.get_columns("instances")}
    assert "last_polled_at" not in instance_cols
    assert "trash_items" not in insp.get_table_names()

    command.upgrade(cfg, "head")
    insp = sa.inspect(engine)
    instance_cols = {c["name"] for c in insp.get_columns("instances")}
    verdict_cols = {c["name"] for c in insp.get_columns("verdicts")}
    assert {"last_polled_at", "last_backfilled_at"} <= instance_cols
    assert "dupe_info" in verdict_cols
    assert "apply_at" in verdict_cols
    assert "trash_items" in insp.get_table_names()


def test_fresh_db_migrates_to_head_with_trash_items_table(tmp_path):
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)

    insp = sa.inspect(engine)
    assert "trash_items" in insp.get_table_names()
    trash_cols = {c["name"] for c in insp.get_columns("trash_items")}
    assert {
        "id", "file_id", "job_id", "instance", "original_path", "trash_path",
        "size", "series_id", "episode_ids", "trashed_at", "expires_at",
        "deleted_at", "outcome",
    } <= trash_cols


def test_trash_items_migration_downgrades_alone(tmp_path):
    """Downgrading past the drop-phash-numbers, maparr-ids, phash-numbering_source,
    verdict-ruling, court-node-reports, and verdict-apply_at revisions
    (-7 from head) must drop only trash_items,
    leaving the sync-timestamps/dupe-info columns from the prior revision
    intact."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-7")
    insp = sa.inspect(engine)
    assert "trash_items" not in insp.get_table_names()
    instance_cols = {c["name"] for c in insp.get_columns("instances")}
    assert "last_polled_at" in instance_cols

    command.upgrade(cfg, "head")
    assert "trash_items" in sa.inspect(engine).get_table_names()


def test_verdict_apply_at_migration_downgrades_alone(tmp_path):
    """Downgrading past the drop-phash-numbers, maparr-ids, phash-numbering_source,
    verdict-ruling and court-node-reports revisions plus the
    verdict-apply_at revision (-6 from head) must drop the
    apply_at column, leaving trash_items and the sync-timestamps/dupe-info
    columns intact."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-6")
    insp = sa.inspect(engine)
    verdict_cols = {c["name"] for c in insp.get_columns("verdicts")}
    assert "apply_at" not in verdict_cols
    assert "dupe_info" in verdict_cols
    assert "trash_items" in insp.get_table_names()

    command.upgrade(cfg, "head")
    assert "apply_at" in {c["name"] for c in sa.inspect(engine).get_columns("verdicts")}


def test_court_node_reports_migration_downgrades_alone(tmp_path):
    """Downgrading past drop-phash-numbers, maparr-ids, phash-numbering_source and
    verdict-ruling to just before the court-node-reports revision
    (-5 from head) must drop only the node-identity/telemetry
    columns and revert the status CHECK constraint, leaving apply_at,
    trash_items, and dupe_info intact."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-5")
    insp = sa.inspect(engine)
    plugin_result_cols = {c["name"] for c in insp.get_columns("plugin_results")}
    assert not plugin_result_cols & {
        "node_path", "node_config_fingerprint", "node_label", "parent_path",
        "duration_s", "tokens_in", "tokens_out", "cost", "provider", "model",
    }
    verdict_cols = {c["name"] for c in insp.get_columns("verdicts")}
    assert "apply_at" in verdict_cols
    assert "dupe_info" in verdict_cols
    assert "trash_items" in insp.get_table_names()

    command.upgrade(cfg, "head")
    plugin_result_cols = {c["name"] for c in sa.inspect(engine).get_columns("plugin_results")}
    assert "node_path" in plugin_result_cols
    assert "model" in plugin_result_cols


def test_verdict_ruling_migration_downgrades_alone(tmp_path):
    """Downgrading past the drop-phash-numbers, maparr-ids and phash-numbering_source
    revisions plus the verdict-ruling revision (-4 from head) must drop
    only the ruling column, leaving the node-identity/telemetry columns,
    apply_at, trash_items, and dupe_info intact."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-4")
    insp = sa.inspect(engine)
    verdict_cols = {c["name"] for c in insp.get_columns("verdicts")}
    assert "ruling" not in verdict_cols
    assert "apply_at" in verdict_cols
    assert "dupe_info" in verdict_cols
    plugin_result_cols = {c["name"] for c in insp.get_columns("plugin_results")}
    assert "node_path" in plugin_result_cols

    command.upgrade(cfg, "head")
    assert "ruling" in {c["name"] for c in sa.inspect(engine).get_columns("verdicts")}


def test_phash_numbering_source_migration_downgrades_alone(tmp_path):
    """Downgrading past the drop-phash-numbers and maparr-ids revisions to just before the
    phash-numbering_source revision (-3 from head) must drop only that
    column, leaving the verdict ruling column intact."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-3")
    insp = sa.inspect(engine)
    phash_cols = {c["name"] for c in insp.get_columns("phash_corpus")}
    assert "numbering_source" not in phash_cols
    assert "ruling" in {c["name"] for c in insp.get_columns("verdicts")}

    command.upgrade(cfg, "head")
    phash_cols = {c["name"] for c in sa.inspect(engine).get_columns("phash_corpus")}
    assert "numbering_source" not in phash_cols


def test_fresh_db_migrates_to_head_with_verdict_ruling_column(tmp_path):
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)

    verdict_cols = {c["name"] for c in sa.inspect(engine).get_columns("verdicts")}
    assert "ruling" in verdict_cols


def test_existing_plugin_results_row_survives_court_node_reports_upgrade(tmp_path):
    """A plugin_results row written under the pre-court schema must survive
    the upgrade unchanged, with the new node-identity/telemetry columns
    NULL (no backfill)."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-4")
    with engine.begin() as conn:
        conn.execute(sa.text("PRAGMA foreign_keys=OFF"))
        conn.execute(
            sa.text(
                "INSERT INTO plugin_results "
                "(job_id, plugin_name, plugin_version, status, candidates, "
                " normalized, input_fingerprint, created_at) "
                "VALUES (1, 'whisper-subs', '0.1.0', 'ok', '[]', '[]', "
                " 'fp-pre-migration', :created_at)"
            ),
            {"created_at": datetime.now(UTC).isoformat()},
        )

    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        row = conn.execute(
            sa.text(
                "SELECT plugin_name, status, node_path, model "
                "FROM plugin_results WHERE input_fingerprint = 'fp-pre-migration'"
            )
        ).one()
    assert row.plugin_name == "whisper-subs"
    assert row.status == "ok"
    assert row.node_path is None
    assert row.model is None


def test_drop_phash_numbers_migration_downgrades_alone(tmp_path):
    """Downgrading just the drop-phash-numbers revision (-1 from head)
    restores the legacy phash number columns and makes episode_ids nullable,
    leaving the maparr-id columns in place; upgrading again drops them,
    backfilling NULL episode_ids with '[]'."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-1")
    insp = sa.inspect(engine)
    phash_cols = {c["name"]: c for c in insp.get_columns("phash_corpus")}
    assert {"season", "episodes", "numbering_source"} <= set(phash_cols)
    assert phash_cols["episode_ids"]["nullable"]

    with engine.begin() as conn:
        conn.execute(sa.text("PRAGMA foreign_keys=OFF"))
        conn.execute(
            sa.text(
                "INSERT INTO phash_corpus "
                "(frame_hash_id, external_ids, season, episodes, confidence, source, "
                " created_at) VALUES (1, '{}', 5, '[16]', 0.9, 'auto', :now)"
            ),
            {"now": datetime.now(UTC).isoformat()},
        )

    command.upgrade(cfg, "head")
    insp = sa.inspect(engine)
    phash = {c["name"]: c for c in insp.get_columns("phash_corpus")}
    assert not {"season", "episodes", "numbering_source"} & set(phash)
    assert not phash["episode_ids"]["nullable"]
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT episode_ids FROM phash_corpus")).scalar_one() == "[]"


def test_maparr_ids_migration_downgrades_alone(tmp_path):
    """Downgrading the drop-phash-numbers and maparr-ids revisions (-2 from
    head) must drop verdicts.claimed_episode_ids and
    phash_corpus.episode_ids."""
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)
    dsn = resolve_dsn(settings)
    cfg = _alembic_config(dsn)

    command.downgrade(cfg, "-2")
    insp = sa.inspect(engine)
    assert "claimed_episode_ids" not in {c["name"] for c in insp.get_columns("verdicts")}
    phash_cols = {c["name"] for c in insp.get_columns("phash_corpus")}
    assert "episode_ids" not in phash_cols
    assert {"season", "episodes", "numbering_source"} <= phash_cols

    command.upgrade(cfg, "head")
    insp = sa.inspect(engine)
    assert "claimed_episode_ids" in {c["name"] for c in insp.get_columns("verdicts")}
    assert "episode_ids" in {c["name"] for c in insp.get_columns("phash_corpus")}


def test_fresh_db_migrates_to_head_with_maparr_id_columns(tmp_path):
    settings = Settings(state_dir=tmp_path)
    engine = init_db(settings)

    insp = sa.inspect(engine)
    assert "claimed_episode_ids" in {c["name"] for c in insp.get_columns("verdicts")}
    assert "episode_ids" in {c["name"] for c in insp.get_columns("phash_corpus")}
