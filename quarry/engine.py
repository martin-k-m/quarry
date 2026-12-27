"""Execute a parsed query against one or two CSV files.

The query runs in stages: a scan over the CSV, an optional hash join with a second
CSV, an optional filter, grouping or projection, an optional sort, then distinct
and limit. Each stage builds its full list of rows before the next one starts, so
nothing streams: LIMIT slices the finished result, and a file has to fit in memory.

Every CSV value is a string. Comparisons coerce a pair to numbers when both look
numeric and fall back to string order otherwise, so `age > 30` does the numeric
thing while `name = 'ada'` does the lexical one, without a schema to declare.

A column is named bare (`age`) or qualified (`people.age`). With a single table
either form resolves against it. With a join a bare name resolves only when one
side has it; a name both sides carry is ambiguous and must be qualified.
"""

from __future__ import annotations

import csv
import itertools
import os
import re
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass

from .parser import (
    Aggregate,
    Alias,
    And,
    Between,
    BinOp,
    Column,
    Compare,
    Func,
    In,
    Like,
    Literal,
    Neg,
    Not,
    Or,
    Query,
    render_expr,
)


class QueryError(ValueError):
    """A query that parses but cannot run, like an unknown column or a missing file."""


# ── Schema and column resolution ─────────────────────────────────────────────
class Schema:
    """The set of tables in play and the rules for naming a column across them.

    With one table, a row is keyed by the bare CSV field names. With a join, a
    row is keyed by qualified `table.column` names, so the two sides never
    collide. `resolve` turns a written reference into the key a row actually
    uses, and is where unknown and ambiguous columns are caught.
    """

    def __init__(self, tables: list[tuple[str, list[str]]]):
        self.tables = tables               # list of (alias, fields), in FROM order
        self.joined = len(tables) > 1
        self._owners: dict[str, list[str]] = {}
        for alias, fields in tables:
            for c in fields:
                self._owners.setdefault(c, []).append(alias)

    def key(self, alias: str, col: str) -> str:
        return f"{alias}.{col}" if self.joined else col

    def all_keys(self) -> list[str]:
        return [self.key(a, c) for a, fields in self.tables for c in fields]

    def resolve(self, ref: str) -> str:
        table, dot, name = ref.partition(".")
        if dot:
            match = [fields for a, fields in self.tables if a == table]
            if not match:
                raise QueryError(f"unknown table {table!r} in {ref!r}")
            if name not in match[0]:
                raise QueryError(
                    f"unknown column {ref!r}; available: {', '.join(self.all_keys())}"
                )
            return self.key(table, name)

        owners = self._owners.get(ref, [])
        if not owners:
            raise QueryError(
                f"unknown column {ref!r}; available: {', '.join(self.all_keys())}"
            )
        if len(owners) > 1:
            qualified = " or ".join(f"{a}.{ref}" for a in owners)
            raise QueryError(f"column {ref!r} is ambiguous; qualify it as {qualified}")
        return self.key(owners[0], ref)


# ── Select item helpers ──────────────────────────────────────────────────────
def _item_expr(item):
    # The underlying thing a select item computes: a column reference (str) or
    # an Aggregate. AS only renames the output, it does not change the value.
    return item.item if isinstance(item, Alias) else item


def _item_name(item) -> str:
    if isinstance(item, Alias):
        return item.name
    if isinstance(item, Aggregate):
        return item.name
    if isinstance(item, str):
        return item  # a column reference string, bare or qualified
    return render_expr(item)  # a computed arithmetic expression


# ── Entry point ──────────────────────────────────────────────────────────────
def execute(query: Query, base_dir: str = ".") -> tuple[list[str], list[dict[str, str]]]:
    schema, rows = _build_source(query, base_dir)
    _check_output_names(query.columns)
    _check_predicate(query.where, schema, "WHERE")
    _check_predicate(query.having, schema, "HAVING")

    if query.where is not None:
        rows = [r for r in rows if _truth(query.where, r, schema)]

    if _is_aggregation(query):
        out_cols, result = _aggregate(query, rows, schema)
    else:
        out_cols, result = _project(query, rows, schema)

    if query.distinct:
        result = _dedup(result, out_cols)
    if query.limit is not None:
        result = result[: query.limit]
    return out_cols, result


