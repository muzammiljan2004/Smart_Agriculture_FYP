"""Offline checks on the migration files themselves (no database)."""
import re
from pathlib import Path

import pytest

MIG = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
SQL = {p.name: p.read_text(encoding="utf-8") for p in sorted(MIG.glob("*.sql"))}
ALL = "\n".join(SQL.values()).lower()


def test_migration_names_are_ordered_and_unique():
    stamps = [n.split("_")[0] for n in SQL]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)
    assert all(re.fullmatch(r"\d{14}", s) for s in stamps)


@pytest.mark.known_defect
@pytest.mark.xfail(strict=True, reason="audit finding 1: advisor_fixes.sql revokes "
                   "public.rls_auto_enable(), which no migration creates, so the schema "
                   "cannot be rebuilt from the repo")
def test_every_referenced_function_is_created():
    referenced = set(re.findall(r"on function public\.(\w+)\(", ALL))
    created = set(re.findall(r"create (?:or replace )?function public\.(\w+)\(", ALL))
    assert referenced <= created, sorted(referenced - created)


def test_every_created_table_enables_rls():
    tables = set(re.findall(r"create table (?:if not exists )?public\.(\w+)", ALL))
    enabled = set(re.findall(r"alter table (?:if exists )?public\.(\w+)\s+enable row level "
                             r"security", ALL))
    assert tables <= enabled, sorted(tables - enabled)

