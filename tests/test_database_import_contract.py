import ast
import importlib
import os
import tempfile
import unittest
from pathlib import Path

import database


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class DatabaseImportContractTests(unittest.TestCase):
    def test_init_db_repairs_missing_tenant_tables_without_resetting_data(self):
        with tempfile.TemporaryDirectory() as folder:
            original_path = database.DB_PATH
            database.DB_PATH = Path(folder) / "existing-teacher.sqlite3"
            try:
                database.init_db({"A": 64.0, "B": 64.0})
                database.confirm_session(
                    session_id="existing-session", day="Tuesday", class_date="2026-12-29",
                    sections=["A"], duration_hours=2.0,
                    confirmed_at="2026-12-29T09:00:00+03:00",
                    course="System Analysis and Design", start="09:00", end="11:00",
                )
                with database.connect() as connection:
                    connection.execute("DROP TABLE makeup_group_notifications")
                    connection.execute("DROP TABLE makeup_obligations")
                    connection.execute("DROP TABLE teacher_section_groups")

                # This simulates an older tenant database missing tables added
                # by newer bot versions. Initialization must repair it additively.
                database.init_db({"A": 999.0, "B": 999.0})

                with database.connect() as connection:
                    tables = {
                        row["name"] for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    columns = {
                        row["name"] for row in connection.execute(
                            "PRAGMA table_info(makeup_obligations)"
                        )
                    }
                    notification_fk_tables = {
                        row["table"] for row in connection.execute(
                            "PRAGMA foreign_key_list(makeup_group_notifications)"
                        )
                    }

                self.assertTrue({
                    "teacher_section_groups", "makeup_obligations",
                    "makeup_group_notifications", "confirmations", "balances",
                }.issubset(tables))
                self.assertTrue({
                    "reminder_date", "reminder_attempted_at", "reminder_sent_at",
                    "reminder_error", "planned_duration_minutes",
                }.issubset(columns))
                self.assertIn("makeup_obligations", notification_fk_tables)
                self.assertEqual(database.get_balances(), {"A": 62.0, "B": 64.0})
                self.assertIsNotNone(database.get_confirmation("existing-session", "2026-12-29"))

                database.link_teacher_section_group(
                    424242, "A", -123456789, "Section A Test Group", "2026-12-29T09:00:00+03:00"
                )
                self.assertEqual(database.get_teacher_section_groups(424242), {"A": -123456789})
            finally:
                database.DB_PATH = original_path

    def test_teacher_database_initializes_before_link_queries(self):
        import app

        with tempfile.TemporaryDirectory() as folder:
            profile = {
                "telegram_id": 424242,
                "database_path": Path(folder) / "tenant.sqlite3",
                "initial_balances": {"A": 64.0, "B": 64.0},
            }
            path = profile["database_path"].resolve()
            app._INITIALIZED_TEACHER_DATABASES.discard(path)
            try:
                app.initialize_teacher_database(profile)
                with database.use_database(path):
                    self.assertEqual(database.get_teacher_section_groups(424242), {})
                    with database.connect() as connection:
                        tables = {
                            row["name"] for row in connection.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            )
                        }
                self.assertIn("teacher_section_groups", tables)
                self.assertIn("makeup_obligations", tables)
                self.assertIn("makeup_group_notifications", tables)
            finally:
                app._INITIALIZED_TEACHER_DATABASES.discard(path)

    def test_all_project_database_imports_are_defined(self):
        imported = set()
        for module_name in ("app.py", "makeup.py"):
            source = (PROJECT_ROOT / module_name).read_text(encoding="utf-8")
            tree = ast.parse(source, filename=module_name)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "database":
                    imported.update(alias.name for alias in node.names)

        missing = sorted(
            symbol for symbol in imported
            if not callable(getattr(database, symbol, None))
        )
        self.assertEqual(missing, [], f"database.py is missing imported functions: {missing}")

    def test_database_does_not_import_bot_or_application_modules(self):
        tree = ast.parse((PROJECT_ROOT / "database.py").read_text(encoding="utf-8"))
        dependencies = {
            node.module for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        dependencies.update(
            alias.name.split(".", 1)[0]
            for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names
        )
        self.assertFalse({"app", "bot", "makeup"} & dependencies)

    def test_main_registers_telegram_entry_points(self):
        tree = ast.parse((PROJECT_ROOT / "app.py").read_text(encoding="utf-8"))
        main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
        command_names = {
            node.args[0].value
            for node in ast.walk(main)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "CommandHandler"
            and node.args and isinstance(node.args[0], ast.Constant)
        }
        handler_types = {
            node.func.id for node in ast.walk(main)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertTrue({"start", "cancel", "makeups"}.issubset(command_names))
        self.assertTrue({"MessageHandler", "CallbackQueryHandler"}.issubset(handler_types))

    def test_app_loads_bot_token_from_dotenv(self):
        import app as app_module

        original_token = os.environ.get("BOT_TOKEN")
        os.environ["BOT_TOKEN"] = "123456:test-token"
        try:
            reloaded = importlib.reload(app_module)
            source = (PROJECT_ROOT / "app.py").read_text(encoding="utf-8")
            self.assertNotIn("DEFAULT_BOT_TOKEN", source)
            self.assertEqual(reloaded.os.getenv("BOT_TOKEN"), "123456:test-token")
        finally:
            if original_token is None:
                os.environ.pop("BOT_TOKEN", None)
            else:
                os.environ["BOT_TOKEN"] = original_token
            importlib.reload(app_module)


if __name__ == "__main__":
    unittest.main()
