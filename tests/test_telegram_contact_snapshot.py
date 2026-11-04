import tempfile
import unittest
from pathlib import Path

from messages.store import Store


class TelegramContactSnapshotTest(unittest.TestCase):
    def test_snapshot_is_account_scoped_persistent_and_immutable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.sqlite3'
            first = Store(path, 'first')
            first.initialize()
            self.assertTrue(first.is_existing_telegram_contact(99))
            first.save_telegram_contacts_snapshot([1, 2])
            first.save_telegram_contacts_snapshot([3])
            self.assertTrue(first.is_existing_telegram_contact(1))
            self.assertFalse(first.is_existing_telegram_contact(3))
            second = Store(path, 'second')
            second.initialize()
            self.assertTrue(second.is_existing_telegram_contact(3))
            second.save_telegram_contacts_snapshot([3])
            self.assertFalse(second.is_existing_telegram_contact(1))
            self.assertTrue(second.is_existing_telegram_contact(3))
            reopened = Store(path, 'first')
            self.assertTrue(reopened.is_existing_telegram_contact(2))
            self.assertFalse(reopened.is_existing_telegram_contact(3))

    def test_empty_snapshot_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state.sqlite3', 'account')
            store.initialize()
            store.save_telegram_contacts_snapshot([])
            self.assertTrue(store.telegram_contacts_snapshot_exists())
            self.assertFalse(store.is_existing_telegram_contact(1))
