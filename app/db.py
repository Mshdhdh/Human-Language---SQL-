"""Sample SQLite database, dynamic schema introspection, and hardened read-only executor."""
import random
import re
import sqlite3
import threading
from datetime import date, timedelta

SCHEMA = """
customers(id, name, region)                      -- region: North/South/East/West
products(id, name, category, price)              -- category: Electronics/Furniture/Stationery/Apparel
orders(id, customer_id, product_id, quantity,
       order_date, ship_date, status)            -- dates ISO text; status: completed/pending/cancelled
"""

_DDL = """
CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT, region TEXT);
CREATE TABLE products(id INTEGER PRIMARY KEY, name TEXT, category TEXT, price REAL);
CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INT, product_id INT, quantity INT,
                    order_date TEXT, ship_date TEXT, status TEXT);
"""

_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)

_DB_LOCK = threading.RLock()


def make_db(seed: int = 42) -> sqlite3.Connection:
    """Create and seed an in-memory SQLite database with deterministic sample retail data."""
    rnd = random.Random(seed)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript(_DDL)
    regions = ["North", "South", "East", "West"]
    names = [
        "Asha Rao", "Ben Ito", "Chloe Park", "Dev Nair", "Eli Stone", "Fatima Noor",
        "Gus Lund", "Hana Kim", "Ivan Petrov", "Jia Wei", "Kofi Mensah", "Lena Berg",
    ]
    db.executemany(
        "INSERT INTO customers VALUES (?,?,?)",
        [(i + 1, n, regions[i % 4]) for i, n in enumerate(names)],
    )
    prods = [
        ("Laptop", "Electronics", 900), ("Headphones", "Electronics", 120), ("Monitor", "Electronics", 260),
        ("Desk", "Furniture", 340), ("Chair", "Furniture", 210), ("Bookshelf", "Furniture", 150),
        ("Notebook", "Stationery", 6), ("Pen Set", "Stationery", 14), ("Planner", "Stationery", 22),
        ("Jacket", "Apparel", 95), ("Sneakers", "Apparel", 80), ("T-Shirt", "Apparel", 25),
    ]
    db.executemany("INSERT INTO products VALUES (?,?,?,?)", [(i + 1, *p) for i, p in enumerate(prods)])
    start = date(2025, 1, 1)
    span = max(1, (date.today() - start).days)
    rows = []
    for i in range(1, 401):
        d = start + timedelta(days=rnd.randrange(span))
        r = rnd.random()
        rows.append((
            i,
            rnd.randint(1, 12),
            rnd.randint(1, 12),
            rnd.randint(1, 4),
            d.isoformat(),
            (d + timedelta(days=rnd.randint(1, 6))).isoformat(),
            "completed" if r < 0.78 else "pending" if r < 0.9 else "cancelled",
        ))
    db.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?)", rows)
    db.commit()
    return db


class UnsafeSQL(ValueError):
    """Raised when generated or supplied SQL violates the read-only single-SELECT policy."""


def _strip_leading_comments(sql: str) -> str:
    """Strip leading whitespace and SQL comments (-- or /* */) to inspect the opening keyword."""
    i, n = 0, len(sql)
    while i < n:
        if sql[i].isspace():
            i += 1
        elif sql.startswith("--", i):
            nl = sql.find("\n", i)
            i = n if nl == -1 else nl + 1
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            if end == -1:
                return ""
            i = end + 2
        else:
            break
    return sql[i:]


def _split_statements_safe(sql: str) -> list[str]:
    """Split SQL on semicolons outside string literals, quoted identifiers, and comments."""
    stmts: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
        elif in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                i += 1
                in_block_comment = False
        elif in_single:
            buf.append(ch)
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 1
            elif ch == "'":
                in_single = False
        elif in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 1
            elif ch == '"':
                in_double = False
        else:
            if ch == "-" and nxt == "-":
                buf.extend((ch, nxt))
                i += 1
                in_line_comment = True
            elif ch == "/" and nxt == "*":
                buf.extend((ch, nxt))
                i += 1
                in_block_comment = True
            elif ch == "'":
                buf.append(ch)
                in_single = True
            elif ch == '"':
                buf.append(ch)
                in_double = True
            elif ch == ";":
                part = "".join(buf).strip()
                if part:
                    stmts.append(part)
                buf = []
            else:
                buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def _readonly_authorizer(action: int, arg1, arg2, dbname, source) -> int:
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def validate_sql(sql: str) -> str:
    """Ensure SQL is a single non-empty SELECT/CTE statement; return cleaned statement."""
    if not sql or not sql.strip():
        raise UnsafeSQL("Only a single read-only SELECT statement is allowed.")
    stmts = _split_statements_safe(sql)
    if len(stmts) != 1:
        raise UnsafeSQL("Only a single read-only SELECT statement is allowed.")
    cleaned = stmts[0]
    head = _strip_leading_comments(cleaned)
    if not re.match(r"(?is)^(select|with)\b", head):
        raise UnsafeSQL("Only a single read-only SELECT statement is allowed.")
    return cleaned


def run_select(db: sqlite3.Connection, sql: str, limit: int = 200) -> tuple[list[str], list[tuple]]:
    """Execute exactly one read-only SELECT/CTE using SQLite's authorizer; raise UnsafeSQL otherwise."""
    cleaned = validate_sql(sql)
    wrapped = f"SELECT * FROM (\n{cleaned}\n) LIMIT {int(limit)}"
    with _DB_LOCK:
        db.execute("PRAGMA query_only = ON")
        db.set_authorizer(_readonly_authorizer)
        try:
            cur = db.execute(wrapped)
            cols = [c[0] for c in cur.description] if cur.description else []
            rows = cur.fetchall()
            return cols, rows
        except sqlite3.DatabaseError as exc:
            if "not authorized" in str(exc).lower():
                raise UnsafeSQL("Only a single read-only SELECT statement is allowed.") from exc
            raise
        finally:
            db.set_authorizer(None)


def get_schema_info(db: sqlite3.Connection) -> dict:
    """Introspect SQLite tables, columns, row counts, and sample categorical values."""
    with _DB_LOCK:
        tables_raw = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        tables = []
        for (table_name,) in tables_raw:
            cols_raw = db.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            row_count = db.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()[0]
            columns = []
            for _, col_name, col_type, _, _, pk in cols_raw:
                sample_values = []
                if col_type.upper() == "TEXT" and col_name not in ("name", "order_date", "ship_date"):
                    vals = db.execute(
                        f'SELECT DISTINCT "{col_name}" FROM "{table_name}" WHERE "{col_name}" IS NOT NULL ORDER BY 1 LIMIT 8'
                    ).fetchall()
                    sample_values = [v[0] for v in vals]
                columns.append({
                    "name": col_name,
                    "type": col_type or "ANY",
                    "primary_key": bool(pk),
                    "sample_values": sample_values,
                })
            tables.append({
                "name": table_name,
                "row_count": row_count,
                "columns": columns,
            })
    return {"tables": tables, "schema_text": SCHEMA.strip()}
