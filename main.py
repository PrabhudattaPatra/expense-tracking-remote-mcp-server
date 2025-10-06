# expenses_mcp.py
from fastmcp import FastMCP
import os
import sqlite3
import json
import csv
import io
import datetime as dt
from typing import Optional, List, Dict, Any

# Optional dependency hints when packaging with FastMCP installer
# mcp = FastMCP("ExpenseTracker", dependencies=["requests"])
mcp = FastMCP("ExpenseTracker")

BASE_DIR = os.path.dirname(__file__)
DB_PATH = os.path.join(BASE_DIR, "expenses.db")
CATEGORIES_PATH = os.path.join(BASE_DIR, "categories.json")
EXPORTS_DIR = os.path.join(BASE_DIR, "exports")
RECEIPTS_DIR = os.path.join(BASE_DIR, "receipts")
os.makedirs(EXPORTS_DIR, exist_ok=True)
os.makedirs(RECEIPTS_DIR, exist_ok=True)

def connect():
    return sqlite3.connect(DB_PATH)

def init_db():
    with connect() as c:
        # Base table
        c.execute("""
            CREATE TABLE IF NOT EXISTS expenses(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,               -- ISO date YYYY-MM-DD
                amount REAL NOT NULL,
                currency TEXT DEFAULT 'INR',      -- 3-letter code
                category TEXT NOT NULL,
                subcategory TEXT DEFAULT '',
                tags TEXT DEFAULT '',             -- comma-separated tags
                note TEXT DEFAULT '',
                merchant TEXT DEFAULT '',
                receipt_path TEXT DEFAULT ''      -- local file path
            )
        """)
        # Budgets per period (month by default)
        c.execute("""
            CREATE TABLE IF NOT EXISTS budgets(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_start TEXT NOT NULL,       -- YYYY-MM-01
                period_end TEXT NOT NULL,         -- YYYY-MM-31
                category TEXT NOT NULL,
                limit_amount REAL NOT NULL,
                currency TEXT DEFAULT 'INR',
                UNIQUE(period_start, period_end, category)
            )
        """)
        # Recurring expenses
        c.execute("""
            CREATE TABLE IF NOT EXISTS recurring(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                amount REAL NOT NULL,
                currency TEXT DEFAULT 'INR',
                category TEXT NOT NULL,
                subcategory TEXT DEFAULT '',
                tags TEXT DEFAULT '',
                note TEXT DEFAULT '',
                merchant TEXT DEFAULT '',
                interval TEXT NOT NULL,           -- daily, weekly, monthly, yearly, custom
                custom_days INTEGER DEFAULT NULL, -- only for custom
                start_date TEXT NOT NULL,
                end_date TEXT DEFAULT NULL,
                next_run_date TEXT NOT NULL
            )
        """)
        # Simple FX rates cache (manual load/update via tool)
        c.execute("""
            CREATE TABLE IF NOT EXISTS fx_rates(
                base TEXT NOT NULL,
                quote TEXT NOT NULL,
                rate REAL NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(base, quote)
            )
        """)
        # Simple settings key-value
        c.execute("""
            CREATE TABLE IF NOT EXISTS settings(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        # For quick full-text-like search (simple index on note, merchant, tags)
        c.execute("CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(date)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expenses_merchant ON expenses(merchant)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expenses_tags ON expenses(tags)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_expenses_note ON expenses(note)")

init_db()

def parse_date(s: str) -> dt.date:
    return dt.datetime.strptime(s, "%Y-%m-%d").date()

def month_bounds(any_date: dt.date):
    start = any_date.replace(day=1)
    if start.month == 12:
        end = start.replace(year=start.year+1, month=1, day=1) - dt.timedelta(days=1)
    else:
        end = start.replace(month=start.month+1, day=1) - dt.timedelta(days=1)
    return start, end

def apply_interval(d: dt.date, interval: str, custom_days: Optional[int]) -> dt.date:
    if interval == "daily":
        return d + dt.timedelta(days=1)
    if interval == "weekly":
        return d + dt.timedelta(weeks=1)
    if interval == "monthly":
        # next month same day or clamp
        y, m = d.year, d.month
        if m == 12:
            y, m = y+1, 1
        else:
            m += 1
        # clamp to last day of target month
        _, end = month_bounds(dt.date(y, m, 15))
        return dt.date(y, m, min(d.day, end.day))
    if interval == "yearly":
        try:
            return dt.date(d.year+1, d.month, d.day)
        except ValueError:
            # Feb 29 -> Feb 28 fallback
            return dt.date(d.year+1, d.month, 28)
    if interval == "custom" and custom_days:
        return d + dt.timedelta(days=custom_days)
    return d

def comma_tags(tags: Optional[str]) -> str:
    if not tags:
        return ""
    # normalize comma-separated tags
    parts = [t.strip() for t in tags.split(",") if t.strip()]
    return ",".join(sorted(set(parts), key=str.lower))

def convert_amount(amount: float, from_ccy: str, to_ccy: str, conn) -> float:
    if from_ccy == to_ccy:
        return amount
    cur = conn.execute(
        "SELECT rate FROM fx_rates WHERE base=? AND quote=?", (from_ccy.upper(), to_ccy.upper())
    )
    row = cur.fetchone()
    if row:
        return amount * float(row[0])
    # Try inverse
    cur = conn.execute(
        "SELECT rate FROM fx_rates WHERE base=? AND quote=?", (to_ccy.upper(), from_ccy.upper())
    )
    r2 = cur.fetchone()
    if r2 and float(r2[0]) != 0:
        return amount / float(r2[0])
    # Fallback: no conversion
    return amount

@mcp.tool()
def add_expense(
    date: str,
    amount: float,
    category: str,
    subcategory: str = "",
    note: str = "",
    merchant: str = "",
    tags: str = "",
    currency: str = "INR",
    receipt_filename: str = ""
) -> Dict[str, Any]:
    """Add a new expense entry."""
    with connect() as c:
        tags_norm = comma_tags(tags)
        cur = c.execute(
            """INSERT INTO expenses(date, amount, currency, category, subcategory, tags, note, merchant, receipt_path)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (date, amount, currency.upper(), category, subcategory, tags_norm, note, merchant, receipt_filename)
        )
        return {"status": "ok", "id": cur.lastrowid}

