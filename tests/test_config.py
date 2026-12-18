import unittest
from urllib.parse import unquote, urlsplit

from app.config import Settings


class ConfigTests(unittest.TestCase):
    def test_password_with_special_chars(self):
        # символы @ / # % не должны ломать хост в DATABASE_URL
        password = "p@ss/word#1%2?&=+ space"
        settings = Settings(
            POSTGRES_USER="repoman",
            POSTGRES_PASSWORD=password,
            POSTGRES_HOST="127.0.0.1",
            POSTGRES_PORT=5432,
            POSTGRES_DB="repo_manager",
            _env_file=None,
        )
        parts = urlsplit(settings.DATABASE_URL)
        self.assertEqual(parts.scheme, "postgresql+asyncpg")
        self.assertEqual(parts.hostname, "127.0.0.1")
        self.assertEqual(parts.port, 5432)
        self.assertEqual(parts.username, "repoman")
        self.assertEqual(unquote(parts.password), password)
        self.assertEqual(parts.path, "/repo_manager")

    def test_simple_password_unchanged(self):
        settings = Settings(POSTGRES_PASSWORD="docker-test-pass-123", _env_file=None)
        self.assertIn("@127.0.0.1:5432/repo_manager", settings.DATABASE_URL)
        self.assertIn(":docker-test-pass-123@", settings.DATABASE_URL)


if __name__ == "__main__":
    unittest.main()