def _walk(node):
    # Every node of an expression tree, including the node itself.
    yield node
    if is_dataclass(node):
        for f in dataclass_fields(node):
            yield from _walk(getattr(node, f.name))
    elif isinstance(node, tuple):
        for item in node:
            yield from _walk(item)


def _check_predicate(tree, schema: Schema, clause: str) -> None:
    # AND and OR stop early and an empty table evaluates nothing, so a misspelled
    # name would otherwise pass whenever no row happens to reach it.
    for node in _walk(tree):
        if isinstance(node, Column):
            schema.resolve(node.ref)
        elif isinstance(node, Func) and node.name not in _SCALAR_FUNCS:
            raise QueryError(f"unknown function {node.name.upper()}")
        elif isinstance(node, Aggregate) and clause == "WHERE":
            raise QueryError(
                f"aggregate {node.name} is not allowed in WHERE; use HAVING to filter groups"
            )


def _check_output_names(columns) -> None:
    # Rows are keyed by output name, so a second column with the same name would
    # silently replace the first.
    seen: dict = {}
    for item in columns:
        if item == "*":
            continue
        name = _item_name(item)
        if seen.setdefault(name, _item_expr(item)) != _item_expr(item):
            raise QueryError(f"two columns are both named {name!r}; rename one with AS")


# ── Scan and join ────────────────────────────────────────────────────────────
def _load(token: str, base_dir: str) -> tuple[str, list[str], list[dict[str, str]]]:
    path = _resolve(token, base_dir)
    if not os.path.isfile(path):
        raise QueryError(f"no such table: {path}")
    # utf-8-sig drops the byte order mark Excel writes, which would otherwise
    # become part of the first column's name.
    with open(path, newline="", encoding="utf-8-sig") as f:
        # The csv module returns a record as soon as its last line is read. One
        # that arrives after the file has run out had a quote left open, and
        # holds every line after that quote as a single field.
        ended: list[bool] = []

        def mark_end():
            ended.append(True)
            yield from ()

        # strict refuses text after a closing quote, which is what a stray quote
        # looks like when a later quote closes it. It cannot catch one closed by
        # a quote at the end of a field: that is valid CSV.
        reader = csv.DictReader(itertools.chain(f, mark_end()), strict=True)
        unclosed = f"a quoted field is never closed in {path}"
        start = 1
        try:
            names = list(reader.fieldnames or [])
            repeated = next((c for i, c in enumerate(names) if c and c in names[:i]), None)
            if repeated is not None:
                raise QueryError(f"{path} has the column {repeated!r} twice; rename one")
            rows = []
            start = reader.line_num + 1
            for r in reader:
                # DictReader leaves a short row's fields None and parks a long row's
                # surplus under a None key. Normalise both, so every value downstream
                # is a str and a missing field reads as a written-but-blank one.
                rows.append({c: r.get(c) or "" for c in names})
                start = reader.line_num + 1
        except csv.Error as e:
            # With strict, a quote still open when the file runs out arrives here.
            if ended:
                raise QueryError(unclosed) from None
            raise QueryError(f"{path} line {start}: {e}") from None
        return _alias(token), names, rows


