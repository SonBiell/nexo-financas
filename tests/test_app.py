import tempfile
import unittest
import sqlite3
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from app import create_app


class FinanceAppTest(unittest.TestCase):
    def setUp(self):
        self.db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db_file.close()
        self.app = create_app({"TESTING": True, "DATABASE": self.db_file.name, "SECRET_KEY": "test"})
        self.client = self.app.test_client()

    def test_dashboard_loads(self):
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Visão geral".encode(), response.data)
        self.assertIn(b"dashboard-recent", response.data)
        self.assertIn(b"expenses-desktop.css", response.data)

    def test_frontend_routes_and_theme_assets_load_without_server_errors(self):
        for path in ("/dashboard", "/transactions", "/expenses", "/auto-posto", "/categories", "/login", "/register", "/health"):
            with self.subTest(path=path):
                response = self.client.get(path)
                try:
                    self.assertLess(response.status_code, 500)
                finally:
                    response.close()
        theme = self.client.get("/static/theme-refresh.css")
        icon = self.client.get("/static/icons/nexo.svg")
        try:
            self.assertEqual(theme.status_code, 200)
            self.assertIn(b"#14b8a6", theme.data)
            self.assertEqual(icon.status_code, 200)
            self.assertIn(b"<svg", icon.data)
        finally:
            theme.close()
            icon.close()

    def test_dashboard_highlights_overdue_expenses(self):
        self.client.post("/expenses", data={
            "description": "Conta vencida", "amount": "99,90", "due_on": "2020-01-01",
            "installment_count": "1", "category_id": "", "notes": "",
        })
        response = self.client.get("/dashboard")
        self.assertIn("Visão das despesas".encode(), response.data)
        self.assertIn(b"Conta vencida", response.data)
        self.assertIn("Atrasada".encode(), response.data)

    def test_create_transaction_and_summary(self):
        response = self.client.post("/transactions", data={
            "type": "income", "description": "Freelance", "amount": "1500,50",
            "occurred_on": "2026-08-05", "category_id": "", "notes": "",
        }, follow_redirects=True)
        self.assertIn("TransaÃ§Ã£o salva".encode(), response.data)
        summary = self.client.get("/api/summary?month=2026-08").get_json()
        self.assertEqual(summary["income_cents"], 150050)
        self.assertEqual(summary["balance_cents"], 150050)

    def test_create_category(self):
        response = self.client.post("/categories", data={"name": "SaÃºde", "color": "#ef4444"}, follow_redirects=True)
        self.assertIn("SaÃºde".encode(), response.data)

    def test_edit_and_delete_category_preserves_linked_records(self):
        self.client.post("/categories", data={"name": "Lazer", "color": "#8b5cf6"})
        connection = sqlite3.connect(self.db_file.name)
        category_id = connection.execute("SELECT id FROM categories WHERE name='Lazer'").fetchone()[0]
        connection.close()
        self.client.post("/transactions", data={
            "type": "income", "description": "Reembolso", "amount": "50,00",
            "occurred_on": "2026-08-05", "category_id": str(category_id), "notes": "",
        })
        edited = self.client.post(f"/categories/{category_id}/edit", data={"name": "DiversÃ£o", "color": "#22c55e"}, follow_redirects=True)
        self.assertIn("DiversÃ£o".encode(), edited.data)
        deleted = self.client.post(f"/categories/{category_id}/delete", follow_redirects=True)
        self.assertNotIn("DiversÃ£o".encode(), deleted.data)
        self.assertIn(b"Reembolso", self.client.get("/transactions?period=all").data)

    def test_pwa_manifest_is_available(self):
        response = self.client.get("/static/manifest.webmanifest")
        try:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Nexo", response.data)
        finally:
            response.close()

    def test_expense_payment_restore_and_delete(self):
        self.client.post("/expenses", data={
            "description": "Notebook", "amount": "120,00", "due_on": "2099-08-10",
            "installment_count": "12", "category_id": "", "notes": "",
        })
        page = self.client.get("/expenses")
        self.assertIn(b"12 x R$ 120,00", page.data)
        self.assertIn(b"R$ 1.440,00 total", page.data)
        self.assertIn("Pendente".encode(), page.data)
        self.assertIn(b'data-label="Vencimento"', page.data)
        insufficient = self.client.post("/expenses/1/pay", follow_redirects=True)
        self.assertIn("Saldo insuficiente".encode(), insufficient.data)
        self.client.post("/transactions", data={
            "type": "income", "description": "DepÃ³sito", "amount": "2000,00",
            "occurred_on": date.today().isoformat(), "category_id": "", "notes": "",
        })
        self.client.post("/expenses/1/pay")
        paid_once = self.client.get("/expenses").data
        self.assertIn(b"1 / 12", paid_once)
        self.assertIn("Pendente".encode(), paid_once)
        summary = self.client.get(f"/api/summary?month={date.today():%Y-%m}").get_json()
        self.assertEqual(summary["balance_cents"], 188000)
        self.client.post("/expenses/1/restore")
        restored = self.client.get("/expenses").data
        self.assertIn(b"0 / 12", restored)
        self.assertIn("Pendente".encode(), restored)
        summary = self.client.get(f"/api/summary?month={date.today():%Y-%m}").get_json()
        self.assertEqual(summary["balance_cents"], 200000)
        self.client.post("/expenses/1/delete")
        self.assertNotIn(b"Notebook", self.client.get("/expenses").data)
        summary = self.client.get(f"/api/summary?month={date.today():%Y-%m}").get_json()
        self.assertEqual(summary["balance_cents"], 200000)

    def test_monthly_recurring_expense_creates_next_occurrence(self):
        self.client.post("/expenses", data={
            "description": "Internet", "amount": "120,00", "due_on": date.today().isoformat(),
            "installment_count": "6", "category_id": "", "notes": "Mensal",
            "recurring_monthly": "1",
        })
        self.client.get("/expenses")
        connection = sqlite3.connect(self.db_file.name)
        rows = connection.execute(
            "SELECT id, amount_cents, installment_count, recurrence_key FROM expenses WHERE description='Internet' ORDER BY due_on"
        ).fetchall()
        connection.close()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row[1] == 12000 and row[2] == 1 and row[3] for row in rows))
        self.client.post(f"/expenses/{rows[0][0]}/delete")
        connection = sqlite3.connect(self.db_file.name)
        remaining = connection.execute("SELECT COUNT(*) FROM expenses WHERE description='Internet'").fetchone()[0]
        connection.close()
        self.assertEqual(remaining, 0)

    def test_auto_posto_closes_invoice_and_restores_limit_only_after_payment(self):
        updated = self.client.post(
            "/auto-posto/limit",
            data={"limit": "1.000,00", "invoice_due_day": "10"},
            follow_redirects=True,
        )
        self.assertIn("Limite do Auto Posto atualizado".encode(), updated.data)
        created = self.client.post("/auto-posto/expenses", data={
            "expense_type": "fuel", "fuel_type": "gasoline", "amount": "250,00",
            "occurred_on": date.today().isoformat(), "odometer_km": "45200",
            "description": "Posto da avenida", "notes": "Tanque cheio",
        }, follow_redirects=True)
        self.assertIn("R$ 750,00".encode(), created.data)
        self.assertIn("Gasolina".encode(), created.data)
        blocked = self.client.post("/auto-posto/expenses", data={
            "expense_type": "maintenance", "fuel_type": "", "amount": "800,00",
            "occurred_on": date.today().isoformat(), "odometer_km": "", "description": "Pneus", "notes": "",
        }, follow_redirects=True)
        self.assertIn("Limite insuficiente".encode(), blocked.data)
        lowered = self.client.post(
            "/auto-posto/limit",
            data={"limit": "200,00", "invoice_due_day": "10"},
            follow_redirects=True,
        )
        self.assertIn("não pode ficar abaixo".encode(), lowered.data)

        connection = sqlite3.connect(self.db_file.name)
        expense_id = connection.execute("SELECT id FROM auto_posto_expenses").fetchone()[0]
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM auto_posto_expenses").fetchone()[0], 1)
        previous_month = date.today().replace(day=1) - timedelta(days=1)
        connection.execute(
            "UPDATE auto_posto_expenses SET occurred_on=? WHERE id=?",
            (previous_month.isoformat(), expense_id),
        )
        connection.commit()
        connection.close()
        deleted = self.client.post(f"/auto-posto/expenses/{expense_id}/delete", follow_redirects=True)
        self.assertIn("não podem ser excluídos".encode(), deleted.data)
        self.assertIn("R$ 750,00".encode(), deleted.data)

        expenses_page = self.client.get("/expenses")
        self.assertIn("Fatura Auto Posto".encode(), expenses_page.data)
        connection = sqlite3.connect(self.db_file.name)
        invoice = connection.execute(
            "SELECT id,expense_id,total_cents,paid_at FROM auto_posto_invoices"
        ).fetchone()
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice[2], 25000)
        connection.close()

        self.client.post("/transactions", data={
            "type": "income", "description": "Saldo para a fatura", "amount": "1000,00",
            "occurred_on": date.today().isoformat(), "category_id": "", "notes": "",
        })
        paid = self.client.post(f"/expenses/{invoice[1]}/pay")
        self.assertEqual(paid.status_code, 200)
        self.assertEqual(paid.mimetype, "application/pdf")
        self.assertTrue(paid.data.startswith(b"%PDF"))
        self.assertIn(f"fatura-auto-posto-{previous_month:%Y-%m}.pdf", paid.headers["Content-Disposition"])
        self.assertIn("R$ 1.000,00".encode(), self.client.get("/auto-posto").data)
        downloaded = self.client.get(f"/auto-posto/invoices/{invoice[0]}/pdf")
        self.assertEqual(downloaded.status_code, 200)
        self.assertTrue(downloaded.data.startswith(b"%PDF"))
        api_login = self.client.post("/api/v2/auth/login", json={
            "identity": "test", "password": "test-password",
        })
        api_download = self.client.get(
            f"/api/v2/auto-posto/invoices/{invoice[0]}/pdf",
            headers={"Authorization": f"Bearer {api_login.get_json()['token']}"},
        )
        self.assertEqual(api_download.status_code, 200)
        self.assertTrue(api_download.data.startswith(b"%PDF"))

        self.client.post(f"/expenses/{invoice[1]}/restore")
        self.assertIn("R$ 750,00".encode(), self.client.get("/auto-posto").data)
        self.assertEqual(self.client.get(f"/auto-posto/invoices/{invoice[0]}/pdf").status_code, 404)
        summary = self.client.get(f"/api/summary?month={date.today():%Y-%m}").get_json()
        self.assertEqual(summary["balance_cents"], 100000)

    def test_auto_posto_accepts_other_expenses(self):
        self.client.post(
            "/auto-posto/limit",
            data={"limit": "500,00", "invoice_due_day": "10"},
        )
        created = self.client.post("/auto-posto/expenses", data={
            "expense_type": "other", "fuel_type": "", "amount": "75,00",
            "occurred_on": date.today().isoformat(), "odometer_km": "",
            "description": "Lavagem completa", "notes": "",
        }, follow_redirects=True)
        self.assertEqual(created.status_code, 200)
        self.assertIn("Outros".encode(), created.data)
        self.assertIn(b"Lavagem completa", created.data)
        connection = sqlite3.connect(self.db_file.name)
        saved = connection.execute(
            "SELECT expense_type,fuel_type,amount_cents FROM auto_posto_expenses"
        ).fetchone()
        connection.close()
        self.assertEqual(saved, ("other", None, 7500))

    def test_daily_general_expense_notifications_are_idempotent(self):
        for description, due_on, amount in (
            ("Conta vencida", date.today() - timedelta(days=1), "90,00"),
            ("Conta próxima", date.today() + timedelta(days=3), "40,00"),
        ):
            self.client.post("/expenses", data={
                "description": description, "amount": amount, "due_on": due_on.isoformat(),
                "installment_count": "1", "category_id": "", "notes": "",
            })
        subscribed = self.client.post("/notifications/subscribe", json={
            "subscription": {"endpoint": "test://push/device-1", "keys": {"p256dh": "public-key", "auth": "auth-key"}},
            "timezone": "America/Sao_Paulo",
        })
        self.assertEqual(subscribed.status_code, 200)
        self.client.post("/notifications/preferences", data={"daily_time": "00:00"})
        self.app.config.update(NOTIFICATION_TASK_TOKEN="task-secret", VAPID_PRIVATE_KEY="test-private-key")
        with patch("app.webpush") as push:
            first = self.client.post(
                "/api/v2/notifications/dispatch?force=1",
                headers={"Authorization": "Bearer task-secret"},
            )
            second = self.client.post(
                "/api/v2/notifications/dispatch?force=1",
                headers={"Authorization": "Bearer task-secret"},
            )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["sent"], 1)
        self.assertEqual(second.get_json()["sent"], 0)
        push.assert_called_once()
        payload = push.call_args.kwargs["data"]
        self.assertIn("despesa(s) vencida(s)", payload)
        self.assertIn("próximos 7 dias", payload)
        self.assertIn('"url": "/expenses"', payload)
        self.assertNotIn("Auto Posto", payload)

    def test_first_day_closes_auto_posto_invoice_and_notifies_once(self):
        self.client.post(
            "/auto-posto/limit",
            data={"limit": "1.000,00", "invoice_due_day": "10"},
        )
        connection = sqlite3.connect(self.db_file.name)
        user_id = connection.execute("SELECT id FROM users WHERE username='test'").fetchone()[0]
        connection.execute(
            """INSERT INTO auto_posto_expenses(
                 user_id,expense_type,fuel_type,description,amount_cents,occurred_on,odometer_km,notes
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (user_id, "fuel", "gasoline", "Viagem", 32000, "2026-08-20", 50000, ""),
        )
        connection.commit()
        connection.close()
        self.client.post("/notifications/subscribe", json={
            "subscription": {"endpoint": "test://push/device-first", "keys": {"p256dh": "public-key", "auth": "auth-key"}},
            "timezone": "America/Sao_Paulo",
        })
        self.client.post("/notifications/preferences", data={"daily_time": "00:00"})
        self.app.config.update(NOTIFICATION_TASK_TOKEN="task-secret", VAPID_PRIVATE_KEY="test-private-key")
        first_day = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
        with patch("app.datetime") as clock, patch("app.webpush") as push:
            clock.now.return_value = first_day
            first = self.client.post(
                "/api/v2/notifications/dispatch?force=1",
                headers={"Authorization": "Bearer task-secret"},
            )
            second = self.client.post(
                "/api/v2/notifications/dispatch?force=1",
                headers={"Authorization": "Bearer task-secret"},
            )
        self.assertEqual(first.get_json()["closed_invoices"], 1)
        self.assertEqual(first.get_json()["sent"], 1)
        self.assertEqual(second.get_json()["closed_invoices"], 0)
        self.assertEqual(second.get_json()["sent"], 0)
        push.assert_called_once()
        self.assertIn("Fatura Auto Posto 08/2026 fechada", push.call_args.kwargs["data"])
        connection = sqlite3.connect(self.db_file.name)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM auto_posto_invoices").fetchone()[0], 1)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM expenses WHERE description LIKE 'Fatura Auto Posto%'").fetchone()[0], 1)
        connection.close()


class AuthenticationTest(unittest.TestCase):
    def setUp(self):
        self.db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db_file.close()
        self.app = create_app({"TESTING": False, "DATABASE": self.db_file.name, "SECRET_KEY": "auth-test"})
        self.client = self.app.test_client()

    def token(self):
        with self.client.session_transaction() as session:
            return session["csrf_token"]

    def test_setup_login_and_protected_dashboard(self):
        landing = self.client.get("/")
        self.assertEqual(landing.status_code, 200)
        self.assertIn(b"Criar conta", landing.data)
        self.assertIn(b"remember", landing.data)
        self.client.get("/setup")
        response = self.client.post("/setup", data={
            "csrf_token": self.token(), "full_name": "Thiago Silva", "document": "123.456.789-00",
            "birth_date": "1990-05-10", "email": "thiago@example.com", "username": "thiago",
            "password": "segura123", "password_confirmation": "segura123",
        })
        self.assertEqual(response.location, "/dashboard")
        dashboard = self.client.get("/dashboard")
        self.assertIn(b"mobile-logout", dashboard.data)
        connection = sqlite3.connect(self.db_file.name)
        stored = connection.execute("SELECT password_hash FROM users").fetchone()[0]
        connection.close()
        self.assertNotIn("segura123", stored)
        self.client.get("/dashboard")
        self.client.post("/logout", data={"csrf_token": self.token()})
        self.assertEqual(self.client.get("/dashboard").location, "/login?next=/dashboard")
        self.client.get("/login")
        invalid = self.client.post("/login", data={"csrf_token": self.token(), "username": "thiago", "password": "errada"}, follow_redirects=True)
        self.assertIn("invÃ¡lidos".encode(), invalid.data)
        valid = self.client.post("/login", data={"csrf_token": self.token(), "username": "thiago", "password": "segura123"})
        self.assertEqual(valid.location, "/dashboard")

    def test_financial_data_is_private_per_user(self):
        def register(suffix):
            self.client.get("/setup")
            return self.client.post("/setup", data={
                "csrf_token": self.token(), "full_name": f"UsuÃ¡rio Completo {suffix}",
                "document": f"1234567890{suffix}", "birth_date": "1990-05-10",
                "email": f"user{suffix}@example.com", "username": f"user{suffix}",
                "password": "segura123", "password_confirmation": "segura123",
            })

        register("1")
        self.client.get("/transactions")
        self.client.post("/transactions", data={
            "csrf_token": self.token(), "type": "income", "description": "Privado do usuÃ¡rio 1",
            "amount": "500,00", "occurred_on": date.today().isoformat(), "category_id": "", "notes": "",
        })
        self.client.get("/dashboard")
        self.client.post("/logout", data={"csrf_token": self.token()})
        register("2")
        second_view = self.client.get("/transactions?period=all")
        self.assertNotIn("Privado do usuÃ¡rio 1".encode(), second_view.data)
        self.client.get("/transactions")
        self.client.post("/transactions/1/delete", data={"csrf_token": self.token()})
        self.client.get("/dashboard")
        self.client.post("/logout", data={"csrf_token": self.token()})
        self.client.get("/")
        self.client.post("/", data={"csrf_token": self.token(), "username": "user1", "password": "segura123"})
        self.assertIn("Privado do usuÃ¡rio 1".encode(), self.client.get("/transactions?period=all").data)


class NativeApiAuthenticationTest(unittest.TestCase):
    def setUp(self):
        self.db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db_file.close()
        self.app = create_app({"TESTING": True, "DATABASE": self.db_file.name, "SECRET_KEY": "native-test"})
        self.client = self.app.test_client()

    def register(self, suffix):
        return self.client.post("/api/v2/auth/register", json={
            "full_name": f"UsuÃ¡rio Teste {suffix}", "email": f"user{suffix}@example.com",
            "username": f"user{suffix}", "password": "segura123",
        })

    def test_register_login_and_logout(self):
        registered = self.register("a")
        self.assertEqual(registered.status_code, 201)
        token = registered.get_json()["token"]
        me = self.client.get("/api/v2/auth/me", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(me.get_json()["user"]["username"], "usera")
        self.client.post("/api/v2/auth/logout", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(self.client.get("/api/v2/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code, 401)
        login = self.client.post("/api/v2/auth/login", json={"identity": "usera", "password": "segura123"})
        self.assertEqual(login.status_code, 200)

    def test_existing_web_account_can_use_native_api_and_shared_wallet(self):
        login = self.client.post("/api/v2/auth/login", json={
            "identity": "test", "password": "test-password",
        })
        self.assertEqual(login.status_code, 200)
        headers = {"Authorization": f"Bearer {login.get_json()['token']}"}
        created = self.client.post("/api/v2/transactions", headers=headers, json={
            "description": "Carteira compartilhada", "amount_cents": 43210,
            "type": "income", "occurred_on": date.today().isoformat(),
        })
        self.assertEqual(created.status_code, 201)
        dashboard = self.client.get("/api/v2/dashboard", headers=headers).get_json()
        self.assertEqual(dashboard["balance_cents"], 43210)
        self.assertIn(b"Carteira compartilhada", self.client.get("/transactions?period=all").data)

    def test_api_rejects_expense_transaction_without_wallet_balance(self):
        registered = self.register("nosaldo")
        headers = {"Authorization": f"Bearer {registered.get_json()['token']}"}
        response = self.client.post("/api/v2/transactions", headers=headers, json={
            "description": "SaÃ­da sem saldo", "amount_cents": 5000,
            "type": "expense", "occurred_on": date.today().isoformat(),
        })
        self.assertEqual(response.status_code, 409)
        self.assertIn("Saldo insuficiente", response.get_json()["error"])

    def test_each_user_receives_separate_categories(self):
        first, second = self.register("one"), self.register("two")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        connection = sqlite3.connect(self.db_file.name)
        users = connection.execute("SELECT id FROM users WHERE username IN ('userone','usertwo') ORDER BY username").fetchall()
        counts = [connection.execute("SELECT COUNT(*) FROM categories WHERE user_id=?", (user[0],)).fetchone()[0] for user in users]
        connection.close()
        self.assertEqual(counts, [4, 4])

    def test_native_dashboard_is_isolated_by_user(self):
        first, second = self.register("dashone"), self.register("dashtwo")
        first_token = first.get_json()["token"]
        second_token = second.get_json()["token"]
        connection = sqlite3.connect(self.db_file.name)
        first_user = connection.execute("SELECT id FROM users WHERE username='userdashone'").fetchone()
        connection.execute("""INSERT INTO transactions(user_id,description,amount_cents,type,occurred_on)
                              VALUES(?,?,?,?,?)""", (first_user[0], "Saldo privado", 75000, "income", date.today().isoformat()))
        connection.commit()
        connection.close()
        first_dashboard = self.client.get("/api/v2/dashboard", headers={"Authorization": f"Bearer {first_token}"}).get_json()
        second_dashboard = self.client.get("/api/v2/dashboard", headers={"Authorization": f"Bearer {second_token}"}).get_json()
        self.assertEqual(first_dashboard["balance_cents"], 75000)
        self.assertEqual(len(first_dashboard["recent_transactions"]), 1)
        self.assertEqual(second_dashboard["balance_cents"], 0)
        self.assertEqual(second_dashboard["recent_transactions"], [])

    def test_native_crud_uses_shared_financial_tables(self):
        registered = self.register("crud")
        headers = {"Authorization": f"Bearer {registered.get_json()['token']}"}
        category = self.client.post("/api/v2/categories", headers=headers, json={"name": "SaÃºde", "color": "#14B8A6"})
        self.assertEqual(category.status_code, 201)
        income = self.client.post("/api/v2/transactions", headers=headers, json={
            "description": "Entrada inicial", "amount_cents": 100000, "type": "income",
            "occurred_on": date.today().isoformat(), "category_id": category.get_json()["id"],
        })
        self.assertEqual(income.status_code, 201)
        expense = self.client.post("/api/v2/expenses", headers=headers, json={
            "description": "Conta compartilhada", "amount_cents": 25000,
            "due_on": date.today().isoformat(), "installment_count": 2,
            "category_id": category.get_json()["id"],
        })
        self.assertEqual(expense.status_code, 201)
        paid = self.client.post(f"/api/v2/expenses/{expense.get_json()['id']}/pay", headers=headers)
        self.assertEqual(paid.status_code, 200)
        connection = sqlite3.connect(self.db_file.name)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM expenses WHERE description='Conta compartilhada'").fetchone()[0], 1)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM transactions WHERE source='expense_payment'").fetchone()[0], 1)
        connection.close()

    def test_native_auto_posto_api_uses_a_separate_limit(self):
        registered = self.register("autoposto")
        headers = {"Authorization": f"Bearer {registered.get_json()['token']}"}
        limit = self.client.put("/api/v2/auto-posto/limit", headers=headers, json={"limit_cents": 60000})
        self.assertEqual(limit.status_code, 200)
        created = self.client.post("/api/v2/auto-posto/expenses", headers=headers, json={
            "expense_type": "fuel", "fuel_type": "ethanol", "amount_cents": 18000,
            "occurred_on": date.today().isoformat(), "odometer_km": 32100,
        })
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.get_json()["available_cents"], 42000)
        blocked = self.client.post("/api/v2/auto-posto/expenses", headers=headers, json={
            "expense_type": "maintenance", "amount_cents": 50000, "occurred_on": date.today().isoformat(),
        })
        self.assertEqual(blocked.status_code, 409)
        listing = self.client.get("/api/v2/auto-posto", headers=headers).get_json()
        self.assertEqual(listing["spent_cents"], 18000)
        self.assertEqual(len(listing["expenses"]), 1)


if __name__ == "__main__":
    unittest.main()