@mcp.tool()
def list_expenses(
    start_date: str,
    end_date: str,
    category: Optional[str] = None,
    subcategory: Optional[str] = None,
    min_amount: Optional[float] = None,
    max_amount: Optional[float] = None,
    merchant: Optional[str] = None,
    tag: Optional[str] = None,
    search: Optional[str] = None
) -> List[Dict[str, Any]]:
    """List expense entries with filters."""
    q = """
        SELECT id, date, amount, currency, category, subcategory, tags, note, merchant, receipt_path
        FROM expenses
        WHERE date BETWEEN ? AND ?
    """
    params: List[Any] = [start_date, end_date]
    if category:
        q += " AND category = ?"
        params.append(category)
    if subcategory:
        q += " AND subcategory = ?"
        params.append(subcategory)
    if min_amount is not None:
        q += " AND amount >= ?"
        params.append(min_amount)
    if max_amount is not None:
        q += " AND amount <= ?"
        params.append(max_amount)
    if merchant:
        q += " AND merchant LIKE ?"
        params.append(f"%{merchant}%")
    if tag:
        q += " AND (',' || tags || ',') LIKE ?"
        params.append(f"%,{tag},%")
    if search:
        q += " AND (note LIKE ? OR merchant LIKE ? OR tags LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
    q += " ORDER BY date ASC, id ASC"
    with connect() as c:
        cur = c.execute(q, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

@mcp.tool()
def get_expense(expense_id: int) -> Dict[str, Any]:
    """Fetch a single expense by id."""
    with connect() as c:
        cur = c.execute("""
            SELECT id, date, amount, currency, category, subcategory, tags, note, merchant, receipt_path
            FROM expenses WHERE id=?
        """, (expense_id,))
        row = cur.fetchone()
        if not row:
            return {"status": "error", "message": "Not found"}
        cols = [d[0] for d in cur.description]
        return {"status": "ok", "expense": dict(zip(cols, row))}

@mcp.tool()
def update_expense(
    expense_id: int,
    date: Optional[str] = None,
    amount: Optional[float] = None,
    currency: Optional[str] = None,
    category: Optional[str] = None,
    subcategory: Optional[str] = None,
    tags: Optional[str] = None,
    note: Optional[str] = None,
    merchant: Optional[str] = None,
    receipt_filename: Optional[str] = None
) -> Dict[str, Any]:
    """Update fields of an existing expense."""
    fields = []
    params: List[Any] = []
    if date is not None:
        fields.append("date=?"); params.append(date)
    if amount is not None:
        fields.append("amount=?"); params.append(amount)
    if currency is not None:
        fields.append("currency=?"); params.append(currency.upper())
    if category is not None:
        fields.append("category=?"); params.append(category)
    if subcategory is not None:
        fields.append("subcategory=?"); params.append(subcategory)
    if tags is not None:
        fields.append("tags=?"); params.append(comma_tags(tags))
    if note is not None:
        fields.append("note=?"); params.append(note)
    if merchant is not None:
        fields.append("merchant=?"); params.append(merchant)
    if receipt_filename is not None:
        fields.append("receipt_path=?"); params.append(receipt_filename)
    if not fields:
        return {"status": "noop"}
    with connect() as c:
        q = f"UPDATE expenses SET {', '.join(fields)} WHERE id=?"
        params.append(expense_id)
        c.execute(q, params)
        return {"status": "ok", "updated": c.total_changes}

@mcp.tool()
def delete_expense(expense_id: int) -> Dict[str, Any]:
    """Delete an expense by id."""
    with connect() as c:
        c.execute("DELETE FROM expenses WHERE id=?", (expense_id,))
        return {"status": "ok", "deleted": c.total_changes}

@mcp.tool()
def summarize(
    start_date: str,
    end_date: str,
    category: Optional[str] = None,
    base_currency: str = "INR"
) -> List[Dict[str, Any]]:
    """Summarize total amounts by category in a base currency."""
    with connect() as c:
        q = """
            SELECT category, currency, SUM(amount) as total_amount
            FROM expenses
            WHERE date BETWEEN ? AND ?
        """
        params: List[Any] = [start_date, end_date]
        if category:
            q += " AND category = ?"
            params.append(category)
        q += " GROUP BY category, currency ORDER BY category ASC"
        cur = c.execute(q, params)
        # Merge currencies into base
        sums: Dict[str, float] = {}
        for cat, ccy, total in cur.fetchall():
            conv = convert_amount(float(total), ccy, base_currency.upper(), c)
            sums[cat] = sums.get(cat, 0.0) + conv
        return [{"category": k, "total_amount": round(v, 2), "currency": base_currency.upper()} for k, v in sorted(sums.items())]

@mcp.tool()
def set_budget(period_start: str, period_end: str, category: str, limit_amount: float, currency: str = "INR") -> Dict[str, Any]:
    """Set or update a budget for a category over a period."""
    with connect() as c:
        c.execute("""
            INSERT INTO budgets(period_start, period_end, category, limit_amount, currency)
            VALUES(?,?,?,?,?)
            ON CONFLICT(period_start, period_end, category)
            DO UPDATE SET limit_amount=excluded.limit_amount, currency=excluded.currency
        """, (period_start, period_end, category, limit_amount, currency.upper()))
        return {"status": "ok"}

@mcp.tool()
def list_budgets(period_start: Optional[str] = None, period_end: Optional[str] = None) -> List[Dict[str, Any]]:
    """List budgets, optionally filtered by period."""
    with connect() as c:
        if period_start and period_end:
            cur = c.execute("""
                SELECT id, period_start, period_end, category, limit_amount, currency
                FROM budgets WHERE period_start=? AND period_end=? ORDER BY category
            """, (period_start, period_end))
        else:
            cur = c.execute("""
                SELECT id, period_start, period_end, category, limit_amount, currency
                FROM budgets ORDER BY period_start DESC, category
            """)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

@mcp.tool()
def budget_progress(period_start: str, period_end: str, base_currency: str = "INR") -> List[Dict[str, Any]]:
    """Report budget vs actual by category for a period."""
    with connect() as c:
        # budgets
        cur = c.execute("""
            SELECT category, limit_amount, currency FROM budgets
            WHERE period_start=? AND period_end=?
        """, (period_start, period_end))
        budgets = {row[0]: (float(row[1]), row[2]) for row in cur.fetchall()}
        # actuals grouped
        cur2 = c.execute("""
            SELECT category, currency, SUM(amount)
            FROM expenses
            WHERE date BETWEEN ? AND ?
            GROUP BY category, currency
        """, (period_start, period_end))
        actuals: Dict[str, float] = {}
        for cat, ccy, total in cur2.fetchall():
            amt = convert_amount(float(total), ccy, base_currency.upper(), c)
            actuals[cat] = actuals.get(cat, 0.0) + amt
        # assemble
        out = []
        for cat, (lim, lim_ccy) in budgets.items():
            lim_base = convert_amount(lim, lim_ccy, base_currency.upper(), c)
            spent = actuals.get(cat, 0.0)
            out.append({
                "category": cat,
                "limit": round(lim_base, 2),
                "spent": round(spent, 2),
                "remaining": round(lim_base - spent, 2),
                "currency": base_currency.upper(),
                "status": "over" if spent > lim_base else ("near" if spent >= 0.9 * lim_base else "ok")
            })
        return out

@mcp.tool()
def add_recurring(
    name: str,
    amount: float,
    category: str,
    interval: str,               # daily|weekly|monthly|yearly|custom
    currency: str = "INR",
    subcategory: str = "",
    tags: str = "",
    note: str = "",
    merchant: str = "",
    custom_days: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None
) -> Dict[str, Any]:
    """Create a recurring expense definition."""
    if interval not in ("daily", "weekly", "monthly", "yearly", "custom"):
        return {"status": "error", "message": "Invalid interval"}
    if interval == "custom" and not custom_days:
        return {"status": "error", "message": "custom_days required for custom interval"}
    if not start_date:
        start_date = dt.date.today().isoformat()
    next_run = start_date
    with connect() as c:
        cur = c.execute("""
            INSERT INTO recurring(name, amount, currency, category, subcategory, tags, note, merchant,
                                  interval, custom_days, start_date, end_date, next_run_date)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (name, amount, currency.upper(), category, subcategory, comma_tags(tags), note, merchant,
              interval, custom_days, start_date, end_date, next_run))
        return {"status": "ok", "id": cur.lastrowid}

@mcp.tool()
def list_recurring() -> List[Dict[str, Any]]:
    """List recurring expense definitions."""
    with connect() as c:
        cur = c.execute("""
            SELECT id, name, amount, currency, category, subcategory, tags, note, merchant, interval, custom_days, start_date, end_date, next_run_date
            FROM recurring ORDER BY id ASC
        """)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

@mcp.tool()
def run_due_recurring(today: Optional[str] = None) -> Dict[str, Any]:
    """Instantiate all recurring expenses that are due on or before today."""
    now = parse_date(today) if today else dt.date.today()
    created = 0
    updated = 0
    with connect() as c:
        cur = c.execute("""
            SELECT id, name, amount, currency, category, subcategory, tags, note, merchant, interval, custom_days, start_date, end_date, next_run_date
            FROM recurring
        """)
        rows = cur.fetchall()
        for r in rows:
            rid, name, amount, currency, category, sub, tags, note, merch, interval, custom_days, start_s, end_s, next_s = r
            next_d = parse_date(next_s)
            end_d = parse_date(end_s) if end_s else None
            while next_d <= now and (end_d is None or next_d <= end_d):
                c.execute("""
                    INSERT INTO expenses(date, amount, currency, category, subcategory, tags, note, merchant, receipt_path)
                    VALUES(?,?,?,?,?,?,?,?,?)
                """, (next_d.isoformat(), amount, currency, category, sub, tags, f"[Recurring] {name}. {note}".strip(), merch, ""))
                created += 1
                next_d = apply_interval(next_d, interval, custom_days)
                updated += 1
            c.execute("UPDATE recurring SET next_run_date=? WHERE id=?", (next_d.isoformat(), rid))
    return {"status": "ok", "created": created, "updated": updated}

@mcp.tool()
def import_csv(csv_content: str, default_currency: str = "INR") -> Dict[str, Any]:
    """Import expenses from CSV (headers: date,amount,category,subcategory,tags,note,merchant,currency)."""
    f = io.StringIO(csv_content)
    reader = csv.DictReader(f)
    inserted = 0
    with connect() as c:
        for row in reader:
            date = row.get("date")
            amount = float(row.get("amount", "0") or 0)
            category = row.get("category") or "Uncategorized"
            subcategory = row.get("subcategory") or ""
            tags = comma_tags(row.get("tags") or "")
            note = row.get("note") or ""
            merchant = row.get("merchant") or ""
            currency = (row.get("currency") or default_currency).upper()
            c.execute("""
                INSERT INTO expenses(date, amount, currency, category, subcategory, tags, note, merchant, receipt_path)
                VALUES (?,?,?,?,?,?,?,?,?)
            """, (date, amount, currency, category, subcategory, tags, note, merchant, ""))
            inserted += 1
    return {"status": "ok", "inserted": inserted}

@mcp.tool()
def export_csv(start_date: str, end_date: str) -> Dict[str, Any]:
    """Export expenses in a date range as CSV content (returned as string)."""
    with connect() as c:
        cur = c.execute("""
            SELECT id, date, amount, currency, category, subcategory, tags, note, merchant, receipt_path
            FROM expenses WHERE date BETWEEN ? AND ? ORDER BY date ASC, id ASC
        """, (start_date, end_date))
        cols = [d[0] for d in cur.description]
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=cols)
        writer.writeheader()
        for r in cur.fetchall():
            writer.writerow(dict(zip(cols, r)))
        return {"status": "ok", "filename": f"expenses_{start_date}_{end_date}.csv", "content": out.getvalue()}

@mcp.tool()
def update_fx_rates(pairs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Upsert FX rates. Example item: {"base":"USD","quote":"INR","rate":83.5}
    """
    now = dt.datetime.utcnow().isoformat()
    with connect() as c:
        for p in pairs:
            base = p["base"].upper()
            quote = p["quote"].upper()
            rate = float(p["rate"])
            c.execute("""
                INSERT INTO fx_rates(base, quote, rate, updated_at)
                VALUES(?,?,?,?)
                ON CONFLICT(base, quote) DO UPDATE SET rate=excluded.rate, updated_at=excluded.updated_at
            """, (base, quote, rate, now))
    return {"status": "ok", "count": len(pairs)}

@mcp.tool()
def set_setting(key: str, value_json: str) -> Dict[str, Any]:
    """Set a JSON-encoded setting value."""
    with connect() as c:
        c.execute("""
            INSERT INTO settings(key, value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, value_json))
        return {"status": "ok"}

@mcp.tool()
def get_setting(key: str) -> Dict[str, Any]:
    """Get a JSON-encoded setting value."""
    with connect() as c:
        cur = c.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = cur.fetchone()
        if not row: return {"status": "missing"}
        return {"status": "ok", "value_json": row[0]}

@mcp.tool()
def auto_categorize_suggest(merchant: Optional[str] = None, note: Optional[str] = None) -> Dict[str, Any]:
    """
    Heuristic category suggestion scaffold (rule-based).
    Extend or replace with an ML model as needed.
    """
    text = " ".join([merchant or "", note or ""]).lower()
    rules = [
        ("food", ["restaurant", "cafe", "zomato", "swiggy", "food", "dining"]),
        ("transport", ["uber", "ola", "metro", "train", "flight", "bus", "fuel", "petrol"]),
        ("utilities", ["electricity", "water", "bill", "recharge", "broadband", "wifi", "gas"]),
        ("shopping", ["amazon", "flipkart", "myntra", "shopping", "mall"]),
        ("health", ["pharmacy", "medical", "doctor", "hospital", "medicines", "gym"]),
        ("subscriptions", ["netflix", "spotify", "youtube", "prime", "subscription"]),
        ("rent", ["rent", "landlord"]),
        ("education", ["tuition", "course", "udemy", "coursera", "college", "exam"]),
    ]
    for cat, kws in rules:
        if any(k in text for k in kws):
            return {"status": "ok", "category": cat}
    return {"status": "none"}

@mcp.tool()
def attach_receipt(expense_id: int, filename: str) -> Dict[str, Any]:
    """Attach a receipt file path (pre-uploaded into receipts/ or absolute path)."""
    # For security, only register the path; actual upload handled by client/app
    # Optionally move/copy validated files into RECEIPTS_DIR in a real app.
    with connect() as c:
        c.execute("UPDATE expenses SET receipt_path=? WHERE id=?", (filename, expense_id))
        return {"status": "ok"}

@mcp.tool()
def monthly_report(month: str, base_currency: str = "INR") -> Dict[str, Any]:
    """
    Return summary for a given month (YYYY-MM) including totals by category,
    top merchants, and daily spend trend data.
    """
    y, m = map(int, month.split("-"))
    start, end = month_bounds(dt.date(y, m, 15))
    start_s, end_s = start.isoformat(), end.isoformat()
    with connect() as c:
        # by category
        cat = summarize(start_s, end_s, base_currency=base_currency)
        # top merchants
        cur = c.execute("""
            SELECT merchant, currency, SUM(amount) FROM expenses
            WHERE date BETWEEN ? AND ? AND merchant <> ''
            GROUP BY merchant, currency
            ORDER BY SUM(amount) DESC
            LIMIT 10
        """, (start_s, end_s))
        merchants: Dict[str, float] = {}
        for merch, ccy, total in cur.fetchall():
            merchants[merch] = merchants.get(merch, 0.0) + convert_amount(float(total), ccy, base_currency.upper(), c)
        # daily trend
        cur2 = c.execute("""
            SELECT date, currency, SUM(amount) FROM expenses
            WHERE date BETWEEN ? AND ?
            GROUP BY date, currency
            ORDER BY date ASC
        """, (start_s, end_s))
        trend: Dict[str, float] = {}
        for d, ccy, total in cur2.fetchall():
            trend[d] = trend.get(d, 0.0) + convert_amount(float(total), ccy, base_currency.upper(), c)
        return {
            "period": {"start": start_s, "end": end_s},
            "base_currency": base_currency.upper(),
            "by_category": cat,
            "top_merchants": [{"merchant": k, "amount": round(v, 2)} for k, v in sorted(merchants.items(), key=lambda x: -x[1])],
            "daily_trend": [{"date": k, "amount": round(v, 2)} for k, v in sorted(trend.items())]
        }

@mcp.resource("expense://categories", mime_type="application/json")
def categories():
    """Return categories.json contents (editable on disk)."""
    with open(CATEGORIES_PATH, "r", encoding="utf-8") as f:
        return f.read()

@mcp.resource("expense://receipt/{expense_id}", mime_type="text/plain")
def get_receipt_path(expense_id: int):
    """Return the file path for a receipt attachment."""
    with connect() as c:
        cur = c.execute("SELECT receipt_path FROM expenses WHERE id=?", (expense_id,))
        row = cur.fetchone()
        return row[0] if row and row[0] else ""

@mcp.resource("expense://export/{start}/{end}", mime_type="text/csv")
def export_resource(start: str, end: str):
    """Provide CSV export as a resource URI for clients that prefer GET-like access."""
    res = export_csv(start, end)
    return res.get("content", "")

if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=8000)
    # mcp.run()
