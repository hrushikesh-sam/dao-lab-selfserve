"""AUD-14 docs parity: the docs name what the code defines.

1. README.md names every `daolab` subcommand path the CLI parser defines.
2. plan/09 names every table of a freshly migrated DB.
3. plan/09 names every job kind and reservation state the code defines.
4. The completion count in README.md and COMPLETION_LOG.md matches plan/10's status column.

Every list is derived from the code (the parser `cli.main` builds, `sqlite_master` after
`models.init_db`, the CHECK constraints and `models.py`'s tuples), never written out here.
A name counts as named in plan/09 only in backticks (`active`), so a common word in prose can't
pass for it; a CLI path counts only as the literal `daolab <path>`.
"""
import argparse
import re
from pathlib import Path

import pytest

from service import cli, models
from tests.conftest import REPO

ROOT = Path(REPO)
PLAN_09 = "plan/09-backend-system-design.md"
PLAN_10 = "plan/10-backend-tasksheet.md"


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8-sig")


def unnamed(names, text):
    return sorted(n for n in set(names) if f"`{n}`" not in text)


# ---- 1. the CLI -------------------------------------------------------------------------------

class _Built(Exception):
    """Raised instead of parsing argv: the parser is complete by then."""


def cli_parser(monkeypatch):
    seen = {}

    def capture(self, *args, **kwargs):
        seen["parser"] = self
        raise _Built

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", capture)
    with pytest.raises(_Built):
        cli.main()
    return seen["parser"]


def command_paths(parser, prefix=()):
    """Every leaf command path, e.g. ("snapshot", "cancel-delete")."""
    groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not groups:
        return [prefix]
    out = []
    for group in groups:
        for name, sub in group.choices.items():
            out += command_paths(sub, prefix + (name,))
    return out


def test_readme_names_every_cli_command(monkeypatch):
    paths = command_paths(cli_parser(monkeypatch))
    assert paths and any(len(p) > 1 for p in paths), "the parser walk found no nested commands"
    readme = read("README.md")
    missing = sorted(" ".join(p) for p in paths if f"daolab {' '.join(p)}" not in readme)
    assert missing == [], f"README.md does not name: {missing}"


# ---- 2. and 3. the schema ---------------------------------------------------------------------

@pytest.fixture
def migrated(tmp_path):
    conn = models.connect(str(tmp_path / "parity.db"))
    try:
        models.init_db(conn)
        yield conn
    finally:
        conn.close()


def table_sql(conn, table):
    return conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,)).fetchone()[0]


def check_values(sql, column):
    """The values of `column ... CHECK (column IN ('a', 'b', ...))` in a CREATE TABLE text."""
    m = re.search(rf"\b{column}\s+TEXT\b[^,]*?CHECK\s*\(\s*{column}\s+IN\s*\(([^)]*)\)", sql, re.S)
    assert m, f"no CHECK ({column} IN (...)) in the table definition"
    return re.findall(r"'([^']*)'", m.group(1))


def test_plan_09_names_every_table(migrated):
    tables = [r[0] for r in migrated.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    assert tables, "the migrated DB has no tables"
    assert unnamed(tables, read(PLAN_09)) == []


def test_plan_09_names_every_job_kind(migrated):
    kinds = set(models.JOB_KINDS) | set(check_values(table_sql(migrated, "jobs"), "kind"))
    assert unnamed(kinds, read(PLAN_09)) == []


def test_plan_09_names_every_reservation_state(migrated):
    states = (set(models.RESERVATION_STATES)
              | set(check_values(table_sql(migrated, "reservations"), "state")))
    assert unnamed(states, read(PLAN_09)) == []


# ---- 4. the completion count ------------------------------------------------------------------

def task_statuses():
    """The Status cell of every row of every plan/10 table whose first header cell is `ID`."""
    statuses, header = [], None
    for line in read(PLAN_10).splitlines():
        if not line.startswith("|"):
            header = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if header is None:
            header = cells
        elif not re.fullmatch(r"[\s|:-]+", line) and header[0] == "ID":
            statuses.append(cells[-1])
    return statuses


@pytest.mark.parametrize("doc", ["README.md", "COMPLETION_LOG.md"])
def test_completion_count_matches_plan_10(doc):
    statuses = task_statuses()
    done = sum(s.lower().startswith("done") for s in statuses)
    m = re.search(r"\b(\d+) of (\d+) tasks\b", read(doc))
    assert m, f"{doc} gives no 'N of M tasks' count"
    assert (int(m.group(1)), int(m.group(2))) == (done, len(statuses))
