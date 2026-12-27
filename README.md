# quarry

Built with Claude Code under Martin Muskov's direction.

**quarry is a SQL query engine over CSV files, in about 1,600 lines of Python with no dependencies.**

[![CI](https://github.com/martin-k-m/quarry/actions/workflows/ci.yml/badge.svg)](https://github.com/martin-k-m/quarry/actions/workflows/ci.yml)

![Terminal session: a GROUP BY query, a query with arithmetic and a function, and a clear error for a misspelled column](docs/img/query.png)

*Real output, run on the sample file in this repository.*

Text goes in one end and rows come out the other, through the two halves every query engine has: a parser that turns SQL into a tree, and an executor that runs it. It reads CSV because that is the least interesting choice available. The point is the machinery in between, in three files with no framework and no query planner deciding things off stage.

If you want to query a CSV file for real work, use DuckDB or [sift](https://github.com/martin-k-m/sift). quarry is here to be read.

## Quick start

You need Python 3.11 or newer. There is nothing to install.

```bash
git clone https://github.com/martin-k-m/quarry
cd quarry
python -m quarry "SELECT name, age FROM 'examples/people.csv' WHERE age > 40 ORDER BY age DESC"
```

```
name  age
----  ---
eve   62
cara  51
ada   44

(3 rows)
```

Run these from the `quarry` folder. Put the whole query in one pair of double quotes. A trailing `;` is fine, and `python -m quarry --help` prints the usage.

Run `python -m quarry` with no query to get a prompt. It reads one query per line, runs it against the current directory and stays open after an error. Blank lines are ignored. Quit with `.exit` or Ctrl-D.

A bare table name means `name.csv` in the current directory, so `FROM people` reads `people.csv`. A path needs single quotes, as above.

Join the two sample files:

```bash
python -m quarry "SELECT people.name, cities.country FROM 'examples/people.csv' LEFT JOIN 'examples/cities.csv' ON people.city = cities.city ORDER BY people.name"
```

```
people.name  cities.country
-----------  --------------
ada          uk            
bob          fr            
cara         uk            
dan          us            
eve          fr            

(5 rows)
```

Count the people in each city and average their ages:

```bash
python -m quarry "SELECT city, COUNT(*), AVG(age) FROM 'examples/people.csv' GROUP BY city ORDER BY avg(age) DESC"
```

```
city     count  avg(age)
-------  -----  --------
london   2      47.5    
paris    2      46      
oakland  1      38      

(3 rows)
```

## How it works

```mermaid
flowchart LR
    SQL["SQL text"] --> LEX["lexer.py<br/>tokens"]
    LEX --> PAR["parser.py<br/>query tree"]
    PAR --> SCAN

    subgraph ENGINE["engine.py"]
        SCAN["read CSV<br/>optional hash join"] --> WHERE["WHERE"]
        WHERE --> AGG{"aggregate<br/>query?"}
        AGG -->|yes| GROUP["group, HAVING,<br/>ORDER BY"]
        AGG -->|no| PROJ["ORDER BY,<br/>select columns"]
        GROUP --> TAIL["DISTINCT, LIMIT"]
        PROJ --> TAIL
    end

    TAIL --> ROWS["rows"]
```

| File | Lines | What it does |
|---|---:|---|
| [`quarry/lexer.py`](quarry/lexer.py) | 129 | Turns text into a flat stream of tokens |
| [`quarry/parser.py`](quarry/parser.py) | 602 | Recursive descent. Operator precedence is the nesting of the functions, not a table |
| [`quarry/engine.py`](quarry/engine.py) | 824 | Runs the tree in the stages above |

Each stage builds its full list of rows before the next one starts. Nothing streams, and `LIMIT` cuts the finished result.

Two parts are worth reading:

- **Expression evaluation** in `engine.py`. `WHERE`, `HAVING`, `ORDER BY` and a selected column share it. Aliases resolve exactly once. That sounds obvious and was a real bug: an alias that shadowed a column name recursed until the stack ran out.
- **The depth guard** in `parser.py`. Recursive descent on hostile input can overflow the stack, so nesting is capped at 100 levels and reported as a normal query error. A property test found this.

## What it supports

| Area | Support |
|---|---|
| Select | A column list or `*`, `DISTINCT`, aliases with `AS`, `table.column` names |
| Join | One `INNER JOIN` or `LEFT JOIN` of two files on one equality key, run as a hash join |
| Filter | `=`, `!=`, `<`, `<=`, `>`, `>=`, `AND`, `OR`, `NOT`, parentheses |
| Predicates | `IN` and `NOT IN` with a literal list, `LIKE` and `NOT LIKE`, `BETWEEN` and `NOT BETWEEN` |
| Arithmetic | `+ - * /` and unary minus, with the usual precedence |
| Functions | `UPPER`, `LOWER`, `LENGTH`, `ROUND`, `ABS`, `COALESCE` |
| Aggregates | `COUNT(*)`, `COUNT(col)`, `SUM`, `AVG`, `MIN`, `MAX`, with `GROUP BY` and `HAVING` |
| Order and limit | `ORDER BY` one key, ascending or descending, and `LIMIT` |

<details>
<summary>The exact rules</summary>

- **Types.** There is no schema. A comparison is numeric when both sides look like numbers and textual otherwise. `nan`, `inf` and `12_34` are text. Two whole numbers compare exactly, however long. Every value a query returns is a string.
- **Order.** `ORDER BY` puts blanks first, then numbers, then text.
- **Names.** Two different columns in one `SELECT` cannot share a name. A misspelled column is an error even when no row would reach it.
- **Joins.** Output columns are named `table.column`. A bare name works when only one side has it. With `LEFT JOIN`, a row with no match appears once with the right columns empty.
- **Arithmetic** needs numbers. Division by zero and a non-numeric operand are query errors. A computed column is named from its text, such as `age * 2`, unless you use `AS`.
- **Functions.** A text function on a number, or a numeric function on text, is a query error. `COALESCE` returns the first argument that is neither missing nor empty.
- **`LIKE`** is case-sensitive. `%` matches any run, `_` one character, and a backslash makes either one literal.
- **`BETWEEN`** includes both ends.
- **Aggregates.** With no `GROUP BY`, the whole file is one group. `COUNT(col)` ignores empty values. `SUM` and `AVG` skip values that are not numbers. `MIN` and `MAX` ignore empty values and compare as numbers when every remaining value is one. A plain column in an aggregate query must be in `GROUP BY`.
- **Output names.** `COUNT(*)` is `count`. Other aggregates are lower case, such as `sum(age)`. Use those names in `ORDER BY`.
- **Ragged rows.** Missing fields read as empty. Extra fields are ignored.
- **Broken files.** A quote that is never closed, text after a closing quote, or a header that names a column twice, is an error. The byte order mark that Excel writes is accepted.

</details>

## How it was tested

| What | Result |
|---|---|
| Full suite | 215 tests pass |
| Comparison with SQLite (`tests/test_differential.py`) | 300 seeded random queries, the same rows from both engines |
| Property tests with Hypothesis | For example: a predicate and its negation partition a table, and `WHERE` agrees with a separate reference |
| Fuzzing | Random queries and arbitrary text may only fail with the engine's own error types |
| Platforms | CI runs `ruff` and the tests on Linux and Windows, on Python 3.11 and 3.15 |

The count was run on Linux with Python 3.13 on 27 December 2026.

The SQLite comparison covers filters, joins, grouping with `HAVING`, `DISTINCT` and arithmetic. It does not generate `ORDER BY` or `LIMIT`. Its data has no blank fields and no columns that mix numbers and text, because quarry treats those differently on purpose.

```bash
uv sync --group dev
uv run pytest
```

With pip, which needs 25.1 or newer for `--group`:

```bash
python -m pip install --group dev
python -m pytest
```

The bugs the tests found are listed in [CHANGELOG.md](CHANGELOG.md) and the commit history.

## Limits

- It is written to be read, not to be fast.
- A file has to fit in memory, and there is no query planner.
- One join of exactly two files on one equality key. No `RIGHT` or `FULL` join.
- No subqueries, so no `IN (SELECT ...)`. No user-defined functions and no string concatenation.
- No `IS NULL` and no `COUNT(DISTINCT col)`.
- `ORDER BY` takes one key. On a grouped query it must be a selected output column, not arithmetic.
- A column whose name has a space, or is a keyword such as `on` or `order`, cannot be named in a query. There are no quoted identifiers, so `'first name'` is a piece of text, not a column. `SELECT *` still shows it.
- Arithmetic, `SUM` and `AVG` use floating point, so whole numbers past 2^53 are rounded there.
- `SUM` over no values is `0`, where SQL gives `NULL`.
- `MIN` and `MAX` of a column that mixes numbers and text compare everything as text, so the order differs from `ORDER BY`.
- There are no declared types. A text column whose values are all digits counts as numeric, so `UPPER` on it is an error.
- A blank field is missing to aggregates but an empty string to `WHERE`. SQL would treat it as `NULL` in both.
- `LIKE` has no `ILIKE` and no `ESCAPE` clause.
- A stray quote at the start of a CSV field can be closed by a later quote. If a comma or a line end follows that later quote, the file is valid CSV and the lines between are read as one field, with no error.
- The prompt has no history file, no multi-line queries, no way to change directory and no command other than `.exit`.

## Related

Four small tools that each do one thing to a table of data:

- [csvpeek](https://github.com/martin-k-m/csvpeek) profiles a file: column types, null counts, statistics.
- [sift](https://github.com/martin-k-m/sift) queries one: filter, sort, aggregate. Filtering streams row by row.
- [drift](https://github.com/martin-k-m/drift) compares two of them, in Rust.
- **quarry** is the long way round, a SQL parser and executor meant to be read.

[strata](https://github.com/martin-k-m/strata) is a storage engine written in the same spirit. The two are separate programs: quarry reads CSV files.

## License

[MIT](LICENSE)