def _build_source(query: Query, base_dir: str):
    la, lf, lrows = _load(query.table, base_dir)
    if query.join is None:
        return Schema([(la, lf)]), lrows

    ra, rf, rrows = _load(query.join.table, base_dir)
    if la == ra:
        raise QueryError(
            f"join needs two differently named tables; both sides are {la!r}"
        )
    schema = Schema([(la, lf), (ra, rf)])

    s1 = _join_side(query.join.left, la, lf, ra, rf)
    s2 = _join_side(query.join.right, la, lf, ra, rf)
    if {s1[0], s2[0]} != {"L", "R"}:
        raise QueryError("JOIN ON must compare a column from each table")
    lcol = s1[1] if s1[0] == "L" else s2[1]
    rcol = s1[1] if s1[0] == "R" else s2[1]

    # Hash join: bucket the right side by its key, then probe once per left row.
    buckets: dict[object, list[dict[str, str]]] = {}
    for rr in rrows:
        buckets.setdefault(_norm(rr[rcol]), []).append(rr)

    joined: list[dict[str, str]] = []
    for lr in lrows:
        matches = buckets.get(_norm(lr[lcol]), [])
        if matches:
            for rr in matches:
                row = {f"{la}.{c}": lr[c] for c in lf}
                row.update({f"{ra}.{c}": rr[c] for c in rf})
                joined.append(row)
        elif query.join.kind == "left":
            # A left row with no match still appears once. The right side's
            # columns are filled with the empty string, the same value a missing
            # CSV field reads as, so nothing downstream has to learn a new null.
            row = {f"{la}.{c}": lr[c] for c in lf}
            row.update({f"{ra}.{c}": "" for c in rf})
            joined.append(row)
    return schema, joined


def _join_side(col: Column, la, lf, ra, rf) -> tuple[str, str]:
    # Which table an ON column belongs to, and its bare name in that CSV.
    if col.table is not None:
        if col.table == la:
            if col.name not in lf:
                raise QueryError(f"unknown column {col.ref!r}")
            return "L", col.name
        if col.table == ra:
            if col.name not in rf:
                raise QueryError(f"unknown column {col.ref!r}")
            return "R", col.name
        raise QueryError(f"unknown table {col.table!r} in {col.ref!r}")

    in_l, in_r = col.name in lf, col.name in rf
    if in_l and in_r:
        raise QueryError(
            f"column {col.name!r} is ambiguous in JOIN ON; qualify it as "
            f"{la}.{col.name} or {ra}.{col.name}"
        )
    if in_l:
        return "L", col.name
    if in_r:
        return "R", col.name
    raise QueryError(f"unknown column {col.name!r} in JOIN ON")


def _norm(v):
    # A join key that matches the way `=` compares: numeric when the value looks
    # numeric, lexical otherwise, so "6" and "6.0" join but "6" and "abc" do not.
    f = _as_number(v)
    return ("n", f) if f is not None else ("s", str(v))


# ── Projection (no aggregation) ──────────────────────────────────────────────
def _project(query: Query, rows, schema: Schema):
    if query.columns == ["*"]:
        keys = schema.all_keys()
        # ("col", key) reads a stored value; every star column is a plain column.
        getters = [(k, ("col", k)) for k in keys]
        out_cols = keys
    else:
        getters = []
        out_cols = []
        for item in query.columns:
            expr = _item_expr(item)
            name = _item_name(item)
            out_cols.append(name)
            if isinstance(expr, str):
                getters.append((name, ("col", schema.resolve(expr))))
            else:
                # A computed arithmetic expression, evaluated per row.
                getters.append((name, ("expr", expr)))

    if query.order_by is not None:
        target, descending = query.order_by
        rows = _sorted_rows(rows, _order_value(target, query, schema), descending)

    projected = []
    for r in rows:
        out = {}
        for name, (kind, payload) in getters:
            if kind == "col":
                out[name] = r[payload]
            else:
                out[name] = _fmt_value(_value(payload, r, schema))
        projected.append(out)
    return out_cols, projected


def _order_value(target, query: Query, schema: Schema):
    # A key function over a raw row for ORDER BY. The target is an output alias,
    # a column (bare or qualified), or an arithmetic expression node. An alias
    # maps back to whatever it renamed; a column resolves directly; an
    # expression is evaluated per row.
    if isinstance(target, str):
        for item in query.columns:
            if isinstance(item, Alias) and item.name == target:
                # An alias resolves exactly once, against the schema: what it
                # renamed is written in terms of the input columns. Going
                # through the alias table again would not terminate for
                # SELECT age AS age, or for a swapped a AS b, b AS a.
                inner = _item_expr(item)
                if isinstance(inner, str):
                    key = schema.resolve(inner)
                    return lambda r: r[key]
                return lambda r: _value(inner, r, schema)
        key = schema.resolve(target)
        return lambda r: r[key]
    # An expression node (Column, BinOp, Neg, Literal).
    return lambda r: _value(target, r, schema)


