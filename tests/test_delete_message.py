import unittest

from mail_finder_server import delete_message_from_mailbox


class DeleteMessageTests(unittest.TestCase):
    def test_delete_message_uses_uid_store_and_expunge(self):
        class FakeIMAP:
            def __init__(self):
                self.selected = None
                self.commands = []

            def select(self, mailbox, readonly=True):
                self.selected = (mailbox, readonly)
                return "OK", [b""]

            def uid(self, command, *args):
                self.commands.append((command, args))
                return "OK", [b""]

            def expunge(self):
                self.commands.append(("EXPUNGE", []))
                return "OK", [b""]

        fake_imap = FakeIMAP()
        acc = {"email": "user@example.com", "password": "secret"}
        ok, err = delete_message_from_mailbox(acc, 42, "INBOX", imap_client=fake_imap)

        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(fake_imap.selected, ("INBOX", False))
        self.assertEqual(fake_imap.commands[0], ("STORE", ("42", "+FLAGS", "(\\Deleted)")))
        self.assertEqual(fake_imap.commands[1], ("EXPUNGE", []))


if __name__ == "__main__":
    unittest.main()
