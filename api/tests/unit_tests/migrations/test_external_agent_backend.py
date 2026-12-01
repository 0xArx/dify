"""The deployed BYOA revisions preserve Native writers and existing data."""

import importlib.util
import io
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType, TracebackType
from typing import Self

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.schema import CreateIndex, CreateTable, SchemaItem

from models.agent import WorkflowAgentNodeBinding
from models.base import TypeBase
from models.types import AdjustedJSON

API = Path(__file__).resolve().parents[3]
VERSIONS = API / "migrations/versions"
BASE_MIGRATION = VERSIONS / "2026_11_09_1200-c3025a2a1109_add_external_agent_backend.py"
WRITER_DEFAULT = VERSIONS / "2026_11_12_1200-c3025dflt1112_default_external_agent_binding_job_config.py"
CAPTURE_POLICY = VERSIONS / "2026_11_20_1200-c3056cap1120_freeze_external_trace_capture_policy.py"
NEW_COLUMNS = frozenset({"binding_epoch", "external_job_config", "original_reference"})


def migration(path: Path) -> ModuleType:
    """Load a deployed revision without importing application orchestration."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def upgrade_byoa() -> None:
    """Apply the BYOA DDL and its two schema follow-ups in deployment order."""
    migration(BASE_MIGRATION).upgrade()
    migration(WRITER_DEFAULT).upgrade()
    migration(CAPTURE_POLICY).upgrade()


def downgrade_byoa() -> None:
    """Remove the BYOA schema through the same historical revisions in reverse order."""
    migration(CAPTURE_POLICY).downgrade()
    migration(WRITER_DEFAULT).downgrade()
    migration(BASE_MIGRATION).downgrade()


def managed_tables() -> dict[str, sa.Table]:
    """Return the final ORM schema created by the deployed revisions."""
    return {
        name: table
        for name, table in TypeBase.metadata.tables.items()
        if name.startswith("external_agent_") or name == "external_workflow_budgets"
    }


def native_values(*, suffix: str, node: str) -> dict[str, str]:
    """Represent a raw pre-BYOA writer; no Python model default can fill new columns."""
    return {
        "id": "00000000-0000-0000-0000-" + suffix,
        "tenant_id": "00000000-0000-0000-0000-000000000002",
        "app_id": "00000000-0000-0000-0000-000000000003",
        "workflow_id": "00000000-0000-0000-0000-000000000004",
        "workflow_version": "draft",
        "node_id": node,
        "binding_type": "reference",
        "current_snapshot_id": "00000000-0000-0000-0000-000000000006",
        "node_job_config": '{"task":"Native content remains unchanged"}',
        "created_at": "2026-11-24 00:00:00",
        "updated_at": "2026-11-24 00:00:00",
    }


def insert_values(connection: sa.Connection, table: str, values: Mapping[str, str | int]) -> None:
    """Insert bound test values into a test-owned, statically selected table."""
    connection.execute(
        sa.text(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(':' + name for name in values)})"),
        values,
    )


def legacy_binding_table() -> sa.Table:
    """Model existing Native columns and an index/constraint that ALTER must preserve."""
    current = WorkflowAgentNodeBinding.__table__
    assert isinstance(current, sa.Table)
    table = sa.Table(
        current.name,
        sa.MetaData(),
        *(
            sa.Column(column.name, column.type, nullable=column.nullable, primary_key=column.primary_key)
            for column in current.columns
            if column.name not in NEW_COLUMNS
        ),
        sa.UniqueConstraint("workflow_id", "node_id", name="native_binding_workflow_node_uq"),
    )
    sa.Index("native_binding_owner_node_idx", table.c.tenant_id, table.c.node_id)
    return table


def assert_final_schema(connection: sa.Connection) -> None:
    """Check final columns and ownership constraints, including nullable consent evidence."""
    expected = managed_tables()
    assert len(expected) == 17
    inspector = sa.inspect(connection)
    assert set(inspector.get_table_names()) == {*expected, "workflow_agent_node_bindings"}
    for name, table in expected.items():
        columns = {column["name"]: column for column in inspector.get_columns(name)}
        assert set(columns) == set(table.c.keys())
        assert {name: column["nullable"] for name, column in columns.items()} == {
            column.name: column.nullable for column in table.c
        }
        assert set(inspector.get_pk_constraint(name)["constrained_columns"]) == set(table.primary_key.columns.keys())
        assert {
            (index["name"], tuple(index["column_names"]), index["unique"]) for index in inspector.get_indexes(name)
        } == {(index.name, tuple(index.columns.keys()), index.unique) for index in table.indexes}
        assert {
            (constraint["name"], tuple(constraint["column_names"]))
            for constraint in inspector.get_unique_constraints(name)
        } == {
            (constraint.name, tuple(constraint.columns.keys()))
            for constraint in table.constraints
            if isinstance(constraint, sa.UniqueConstraint)
        }
    binding_columns = {column["name"]: column for column in inspector.get_columns("workflow_agent_node_bindings")}
    assert not binding_columns["external_job_config"]["nullable"]
    assert binding_columns["external_job_config"]["default"] is not None
    policy = next(
        column for column in inspector.get_columns("external_agent_trace_targets") if column["name"] == "capture_policy"
    )
    assert policy["nullable"]
    assert policy["default"] is None


def test_sqlite_upgrade_downgrade_reupgrade_preserves_native_rows_and_indexes(tmp_path: Path) -> None:
    """Real SQL preserves old data/writers and restores the predecessor on downgrade."""
    engine = sa.create_engine(sa.URL.create("sqlite", database=str(tmp_path / "external-agent-migration.db")))
    legacy = legacy_binding_table()
    legacy.metadata.create_all(engine)
    with engine.begin() as connection:
        before = native_values(suffix="000000000001", node="existing-native")
        insert_values(connection, legacy.name, before)
        original = connection.exec_driver_sql(f"SELECT {', '.join(before)} FROM {legacy.name}").one()
        context = MigrationContext.configure(connection, opts={"render_as_batch": True})
        with Operations.context(context):
            upgrade_byoa()
        assert_final_schema(connection)
        assert connection.exec_driver_sql(f"SELECT {', '.join(before)} FROM {legacy.name}").one() == original
        backfilled = connection.exec_driver_sql(
            "SELECT external_job_config, binding_epoch, original_reference FROM workflow_agent_node_bindings"
        ).one()
        assert json.loads(backfilled[0]) == {}
        assert backfilled[1:] == (None, None)
        after = native_values(suffix="000000000005", node="rolling-native")
        insert_values(connection, legacy.name, after)
        assert (
            json.loads(
                connection.exec_driver_sql(
                    "SELECT external_job_config FROM workflow_agent_node_bindings WHERE node_id='rolling-native'"
                ).scalar_one()
            )
            == {}
        )
        # Frozen evidence starts unknown even when a rolling writer reports a
        # true/false capture flag. There is no synthesized consent or default {}.
        for sequence, capture_content in enumerate((0, 1), start=1):
            insert_values(
                connection,
                "external_agent_trace_targets",
                {
                    "id": f"00000000-0000-0000-0000-{sequence:012}",
                    "tenant_id": before["tenant_id"],
                    "invocation_id": f"00000000-0000-0000-0001-{sequence:012}",
                    "target_kind": "asset",
                    "target_id": before["id"],
                    "provider": "langfuse",
                    "config_revision": "1",
                    "encrypted_config": "{}",
                    "capture_content": capture_content,
                },
            )
        assert connection.exec_driver_sql(
            "SELECT capture_content, capture_policy FROM external_agent_trace_targets ORDER BY id"
        ).all() == [(0, None), (1, None)]
        with Operations.context(context):
            downgrade_byoa()
        inspector = sa.inspect(connection)
        assert inspector.get_table_names() == [legacy.name]
        assert not NEW_COLUMNS.intersection(column["name"] for column in inspector.get_columns(legacy.name))
        assert {index["name"] for index in inspector.get_indexes(legacy.name)} == {"native_binding_owner_node_idx"}
        assert {item["name"] for item in inspector.get_unique_constraints(legacy.name)} == {
            "native_binding_workflow_node_uq"
        }
        native_snapshot = connection.exec_driver_sql(f"SELECT * FROM {legacy.name} ORDER BY node_id").all()
        assert len(native_snapshot) == 2
        with Operations.context(context):
            upgrade_byoa()
        assert_final_schema(connection)
        assert (
            connection.exec_driver_sql(f"SELECT {', '.join(legacy.c.keys())} FROM {legacy.name} ORDER BY node_id").all()
            == native_snapshot
        )
    engine.dispose()


def test_deploy_revision_joins_end_user_auth_and_preserves_byoa_history() -> None:
    """Apply only new DDL when upgrading from the previously deployed head."""
    scripts = ScriptDirectory(str(API / "migrations"))
    assert scripts.get_heads() == ["d3013dev1201"]
    merge = scripts.get_revision("d3013dev1201")
    assert merge is not None
    assert merge.down_revision == ("c1120oauthfix", "6ef794ace1e2")
    deployed = scripts.get_revision("c1120oauthfix")
    assert deployed is not None
    assert deployed.down_revision == "c3056dev1120"
    revisions = {revision.revision for revision in scripts.walk_revisions()}
    assert "c3025byoa1124" not in revisions
    dev_merge = scripts.get_revision("c3056dev1120")
    assert dev_merge is not None
    assert dev_merge.down_revision == ("b3025merge1119", "c3056merge1120")
    capture_merge = scripts.get_revision("c3056merge1120")
    assert capture_merge is not None
    assert capture_merge.down_revision == ("c3051merge1117", "c3056cap1120")
    capture_policy = scripts.get_revision("c3056cap1120")
    assert capture_policy is not None
    assert capture_policy.down_revision == "c3025dflt1112"
    head = scripts.get_revision("b3025merge1119")
    assert head is not None
    assert head.down_revision == ("b6b0741cf19d", "c3051merge1117")
    revisions = {rev.revision for rev in scripts.iterate_revisions("c3056dev1120", "base")}
    assert {"b3025merge1119", "c3056cap1120", "c3056merge1120", "c3056dev1120"} <= revisions
    assert {
        "d3025a2a1112",
        "d3046fe1115",
        "a6d8e0f2b413",
        "c3025a2a1109",
        "c3025merge1112",
        "c3046merge1115",
        "c3051merge1117",
        "8c2f5d7a1e30",
        "f8b6e2c4a901",
    } <= revisions
    deployed_merge = scripts.get_revision("b6b0741cf19d")
    assert deployed_merge is not None
    assert deployed_merge.down_revision == ("d3046fe1115", "a6d8e0f2b413", "f8b6e2c4a901")
    tokener = scripts.get_revision("a6d8e0f2b413")
    assert tokener is not None
    assert tokener.down_revision == "d4e5f6a7b8c9"
    external = scripts.get_revision("c3025a2a1109")
    assert external is not None
    assert external.down_revision == "e4f9a2c7b681"
    agent_merge = scripts.get_revision("d3025a2a1112")
    assert agent_merge is not None
    assert agent_merge.down_revision == ("f9b1c3e5a724", "c3025dflt1112")
    preserved_merge = scripts.get_revision("d3046fe1115")
    assert preserved_merge is not None
    assert preserved_merge.down_revision == ("d3025a2a1112", "b2e4c6d8a013")
    incoming_merge = scripts.get_revision("c3051merge1117")
    assert incoming_merge is not None
    assert incoming_merge.down_revision == ("c3046merge1115", "f8b6e2c4a901")
    file_scanning_merge = scripts.get_revision("c3046merge1115")
    assert file_scanning_merge is not None
    assert file_scanning_merge.down_revision == ("c3025merge1112", "8c2f5d7a1e30")
    evaluation_merge = scripts.get_revision("f8b6e2c4a901")
    assert evaluation_merge is not None
    assert evaluation_merge.down_revision == ("8c2f5d7a1e30", "c7e4a1b2d9f0")
    merged = scripts.get_revision("c3025merge1112")
    assert merged is not None
    assert merged.down_revision == ("c3025dflt1112", "b2e4c6d8a013")


@pytest.mark.parametrize("dialect", [postgresql.dialect(), mysql.dialect()])
def test_static_final_tables_match_models_for_supported_server_dialects(
    dialect: Dialect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The complete declared DDL is portable and matches every final model column."""
    metadata = sa.MetaData()
    tables: list[sa.Table] = []

    class Batch:
        def __enter__(self) -> Self:
            return self

        def __exit__(
            self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
        ) -> bool:
            del exc_type, exc_value, traceback
            return False

        def add_column(self, column: sa.Column[object]) -> None:
            compiled = str(sa.schema.CreateColumn(column).compile(dialect=dialect))
            if column.name == "external_job_config":
                assert column.server_default is not None
                assert "DEFAULT ('{}')" in compiled

        def alter_column(
            self,
            name: str,
            *,
            nullable: bool,
            existing_type: object,
            server_default: object,
            existing_nullable: bool | None = None,
        ) -> None:
            assert name == "external_job_config"
            assert nullable is False
            assert existing_nullable is not True
            assert isinstance(existing_type, AdjustedJSON)
            assert str(server_default) == "('{}')"

    class DDL:
        def create_table(self, name: str, *items: SchemaItem) -> None:
            table = sa.Table(name, metadata, *items)
            str(CreateTable(table).compile(dialect=dialect))
            tables.append(table)

        def create_index(self, name: str, table_name: str, columns: Sequence[str], unique: bool = False) -> None:
            index = sa.Index(name, *(metadata.tables[table_name].c[column] for column in columns), unique=unique)
            str(CreateIndex(index).compile(dialect=dialect))

        def add_column(self, table_name: str, column: sa.Column[object]) -> None:
            metadata.tables[table_name].append_column(column)
            str(sa.schema.CreateColumn(column).compile(dialect=dialect))

        def batch_alter_table(self, name: str) -> Batch:
            assert name == "workflow_agent_node_bindings"
            return Batch()

        def execute(self, statement: str) -> None:
            assert statement == (
                "UPDATE workflow_agent_node_bindings SET external_job_config = '{}' WHERE external_job_config IS NULL"
            )

    fake_operations = DDL()
    for path in (BASE_MIGRATION, WRITER_DEFAULT, CAPTURE_POLICY):
        module = migration(path)
        monkeypatch.setattr(module, "op", fake_operations)
        module.upgrade()
    assert len(tables) == 17
    assert sum(len(table.indexes) for table in tables) == 18
    assert (
        sum(isinstance(constraint, sa.UniqueConstraint) for table in tables for constraint in table.constraints) == 10
    )
    for table in tables:
        current = TypeBase.metadata.tables[table.name]
        assert set(table.c.keys()) == set(current.c.keys())
        assert set(table.primary_key.columns.keys()) == set(current.primary_key.columns.keys())
        assert {
            (constraint.name, tuple(constraint.columns.keys()))
            for constraint in table.constraints
            if isinstance(constraint, sa.UniqueConstraint)
        } == {
            (constraint.name, tuple(constraint.columns.keys()))
            for constraint in current.constraints
            if isinstance(constraint, sa.UniqueConstraint)
        }
        for column in table.c:
            expected = current.c[column.name]
            assert column.nullable == expected.nullable
            assert column.primary_key == expected.primary_key
            assert column.type.compile(dialect=dialect) == expected.type.compile(dialect=dialect)
        assert {(index.name, tuple(index.columns.keys()), index.unique) for index in table.indexes} == {
            (index.name, tuple(index.columns.keys()), index.unique) for index in current.indexes
        }
    policy = metadata.tables["external_agent_trace_targets"].c.capture_policy
    assert policy.nullable
    assert policy.server_default is None