# ── Aggregation ──────────────────────────────────────────────────────────────
def _is_aggregation(query: Query) -> bool:
    return (
        query.group_by is not None
        or query.having is not None
        or any(_aggregates_in(_item_expr(c)) for c in query.columns)
    )


def _aggregate(query: Query, rows, schema: Schema):
    group_keys = [schema.resolve(r) for r in (query.group_by or [])]

    # A plain column in the SELECT list of an aggregate query must be a group
    # column, the usual SQL rule; anything else has no single value per group.
    for item in query.columns:
        expr = _item_expr(item)
        if isinstance(expr, str):
            if expr == "*":
                raise QueryError("SELECT * cannot be combined with aggregation")
            if schema.resolve(expr) not in group_keys:
                raise QueryError(
                    f"column {expr!r} must appear in GROUP BY or an aggregate"
                )

    # Every aggregate to compute: those in the SELECT list (including inside a
    # computed expression), plus any only HAVING names.
    aggs: list[Aggregate] = []
    seen: set[str] = set()
    for c in query.columns:
        for a in _aggregates_in(_item_expr(c)):
            if a.name not in seen:
                aggs.append(a)
                seen.add(a.name)
    for a in _aggregates_in(query.having):
        if a.name not in seen:
            aggs.append(a)
            seen.add(a.name)
    agg_keys = {a.name: (a.arg if a.arg == "*" else schema.resolve(a.arg)) for a in aggs}

    # Group the rows. One group per distinct tuple of group-column values, in
    # first-seen order. With no GROUP BY the whole relation is a single group.
    groups: dict[tuple, list] = {}
    for r in rows:
        key = tuple(r[k] for k in group_keys)
        groups.setdefault(key, []).append(r)
    if not group_keys and not groups:
        groups[()] = []  # aggregates over an empty relation still yield one row

    out_cols = [_item_name(item) for item in query.columns]

    result_rows = []
    for key, members in groups.items():
        group_row = dict(zip(group_keys, key, strict=True))
        for a in aggs:
            group_row[a] = _compute(a, members, agg_keys[a.name])
        if query.having is not None and not _group_truth(query.having, group_row, schema):
            continue
        result_rows.append(_project_group(query.columns, group_row, schema))

    if query.order_by is not None:
        col, descending = query.order_by
        # An aggregate query sorts on a selected output column by name. An
        # arithmetic ORDER BY over grouped rows is not supported.
        if not isinstance(col, str) or col not in out_cols:
            raise QueryError(f"ORDER BY {col!r} is not a selected output column")
        result_rows = _sorted_rows(result_rows, lambda r, c=col: r[c], descending)

    return out_cols, result_rows


def _project_group(columns, group_row, schema: Schema) -> dict:
    out = {}
    for item in columns:
        expr = _item_expr(item)
        name = _item_name(item)
        if isinstance(expr, Aggregate):
            out[name] = group_row[expr]
        elif isinstance(expr, str):
            out[name] = group_row[schema.resolve(expr)]
        else:
            # A computed expression over aggregates or group columns.
            out[name] = _fmt_value(_group_value(expr, group_row, schema))
    return out


def _aggregates_in(node) -> list:
    if isinstance(node, Aggregate):
        return [node]
    if isinstance(node, (And, Or, Compare, BinOp)):
        return _aggregates_in(node.left) + _aggregates_in(node.right)
    if isinstance(node, Not):
        return _aggregates_in(node.operand)
    if isinstance(node, Neg):
        return _aggregates_in(node.operand)
    if isinstance(node, Func):
        out = []
        for a in node.args:
            out += _aggregates_in(a)
        return out
    if isinstance(node, In):
        out = _aggregates_in(node.value)
        for item in node.items:
            out += _aggregates_in(item)
        return out
    if isinstance(node, Like):
        return _aggregates_in(node.value) + _aggregates_in(node.pattern)
    if isinstance(node, Between):
        return _aggregates_in(node.value) + _aggregates_in(node.low) + _aggregates_in(node.high)
    return []


