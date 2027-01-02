"""A look at the model's SQL before it runs: one SELECT that reads only the view analyst_events.

It's the second layer. The first is the database itself, where the analyst's role can read that view and
nothing else (see access.py), and that one holds even if this check misses something.
"""

from __future__ import annotations

import logging
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

VIEW = "analyst_events"

ONLY_THE_VIEW = f"Only the view {VIEW} can be read."

# Statements it can't parse are logged as a warning, then come back as a Command, which is refused here.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_WRITES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Into,
    exp.Lock,
    exp.DDL,
    exp.Drop,
    exp.Alter,
    exp.Command,
    exp.Copy,
    exp.Set,
)

# Functions that reach past the view: into the server and its files, into settings, into other tables by
# running SQL given as text, or that only wait.
_REFUSED_FUNCTIONS = re.compile(
    r"pg_(?!typeof$).*|lo_.*|dblink.*|ts_stat|ts_rewrite|(?:query|table|schema|database|cursor)_to_xml.*"
    r"|set_config|current_setting|nextval|setval|currval|lastval|has_\w+_privilege",
    re.IGNORECASE,
)


class QueryRefused(ValueError):
    """A query that isn't one SELECT over the view, with what to change."""


class QueryUnreadable(QueryRefused):
    """A query the parser can't read. Postgres's own message is better, if it can't read it either."""


def check_sql(sql: str) -> None:
    """Raise QueryRefused unless `sql` is one SELECT that reads only analyst_events."""
    # Step 1: Parse the SQL into a tree, so text inside strings and comments can't be mistaken for commands.
    try:
        statements = [statement for statement in sqlglot.parse(sql, dialect="postgres") if statement]
    except (SqlglotError, RecursionError) as error:
        raise QueryUnreadable(
            "The query couldn't be read as one SELECT, so it didn't run. Write it more simply."
        ) from error
    # Step 2: Allow exactly one statement, so nothing can be added after a semicolon.
    if len(statements) != 1:
        raise QueryRefused("Send one statement per call.")
    [statement] = statements
    # Step 3: Allow only reads, looking through the whole tree for writes hidden in a WITH or subquery.
    if not isinstance(statement, (exp.Query, *_WRITES)):
        raise QueryUnreadable("The query isn't a SELECT, so it didn't run.")  # a typo, such as SELEKT 1
    if not isinstance(statement, exp.Query) or statement.find(*_WRITES):
        raise QueryRefused("Only reads are allowed: send one SELECT, or WITH ... SELECT.")
    # Step 4: Allow only the view, names the query defines itself, and functions used as tables.
    for table in statement.find_all(exp.Table):
        if not _may_read(table):
            raise QueryRefused(f"{ONLY_THE_VIEW} The query also names {table.sql(dialect='postgres')}.")
    # Step 5: Refuse functions that reach past the view, such as pg_read_file, or only wait, such as pg_sleep.
    for function in statement.find_all(exp.Func):
        name = function.name if isinstance(function, exp.Anonymous) else function.sql_name()
        if _REFUSED_FUNCTIONS.fullmatch(name):
            raise QueryRefused(f"The function {name.lower()} isn't allowed.")


def _may_read(table: exp.Table) -> bool:
    """Whether a name in FROM is the view, something the query itself defines, or a function's rows."""
    if not isinstance(table.this, exp.Identifier):
        return True  # a function, such as jsonb_each(properties), which is checked as one
    # Postgres folds names that aren't quoted to lowercase.
    name = table.name if table.this.args.get("quoted") else table.name.lower()
    if table.args.get("db") or table.args.get("catalog"):
        return name == VIEW and table.db == "public" and not table.catalog
    return name == VIEW or name in _defined_around(table)


def _defined_around(table: exp.Table) -> set[str]:
    """The names a table could take from the WITHs around it. A name defined elsewhere in the query
    doesn't count, nor does one defined later or by the very CTE it's in, unless that's RECURSIVE: there,
    Postgres looks for a real table. In `WITH events AS (SELECT * FROM events) ...`, the inner one is real.
    """
    names = set[str]()
    inside: exp.Expr | None = None
    child: exp.Expr = table
    node = table.parent
    while node is not None:
        if isinstance(node, exp.With):
            inside = node
            for cte in node.expressions:
                if cte is child and not node.args.get("recursive"):
                    break
                names.add(_cte_name(cte))
        else:
            for with_ in node.args.values():
                if isinstance(with_, exp.With) and with_ is not inside:
                    names.update(_cte_name(cte) for cte in with_.expressions)
        child, node = node, node.parent
    return names


def _cte_name(cte: exp.Expr) -> str:
    quoted = cte.args["alias"].this.args.get("quoted")
    return cte.alias if quoted else cte.alias.lower()
