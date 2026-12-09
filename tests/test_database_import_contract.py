import ast
import importlib
import os
import unittest
from pathlib import Path

import database


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class DatabaseImportContractTests(unittest.TestCase):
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