def _compute(agg: Aggregate, members: list, key: str) -> str:
    if agg.func == "count":
        if agg.arg == "*":
            return str(len(members))
        # COUNT(col) ignores empty and missing values.
        return str(sum(1 for r in members if r.get(key, "") != ""))

    values = [r[key] for r in members if r.get(key, "") != ""]

    if agg.func in ("sum", "avg"):
        nums = [f for f in (_as_float(v) for v in values) if f is not None]
        if agg.func == "sum":
            return _fmt_num(sum(nums))
        if not nums:
            return ""  # AVG over no numeric values has no defined mean
        return _fmt_num(sum(nums) / len(nums))

    # MIN / MAX: numeric when every present value is numeric, else lexical.
    if not values:
        return ""
    numeric = all(_as_float(v) is not None for v in values)
    if numeric:
        return (min if agg.func == "min" else max)(values, key=_as_number)
    return (min if agg.func == "min" else max)(values)


def _fmt_num(x: float) -> str:
    f = float(x)
    return str(int(f)) if f.is_integer() else repr(f)


def _group_truth(node, group_row: dict, schema: Schema) -> bool:
    if isinstance(node, And):
        return (_group_truth(node.left, group_row, schema)
                and _group_truth(node.right, group_row, schema))
    if isinstance(node, Or):
        return (_group_truth(node.left, group_row, schema)
                or _group_truth(node.right, group_row, schema))
    if isinstance(node, Not):
        return not _group_truth(node.operand, group_row, schema)
    if isinstance(node, Compare):
        return _compare(
            node.op,
            _group_value(node.left, group_row, schema),
            _group_value(node.right, group_row, schema),
        )
    if isinstance(node, In):
        return _in_members(node, lambda n: _group_value(n, group_row, schema))
    if isinstance(node, Like):
        return _like_match(node, lambda n: _group_value(n, group_row, schema))
    if isinstance(node, Between):
        return _between_test(node, lambda n: _group_value(n, group_row, schema))
    v = _group_value(node, group_row, schema)
    f = _as_float(v)
    return f != 0.0 if f is not None else bool(v)


def _group_value(node, group_row: dict, schema: Schema):
    if isinstance(node, Aggregate):
        return group_row[node]
    if isinstance(node, Column):
        key = schema.resolve(node.ref)
        if key not in group_row:
            raise QueryError(
                f"HAVING may only reference group columns or aggregates, not {node.ref!r}"
            )
        return group_row[key]
    if isinstance(node, Literal):
        return node.value
    if isinstance(node, BinOp):
        return _binop(
            node.op,
            _group_value(node.left, group_row, schema),
            _group_value(node.right, group_row, schema),
        )
    if isinstance(node, Neg):
        return -_require_number(_group_value(node.operand, group_row, schema))
    if isinstance(node, Func):
        return _call_func(node, [_group_value(a, group_row, schema) for a in node.args])
    return _group_truth(node, group_row, schema)


# ── Resolution and validation ────────────────────────────────────────────────
def _resolve(table: str, base_dir: str) -> str:
    looks_like_path = table.endswith(".csv") or os.sep in table or "/" in table
    name = table if looks_like_path else table + ".csv"
    return name if os.path.isabs(name) else os.path.join(base_dir, name)


def _alias(token: str) -> str:
    # The name a qualified column uses: the file's stem, so FROM orders.csv and
    # FROM orders both qualify as orders.column.
    return os.path.splitext(os.path.basename(token))[0]


def _dedup(rows: list[dict], cols: list[str]) -> list[dict]:
    seen: set = set()
    out = []
    for r in rows:
        key = tuple(r[c] for c in cols)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


