"""Owner approval flow through NotificationFastBot."""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
import urllib.request
from pathlib import Path
from typing import Any

LOG = logging.getLogger(__name__)
DEFAULT_CONFIG = Path('/home/admin/messages-runtime/gmail/notification.json')


class ReplyApprovals:
    def __init__(self, database: Path, config: Path = DEFAULT_CONFIG) -> None:
        self.database = database
        self.config = config
        self.db = sqlite3.connect(database, timeout=30, check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS reply_approvals (
                id TEXT PRIMARY KEY, platform TEXT NOT NULL, conversation TEXT NOT NULL,
                draft TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL,
                bot_message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS reply_approval_modes (
                platform TEXT NOT NULL, conversation TEXT NOT NULL, mode TEXT NOT NULL,
                PRIMARY KEY(platform, conversation)
            );
            CREATE TABLE IF NOT EXISTS reply_approval_settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
        ''')
        self.db.commit()
        self.token = ''
        self.chat_id: int | str = ''

    def _load(self) -> None:
        value = json.loads(self.config.read_text(encoding='utf-8'))
        self.token, self.chat_id = value['token'], value['chat_id']

    def _api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.token:
            self._load()
        req = urllib.request.Request(
            f'https://api.telegram.org/bot{self.token}/{method}',
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(req, timeout=35) as response:
            result = json.load(response)
        if not result.get('ok'):
            raise RuntimeError(f'NotificationFastBot {method} failed')
        return result.get('result', {})

    def mode(self, platform: str, conversation: str) -> str:
        row = self.db.execute(
            'SELECT mode FROM reply_approval_modes WHERE platform=? AND conversation=?',
            (platform, conversation),
        ).fetchone()
        return row[0] if row else 'confirm'

    def set_mode(self, platform: str, conversation: str, mode: str) -> None:
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO reply_approval_modes VALUES (?,?,?)',
                             (platform, conversation, mode))

    def submit(self, platform: str, conversation: str, draft: str) -> str | None:
        if self.mode(platform, conversation) == 'auto':
            return draft
        approval_id = secrets.token_urlsafe(9)
        with self.db:
            self.db.execute('INSERT INTO reply_approvals VALUES (?,?,?,?,?,?,?)',
                             (approval_id, platform, conversation, draft, 'pending', time.time(), None))
        try:
            sent = self._api('sendMessage', {
                'chat_id': self.chat_id,
                'text': f'{platform}: вариант ответа\n\n{draft}',
                'reply_markup': {'inline_keyboard': [[
                    {'text': 'Подтвердить', 'callback_data': f'ap:{approval_id}:yes'},
                    {'text': 'Сам отвечу', 'callback_data': f'ap:{approval_id}:no'},
                ]]},
                'link_preview_options': {'is_disabled': True},
            })
        except Exception:
            with self.db:
                self.db.execute("UPDATE reply_approvals SET status='failed' WHERE id=?", (approval_id,))
            raise
        with self.db:
            self.db.execute('UPDATE reply_approvals SET bot_message_id=? WHERE id=?',
                             (sent['message_id'], approval_id))
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            row = self.db.execute('SELECT status FROM reply_approvals WHERE id=?', (approval_id,)).fetchone()
            if not row or row[0] != 'pending':
                break
            time.sleep(0.25)
        row = self.db.execute('SELECT status FROM reply_approvals WHERE id=?', (approval_id,)).fetchone()
        status = row[0] if row else 'cancelled'
        if status == 'pending':
            with self.db:
                self.db.execute("UPDATE reply_approvals SET status='timeout' WHERE id=? AND status='pending'", (approval_id,))
                status = self.db.execute('SELECT status FROM reply_approvals WHERE id=?', (approval_id,)).fetchone()[0]
            if status == 'timeout':
                self.set_mode(platform, conversation, 'auto')
        try:
            self._api('deleteMessage', {'chat_id': self.chat_id, 'message_id': sent['message_id']})
        except Exception:
            LOG.warning('Could not remove resolved reply preview')
        if status in {'yes', 'timeout'}:
            return draft
        return None

    def poll_once(self) -> None:
        if not self.token:
            self._load()
        offset_row = self.db.execute("SELECT value FROM reply_approval_settings WHERE key='offset'").fetchone()
        offset = int(offset_row[0]) if offset_row else 0
        req = urllib.request.Request(
            f'https://api.telegram.org/bot{self.token}/getUpdates?timeout=20&offset={offset}&allowed_updates=%5B%22callback_query%22%5D'
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            updates = json.load(response).get('result', [])
        for update in updates:
            query = update.get('callback_query', {})
            data = query.get('data', '')
            if data.startswith('ap:'):
                _, approval_id, choice = data.split(':', 2)
                chat_id = str(query.get('message', {}).get('chat', {}).get('id', ''))
                if chat_id == str(self.chat_id):
                    row = self.db.execute('SELECT platform,conversation,status FROM reply_approvals WHERE id=?', (approval_id,)).fetchone()
                    if row and row[2] == 'pending' and choice in {'yes','no'}:
                        with self.db:
                            self.db.execute('UPDATE reply_approvals SET status=? WHERE id=? AND status=\'pending\'', (choice, approval_id))
                        self._api('answerCallbackQuery', {'callback_query_id': query['id']})
                    else:
                        self._api('answerCallbackQuery', {'callback_query_id': query['id'], 'text': 'Этот вариант уже закрыт.'})
            with self.db:
                self.db.execute('INSERT OR REPLACE INTO reply_approval_settings VALUES (?,?)', ('offset', str(update['update_id'] + 1)))

    def run_forever(self) -> None:
        while True:
            try:
                self.poll_once()
            except Exception as exc:
                LOG.warning('NotificationFastBot approval polling failed (%s)', type(exc).__name__)
                time.sleep(5)
