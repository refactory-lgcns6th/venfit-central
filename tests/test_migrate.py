import psycopg
import pytest

from common import migrate, v4
from common.clients import LockedError, advisory_lock, connect_db
from common.migrate import MigrationError, apply, load_migrations


def write(directory, **files):
    for name, sql in files.items():
        (directory / f"{name}.sql").write_text(sql, encoding="utf-8", newline="\n")
    return directory


def test_repository_migrations_are_valid():
    load_migrations()


def test_repository_rejects_missing_or_changed_v4(tmp_path, monkeypatch):
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    write(tmp_path, V1__a="select 1", V2__b="select 2", V3__c="select 3")
    with pytest.raises(MigrationError, match="v6.0"):
        load_migrations(tmp_path)
    (tmp_path / v4.FILE).write_text("select 4")
    with pytest.raises(MigrationError, match="v6.0"):
        load_migrations(tmp_path)


def test_docs_next_to_main_repo_even_from_other_worktree(tmp_path, monkeypatch):
    main_git = tmp_path / "main repo" / ".git"
    worktree = tmp_path / "elsewhere" / "worktree"
    worktree.mkdir(parents=True)
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(v4.subprocess, "check_output", lambda *a, **kw: f"{main_git}\n")
    assert v4.docs_repo() == tmp_path / "venfit-docs"


def test_install_v4_checks_before_writing_and_preserves_existing(tmp_path):
    data = (migrate.MIGRATIONS_DIR / v4.FILE).read_bytes()
    target = tmp_path / v4.FILE
    with pytest.raises(ValueError, match="해시"):
        v4.install(tmp_path, b"broken")
    assert not target.exists()
    v4.install(tmp_path, data)
    v4.install(tmp_path, data)
    assert target.read_bytes() == data
    target.write_bytes(b"other")
    with pytest.raises(ValueError, match="덮어쓰지"):
        v4.install(tmp_path, data)
    assert target.read_bytes() == b"other"


def test_sorted_by_number_not_by_text(tmp_path):
    write(tmp_path, **{f"V{i}__t": f"select {i}" for i in range(1, 12)})
    assert [m.version for m in load_migrations(tmp_path)] == list(range(1, 12))


@pytest.mark.parametrize(
    "names", [["V1__a", "V3__b"], ["V2__a"], ["V1__a", "V1__b"], ["v1__a"], ["V01__a"], ["V1_a"]]
)
def test_rejects_wrong_names_and_numbers(tmp_path, names):
    write(tmp_path, **dict.fromkeys(names, "select 1"))
    with pytest.raises(MigrationError):
        load_migrations(tmp_path)


@pytest.mark.parametrize("sql", ["BEGIN;\nselect 1;", "select 1;\ncommit;", "rollback ;"])
def test_rejects_transaction_commands(tmp_path, sql):
    write(tmp_path, V1__a=sql)
    with pytest.raises(MigrationError, match="COMMIT"):
        load_migrations(tmp_path)


def test_allows_plpgsql_block(tmp_path):
    write(tmp_path, V1__a="do $$\nbegin\n  perform 1;\nend;\n$$;")
    assert len(load_migrations(tmp_path)) == 1


def test_checksum_ignores_line_endings(tmp_path):
    path = tmp_path / "V1__a.sql"
    path.write_bytes(b"select 1;\nselect 2;\n")
    unix = load_migrations(tmp_path)[0].checksum
    path.write_bytes(b"select 1;\r\nselect 2;\r\n")
    assert load_migrations(tmp_path)[0].checksum == unix


@pytest.fixture
def conn(database):
    with connect_db(database, autocommit=True) as connection:
        yield connection


@pytest.mark.services
def test_applies_each_file_once(conn, tmp_path):
    write(tmp_path, V1__a="create table a (n int); insert into a values (1);")
    assert apply(conn, load_migrations(tmp_path)) == 1
    write(tmp_path, V2__b="insert into a values (2); -- 100%")
    assert apply(conn, load_migrations(tmp_path)) == 1
    assert apply(conn, load_migrations(tmp_path)) == 0
    assert conn.execute("select n from a order by n").fetchall() == [(1,), (2,)]


@pytest.mark.services
def test_failed_file_leaves_nothing_and_can_be_fixed(conn, tmp_path):
    write(tmp_path, V1__a="create table a (n int)", V2__b="create table b (n int); select 1/0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        apply(conn, load_migrations(tmp_path))
    assert conn.execute("select to_regclass('a') is null, to_regclass('b') is null").fetchone() == (
        False,
        True,
    )
    write(tmp_path, V2__b="create table b (n int)")
    assert apply(conn, load_migrations(tmp_path)) == 1


@pytest.mark.services
def test_stops_when_applied_file_changed_or_is_missing(conn, tmp_path):
    write(tmp_path, V1__a="select 1", V2__b="select 2")
    migrations = load_migrations(tmp_path)
    apply(conn, migrations)
    with pytest.raises(MigrationError, match="새 버전"):
        apply(conn, migrations[:1])
    write(tmp_path, V1__a="select 9", V3__c="create table c (n int)")
    with pytest.raises(MigrationError, match="V1__a.sql"):
        apply(conn, load_migrations(tmp_path))
    assert conn.execute("select to_regclass('c')").fetchone() == (None,)


@pytest.mark.services
def test_two_runs_do_not_overlap(conn, database, tmp_path):
    with connect_db(database, autocommit=True) as other, advisory_lock(other, "migrate"):
        with pytest.raises(LockedError):
            apply(conn, [])
    assert apply(conn, []) == 0