# ── Expression evaluation ────────────────────────────────────────────────────
def _truth(node, row: dict[str, str], schema: Schema) -> bool:
    if isinstance(node, And):
        return _truth(node.left, row, schema) and _truth(node.right, row, schema)
    if isinstance(node, Or):
        return _truth(node.left, row, schema) or _truth(node.right, row, schema)
    if isinstance(node, Not):
        return not _truth(node.operand, row, schema)
    if isinstance(node, Compare):
        return _compare(node.op, _value(node.left, row, schema), _value(node.right, row, schema))
    if isinstance(node, In):
        return _in_members(node, lambda n: _value(n, row, schema))
    if isinstance(node, Like):
        return _like_match(node, lambda n: _value(n, row, schema))
    if isinstance(node, Between):
        return _between_test(node, lambda n: _value(n, row, schema))
    # A bare column or literal in boolean position: truthy if non-zero / non-empty.
    v = _value(node, row, schema)
    f = _as_float(v)
    return f != 0.0 if f is not None else bool(v)


def _value(node, row: dict[str, str], schema: Schema):
    if isinstance(node, Column):
        return row[schema.resolve(node.ref)]
    if isinstance(node, Literal):
        return node.value
    if isinstance(node, BinOp):
        return _binop(node.op, _value(node.left, row, schema), _value(node.right, row, schema))
    if isinstance(node, Neg):
        return -_require_number(_value(node.operand, row, schema))
    if isinstance(node, Func):
        return _call_func(node, [_value(a, row, schema) for a in node.args])
    if isinstance(node, (And, Or, Not, Compare, In, Like, Between)):
        return _truth(node, row, schema)  # a parenthesised boolean used as a value
    # _truth falls back to _value for anything it does not know, so a node that
    # neither function handles used to bounce between them until Python raised
    # RecursionError. An aggregate in WHERE is the way to get here.
    if isinstance(node, Aggregate):
        raise QueryError(
            f"aggregate {node.name} is not allowed in WHERE; use HAVING to filter groups"
        )
    raise QueryError(f"cannot evaluate {type(node).__name__} as a value")


def _in_members(node: In, valuefn) -> bool:
    # Membership using the same numeric-or-lexical rule the = operator uses.
    v = valuefn(node.value)
    hit = any(_compare("=", v, valuefn(item)) for item in node.items)
    return (not hit) if node.negated else hit


def _between_test(node: Between, valuefn) -> bool:
    # Inclusive on both ends, using the same numeric-or-lexical comparison as the
    # other operators: low <= value AND value <= high.
    v = valuefn(node.value)
    lo, hi = valuefn(node.low), valuefn(node.high)
    hit = _compare("<=", lo, v) and _compare("<=", v, hi)
    return (not hit) if node.negated else hit


def _like_match(node: Like, valuefn) -> bool:
    v = valuefn(node.value)
    pattern = valuefn(node.pattern)
    hit = re.fullmatch(_like_to_regex(str(pattern)), str(v), re.DOTALL) is not None
    return (not hit) if node.negated else hit


def _like_to_regex(pattern: str) -> str:
    # Translate a SQL LIKE pattern to a regex. A backslash escapes a literal % or
    # _; % becomes .* and _ becomes any single character. Every run of literal
    # text is passed through re.escape, so regex metacharacters in the pattern
    # (like . or *) only ever match themselves.
    out: list[str] = []
    i, n = 0, len(pattern)
    literal: list[str] = []

    def flush():
        if literal:
            out.append(re.escape("".join(literal)))
            literal.clear()

    while i < n:
        c = pattern[i]
        if c == "\\" and i + 1 < n and pattern[i + 1] in "%_\\":
            literal.append(pattern[i + 1])
            i += 2
            continue
        if c == "%":
            flush()
            out.append(".*")
        elif c == "_":
            flush()
            out.append(".")
        else:
            literal.append(c)
        i += 1
    flush()
    return "".join(out)


def _compare(op: str, a, b) -> bool:
    fa, fb = _as_number(a), _as_number(b)
    if fa is not None and fb is not None:
        a, b = fa, fb
    else:
        a, b = str(a), str(b)
    match op:
        case "=":
            return a == b
        case "!=":
            return a != b
        case "<":
            return a < b
        case "<=":
            return a <= b
        case ">":
            return a > b
        case ">=":
            return a >= b
    raise QueryError(f"unknown operator {op!r}")  # unreachable via the parser


