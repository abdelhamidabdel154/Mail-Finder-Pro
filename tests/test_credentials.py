import unittest

from mail_finder_server import normalize_credentials


class NormalizeCredentialsTests(unittest.TestCase):
    def test_strips_invisible_whitespace_from_password(self):
        email, password = normalize_credentials(" user@example.com ", "ab\u00a0cd\t ef")
        self.assertEqual(email, "user@example.com")
        self.assertEqual(password, "abcdef")

    def test_removes_spaces_from_app_password(self):
        email, password = normalize_credentials("user@example.com", "1234 5678 9012 3456")
        self.assertEqual(email, "user@example.com")
        self.assertEqual(password, "1234567890123456")


if __name__ == "__main__":
    unittest.main()
