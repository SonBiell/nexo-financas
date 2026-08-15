from __future__ import annotations

import base64
import json
import hashlib
import calendar
import os
import re
import secrets
import sqlite3
import threading
import time
from io import BytesIO
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from pywebpush import WebPushException, webpush
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix

from invoice_pdf import build_auto_posto_invoice_pdf


BASE_DIR = Path(__file__).resolve().parent
AUTO_POSTO_TYPES = {"fuel", "oil_change", "maintenance", "other"}
AUTO_POSTO_FUELS = {"gasoline", "ethanol"}
_NOTIFICATION_SCHEDULERS_STARTED: set[str] = set()


def format_money_cents(value: int | None) -> str:
    amount = (value or 0) / 100
    return f"R$ {amount:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def public_vapid_key(private_key: ec.EllipticCurvePrivateKey) -> str:
    numbers = private_key.public_key().public_numbers()
    raw_key = b"\x04" + numbers.x.to_bytes(32, "big") + numbers.y.to_bytes(32, "big")
    return base64.urlsafe_b64encode(raw_key).rstrip(b"=").decode("ascii")


def configure_vapid_keys(app: Flask) -> None:
    configured_private = app.config.get("VAPID_PRIVATE_KEY")
    configured_public = app.config.get("VAPID_PUBLIC_KEY")
    if configured_private and configured_public:
        return
    if app.config.get("TESTING"):
        return

    key_directory = Path(app.config["DATABASE"]).parent
    private_path = key_directory / "vapid_private.pem"
    public_path = key_directory / "vapid_public.txt"
    if configured_private:
        private_value = str(configured_private)
        if "BEGIN PRIVATE KEY" in private_value or "BEGIN EC PRIVATE KEY" in private_value:
            private_bytes = private_value.replace("\\n", "\n").encode()
        else:
            private_bytes = Path(private_value).read_bytes()
        private_key = serialization.load_pem_private_key(private_bytes, password=None)
        app.config["VAPID_PRIVATE_KEY"] = configured_private
        app.config["VAPID_PUBLIC_KEY"] = public_vapid_key(private_key)
        return

    lock_path = key_directory / ".vapid-key-generation.lock"
    lock_handle = None
    deadline = time.monotonic() + 10
    while lock_handle is None and (not private_path.exists() or not public_path.exists()):
        try:
            lock_handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise RuntimeError("Não foi possível concluir a geração das chaves de notificação.")
            time.sleep(0.05)
    if lock_handle is not None:
        try:
            if not private_path.exists():
                private_key = ec.generate_private_key(ec.SECP256R1())
                private_path.write_bytes(private_key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                ))
                private_path.chmod(0o600)
            else:
                private_key = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
            if not public_path.exists():
                public_path.write_text(public_vapid_key(private_key), encoding="ascii")
        finally:
            os.close(lock_handle)
            lock_path.unlink(missing_ok=True)
    app.config["VAPID_PRIVATE_KEY"] = str(private_path)
    app.config["VAPID_PUBLIC_KEY"] = public_path.read_text(encoding="ascii").strip()