def _require_number(v) -> float:
    # Arithmetic is numeric only. A value that does not look like a number is a
    # query error, the same way an unknown column is, rather than a silent zero.
    f = _as_float(v)
    if f is None:
        raise QueryError(f"arithmetic needs a number, got {v!r}")
    return f


def _binop(op: str, a, b) -> float:
    x, y = _require_number(a), _require_number(b)
    if op == "+":
        return x + y
    if op == "-":
        return x - y
    if op == "*":
        return x * y
    if op == "/":
        if y == 0:
            raise QueryError("division by zero")
        return x / y
    raise QueryError(f"unknown operator {op!r}")  # unreachable via the parser


_SCALAR_FUNCS = {"upper", "lower", "length", "round", "abs", "coalesce"}


def _text_arg(name: str, v):
    # A string function needs text. A value that looks numeric is the wrong type,
    # the same duck-typed notion of "numeric" the comparisons and joins use.
    if _as_float(v) is not None:
        raise QueryError(f"{name.upper()} needs text, got numeric {v!r}")
    return str(v)


def _num_arg(name: str, v) -> float:
    f = _as_float(v)
    if f is None:
        raise QueryError(f"{name.upper()} needs a number, got {v!r}")
    return f


def _call_func(func: Func, args: list):
    # args are already-evaluated argument values. The return is a str (for the
    # text functions and COALESCE) or a float (for the numeric ones); the
    # projection formats either through _fmt_value.
    name = func.name
    if name not in _SCALAR_FUNCS:
        raise QueryError(f"unknown function {name.upper()}")
    n = len(args)

    if name in ("upper", "lower", "length"):
        if n != 1:
            raise QueryError(f"{name.upper()} takes one argument, got {n}")
        s = _text_arg(name, args[0])
        if name == "upper":
            return s.upper()
        if name == "lower":
            return s.lower()
        return float(len(s))

    if name == "abs":
        if n != 1:
            raise QueryError(f"ABS takes one argument, got {n}")
        return abs(_num_arg("abs", args[0]))

    if name == "round":
        if n not in (1, 2):
            raise QueryError(f"ROUND takes one or two arguments, got {n}")
        x = _num_arg("round", args[0])
        if n == 1:
            return float(round(x))
        digits = _as_float(args[1])
        if digits is None or not digits.is_integer():
            raise QueryError(f"ROUND digit count must be a whole number, got {args[1]!r}")
        return round(x, int(digits))

    # coalesce: the first argument that is present, meaning not missing and not
    # the empty string. With every argument empty it returns the empty string.
    if n < 1:
        raise QueryError("COALESCE needs at least one argument")
    for a in args:
        if a is not None and str(a) != "":
            return a
    return ""


def _fmt_value(v) -> str:
    # Format a computed value for output: a number the way arithmetic already
    # renders one, anything else as its string form.
    if isinstance(v, (int, float)):
        return _fmt_num(v)
    return str(v)


def _sort_key(v) -> tuple[int, object]:
    # Blanks, then numbers, then text, the order SQLite gives NULL, numbers and
    # text. One blank or "n/a" must not turn a numeric column into text order.
    if v == "":
        return (0, "")
    number = _as_number(v)
    return (1, number) if number is not None else (2, str(v))


def _sorted_rows(rows, valuefn, descending: bool):
    # valuefn maps a row to the scalar it sorts by.
    return sorted(rows, key=lambda r: _sort_key(valuefn(r)), reverse=descending)


def _as_float(x):
    if isinstance(x, (int, float)):
        return float(x)
    # float() also accepts "nan", "inf" and "12_34". In a data file those are a
    # name and an identifier, not numbers.
    if isinstance(x, str) and ("_" in x or not any(c.isdigit() for c in x)):
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _as_number(x):
    # Like _as_float, but a whole number stays an int, so that two long ids that
    # round to the same float still compare as different.
    if isinstance(x, int):
        return x
    if isinstance(x, str) and "_" not in x:
        try:
            return int(x)
        except ValueError:
            pass
    return _as_float(x)