@pytest.mark.parametrize("dialect", [postgresql.dialect(), mysql.dialect()])
def test_real_offline_ddl_preserves_json_default_through_not_null(dialect: Dialect) -> None:
    """Actual Alembic rendering retains the old-writer default on both ALTER steps."""
    output = io.StringIO()
    with Operations.context(
        MigrationContext.configure(dialect=dialect, opts={"as_sql": True, "output_buffer": output})
    ):
        upgrade_byoa()
        downgrade_byoa()
    rendered = output.getvalue()
    assert "capture_policy" in rendered
    assert "external_job_config" in rendered
    assert rendered.count("('{}')") >= 2
    assert "UPDATE workflow_agent_node_bindings SET external_job_config = '{}'" in rendered
    if dialect.name == "mysql":
        assert "MODIFY external_job_config JSON NOT NULL DEFAULT ('{}')" in rendered
    else:
        assert "ALTER COLUMN external_job_config SET DEFAULT ('{}')" in rendered


@pytest.mark.parametrize("dialect", [postgresql.dialect(), mysql.dialect(), sqlite.dialect()])
def test_model_default_is_the_same_portable_json_expression(dialect: Dialect) -> None:
    current = WorkflowAgentNodeBinding.__table__
    assert isinstance(current, sa.Table)
    column = current.c.external_job_config
    assert column.server_default is not None
    assert "DEFAULT ('{}')" in str(sa.schema.CreateColumn(column).compile(dialect=dialect))
    assert WorkflowAgentNodeBinding.__dataclass_fields__["external_job_config"].default_factory is dict