class ClosingConnection(sqlite3.Connection):
    """Commit or roll back, then always release the local database file."""

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    production = os.environ.get("FINANCE_ENV") == "production"
    secret_key = os.environ.get("FINANCE_SECRET")
    if production and not secret_key:
        raise RuntimeError("FINANCE_SECRET Ã© obrigatÃ³ria em produÃ§Ã£o")
    app.config.from_mapping(
        SECRET_KEY=secret_key or "local-development-key",
        DATABASE=os.environ.get("DATABASE_PATH", str(BASE_DIR / "instance" / "financas.db")),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=production or os.environ.get("FINANCE_HTTPS", "0") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        VAPID_PRIVATE_KEY=os.environ.get("VAPID_PRIVATE_KEY"),
        VAPID_PUBLIC_KEY=os.environ.get("VAPID_PUBLIC_KEY"),
        VAPID_SUBJECT=os.environ.get("VAPID_SUBJECT", "mailto:noreply@nexo.local"),
        NOTIFICATION_TASK_TOKEN=os.environ.get("NOTIFICATION_TASK_TOKEN"),
        ENABLE_NOTIFICATION_SCHEDULER=(
            os.environ.get("ENABLE_NOTIFICATION_SCHEDULER", "1" if production else "0") == "1"
        ),
        NOTIFICATION_POLL_SECONDS=max(15, int(os.environ.get("NOTIFICATION_POLL_SECONDS", "60"))),
    )
    if test_config:
        app.config.update(test_config)
    if production:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
    configure_vapid_keys(app)

    def db() -> sqlite3.Connection:
        connection = sqlite3.connect(app.config["DATABASE"], factory=ClosingConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def init_db() -> None:
        with db() as connection:
            connection.executescript((BASE_DIR / "schema.sql").read_text(encoding="utf-8"))
            connection.executescript((BASE_DIR / "native_schema.sql").read_text(encoding="utf-8"))
            existing = {row["name"] for row in connection.execute("PRAGMA table_info(transactions)")}
            migrations = {
                "due_on": "ALTER TABLE transactions ADD COLUMN due_on TEXT",
                "installment_count": "ALTER TABLE transactions ADD COLUMN installment_count INTEGER NOT NULL DEFAULT 1",
                "installments_paid": "ALTER TABLE transactions ADD COLUMN installments_paid INTEGER NOT NULL DEFAULT 0",
                "paid_at": "ALTER TABLE transactions ADD COLUMN paid_at TEXT",
                "source": "ALTER TABLE transactions ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'",
                "expense_id": "ALTER TABLE transactions ADD COLUMN expense_id INTEGER",
            }
            for column, statement in migrations.items():
                if column not in existing:
                    connection.execute(statement)
            user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
            user_migrations = {
                "full_name": "ALTER TABLE users ADD COLUMN full_name TEXT NOT NULL DEFAULT ''",
                "document": "ALTER TABLE users ADD COLUMN document TEXT NOT NULL DEFAULT ''",
                "birth_date": "ALTER TABLE users ADD COLUMN birth_date TEXT NOT NULL DEFAULT ''",
                "email": "ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''",
            }
            for column, statement in user_migrations.items():
                if column not in user_columns:
                    connection.execute(statement)
            owner = connection.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
            for table in ("categories", "transactions", "expenses"):
                columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
                if "user_id" not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE")
                if owner:
                    connection.execute(f"UPDATE {table} SET user_id=? WHERE user_id IS NULL", (owner["id"],))
            categories_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='categories'"
            ).fetchone()["sql"]
            if "UNIQUE(user_id, name)" not in categories_sql.replace("\n", " "):
                connection.commit()
                connection.execute("PRAGMA foreign_keys=OFF")
                connection.execute("""CREATE TABLE categories_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL COLLATE NOCASE,
                    color TEXT NOT NULL DEFAULT '#8b5cf6',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, name))""")
                connection.execute("""INSERT INTO categories_v2(id,user_id,name,color,created_at)
                                      SELECT id,user_id,name,color,created_at FROM categories WHERE user_id IS NOT NULL""")
                connection.execute("DROP TABLE categories")
                connection.execute("ALTER TABLE categories_v2 RENAME TO categories")
                connection.commit()
                connection.execute("PRAGMA foreign_keys=ON")
            expense_columns = {row["name"] for row in connection.execute("PRAGMA table_info(expenses)")}
            expense_migrations = {
                "recurring_monthly": "ALTER TABLE expenses ADD COLUMN recurring_monthly INTEGER NOT NULL DEFAULT 0",
                "recurrence_key": "ALTER TABLE expenses ADD COLUMN recurrence_key TEXT",
                "recurrence_day": "ALTER TABLE expenses ADD COLUMN recurrence_day INTEGER",
            }
            for column, statement in expense_migrations.items():
                if column not in expense_columns:
                    connection.execute(statement)
            auto_account_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(auto_posto_accounts)")
            }
            if "invoice_due_day" not in auto_account_columns:
                connection.execute(
                    "ALTER TABLE auto_posto_accounts ADD COLUMN invoice_due_day INTEGER NOT NULL DEFAULT 10"
                )
            auto_expense_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(auto_posto_expenses)")
            }
            if "invoice_id" not in auto_expense_columns:
                connection.execute(
                    "ALTER TABLE auto_posto_expenses ADD COLUMN invoice_id INTEGER REFERENCES auto_posto_invoices(id) ON DELETE RESTRICT"
                )
            auto_expense_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='auto_posto_expenses'"
            ).fetchone()["sql"]
            if "'other'" not in auto_expense_sql:
                connection.commit()
                connection.execute("PRAGMA foreign_keys=OFF")
                connection.execute("""CREATE TABLE auto_posto_expenses_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    invoice_id INTEGER REFERENCES auto_posto_invoices(id) ON DELETE RESTRICT,
                    expense_type TEXT NOT NULL CHECK(expense_type IN ('fuel','oil_change','maintenance','other')),
                    fuel_type TEXT CHECK(fuel_type IN ('gasoline','ethanol') OR fuel_type IS NULL),
                    description TEXT NOT NULL DEFAULT '',
                    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                    occurred_on TEXT NOT NULL,
                    odometer_km INTEGER CHECK(odometer_km IS NULL OR odometer_km >= 0),
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CHECK((expense_type = 'fuel' AND fuel_type IS NOT NULL) OR (expense_type != 'fuel' AND fuel_type IS NULL)))""")
                connection.execute("""INSERT INTO auto_posto_expenses_v2(
                    id,user_id,invoice_id,expense_type,fuel_type,description,amount_cents,
                    occurred_on,odometer_km,notes,created_at)
                    SELECT id,user_id,invoice_id,expense_type,fuel_type,description,amount_cents,
                           occurred_on,odometer_km,notes,created_at
                    FROM auto_posto_expenses""")
                connection.execute("DROP TABLE auto_posto_expenses")
                connection.execute("ALTER TABLE auto_posto_expenses_v2 RENAME TO auto_posto_expenses")
                connection.commit()
                connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_expenses_recurrence_due ON expenses(recurrence_key, due_on) WHERE recurrence_key IS NOT NULL")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_auto_posto_expenses_user_date ON auto_posto_expenses(user_id, occurred_on DESC)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_auto_posto_expenses_invoice ON auto_posto_expenses(invoice_id)")
            migrated = connection.execute("SELECT value FROM app_metadata WHERE key='expenses_split_v1'").fetchone()
            if not migrated:
                connection.execute(
                    """INSERT INTO expenses(user_id, description, amount_cents, category_id, due_on, installment_count, installments_paid, notes, paid_at, created_at)
                       SELECT user_id, description, amount_cents, category_id, COALESCE(due_on,occurred_on), installment_count,
                              installments_paid, notes, paid_at, created_at FROM transactions WHERE type='expense'"""
                )
                connection.execute("DELETE FROM transactions WHERE type='expense'")
                connection.execute("INSERT INTO app_metadata(key,value) VALUES('expenses_split_v1','done')")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_categories_user ON categories(user_id)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_transactions_user ON transactions(user_id)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_expenses_user ON expenses(user_id)")
            for user in connection.execute("SELECT id FROM users").fetchall():
                connection.executemany(
                    "INSERT OR IGNORE INTO categories (user_id, name, color) VALUES (?, ?, ?)",
                    [(user["id"], "Moradia", "#8b5cf6"), (user["id"], "AlimentaÃ§Ã£o", "#22c55e"), (user["id"], "Transporte", "#38bdf8"), (user["id"], "SalÃ¡rio", "#f59e0b")],
                )
            for damaged_name, correct_name in (("AlimentaÃƒÂ§ÃƒÂ£o", "AlimentaÃ§Ã£o"), ("SalÃƒÂ¡rio", "SalÃ¡rio")):
                damaged = connection.execute("SELECT id,user_id FROM categories WHERE name=?", (damaged_name,)).fetchone()
                correct = connection.execute("SELECT id FROM categories WHERE name=? AND user_id=?", (correct_name, damaged["user_id"] if damaged else -1)).fetchone()
                if damaged and correct:
                    connection.execute("UPDATE transactions SET category_id=? WHERE category_id=?", (correct["id"], damaged["id"]))
                    connection.execute("UPDATE expenses SET category_id=? WHERE category_id=?", (correct["id"], damaged["id"]))
                    connection.execute("DELETE FROM categories WHERE id=?", (damaged["id"],))
                elif damaged:
                    connection.execute("UPDATE categories SET name=? WHERE id=?", (correct_name, damaged["id"]))

            native_migrated = connection.execute(
                "SELECT value FROM app_metadata WHERE key='native_data_unified_v1'"
            ).fetchone()
            if not native_migrated:
                native_user_map = {}
                for native_user in connection.execute("SELECT * FROM native_users ORDER BY id").fetchall():
                    unified = connection.execute(
                        "SELECT id FROM users WHERE lower(email)=lower(?) OR lower(username)=lower(?)",
                        (native_user["email"], native_user["username"]),
                    ).fetchone()
                    if unified:
                        unified_id = unified["id"]
                    else:
                        cursor = connection.execute(
                            """INSERT INTO users(full_name,document,birth_date,email,username,password_hash,created_at,last_login_at)
                               VALUES(?,?,?,?,?,?,?,?)""",
                            (native_user["full_name"], "", "", native_user["email"], native_user["username"],
                             native_user["password_hash"], native_user["created_at"], native_user["last_login_at"]),
                        )
                        unified_id = cursor.lastrowid
                    native_user_map[native_user["id"]] = unified_id

                category_map = {}
                for item in connection.execute("SELECT * FROM native_categories ORDER BY id").fetchall():
                    unified_user_id = native_user_map.get(item["user_id"])
                    if not unified_user_id:
                        continue
                    connection.execute(
                        "INSERT OR IGNORE INTO categories(user_id,name,color,created_at) VALUES(?,?,?,?)",
                        (unified_user_id, item["name"], item["color"], item["created_at"]),
                    )
                    category = connection.execute(
                        "SELECT id FROM categories WHERE user_id=? AND name=?", (unified_user_id, item["name"])
                    ).fetchone()
                    category_map[item["id"]] = category["id"]

                for item in connection.execute("SELECT * FROM native_transactions ORDER BY id").fetchall():
                    unified_user_id = native_user_map.get(item["user_id"])
                    if unified_user_id:
                        connection.execute(
                            """INSERT INTO transactions(user_id,category_id,description,amount_cents,type,occurred_on,
                                                        notes,source,expense_id,created_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?)""",
                            (unified_user_id, category_map.get(item["category_id"]), item["description"],
                             item["amount_cents"], item["type"], item["occurred_on"], item["notes"],
                             item["source"], item["expense_id"], item["created_at"]),
                        )
                for item in connection.execute("SELECT * FROM native_expenses ORDER BY id").fetchall():
                    unified_user_id = native_user_map.get(item["user_id"])
                    if unified_user_id:
                        connection.execute(
                            """INSERT INTO expenses(user_id,category_id,description,amount_cents,due_on,installment_count,
                                                    installments_paid,notes,paid_at,created_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?)""",
                            (unified_user_id, category_map.get(item["category_id"]), item["description"],
                             item["amount_cents"], item["due_on"], item["installment_count"],
                             item["installments_paid"], item["notes"], item["paid_at"], item["created_at"]),
                        )
                connection.execute("INSERT INTO app_metadata(key,value) VALUES('native_data_unified_v1','done')")

    init_db()

    if app.config.get("TESTING"):
        with db() as connection:
            if not connection.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                connection.execute("""INSERT INTO users(full_name,document,birth_date,email,username,password_hash)
                                      VALUES('UsuÃ¡rio de Teste','00000000000','1990-01-01','test@nexo.local','test',?)""",
                                   (generate_password_hash("test-password"),))
                test_user_id = connection.execute("SELECT id FROM users WHERE username='test'").fetchone()["id"]
                connection.executemany("INSERT INTO categories(user_id,name,color) VALUES(?,?,?)", [
                    (test_user_id, "Moradia", "#8b5cf6"), (test_user_id, "AlimentaÃ§Ã£o", "#22c55e"),
                    (test_user_id, "Transporte", "#38bdf8"), (test_user_id, "SalÃ¡rio", "#f59e0b")])

    def active_user_id() -> int:
        if "user_id" in session:
            return int(session["user_id"])
        if app.config.get("TESTING"):
            with db() as connection:
                return int(connection.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()["id"])
        abort(401)

    def following_month(due_on: str, preferred_day: int) -> str:
        current = datetime.strptime(due_on, "%Y-%m-%d").date()
        year, month = (current.year + 1, 1) if current.month == 12 else (current.year, current.month + 1)
        day = min(preferred_day, calendar.monthrange(year, month)[1])
        return date(year, month, day).isoformat()

    def ensure_recurring_expenses(user_id: int) -> None:
        with db() as connection:
            series = connection.execute(
                """SELECT e.* FROM expenses e JOIN (
                     SELECT recurrence_key, MAX(due_on) latest_due FROM expenses
                     WHERE recurring_monthly=1 AND recurrence_key IS NOT NULL AND user_id=? GROUP BY recurrence_key
                   ) latest ON latest.recurrence_key=e.recurrence_key AND latest.latest_due=e.due_on
                   WHERE e.user_id=?"""
                , (user_id, user_id)).fetchall()
            for item in series:
                latest_due = item["due_on"]
                preferred_day = item["recurrence_day"] or int(latest_due[-2:])
                while latest_due <= date.today().isoformat():
                    latest_due = following_month(latest_due, preferred_day)
                    connection.execute(
                        """INSERT OR IGNORE INTO expenses(
                             user_id,description,amount_cents,category_id,due_on,installment_count,notes,
                             recurring_monthly,recurrence_key,recurrence_day
                           ) VALUES(?,?,?,?,?,1,?,1,?,?)""",
                        (user_id, item["description"], item["amount_cents"], item["category_id"], latest_due, item["notes"], item["recurrence_key"], preferred_day),
                    )

    def auto_posto_snapshot(connection: sqlite3.Connection, user_id: int) -> dict:
        account = connection.execute(
            "SELECT limit_cents,invoice_due_day FROM auto_posto_accounts WHERE user_id=?", (user_id,)
        ).fetchone()
        limit_cents = int(account["limit_cents"]) if account else 0
        invoice_due_day = int(account["invoice_due_day"]) if account else 10
        totals = connection.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN a.invoice_id IS NULL OR i.paid_at IS NULL THEN a.amount_cents ELSE 0 END),0) outstanding,
                 COALESCE(SUM(CASE WHEN a.invoice_id IS NULL THEN a.amount_cents ELSE 0 END),0) current_cycle,
                 COALESCE(SUM(CASE WHEN a.invoice_id IS NOT NULL AND i.paid_at IS NULL THEN a.amount_cents ELSE 0 END),0) invoiced
               FROM auto_posto_expenses a
               LEFT JOIN auto_posto_invoices i ON i.id=a.invoice_id
               WHERE a.user_id=?""",
            (user_id,),
        ).fetchone()
        spent_cents = int(totals["outstanding"])
        return {
            "limit_cents": limit_cents,
            "invoice_due_day": invoice_due_day,
            "spent_cents": spent_cents,
            "current_cycle_cents": int(totals["current_cycle"]),
            "unpaid_invoices_cents": int(totals["invoiced"]),
            "available_cents": max(0, limit_cents - spent_cents),
            "usage_percent": min(100, round(spent_cents / limit_cents * 100)) if limit_cents else 0,
        }

    def auto_posto_reference_label(reference_month: str) -> str:
        return f"{reference_month[5:7]}/{reference_month[:4]}"

    def ensure_auto_posto_category(connection: sqlite3.Connection, user_id: int) -> int:
        connection.execute(
            "INSERT OR IGNORE INTO categories(user_id,name,color) VALUES(?, 'Auto Posto', '#0f766e')",
            (user_id,),
        )
        return int(connection.execute(
            "SELECT id FROM categories WHERE user_id=? AND name='Auto Posto'", (user_id,)
        ).fetchone()["id"])

    def close_due_auto_posto_invoices(as_of: date, user_id: int | None = None) -> list[dict]:
        """Close every unbilled month before the current one and create its payable expense."""

        current_month = as_of.strftime("%Y-%m")
        closed: list[dict] = []
        with db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            filters = ["a.invoice_id IS NULL", "substr(a.occurred_on,1,7) < ?"]
            parameters: list[object] = [current_month]
            if user_id is not None:
                filters.append("a.user_id=?")
                parameters.append(user_id)
            groups = connection.execute(
                f"""SELECT a.user_id,substr(a.occurred_on,1,7) reference_month,
                            SUM(a.amount_cents) total_cents,COUNT(*) item_count
                     FROM auto_posto_expenses a
                     WHERE {' AND '.join(filters)}
                     GROUP BY a.user_id,substr(a.occurred_on,1,7)
                     ORDER BY reference_month""",
                tuple(parameters),
            ).fetchall()

            for group in groups:
                existing = connection.execute(
                    "SELECT * FROM auto_posto_invoices WHERE user_id=? AND reference_month=?",
                    (group["user_id"], group["reference_month"]),
                ).fetchone()
                if existing:
                    connection.execute(
                        """UPDATE auto_posto_expenses SET invoice_id=?
                           WHERE user_id=? AND invoice_id IS NULL AND substr(occurred_on,1,7)=?""",
                        (existing["id"], group["user_id"], group["reference_month"]),
                    )
                    continue

                account = connection.execute(
                    "SELECT invoice_due_day FROM auto_posto_accounts WHERE user_id=?", (group["user_id"],)
                ).fetchone()
                due_day = int(account["invoice_due_day"]) if account else 10
                due_on = date(as_of.year, as_of.month, min(28, max(1, due_day))).isoformat()
                category_id = ensure_auto_posto_category(connection, int(group["user_id"]))
                reference_label = auto_posto_reference_label(group["reference_month"])
                expense_cursor = connection.execute(
                    """INSERT INTO expenses(
                         user_id,description,amount_cents,category_id,due_on,installment_count,notes
                       ) VALUES(?,?,?,?,?,1,?)""",
                    (
                        group["user_id"],
                        f"Fatura Auto Posto - {reference_label}",
                        group["total_cents"],
                        category_id,
                        due_on,
                        f"Fatura fechada com {group['item_count']} lançamento(s) do Auto Posto.",
                    ),
                )
                invoice_cursor = connection.execute(
                    """INSERT INTO auto_posto_invoices(
                         user_id,reference_month,total_cents,closed_on,due_on,expense_id
                       ) VALUES(?,?,?,?,?,?)""",
                    (
                        group["user_id"], group["reference_month"], group["total_cents"],
                        as_of.isoformat(), due_on, expense_cursor.lastrowid,
                    ),
                )
                connection.execute(
                    """UPDATE auto_posto_expenses SET invoice_id=?
                       WHERE user_id=? AND invoice_id IS NULL AND substr(occurred_on,1,7)=?""",
                    (invoice_cursor.lastrowid, group["user_id"], group["reference_month"]),
                )
                closed.append({
                    "id": invoice_cursor.lastrowid,
                    "user_id": int(group["user_id"]),
                    "reference_month": group["reference_month"],
                    "total_cents": int(group["total_cents"]),
                    "due_on": due_on,
                    "expense_id": expense_cursor.lastrowid,
                })
        return closed

    def auto_posto_invoice_pdf_response(invoice_id: int, user_id: int):
        with db() as connection:
            invoice = connection.execute(
                """SELECT i.*,u.full_name,u.username,a.limit_cents
                   FROM auto_posto_invoices i
                   JOIN users u ON u.id=i.user_id
                   LEFT JOIN auto_posto_accounts a ON a.user_id=i.user_id
                   WHERE i.id=? AND i.user_id=?""",
                (invoice_id, user_id),
            ).fetchone()
            if not invoice or not invoice["paid_at"]:
                abort(404)
            items = connection.execute(
                """SELECT * FROM auto_posto_expenses
                   WHERE invoice_id=? AND user_id=? ORDER BY occurred_on,id""",
                (invoice_id, user_id),
            ).fetchall()
        invoice_data = dict(invoice)
        pdf_bytes = build_auto_posto_invoice_pdf(
            invoice_data,
            {"full_name": invoice_data["full_name"], "username": invoice_data["username"]},
            [dict(item) for item in items],
            int(invoice_data["limit_cents"] or 0),
        )
        filename = f"fatura-auto-posto-{invoice_data['reference_month']}.pdf"
        return send_file(
            BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
            max_age=0,
        )

    def notification_state(user_id: int) -> dict:
        with db() as connection:
            preference = connection.execute(
                "SELECT * FROM notification_preferences WHERE user_id=?", (user_id,)
            ).fetchone()
            subscription_count = connection.execute(
                "SELECT COUNT(*) FROM push_subscriptions WHERE user_id=?", (user_id,)
            ).fetchone()[0]
        state = dict(preference) if preference else {
            "enabled": 0,
            "daily_time": "09:00",
            "timezone": "America/Sao_Paulo",
            "last_notified_on": None,
        }
        state["active"] = bool(state["enabled"] and subscription_count)
        return state

    def parse_amount_cents(raw_value: str) -> int:
        normalized = str(raw_value).strip().replace(".", "").replace(",", ".")
        value = Decimal(normalized)
        if value < 0:
            raise ValueError("O valor não pode ser negativo.")
        return int(value * 100)

    def push_subscription_payload(row: sqlite3.Row) -> dict:
        return {
            "endpoint": row["endpoint"],
            "keys": {"p256dh": row["p256dh"], "auth": row["auth"]},
        }

    def send_due_notifications(now_utc: datetime | None = None, force: bool = False) -> dict:
        current_utc = now_utc or datetime.now(ZoneInfo("UTC"))
        closing_day = current_utc.astimezone(ZoneInfo("America/Sao_Paulo")).date()
        closed_invoices = close_due_auto_posto_invoices(closing_day)
        if not app.config.get("VAPID_PRIVATE_KEY"):
            return {
                "users": 0, "sent": 0, "failed": 0, "skipped": 0,
                "closed_invoices": len(closed_invoices), "available": False,
            }
        with db() as connection:
            preferences = connection.execute(
                """SELECT p.* FROM notification_preferences p
                   WHERE p.enabled=1 AND EXISTS(
                     SELECT 1 FROM push_subscriptions s WHERE s.user_id=p.user_id
                   )"""
            ).fetchall()

        result = {
            "users": 0, "sent": 0, "failed": 0, "skipped": 0,
            "closed_invoices": len(closed_invoices), "available": True,
        }
        for preference in preferences:
            try:
                local_now = current_utc.astimezone(ZoneInfo(preference["timezone"]))
            except ZoneInfoNotFoundError:
                local_now = current_utc.astimezone(ZoneInfo("America/Sao_Paulo"))
            local_day = local_now.date().isoformat()
            if not force and local_now.strftime("%H:%M") < preference["daily_time"]:
                continue
            with db() as connection:
                claim = connection.execute(
                    """UPDATE notification_preferences SET last_notified_on=?,updated_at=CURRENT_TIMESTAMP
                       WHERE user_id=? AND enabled=1 AND COALESCE(last_notified_on,'')<>?""",
                    (local_day, preference["user_id"], local_day),
                )
                if not claim.rowcount:
                    continue
                subscriptions = connection.execute(
                    "SELECT * FROM push_subscriptions WHERE user_id=?", (preference["user_id"],)
                ).fetchall()
                due_soon_end = (local_now.date() + timedelta(days=7)).isoformat()
                expense_alerts = connection.execute(
                    """SELECT
                         COUNT(CASE WHEN due_on < ? THEN 1 END) overdue_count,
                         COALESCE(SUM(CASE WHEN due_on < ? THEN amount_cents ELSE 0 END),0) overdue_cents,
                         COUNT(CASE WHEN due_on BETWEEN ? AND ? THEN 1 END) due_soon_count,
                         COALESCE(SUM(CASE WHEN due_on BETWEEN ? AND ? THEN amount_cents ELSE 0 END),0) due_soon_cents
                       FROM expenses WHERE user_id=? AND paid_at IS NULL""",
                    (
                        local_day, local_day, local_day, due_soon_end,
                        local_day, due_soon_end, preference["user_id"],
                    ),
                ).fetchone()
                invoice = None
                if local_now.day == 1:
                    invoice = connection.execute(
                        """SELECT * FROM auto_posto_invoices
                           WHERE user_id=? AND closed_on=? ORDER BY id DESC LIMIT 1""",
                        (preference["user_id"], local_day),
                    ).fetchone()

            result["users"] += 1
            parts = []
            if invoice:
                parts.append(
                    f"Fatura Auto Posto {auto_posto_reference_label(invoice['reference_month'])} fechada: "
                    f"{format_money_cents(invoice['total_cents'])}, vencimento em "
                    f"{invoice['due_on'][8:10]}/{invoice['due_on'][5:7]}."
                )
            if expense_alerts["overdue_count"]:
                parts.append(
                    f"{expense_alerts['overdue_count']} despesa(s) vencida(s), total de "
                    f"{format_money_cents(expense_alerts['overdue_cents'])}."
                )
            if expense_alerts["due_soon_count"]:
                parts.append(
                    f"{expense_alerts['due_soon_count']} despesa(s) vence(m) nos próximos 7 dias, total de "
                    f"{format_money_cents(expense_alerts['due_soon_cents'])}."
                )
            if not parts:
                result["skipped"] += 1
                continue
            message = {
                "title": "Nexo · fatura fechada" if invoice else "Nexo · despesas para acompanhar",
                "body": " ".join(parts),
                "url": "/expenses",
                "tag": f"nexo-expenses-{local_day}",
            }
            delivered = 0
            for subscription in subscriptions:
                try:
                    webpush(
                        subscription_info=push_subscription_payload(subscription),
                        data=json.dumps(message, ensure_ascii=False),
                        vapid_private_key=app.config["VAPID_PRIVATE_KEY"],
                        vapid_claims={"sub": app.config["VAPID_SUBJECT"]},
                        ttl=86400,
                    )
                    delivered += 1
                    result["sent"] += 1
                except WebPushException as exc:
                    result["failed"] += 1
                    status_code = getattr(getattr(exc, "response", None), "status_code", None)
                    if status_code in {404, 410}:
                        with db() as connection:
                            connection.execute("DELETE FROM push_subscriptions WHERE id=?", (subscription["id"],))
                except Exception:
                    result["failed"] += 1
                    app.logger.exception("Falha ao enviar Web Push para a assinatura %s", subscription["id"])
            if not delivered:
                with db() as connection:
                    connection.execute(
                        """UPDATE notification_preferences SET last_notified_on=?
                           WHERE user_id=? AND last_notified_on=?""",
                        (preference["last_notified_on"], preference["user_id"], local_day),
                    )
        return result

    def csrf_token() -> str:
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return session["csrf_token"]

    @app.before_request
    def protect_application():
        if request.path.startswith("/api/v2/"):
            return None
        if app.config.get("TESTING"):
            return None
        endpoint = request.endpoint or ""
        public_endpoints = {"login", "setup", "static", "health"}
        if request.method == "POST":
            received = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not received or not secrets.compare_digest(received, session.get("csrf_token", "")):
                abort(400, "FormulÃ¡rio expirado. Atualize a pÃ¡gina e tente novamente.")
        if endpoint not in public_endpoints and "user_id" not in session:
            return redirect(url_for("login", next=request.path))
        return None

    @app.after_request
    def security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' https://fonts.googleapis.com 'unsafe-inline'; font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'"
        if production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.get("/health")
    def health():
        try:
            with db() as connection:
                connection.execute("SELECT 1").fetchone()
            return jsonify({"status": "ok"})
        except sqlite3.Error:
            return jsonify({"status": "unavailable"}), 503

    def issue_native_token(connection: sqlite3.Connection, user_id: int) -> str:
        token = secrets.token_urlsafe(48)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        expires_at = (datetime.now() + timedelta(days=30)).isoformat(timespec="seconds")
        connection.execute(
            "INSERT INTO api_sessions(user_id,token_hash,expires_at) VALUES(?,?,?)",
            (user_id, token_hash, expires_at),
        )
        return token

    def native_user_from_request(connection: sqlite3.Connection):
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            return None
        token_hash = hashlib.sha256(authorization[7:].strip().encode()).hexdigest()
        return connection.execute(
            """SELECT u.* FROM users u JOIN api_sessions s ON s.user_id=u.id
               WHERE s.token_hash=? AND s.expires_at>?""",
            (token_hash, datetime.now().isoformat(timespec="seconds")),
        ).fetchone()

    @app.post("/api/v2/auth/register")
    def native_register():
        payload = request.get_json(silent=True) or {}
        full_name = " ".join(str(payload.get("full_name", "")).split())
        email = str(payload.get("email", "")).strip().lower()
        username = str(payload.get("username", "")).strip()
        password = str(payload.get("password", ""))
        if len(full_name) < 5 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return jsonify({"error": "Informe nome completo e e-mail vÃ¡lido."}), 400
        if len(username) < 3 or len(password) < 8:
            return jsonify({"error": "UsuÃ¡rio deve ter 3 caracteres e a senha pelo menos 8."}), 400
        try:
            with db() as connection:
                cursor = connection.execute(
                    "INSERT INTO users(full_name,document,birth_date,email,username,password_hash) VALUES(?,?,?,?,?,?)",
                    (full_name, "", "", email, username, generate_password_hash(password)),
                )
                user_id = cursor.lastrowid
                connection.executemany(
                    "INSERT INTO categories(user_id,name,color) VALUES(?,?,?)",
                    [(user_id, "Moradia", "#8b5cf6"), (user_id, "AlimentaÃ§Ã£o", "#22c55e"), (user_id, "Transporte", "#38bdf8"), (user_id, "SalÃ¡rio", "#f59e0b")],
                )
                token = issue_native_token(connection, user_id)
            return jsonify({"token": token, "user": {"id": user_id, "full_name": full_name, "email": email, "username": username}}), 201
        except sqlite3.IntegrityError:
            return jsonify({"error": "E-mail ou usuÃ¡rio jÃ¡ cadastrado."}), 409

    @app.post("/api/v2/auth/login")
    def native_login():
        payload = request.get_json(silent=True) or {}
        identity = str(payload.get("identity", "")).strip()
        password = str(payload.get("password", ""))
        with db() as connection:
            user = connection.execute(
                "SELECT * FROM users WHERE lower(email)=lower(?) OR lower(username)=lower(?)", (identity, identity)
            ).fetchone()
            if not user or not check_password_hash(user["password_hash"], password):
                return jsonify({"error": "UsuÃ¡rio ou senha invÃ¡lidos."}), 401
            connection.execute("UPDATE users SET last_login_at=? WHERE id=?", (datetime.now().isoformat(timespec="seconds"), user["id"]))
            token = issue_native_token(connection, user["id"])
        return jsonify({"token": token, "user": {"id": user["id"], "full_name": user["full_name"], "email": user["email"], "username": user["username"]}})

    @app.get("/api/v2/auth/me")
    def native_me():
        with db() as connection:
            user = native_user_from_request(connection)
        if not user:
            return jsonify({"error": "SessÃ£o invÃ¡lida ou expirada."}), 401
        return jsonify({"user": {"id": user["id"], "full_name": user["full_name"], "email": user["email"], "username": user["username"]}})

    @app.post("/api/v2/auth/logout")
    def native_logout():
        authorization = request.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            token_hash = hashlib.sha256(authorization[7:].strip().encode()).hexdigest()
            with db() as connection:
                connection.execute("DELETE FROM api_sessions WHERE token_hash=?", (token_hash,))
        return "", 204

    @app.get("/api/v2/dashboard")
    def native_dashboard():
        month = request.args.get("month", date.today().strftime("%Y-%m"))
        try:
            datetime.strptime(month, "%Y-%m")
        except ValueError:
            return jsonify({"error": "MÃªs invÃ¡lido."}), 400
        today = date.today().isoformat()
        due_limit = (date.today() + timedelta(days=7)).isoformat()
        with db() as connection:
            user = native_user_from_request(connection)
            if not user:
                return jsonify({"error": "SessÃ£o invÃ¡lida ou expirada."}), 401
            totals = connection.execute(
                """SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents END),0) income,
                          COALESCE(SUM(CASE WHEN type='expense' THEN amount_cents END),0) expense
                   FROM transactions WHERE user_id=? AND substr(occurred_on,1,7)=?""",
                (user["id"], month),
            ).fetchone()
            balance = connection.execute(
                """SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents ELSE -amount_cents END),0)
                   FROM transactions WHERE user_id=?""", (user["id"],)
            ).fetchone()[0]
            expense_counts = connection.execute(
                """SELECT COUNT(CASE WHEN paid_at IS NULL THEN 1 END) pending,
                          COUNT(CASE WHEN paid_at IS NULL AND due_on < ? THEN 1 END) overdue,
                          COUNT(CASE WHEN paid_at IS NULL AND due_on BETWEEN ? AND ? THEN 1 END) due_soon
                   FROM expenses WHERE user_id=?""",
                (today, today, due_limit, user["id"]),
            ).fetchone()
            recent = connection.execute(
                """SELECT t.id,t.description,t.amount_cents,t.type,t.occurred_on,
                          COALESCE(c.name,'Sem categoria') category_name,COALESCE(c.color,'#64748b') color
                   FROM transactions t LEFT JOIN categories c ON c.id=t.category_id
                   WHERE t.user_id=? ORDER BY t.occurred_on DESC,t.id DESC LIMIT 6""",
                (user["id"],),
            ).fetchall()
        return jsonify({
            "month": month,
            "user": {"id": user["id"], "full_name": user["full_name"], "username": user["username"]},
            "balance_cents": balance,
            "income_cents": totals["income"],
            "expense_cents": totals["expense"],
            "pending_expenses": expense_counts["pending"],
            "overdue_expenses": expense_counts["overdue"],
            "due_soon_expenses": expense_counts["due_soon"],
            "recent_transactions": [dict(row) for row in recent],
        })

    def api_user(connection: sqlite3.Connection):
        user = native_user_from_request(connection)
        if not user:
            return None, (jsonify({"error": "SessÃƒÂ£o invÃƒÂ¡lida ou expirada."}), 401)
        return user, None

    def api_amount(payload: dict) -> int:
        try:
            value = int(payload.get("amount_cents", 0))
        except (TypeError, ValueError):
            return 0
        return value if value > 0 else 0

    @app.get("/api/v2/categories")
    def api_categories_list():
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            rows = connection.execute(
                """SELECT c.id,c.name,c.color,COUNT(e.id) expense_count
                   FROM categories c LEFT JOIN expenses e ON e.category_id=c.id AND e.user_id=c.user_id
                   WHERE c.user_id=? GROUP BY c.id ORDER BY c.name COLLATE NOCASE""", (user["id"],)
            ).fetchall()
        return jsonify({"categories": [dict(row) for row in rows]})

    @app.post("/api/v2/categories")
    def api_categories_create():
        payload = request.get_json(silent=True) or {}
        name = " ".join(str(payload.get("name", "")).split())
        color = str(payload.get("color", "#14b8a6"))
        if len(name) < 2 or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
            return jsonify({"error": "Informe um nome e uma cor vÃƒÂ¡lidos."}), 400
        try:
            with db() as connection:
                user, failure = api_user(connection)
                if failure:
                    return failure
                cursor = connection.execute(
                    "INSERT INTO categories(user_id,name,color) VALUES(?,?,?)", (user["id"], name, color)
                )
                category_id = cursor.lastrowid
            return jsonify({"id": category_id, "name": name, "color": color}), 201
        except sqlite3.IntegrityError:
            return jsonify({"error": "Esta categoria jÃƒÂ¡ existe."}), 409

    @app.put("/api/v2/categories/<int:category_id>")
    def api_categories_update(category_id: int):
        payload = request.get_json(silent=True) or {}
        name = " ".join(str(payload.get("name", "")).split())
        color = str(payload.get("color", "#14b8a6"))
        if len(name) < 2 or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
            return jsonify({"error": "Informe um nome e uma cor vÃƒÂ¡lidos."}), 400
        try:
            with db() as connection:
                user, failure = api_user(connection)
                if failure:
                    return failure
                result = connection.execute(
                    "UPDATE categories SET name=?,color=? WHERE id=? AND user_id=?",
                    (name, color, category_id, user["id"]),
                )
                if not result.rowcount:
                    return jsonify({"error": "Categoria nÃƒÂ£o encontrada."}), 404
            return jsonify({"id": category_id, "name": name, "color": color})
        except sqlite3.IntegrityError:
            return jsonify({"error": "Esta categoria jÃƒÂ¡ existe."}), 409

    @app.delete("/api/v2/categories/<int:category_id>")
    def api_categories_delete(category_id: int):
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            result = connection.execute("DELETE FROM categories WHERE id=? AND user_id=?", (category_id, user["id"]))
            if not result.rowcount:
                return jsonify({"error": "Categoria nÃƒÂ£o encontrada."}), 404
        return "", 204

    @app.get("/api/v2/transactions")
    def api_transactions_list():
        month = request.args.get("month", "")
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            parameters = [user["id"]]
            month_filter = ""
            if month:
                month_filter = " AND substr(t.occurred_on,1,7)=?"
                parameters.append(month)
            rows = connection.execute(
                f"""SELECT t.id,t.description,t.amount_cents,t.type,t.occurred_on,t.notes,t.source,
                           t.category_id,COALESCE(c.name,'Sem categoria') category_name,COALESCE(c.color,'#64748b') color
                    FROM transactions t LEFT JOIN categories c ON c.id=t.category_id
                    WHERE t.user_id=?{month_filter} ORDER BY t.occurred_on DESC,t.id DESC""", parameters
            ).fetchall()
        return jsonify({"transactions": [dict(row) for row in rows]})

    @app.post("/api/v2/transactions")
    def api_transactions_create():
        payload = request.get_json(silent=True) or {}
        description = " ".join(str(payload.get("description", "")).split())
        amount = api_amount(payload)
        transaction_type = str(payload.get("type", ""))
        occurred_on = str(payload.get("occurred_on", date.today().isoformat()))
        if len(description) < 2 or not amount or transaction_type not in {"income", "expense"}:
            return jsonify({"error": "Preencha descriÃƒÂ§ÃƒÂ£o, valor e tipo."}), 400
        try:
            datetime.strptime(occurred_on, "%Y-%m-%d")
        except ValueError:
            return jsonify({"error": "Data invÃƒÂ¡lida."}), 400
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            if transaction_type == "expense":
                balance = connection.execute(
                    "SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents ELSE -amount_cents END),0) FROM transactions WHERE user_id=?",
                    (user["id"],),
                ).fetchone()[0]
                if balance < amount:
                    return jsonify({"error": "Saldo insuficiente para esta saÃƒÂ­da."}), 409
            cursor = connection.execute(
                """INSERT INTO transactions(user_id,category_id,description,amount_cents,type,occurred_on,notes,source)
                   VALUES(?,?,?,?,?,?,?,'manual')""",
                (user["id"], payload.get("category_id"), description, amount, transaction_type,
                 occurred_on, str(payload.get("notes", ""))),
            )
        return jsonify({"id": cursor.lastrowid}), 201

    @app.delete("/api/v2/transactions/<int:transaction_id>")
    def api_transactions_delete(transaction_id: int):
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            item = connection.execute(
                "SELECT source FROM transactions WHERE id=? AND user_id=?", (transaction_id, user["id"])
            ).fetchone()
            if not item:
                return jsonify({"error": "TransaÃƒÂ§ÃƒÂ£o nÃƒÂ£o encontrada."}), 404
            if item["source"] != "manual":
                return jsonify({"error": "MovimentaÃƒÂ§ÃƒÂµes automÃƒÂ¡ticas devem ser alteradas pela despesa."}), 409
            connection.execute("DELETE FROM transactions WHERE id=? AND user_id=?", (transaction_id, user["id"]))
        return "", 204

    @app.get("/api/v2/expenses")
    def api_expenses_list():
        user_id = None
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            user_id = user["id"]
        ensure_recurring_expenses(user_id)
        close_due_auto_posto_invoices(date.today(), user_id)
        with db() as connection:
            rows = connection.execute(
                """SELECT e.*,COALESCE(c.name,'Sem categoria') category_name,COALESCE(c.color,'#64748b') color,
                          i.id auto_posto_invoice_id,i.reference_month
                   FROM expenses e LEFT JOIN categories c ON c.id=e.category_id
                   LEFT JOIN auto_posto_invoices i ON i.expense_id=e.id
                   WHERE e.user_id=? ORDER BY CASE WHEN e.paid_at IS NULL THEN 0 ELSE 1 END,e.due_on,e.id""",
                (user_id,),
            ).fetchall()
        return jsonify({"expenses": [dict(row) for row in rows]})

    @app.post("/api/v2/expenses")
    def api_expenses_create():
        payload = request.get_json(silent=True) or {}
        description = " ".join(str(payload.get("description", "")).split())
        amount = api_amount(payload)
        due_on = str(payload.get("due_on", ""))
        installments = max(1, min(360, int(payload.get("installment_count", 1) or 1)))
        try:
            due_date = datetime.strptime(due_on, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "Vencimento invÃƒÂ¡lido."}), 400
        if len(description) < 2 or not amount:
            return jsonify({"error": "Informe descriÃƒÂ§ÃƒÂ£o e valor da parcela."}), 400
        recurring = bool(payload.get("recurring_monthly", False))
        recurrence_key = secrets.token_hex(12) if recurring else None
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            cursor = connection.execute(
                """INSERT INTO expenses(user_id,category_id,description,amount_cents,due_on,installment_count,notes,
                                        recurring_monthly,recurrence_key,recurrence_day)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (user["id"], payload.get("category_id"), description, amount, due_on, installments,
                 str(payload.get("notes", "")), int(recurring), recurrence_key, due_date.day if recurring else None),
            )
        return jsonify({"id": cursor.lastrowid}), 201

    @app.post("/api/v2/expenses/<int:expense_id>/pay")
    def api_expenses_pay(expense_id: int):
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            expense = connection.execute("SELECT * FROM expenses WHERE id=? AND user_id=?", (expense_id, user["id"])).fetchone()
            invoice = connection.execute(
                "SELECT * FROM auto_posto_invoices WHERE expense_id=? AND user_id=?", (expense_id, user["id"])
            ).fetchone()
            if not expense or expense["paid_at"]:
                return jsonify({"error": "Despesa indisponÃƒÂ­vel para pagamento."}), 409
            installment_amount = round(expense["amount_cents"] / expense["installment_count"])
            balance = connection.execute(
                "SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents ELSE -amount_cents END),0) FROM transactions WHERE user_id=?",
                (user["id"],),
            ).fetchone()[0]
            if balance < installment_amount:
                return jsonify({"error": "Saldo insuficiente para pagar esta parcela."}), 409
            paid = expense["installments_paid"] + 1
            completed = paid >= expense["installment_count"]
            paid_at = datetime.now().isoformat(timespec="seconds") if completed else None
            connection.execute(
                "UPDATE expenses SET installments_paid=?,paid_at=? WHERE id=? AND user_id=?",
                (paid, paid_at, expense_id, user["id"]),
            )
            connection.execute(
                """INSERT INTO transactions(user_id,category_id,description,amount_cents,type,occurred_on,notes,source,expense_id)
                   VALUES(?,?,?,?, 'expense', ?,?,'expense_payment',?)""",
                (user["id"], expense["category_id"], f"Pagamento: {expense['description']}", installment_amount,
                 date.today().isoformat(), f"Parcela {paid}/{expense['installment_count']}", expense_id),
            )
            if invoice and completed:
                connection.execute(
                    "UPDATE auto_posto_invoices SET paid_at=? WHERE id=? AND user_id=?",
                    (paid_at, invoice["id"], user["id"]),
                )
        return jsonify({
            "paid_installments": paid,
            "completed": completed,
            "invoice_pdf_url": url_for("api_auto_posto_invoice_pdf", invoice_id=invoice["id"])
            if invoice and completed else None,
        })

    @app.post("/api/v2/expenses/<int:expense_id>/restore")
    def api_expenses_restore(expense_id: int):
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            expense = connection.execute("SELECT * FROM expenses WHERE id=? AND user_id=?", (expense_id, user["id"])).fetchone()
            invoice = connection.execute(
                "SELECT id FROM auto_posto_invoices WHERE expense_id=? AND user_id=?", (expense_id, user["id"])
            ).fetchone()
            if not expense or expense["installments_paid"] < 1:
                return jsonify({"error": "Esta despesa ainda nÃƒÂ£o possui parcela paga."}), 409
            restored = expense["installments_paid"]
            installment_amount = round(expense["amount_cents"] / expense["installment_count"])
            connection.execute(
                "UPDATE expenses SET installments_paid=?,paid_at=NULL WHERE id=? AND user_id=?",
                (restored - 1, expense_id, user["id"]),
            )
            connection.execute(
                """INSERT INTO transactions(user_id,category_id,description,amount_cents,type,occurred_on,notes,source,expense_id)
                   VALUES(?,?,?,?, 'income', ?,?,'expense_restore',?)""",
                (user["id"], expense["category_id"], f"Estorno: {expense['description']}", installment_amount,
                 date.today().isoformat(), f"RestauraÃƒÂ§ÃƒÂ£o da parcela {restored}", expense_id),
            )
            if invoice:
                connection.execute(
                    "UPDATE auto_posto_invoices SET paid_at=NULL WHERE id=? AND user_id=?",
                    (invoice["id"], user["id"]),
                )
        return jsonify({"paid_installments": restored - 1})

    @app.delete("/api/v2/expenses/<int:expense_id>")
    def api_expenses_delete(expense_id: int):
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            expense = connection.execute(
                """SELECT e.recurrence_key,i.id auto_posto_invoice_id
                   FROM expenses e LEFT JOIN auto_posto_invoices i ON i.expense_id=e.id
                   WHERE e.id=? AND e.user_id=?""",
                (expense_id, user["id"]),
            ).fetchone()
            if not expense:
                return jsonify({"error": "Despesa nÃƒÂ£o encontrada."}), 404
            if expense["auto_posto_invoice_id"]:
                return jsonify({"error": "A fatura do Auto Posto não pode ser excluída."}), 409
            if expense["recurrence_key"]:
                connection.execute("DELETE FROM expenses WHERE recurrence_key=? AND user_id=?", (expense["recurrence_key"], user["id"]))
            else:
                connection.execute("DELETE FROM expenses WHERE id=? AND user_id=?", (expense_id, user["id"]))
        return "", 204

    @app.get("/api/v2/auto-posto")
    def api_auto_posto():
        user_id = None
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            user_id = user["id"]
        close_due_auto_posto_invoices(date.today(), user_id)
        with db() as connection:
            snapshot = auto_posto_snapshot(connection, user_id)
            rows = connection.execute(
                """SELECT a.id,a.expense_type,a.fuel_type,a.description,a.amount_cents,a.occurred_on,
                          a.odometer_km,a.notes,a.created_at,a.invoice_id,i.reference_month,i.paid_at invoice_paid_at
                   FROM auto_posto_expenses a LEFT JOIN auto_posto_invoices i ON i.id=a.invoice_id
                   WHERE a.user_id=? ORDER BY a.occurred_on DESC,a.id DESC""",
                (user_id,),
            ).fetchall()
        return jsonify({**snapshot, "expenses": [dict(row) for row in rows]})

    @app.put("/api/v2/auto-posto/limit")
    def api_auto_posto_limit():
        payload = request.get_json(silent=True) or {}
        try:
            limit_cents = int(payload.get("limit_cents", -1))
        except (TypeError, ValueError):
            limit_cents = -1
        if limit_cents < 0:
            return jsonify({"error": "Informe um limite válido."}), 400
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            current_snapshot = auto_posto_snapshot(connection, user["id"])
            try:
                invoice_due_day = int(payload.get("invoice_due_day", current_snapshot["invoice_due_day"]))
            except (TypeError, ValueError):
                invoice_due_day = 0
            if not 1 <= invoice_due_day <= 28:
                return jsonify({"error": "Informe um dia de vencimento entre 1 e 28."}), 400
            spent_cents = current_snapshot["spent_cents"]
            if limit_cents < spent_cents:
                return jsonify({"error": "O limite não pode ser menor que o valor já utilizado."}), 409
            connection.execute(
                """INSERT INTO auto_posto_accounts(user_id,limit_cents,invoice_due_day,updated_at)
                   VALUES(?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(user_id) DO UPDATE SET limit_cents=excluded.limit_cents,
                     invoice_due_day=excluded.invoice_due_day,updated_at=CURRENT_TIMESTAMP""",
                (user["id"], limit_cents, invoice_due_day),
            )
            snapshot = auto_posto_snapshot(connection, user["id"])
        return jsonify(snapshot)

    @app.post("/api/v2/auto-posto/expenses")
    def api_auto_posto_expense_create():
        payload = request.get_json(silent=True) or {}
        expense_type = str(payload.get("expense_type", ""))
        fuel_type = str(payload.get("fuel_type", "")) or None
        occurred_on = str(payload.get("occurred_on", date.today().isoformat()))
        amount_cents = api_amount(payload)
        try:
            occurred_date = datetime.strptime(occurred_on, "%Y-%m-%d").date()
            odometer_km = int(payload["odometer_km"]) if payload.get("odometer_km") not in {None, ""} else None
        except (TypeError, ValueError):
            return jsonify({"error": "Informe uma data e quilometragem válidas."}), 400
        if expense_type not in AUTO_POSTO_TYPES or not amount_cents or (odometer_km is not None and odometer_km < 0):
            return jsonify({"error": "Preencha o tipo e o valor da despesa."}), 400
        if (expense_type == "fuel" and fuel_type not in AUTO_POSTO_FUELS) or (expense_type != "fuel" and fuel_type):
            return jsonify({"error": "Selecione Gasolina ou Etanol para o abastecimento."}), 400
        if occurred_date < date.today().replace(day=1):
            return jsonify({"error": "A fatura desse período já foi fechada; use uma data do mês atual."}), 409
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            connection.execute("BEGIN IMMEDIATE")
            snapshot = auto_posto_snapshot(connection, user["id"])
            if amount_cents > snapshot["available_cents"]:
                missing = amount_cents - snapshot["available_cents"]
                return jsonify({"error": f"Limite insuficiente. Faltam {format_money_cents(missing)}."}), 409
            cursor = connection.execute(
                """INSERT INTO auto_posto_expenses(
                     user_id,expense_type,fuel_type,description,amount_cents,occurred_on,odometer_km,notes
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (user["id"], expense_type, fuel_type, " ".join(str(payload.get("description", "")).split()),
                 amount_cents, occurred_on, odometer_km, str(payload.get("notes", "")).strip()),
            )
            snapshot = auto_posto_snapshot(connection, user["id"])
        return jsonify({"id": cursor.lastrowid, **snapshot}), 201

    @app.delete("/api/v2/auto-posto/expenses/<int:expense_id>")
    def api_auto_posto_expense_delete(expense_id: int):
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            item = connection.execute(
                "SELECT id FROM auto_posto_expenses WHERE id=? AND user_id=?", (expense_id, user["id"])
            ).fetchone()
            if not item:
                return jsonify({"error": "Despesa automotiva não encontrada."}), 404
        return jsonify({"error": "Lançamentos do Auto Posto não podem ser excluídos; o limite retorna no pagamento da fatura."}), 409

    @app.get("/api/v2/auto-posto/invoices/<int:invoice_id>/pdf")
    def api_auto_posto_invoice_pdf(invoice_id: int):
        with db() as connection:
            user, failure = api_user(connection)
            if failure:
                return failure
            user_id = user["id"]
        return auto_posto_invoice_pdf_response(invoice_id, user_id)

    @app.post("/api/v2/notifications/dispatch")
    def dispatch_daily_notifications():
        expected = app.config.get("NOTIFICATION_TASK_TOKEN")
        received = request.headers.get("X-Notification-Token", "")
        authorization = request.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            received = authorization[7:].strip()
        if not expected or not received or not secrets.compare_digest(received, expected):
            return jsonify({"error": "Credencial da tarefa inválida."}), 401
        return jsonify(send_due_notifications(force=request.args.get("force") == "1"))

    @app.post("/notifications/subscribe")
    def subscribe_notifications():
        user_id = active_user_id()
        payload = request.get_json(silent=True) or {}
        subscription = payload.get("subscription") or payload
        keys = subscription.get("keys") or {}
        endpoint = str(subscription.get("endpoint", "")).strip()
        p256dh, auth = str(keys.get("p256dh", "")).strip(), str(keys.get("auth", "")).strip()
        timezone_name = str(payload.get("timezone", "America/Sao_Paulo"))
        try:
            ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            timezone_name = "America/Sao_Paulo"
        if not endpoint or not p256dh or not auth or (not app.config.get("TESTING") and not endpoint.startswith("https://")):
            return jsonify({"error": "Assinatura de notificação inválida."}), 400
        with db() as connection:
            connection.execute(
                """INSERT INTO push_subscriptions(user_id,endpoint,p256dh,auth,updated_at)
                   VALUES(?,?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id,p256dh=excluded.p256dh,
                     auth=excluded.auth,updated_at=CURRENT_TIMESTAMP""",
                (user_id, endpoint, p256dh, auth),
            )
            connection.execute(
                """INSERT INTO notification_preferences(user_id,enabled,timezone,updated_at)
                   VALUES(?,1,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(user_id) DO UPDATE SET enabled=1,timezone=excluded.timezone,updated_at=CURRENT_TIMESTAMP""",
                (user_id, timezone_name),
            )
        return jsonify({"enabled": True})

    @app.post("/notifications/unsubscribe")
    def unsubscribe_notifications():
        user_id = active_user_id()
        payload = request.get_json(silent=True) or {}
        endpoint = str(payload.get("endpoint", "")).strip()
        with db() as connection:
            if endpoint:
                connection.execute("DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?", (endpoint, user_id))
            else:
                connection.execute("DELETE FROM push_subscriptions WHERE user_id=?", (user_id,))
            remaining = connection.execute(
                "SELECT COUNT(*) FROM push_subscriptions WHERE user_id=?", (user_id,)
            ).fetchone()[0]
            if not remaining:
                connection.execute(
                    "UPDATE notification_preferences SET enabled=0,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                    (user_id,),
                )
        return jsonify({"enabled": bool(remaining)})

    @app.post("/notifications/preferences")
    def update_notification_preferences():
        user_id = active_user_id()
        daily_time = request.form.get("daily_time", "09:00")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", daily_time):
            flash("Informe um horário válido para a notificação.", "error")
            return redirect(url_for("expenses"))
        with db() as connection:
            connection.execute(
                """INSERT INTO notification_preferences(user_id,daily_time,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(user_id) DO UPDATE SET daily_time=excluded.daily_time,updated_at=CURRENT_TIMESTAMP""",
                (user_id, daily_time),
            )
        flash("Horário da notificação atualizado.", "success")
        return redirect(url_for("expenses"))

    @app.context_processor
    def inject_security():
        return {"csrf_token": csrf_token, "logged_in": "user_id" in session, "current_username": session.get("username"), "current_full_name": session.get("full_name", session.get("username"))}

    @app.route("/register", methods=["GET", "POST"])
    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if request.method == "POST":
            full_name = " ".join(request.form.get("full_name", "").split())
            document = re.sub(r"[^0-9A-Za-z]", "", request.form.get("document", "")).upper()
            birth_date = request.form.get("birth_date", "")
            email = request.form.get("email", "").strip().lower()
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            confirmation = request.form.get("password_confirmation", "")
            try:
                born = datetime.strptime(birth_date, "%Y-%m-%d").date()
                valid_birth_date = born < date.today()
            except ValueError:
                valid_birth_date = False
            if len(full_name) < 5:
                flash("Informe seu nome completo.", "error")
            elif len(document) < 7 or len(document) > 14:
                flash("Informe um RG ou CPF vÃ¡lido.", "error")
            elif not valid_birth_date:
                flash("Informe uma data de nascimento vÃ¡lida.", "error")
            elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                flash("Informe um endereÃ§o de e-mail vÃ¡lido.", "error")
            elif len(username) < 3:
                flash("O usuÃ¡rio deve ter pelo menos 3 caracteres.", "error")
            elif len(password) < 8:
                flash("A senha deve ter pelo menos 8 caracteres.", "error")
            elif password != confirmation:
                flash("As senhas nÃ£o coincidem.", "error")
            else:
                try:
                    with db() as connection:
                        cursor = connection.execute("""INSERT INTO users(full_name,document,birth_date,email,username,password_hash)
                                                       VALUES(?,?,?,?,?,?)""", (full_name, document, birth_date, email, username, generate_password_hash(password)))
                        connection.executemany("INSERT INTO categories(user_id,name,color) VALUES(?,?,?)", [
                            (cursor.lastrowid, "Moradia", "#8b5cf6"), (cursor.lastrowid, "AlimentaÃ§Ã£o", "#22c55e"),
                            (cursor.lastrowid, "Transporte", "#38bdf8"), (cursor.lastrowid, "SalÃ¡rio", "#f59e0b")])
                    session.clear()
                    session["user_id"], session["username"], session["full_name"] = cursor.lastrowid, username, full_name
                    session.permanent = False
                    flash("Conta criada com sucesso. Seus dados financeiros sÃ£o privados.", "success")
                    return redirect(url_for("dashboard"))
                except sqlite3.IntegrityError:
                    flash("Este e-mail ou nome de usuÃ¡rio jÃ¡ estÃ¡ em uso.", "error")
        return render_template("setup.html")

    @app.route("/", methods=["GET", "POST"])
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if "user_id" in session:
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            with db() as connection:
                user = connection.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
                if user and check_password_hash(user["password_hash"], password):
                    connection.execute("UPDATE users SET last_login_at=? WHERE id=?", (datetime.now().isoformat(timespec="seconds"), user["id"]))
                    session.clear()
                    session["user_id"], session["username"], session["full_name"] = user["id"], user["username"], user["full_name"] or user["username"]
                    session.permanent = request.form.get("remember") == "1"
                    destination = request.args.get("next", "")
                    return redirect(destination if destination.startswith("/") and not destination.startswith("//") else url_for("dashboard"))
            flash("UsuÃ¡rio ou senha invÃ¡lidos.", "error")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        flash("SessÃ£o encerrada com seguranÃ§a.", "success")
        return redirect(url_for("login"))

    @app.template_filter("money")
    def money(value: int | None) -> str:
        return format_money_cents(value)

    @app.context_processor
    def inject_year():
        return {"current_year": date.today().year}

    @app.get("/dashboard")
    def dashboard():
        user_id = active_user_id()
        ensure_recurring_expenses(user_id)
        month = request.args.get("month", date.today().strftime("%Y-%m"))
        try:
            datetime.strptime(month, "%Y-%m")
        except ValueError:
            month = date.today().strftime("%Y-%m")
        today = date.today()
        due_soon_limit = today + timedelta(days=7)
        with db() as connection:
            totals = connection.execute(
                """SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents END),0) income,
                          COALESCE(SUM(CASE WHEN type='expense' THEN amount_cents END),0) expense
                   FROM transactions WHERE substr(occurred_on,1,7)=? AND user_id=?""", (month, user_id)
            ).fetchone()
            recent = connection.execute(
                """SELECT t.*, c.name category_name, c.color FROM transactions t
                   LEFT JOIN categories c ON c.id=t.category_id
                   WHERE substr(t.occurred_on,1,7)=? AND t.user_id=? ORDER BY t.occurred_on DESC, t.id DESC LIMIT 8""", (month, user_id)
            ).fetchall()
            breakdown = connection.execute(
                """SELECT COALESCE(c.name,'Sem categoria') name, COALESCE(c.color,'#64748b') color,
                          SUM(t.amount_cents) total
                   FROM transactions t LEFT JOIN categories c ON c.id=t.category_id
                   WHERE t.type='expense' AND substr(t.occurred_on,1,7)=? AND t.user_id=?
                   GROUP BY c.id ORDER BY total DESC""", (month, user_id)
            ).fetchall()
            wallet = connection.execute(
                "SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents ELSE -amount_cents END),0) balance FROM transactions WHERE user_id=?",
                (user_id,)
            ).fetchone()["balance"]
            expense_overview = connection.execute(
                """SELECT
                     COUNT(CASE WHEN paid_at IS NULL THEN 1 END) open_count,
                     COALESCE(SUM(CASE WHEN paid_at IS NULL THEN amount_cents ELSE 0 END),0) open_total,
                     COUNT(CASE WHEN paid_at IS NULL AND due_on < ? THEN 1 END) overdue_count,
                     COALESCE(SUM(CASE WHEN paid_at IS NULL AND due_on < ? THEN amount_cents ELSE 0 END),0) overdue_total,
                     COUNT(CASE WHEN paid_at IS NULL AND due_on BETWEEN ? AND ? THEN 1 END) due_soon_count
                   FROM expenses WHERE user_id=?""", (today.isoformat(), today.isoformat(), today.isoformat(), due_soon_limit.isoformat(), user_id)
            ).fetchone()
            urgent_expenses = connection.execute(
                """SELECT e.*, c.name category_name, c.color FROM expenses e
                   LEFT JOIN categories c ON c.id=e.category_id
                   WHERE e.paid_at IS NULL AND e.due_on <= ? AND e.user_id=?
                   ORDER BY CASE WHEN e.due_on < ? THEN 0 ELSE 1 END, e.due_on, e.id LIMIT 6""",
                (due_soon_limit.isoformat(), user_id, today.isoformat()),
            ).fetchall()
        return render_template("dashboard.html", month=month, totals=totals, recent=recent, breakdown=breakdown, wallet=wallet, expense_overview=expense_overview, urgent_expenses=urgent_expenses, today=today.isoformat())

    @app.get("/auto-posto")
    def auto_posto():
        user_id = active_user_id()
        close_due_auto_posto_invoices(date.today(), user_id)
        with db() as connection:
            snapshot = auto_posto_snapshot(connection, user_id)
            rows = connection.execute(
                """SELECT a.*,i.reference_month,i.paid_at invoice_paid_at
                   FROM auto_posto_expenses a LEFT JOIN auto_posto_invoices i ON i.id=a.invoice_id
                   WHERE a.user_id=? ORDER BY a.occurred_on DESC,a.id DESC""", (user_id,)
            ).fetchall()
            invoices = connection.execute(
                """SELECT i.*,e.paid_at expense_paid_at
                   FROM auto_posto_invoices i JOIN expenses e ON e.id=i.expense_id
                   WHERE i.user_id=? ORDER BY i.reference_month DESC""", (user_id,)
            ).fetchall()
        return render_template(
            "auto_posto.html",
            expenses=rows,
            invoices=invoices,
            summary=snapshot,
            today=date.today().isoformat(),
        )

    @app.get("/auto-posto/invoices/<int:invoice_id>/pdf")
    def download_auto_posto_invoice(invoice_id: int):
        return auto_posto_invoice_pdf_response(invoice_id, active_user_id())

    @app.post("/auto-posto/limit")
    def update_auto_posto_limit():
        user_id = active_user_id()
        try:
            limit_cents = parse_amount_cents(request.form.get("limit", ""))
            invoice_due_day = int(request.form.get("invoice_due_day", "10"))
            if not 1 <= invoice_due_day <= 28:
                raise ValueError("O vencimento deve ficar entre os dias 1 e 28.")
        except (InvalidOperation, ValueError):
            flash("Informe um limite válido e um dia de vencimento entre 1 e 28.", "error")
            return redirect(url_for("auto_posto"))
        with db() as connection:
            spent_cents = auto_posto_snapshot(connection, user_id)["spent_cents"]
            if limit_cents < spent_cents:
                flash(f"O limite não pode ficar abaixo dos {format_money_cents(spent_cents)} já utilizados.", "error")
                return redirect(url_for("auto_posto"))
            connection.execute(
                """INSERT INTO auto_posto_accounts(user_id,limit_cents,invoice_due_day,updated_at)
                   VALUES(?,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(user_id) DO UPDATE SET limit_cents=excluded.limit_cents,
                     invoice_due_day=excluded.invoice_due_day,updated_at=CURRENT_TIMESTAMP""",
                (user_id, limit_cents, invoice_due_day),
            )
        flash("Limite do Auto Posto atualizado.", "success")
        return redirect(url_for("auto_posto"))

    @app.post("/auto-posto/expenses")
    def create_auto_posto_expense():
        user_id = active_user_id()
        expense_type = request.form.get("expense_type", "")
        fuel_type = request.form.get("fuel_type") or None
        try:
            amount_cents = parse_amount_cents(request.form.get("amount", ""))
            occurred_date = datetime.strptime(request.form.get("occurred_on", ""), "%Y-%m-%d").date()
            occurred_on = occurred_date.isoformat()
            odometer_raw = request.form.get("odometer_km", "").strip()
            odometer_km = int(odometer_raw) if odometer_raw else None
            if amount_cents <= 0 or expense_type not in AUTO_POSTO_TYPES or (odometer_km is not None and odometer_km < 0):
                raise ValueError("Confira o tipo, o valor e a quilometragem.")
            if (expense_type == "fuel" and fuel_type not in AUTO_POSTO_FUELS) or (expense_type != "fuel" and fuel_type):
                raise ValueError("Selecione Gasolina ou Etanol para o abastecimento.")
            if occurred_date < date.today().replace(day=1):
                raise ValueError("A fatura desse período já foi fechada; use uma data do mês atual.")
        except (InvalidOperation, ValueError) as exc:
            flash(str(exc) or "Confira o tipo, o valor, a data e a quilometragem.", "error")
            return redirect(url_for("auto_posto"))

        with db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            snapshot = auto_posto_snapshot(connection, user_id)
            if amount_cents > snapshot["available_cents"]:
                missing = amount_cents - snapshot["available_cents"]
                flash(f"Limite insuficiente. Faltam {format_money_cents(missing)} para este lançamento.", "error")
                return redirect(url_for("auto_posto"))
            connection.execute(
                """INSERT INTO auto_posto_expenses(
                     user_id,expense_type,fuel_type,description,amount_cents,occurred_on,odometer_km,notes
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (user_id, expense_type, fuel_type, " ".join(request.form.get("description", "").split()),
                 amount_cents, occurred_on, odometer_km, request.form.get("notes", "").strip()),
            )
        flash("Despesa automotiva registrada e descontada do limite.", "success")
        return redirect(url_for("auto_posto"))

    @app.post("/auto-posto/expenses/<int:expense_id>/delete")
    def delete_auto_posto_expense(expense_id: int):
        user_id = active_user_id()
        with db() as connection:
            item = connection.execute(
                "SELECT id FROM auto_posto_expenses WHERE id=? AND user_id=?", (expense_id, user_id)
            ).fetchone()
        flash(
            "Lançamentos do Auto Posto não podem ser excluídos; o limite retorna apenas no pagamento da fatura."
            if item else "Despesa automotiva não encontrada.",
            "error",
        )
        return redirect(url_for("auto_posto"))

    @app.route("/transactions", methods=["GET", "POST"])
    def transactions():
        user_id = active_user_id()
        if request.method == "POST":
            try:
                kind = request.form["type"]
                if kind not in {"income", "expense"}:
                    raise ValueError("Tipo invÃ¡lido")
                amount = Decimal(request.form["amount"].replace(",", "."))
                if amount <= 0:
                    raise ValueError("O valor deve ser positivo")
                amount_cents = int(amount * 100)
                description = request.form["description"].strip()
                if not description:
                    raise ValueError("Informe uma descriÃ§Ã£o")
                occurred_on = datetime.strptime(request.form["occurred_on"], "%Y-%m-%d").date().isoformat()
                category_id = request.form.get("category_id") or None
                with db() as connection:
                    if category_id and not connection.execute("SELECT 1 FROM categories WHERE id=? AND user_id=?", (category_id, user_id)).fetchone():
                        category_id = None
                    connection.execute(
                        "INSERT INTO transactions(user_id, description, amount_cents, type, category_id, occurred_on, notes, source) VALUES(?,?,?,?,?,?,?, 'manual')",
                        (user_id, description, amount_cents, kind, category_id, occurred_on, request.form.get("notes", "").strip()),
                    )
                flash("TransaÃ§Ã£o salva com sucesso.", "success")
                return redirect(url_for("transactions"))
            except (ValueError, InvalidOperation, KeyError) as exc:
                flash(str(exc) or "Confira os dados informados.", "error")

        kind_filter, period = request.args.get("type", "all"), request.args.get("period", "month")
        reference = date.today()
        conditions, params = ["t.user_id=?"], [user_id]
        if kind_filter in {"income", "expense"}:
            conditions.append("t.type=?"); params.append(kind_filter)
        if period == "day":
            conditions.append("t.occurred_on=?"); params.append(reference.isoformat())
        elif period == "week":
            start = reference - timedelta(days=reference.weekday())
            conditions.append("t.occurred_on BETWEEN ? AND ?"); params.extend([start.isoformat(), (start + timedelta(days=6)).isoformat()])
        elif period == "month":
            conditions.append("substr(t.occurred_on,1,7)=?"); params.append(reference.strftime("%Y-%m"))
        sql_filter = "WHERE " + " AND ".join(conditions) if conditions else ""
        with db() as connection:
            rows = connection.execute(
                f"""SELECT t.*, c.name category_name, c.color FROM transactions t
                    LEFT JOIN categories c ON c.id=t.category_id {sql_filter}
                    ORDER BY t.occurred_on DESC, t.id DESC""", tuple(params)
            ).fetchall()
            categories = connection.execute("SELECT * FROM categories WHERE user_id=? ORDER BY name", (user_id,)).fetchall()
        return render_template("transactions.html", transactions=rows, categories=categories, today=date.today().isoformat(), kind_filter=kind_filter, period=period)

    @app.route("/expenses", methods=["GET", "POST"])
    def expenses():
        user_id = active_user_id()
        close_due_auto_posto_invoices(date.today(), user_id)
        if request.method == "POST":
            try:
                installment_amount = Decimal(request.form["amount"].replace(",", "."))
                installments = int(request.form.get("installment_count", 1))
                description = request.form["description"].strip()
                due_on = datetime.strptime(request.form["due_on"], "%Y-%m-%d").date().isoformat()
                recurring_monthly = request.form.get("recurring_monthly") == "1"
                if recurring_monthly:
                    installments = 1
                if not description or installment_amount <= 0 or not 1 <= installments <= 360:
                    raise ValueError("Confira a descriÃ§Ã£o, o valor e as parcelas.")
                total_cents = int(installment_amount * 100) * installments
                with db() as connection:
                    category_id = request.form.get("category_id") or None
                    if category_id and not connection.execute("SELECT 1 FROM categories WHERE id=? AND user_id=?", (category_id, user_id)).fetchone():
                        category_id = None
                    connection.execute("""INSERT INTO expenses(
                                          user_id,description,amount_cents,category_id,due_on,installment_count,notes,
                                          recurring_monthly,recurrence_key,recurrence_day)
                                          VALUES(?,?,?,?,?,?,?,?,?,?)""", (
                                          user_id, description, total_cents, category_id,
                                          due_on, installments, request.form.get("notes", "").strip(),
                                          int(recurring_monthly), secrets.token_urlsafe(16) if recurring_monthly else None,
                                          int(due_on[-2:]) if recurring_monthly else None))
                flash("Despesa cadastrada sem alterar o saldo.", "success")
                return redirect(url_for("expenses"))
            except (ValueError, InvalidOperation, KeyError) as exc:
                flash(str(exc) or "Confira os dados.", "error")
        ensure_recurring_expenses(user_id)
        status_filter = request.args.get("status", "all")
        with db() as connection:
            rows = connection.execute(
                """SELECT e.*,c.name category_name,c.color,i.id auto_posto_invoice_id,i.reference_month
                   FROM expenses e
                   LEFT JOIN categories c ON c.id=e.category_id
                   LEFT JOIN auto_posto_invoices i ON i.expense_id=e.id
                   WHERE e.user_id=? ORDER BY e.due_on,e.id DESC""",
                (user_id,)
            ).fetchall()
            categories = connection.execute("SELECT * FROM categories WHERE user_id=? ORDER BY name", (user_id,)).fetchall()
        today = date.today().isoformat()
        items, counts = [], {"paid": 0, "pending": 0, "overdue": 0}
        for row in rows:
            item = dict(row)
            item["display_status"] = "paid" if item["paid_at"] else ("overdue" if item["due_on"] < today else "pending")
            counts[item["display_status"]] += 1
            if status_filter == "all" or item["display_status"] == status_filter:
                items.append(item)
        return render_template(
            "expenses.html",
            expenses=items,
            status_filter=status_filter,
            counts=counts,
            categories=categories,
            today=today,
            notification=notification_state(user_id),
            vapid_public_key=app.config.get("VAPID_PUBLIC_KEY", ""),
        )

    @app.post("/expenses/<int:transaction_id>/pay")
    def pay_expense(transaction_id: int):
        user_id = active_user_id()
        with db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            expense = connection.execute("SELECT * FROM expenses WHERE id=? AND user_id=?", (transaction_id, user_id)).fetchone()
            invoice = connection.execute(
                "SELECT * FROM auto_posto_invoices WHERE expense_id=? AND user_id=?", (transaction_id, user_id)
            ).fetchone()
            balance = connection.execute("SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents ELSE -amount_cents END),0) FROM transactions WHERE user_id=?", (user_id,)).fetchone()[0]
            if not expense or expense["paid_at"]:
                flash("Essa despesa nÃ£o estÃ¡ disponÃ­vel para pagamento.", "error")
                return redirect(url_for("expenses"))
            installment_amount = round(expense["amount_cents"] / expense["installment_count"])
            if balance < installment_amount:
                flash(f"Saldo insuficiente. Faltam {money(installment_amount - balance)}.", "error")
                return redirect(url_for("expenses"))
            now = datetime.now()
            next_installment = expense["installments_paid"] + 1
            paid_at = now.isoformat(timespec="seconds") if next_installment >= expense["installment_count"] else None
            connection.execute("UPDATE expenses SET paid_at=?, installments_paid=? WHERE id=? AND user_id=?", (paid_at, next_installment, transaction_id, user_id))
            connection.execute("""INSERT INTO transactions(user_id,description,amount_cents,type,category_id,occurred_on,notes,source,expense_id)
                                  VALUES(?,?,?,'expense',?,?,?,'expense_payment',?)""", (user_id, f"Pagamento: {expense['description']} (parcela {next_installment}/{expense['installment_count']})", installment_amount, expense["category_id"], now.date().isoformat(), "Pagamento de parcela", transaction_id))
            if invoice and paid_at:
                connection.execute(
                    "UPDATE auto_posto_invoices SET paid_at=? WHERE id=? AND user_id=?",
                    (paid_at, invoice["id"], user_id),
                )
        if invoice and paid_at:
            return auto_posto_invoice_pdf_response(invoice["id"], user_id)
        flash("Parcela paga com sucesso.", "success")
        return redirect(url_for("expenses"))

    @app.post("/expenses/<int:transaction_id>/restore")
    def restore_expense(transaction_id: int):
        user_id = active_user_id()
        with db() as connection:
            expense = connection.execute("SELECT * FROM expenses WHERE id=? AND user_id=?", (transaction_id, user_id)).fetchone()
            invoice = connection.execute(
                "SELECT id FROM auto_posto_invoices WHERE expense_id=? AND user_id=?", (transaction_id, user_id)
            ).fetchone()
            if not expense or expense["installments_paid"] <= 0:
                flash("A despesa ainda nÃ£o foi paga.", "error")
                return redirect(url_for("expenses"))
            now = datetime.now()
            restored_installment = expense["installments_paid"]
            installment_amount = round(expense["amount_cents"] / expense["installment_count"])
            connection.execute("UPDATE expenses SET paid_at=NULL, installments_paid=? WHERE id=? AND user_id=?", (restored_installment - 1, transaction_id, user_id))
            connection.execute("""INSERT INTO transactions(user_id,description,amount_cents,type,category_id,occurred_on,notes,source,expense_id)
                                  VALUES(?,?,?,'income',?,?,?,'expense_restore',?)""", (user_id, f"Estorno: {expense['description']} (parcela {restored_installment}/{expense['installment_count']})", installment_amount, expense["category_id"], now.date().isoformat(), "RestauraÃ§Ã£o de parcela", transaction_id))
            if invoice:
                connection.execute(
                    "UPDATE auto_posto_invoices SET paid_at=NULL WHERE id=? AND user_id=?",
                    (invoice["id"], user_id),
                )
        flash("Parcela restaurada com sucesso.", "success")
        return redirect(url_for("expenses"))

    @app.post("/expenses/<int:transaction_id>/delete")
    def delete_expense(transaction_id: int):
        user_id = active_user_id()
        with db() as connection:
            expense = connection.execute(
                """SELECT e.recurrence_key,i.id auto_posto_invoice_id
                   FROM expenses e LEFT JOIN auto_posto_invoices i ON i.expense_id=e.id
                   WHERE e.id=? AND e.user_id=?""",
                (transaction_id, user_id),
            ).fetchone()
            if expense and expense["auto_posto_invoice_id"]:
                flash("A fatura do Auto Posto não pode ser excluída; pague ou estorne o pagamento.", "error")
                return redirect(url_for("expenses"))
            if expense and expense["recurrence_key"]:
                connection.execute("DELETE FROM expenses WHERE recurrence_key=? AND user_id=?", (expense["recurrence_key"], user_id))
                flash("Despesa e repetiÃ§Ã£o mensal excluÃ­das.", "success")
            else:
                connection.execute("DELETE FROM expenses WHERE id=? AND user_id=?", (transaction_id, user_id))
                flash("Despesa excluÃ­da.", "success")
        return redirect(url_for("expenses"))

    @app.post("/transactions/<int:transaction_id>/delete")
    def delete_transaction(transaction_id: int):
        user_id = active_user_id()
        with db() as connection:
            connection.execute("DELETE FROM transactions WHERE id=? AND user_id=?", (transaction_id, user_id))
        flash("TransaÃ§Ã£o excluÃ­da.", "success")
        return redirect(url_for("transactions"))

    @app.route("/categories", methods=["GET", "POST"])
    def categories():
        user_id = active_user_id()
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            color = request.form.get("color", "#8b5cf6")
            if not name:
                flash("Informe o nome da categoria.", "error")
            else:
                try:
                    with db() as connection:
                        connection.execute("INSERT INTO categories(user_id,name,color) VALUES(?,?,?)", (user_id, name, color))
                    flash("Categoria criada.", "success")
                    return redirect(url_for("categories"))
                except sqlite3.IntegrityError:
                    flash("Essa categoria jÃ¡ existe.", "error")
        with db() as connection:
            rows = connection.execute(
                """SELECT c.*, COUNT(DISTINCT t.id) transaction_count,
                          COUNT(DISTINCT e.id) expense_count
                   FROM categories c
                   LEFT JOIN transactions t ON t.category_id=c.id AND t.user_id=c.user_id
                   LEFT JOIN expenses e ON e.category_id=c.id AND e.user_id=c.user_id
                   WHERE c.user_id=? GROUP BY c.id ORDER BY c.name""",
                (user_id,)
            ).fetchall()
        return render_template("categories.html", categories=rows)

    @app.post("/categories/<int:category_id>/edit")
    def edit_category(category_id: int):
        user_id = active_user_id()
        name = request.form.get("name", "").strip()
        color = request.form.get("color", "#8b5cf6").lower()
        if not name or not re.fullmatch(r"#[0-9a-f]{6}", color):
            flash("Informe um nome e uma cor vÃ¡lidos.", "error")
            return redirect(url_for("categories"))
        try:
            with db() as connection:
                updated = connection.execute(
                    "UPDATE categories SET name=?, color=? WHERE id=? AND user_id=?", (name, color, category_id, user_id)
                )
            flash("Categoria atualizada." if updated.rowcount else "Categoria nÃ£o encontrada.", "success" if updated.rowcount else "error")
        except sqlite3.IntegrityError:
            flash("JÃ¡ existe uma categoria com esse nome.", "error")
        return redirect(url_for("categories"))

    @app.post("/categories/<int:category_id>/delete")
    def delete_category(category_id: int):
        user_id = active_user_id()
        with db() as connection:
            deleted = connection.execute("DELETE FROM categories WHERE id=? AND user_id=?", (category_id, user_id))
        if deleted.rowcount:
            flash("Categoria excluÃ­da. Os registros vinculados foram mantidos como sem categoria.", "success")
        else:
            flash("Categoria nÃ£o encontrada.", "error")
        return redirect(url_for("categories"))

    @app.get("/api/summary")
    def api_summary():
        user_id = active_user_id()
        month = request.args.get("month", date.today().strftime("%Y-%m"))
        with db() as connection:
            row = connection.execute(
                """SELECT COALESCE(SUM(CASE WHEN type='income' THEN amount_cents END),0) income,
                          COALESCE(SUM(CASE WHEN type='expense' THEN amount_cents END),0) expense
                   FROM transactions WHERE substr(occurred_on,1,7)=? AND user_id=?""", (month, user_id)
            ).fetchone()
        return jsonify({"month": month, "income_cents": row["income"], "expense_cents": row["expense"], "balance_cents": row["income"] - row["expense"]})

    @app.get("/export")
    def export_data():
        user_id = active_user_id()
        with db() as connection:
            payload = {
                "exported_at": datetime.now().isoformat(timespec="seconds"),
                "categories": [dict(r) for r in connection.execute("SELECT * FROM categories WHERE user_id=?", (user_id,))],
                "transactions": [dict(r) for r in connection.execute("SELECT * FROM transactions WHERE user_id=?", (user_id,))],
                "expenses": [dict(r) for r in connection.execute("SELECT * FROM expenses WHERE user_id=?", (user_id,))],
                "auto_posto_account": [dict(r) for r in connection.execute("SELECT * FROM auto_posto_accounts WHERE user_id=?", (user_id,))],
                "auto_posto_expenses": [dict(r) for r in connection.execute("SELECT * FROM auto_posto_expenses WHERE user_id=?", (user_id,))],
                "auto_posto_invoices": [dict(r) for r in connection.execute("SELECT * FROM auto_posto_invoices WHERE user_id=?", (user_id,))],
                "notification_preferences": [dict(r) for r in connection.execute("SELECT * FROM notification_preferences WHERE user_id=?", (user_id,))],
            }
        response = app.response_class(json.dumps(payload, ensure_ascii=False, indent=2), mimetype="application/json")
        response.headers["Content-Disposition"] = "attachment; filename=financas-backup.json"
        return response

    if app.config.get("ENABLE_NOTIFICATION_SCHEDULER") and app.config.get("VAPID_PRIVATE_KEY"):
        scheduler_key = str(Path(app.config["DATABASE"]).resolve())
        if scheduler_key not in _NOTIFICATION_SCHEDULERS_STARTED:
            _NOTIFICATION_SCHEDULERS_STARTED.add(scheduler_key)

            def notification_scheduler() -> None:
                while True:
                    try:
                        send_due_notifications()
                    except Exception:
                        app.logger.exception("Falha ao processar notificações diárias")
                    time.sleep(app.config["NOTIFICATION_POLL_SECONDS"])

            threading.Thread(
                target=notification_scheduler,
                name="nexo-daily-notifications",
                daemon=True,
            ).start()

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
