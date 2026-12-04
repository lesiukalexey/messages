import asyncio
import base64
import tempfile
import unittest
from email import message_from_bytes
from pathlib import Path
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from messages.gmail import ACCOUNT, Gmail, MailState, ReplyNotifier, automatic_mail, body_text, create_reply, outgoing_id, process, notify_replies, run
from messages.calendar import GoogleCalendar
from messages.reply_api import ReplyAPI


def mail(message_id='incoming', *, sender='Recruiter <person@example.com>', text='Hello, are you interested in this role?', labels=None, extra=None):
    headers = [
        {'name': 'From', 'value': sender},
        {'name': 'Message-ID', 'value': '<original@example.com>'},
        {'name': 'Subject', 'value': 'Backend role'},
    ] + (extra or [])
    return {'id': message_id, 'threadId': 'thread', 'internalDate': '1793724000000',
            'labelIds': labels or ['INBOX'], 'payload': {'mimeType': 'text/plain', 'headers': headers,
            'body': {'data': base64.urlsafe_b64encode(text.encode()).decode()}}}


class GmailWorkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = MailState(Path(self.tmp.name) / 'state.sqlite3')
        self.addCleanup(self.state.db.close)
        self.state.add({'id': 'incoming', 'threadId': 'thread'})
        self.mail = mail()
        self.gmail = SimpleNamespace(thread=Mock(return_value=[self.mail]), send=Mock(), sent=Mock(return_value=False),
                                     reply_text=Mock(return_value='Thank you!'))
        store = SimpleNamespace(close=Mock())
        self.api = SimpleNamespace(
            settings=SimpleNamespace(reply_api_persona_id='alexey-lesiuk', job_apply_telegram_accounts={}),
            _new_store=Mock(return_value=store), _model_for_profile=Mock(return_value=('test', 'medium', 'default')),
            handle=AsyncMock(return_value=(200, {'outcome': 'reply', 'reply_text': 'Thank you!'})))

    def run_process(self, classification='recruiter'):
        with patch('messages.gmail.classify', AsyncMock(return_value=classification)):
            asyncio.run(process(self.gmail, self.state, self.api, 'incoming', 'thread', 'pending'))

    def status(self):
        return self.state.db.execute('SELECT status FROM messages WHERE id=?', ('incoming',)).fetchone()[0]

    def test_bootstrap_only_requests_twenty_and_captures_cursor_first(self):
        gmail = object.__new__(Gmail)
        gmail.service = Mock()
        users = gmail.service.users.return_value
        users.getProfile.return_value.execute.return_value = {'historyId': '100'}
        users.messages.return_value.list.return_value.execute.return_value = {
            'messages': [{'id': str(n), 'threadId': 't'} for n in range(20)],
            'nextPageToken': 'older'}
        items, cursor = gmail.scan()
        self.assertEqual(len(items), 20)
        self.assertEqual(cursor, '100')
        users.messages.return_value.list.assert_called_once_with(
            userId='me', labelIds=['INBOX'], maxResults=20)
        users.history.assert_not_called()
        self.assertLess(str(users.mock_calls).index('getProfile'), str(users.mock_calls).index('messages'))

    def test_incremental_scan_reads_all_pages_without_listing_old_mail(self):
        gmail = object.__new__(Gmail)
        gmail.service = Mock()
        users = gmail.service.users.return_value
        users.history.return_value.list.return_value.execute.side_effect = [
            {'history': [{'messagesAdded': [{'message': {'id': 'new1', 'threadId': 't'}}]}],
             'nextPageToken': 'next', 'historyId': '200'},
            {'history': [{'messagesAdded': [{'message': {'id': 'new2', 'threadId': 't'}}]}],
             'historyId': '201'}]
        items, cursor = gmail.scan('100')
        self.assertEqual([i['id'] for i in items], ['new1', 'new2'])
        self.assertEqual(cursor, '201')
        self.assertEqual(users.history.return_value.list.call_count, 2)
        users.messages.assert_not_called()

    def test_cursor_and_pending_items_survive_restart_without_duplicates(self):
        self.assertIsNone(self.state.cursor())
        self.state.save_scan([{'id': 'new', 'threadId': 't'}], '100')
        reopened = MailState(Path(self.tmp.name) / 'state.sqlite3')
        try:
            self.assertEqual(reopened.cursor(), '100')
            reopened.save_scan([{'id': 'new', 'threadId': 't'}], '200')
            self.assertEqual(sum(row[0] == 'new' for row in reopened.rows()), 1)
            self.assertEqual(reopened.cursor(), '200')
        finally:
            reopened.db.close()

    def test_once_scans_and_exits_without_polling_sleep(self):
        gmail = SimpleNamespace(scan=Mock(return_value=([], '100')))
        with patch.dict('os.environ', {'GMAIL_RUNTIME_DIR': self.tmp.name}), \
             patch('messages.gmail.load_environment'), \
             patch('messages.gmail.Settings.from_environment'), \
             patch('messages.gmail.Gmail', return_value=gmail), \
             patch('messages.gmail.ReplyAPI'), \
             patch('messages.gmail.ReplyNotifier'), \
             patch('messages.gmail.notify_replies', new_callable=AsyncMock), \
             patch('messages.gmail.process', new_callable=AsyncMock), \
             patch('messages.gmail.asyncio.sleep', new_callable=AsyncMock) as sleep:
            asyncio.run(run(once=True))
        gmail.scan.assert_called_once_with(None)
        sleep.assert_not_awaited()
        self.assertEqual(self.state.cursor(), '100')

    def test_expired_history_never_falls_back_to_old_inbox(self):
        gmail = object.__new__(Gmail)
        gmail.service = Mock()
        gmail.service.users.return_value.history.return_value.list.return_value.execute.side_effect = RuntimeError('expired')
        self.state.save_scan([], '100')
        with self.assertRaises(RuntimeError):
            gmail.scan(self.state.cursor())
        self.assertEqual(self.state.cursor(), '100')
        gmail.service.users.return_value.messages.assert_not_called()

    def test_recruiter_gets_threaded_response_and_durable_state(self):
        self.run_process()
        self.assertEqual(self.status(), 'sent')
        payload = self.gmail.send.call_args.args[0]
        sent = message_from_bytes(base64.urlsafe_b64decode(payload['raw']))
        self.assertEqual(payload['threadId'], 'thread')
        self.assertEqual(sent['To'], 'person@example.com')
        self.assertEqual(sent['In-Reply-To'], '<original@example.com>')
        self.assertEqual(sent['Message-ID'], outgoing_id('incoming'))
        self.assertEqual(sent['Subject'], 'Backend role')
        self.assertEqual(self.api.handle.await_args.kwargs['platform'], 'gmail')

    def test_non_recruiter_and_uncertain_never_send(self):
        for classification in ('other', 'uncertain'):
            with self.subTest(classification=classification):
                self.state.set('incoming', 'pending')
                self.run_process(classification)
                self.assertEqual(self.status(), 'skipped')
        self.gmail.send.assert_not_called()
        self.api.handle.assert_not_awaited()

    def test_successful_reply_notifies_once_with_metadata(self):
        notifier = SimpleNamespace(send=Mock())
        self.run_process()
        asyncio.run(notify_replies(self.gmail, self.state, notifier))
        asyncio.run(notify_replies(self.gmail, self.state, notifier))
        notifier.send.assert_called_once()
        text = notifier.send.call_args.args[0]
        self.assertIn('person@example.com', text)
        self.assertIn('Backend role', text)
        self.assertIn('Ответ:\nThank you!', text)
        self.assertNotIn('are you interested', text)

    def test_delayed_sent_visibility_keeps_notification_pending(self):
        self.run_process()
        notifier = SimpleNamespace(send=Mock())
        self.gmail.reply_text.side_effect = LookupError()
        asyncio.run(notify_replies(self.gmail, self.state, notifier))
        notifier.send.assert_not_called()
        self.assertEqual(self.state.notification_rows(), [('incoming', 'thread')])

    def test_long_notification_preserves_full_unicode_text(self):
        notifier = object.__new__(ReplyNotifier)
        notifier._send_chunk = Mock()
        text = 'Ответ:\n' + ('Длинный ответ 😀\n' * 900)
        notifier.send(text)
        parts = [call.args[0] for call in notifier._send_chunk.call_args_list]
        self.assertGreater(len(parts), 1)
        self.assertEqual(''.join(parts), text)
        self.assertTrue(all(len(p.encode('utf-16-le')) // 2 <= 3500 for p in parts))

    def test_reply_text_fetches_exact_sent_message_without_truncation(self):
        gmail = object.__new__(Gmail)
        gmail.service = Mock()
        messages = gmail.service.users.return_value.messages.return_value
        messages.list.return_value.execute.return_value = {'messages': [{'id': 'our-sent'}]}
        messages.get.return_value.execute.return_value = mail('our-sent', text='A' * 9000)
        self.assertEqual(gmail.reply_text('incoming'), 'A' * 9000)
        messages.list.assert_called_once_with(userId='me', labelIds=['SENT'],
            q='rfc822msgid:' + outgoing_id('incoming')[1:-1], maxResults=1)
        messages.get.assert_called_once_with(userId='me', id='our-sent', format='full')

    def test_reply_text_falls_back_to_unambiguous_thread_reply(self):
        gmail = object.__new__(Gmail)
        gmail.service = Mock()
        gmail.service.users.return_value.messages.return_value.list.return_value.execute.return_value = {}
        sent = mail('our-sent', sender=ACCOUNT, text='Actual delivered reply', labels=['SENT'],
                    extra=[{'name': 'In-Reply-To', 'value': '<original@example.com>'}])
        gmail.thread = Mock(return_value=[self.mail, sent])
        self.assertEqual(gmail.reply_text('incoming', 'thread'), 'Actual delivered reply')
        gmail.thread.return_value = [self.mail, sent, dict(sent, id='manual-reply')]
        with self.assertRaises(LookupError):
            gmail.reply_text('incoming', 'thread')

    def test_failed_mail_send_does_not_queue_notification(self):
        self.gmail.send.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.run_process()
        self.assertEqual(self.state.notification_rows(), [])

    def test_notification_failure_never_resends_email_or_notice(self):
        notifier = SimpleNamespace(send=Mock(side_effect=TimeoutError()))
        self.run_process()
        asyncio.run(notify_replies(self.gmail, self.state, notifier))
        asyncio.run(notify_replies(self.gmail, self.state, notifier))
        self.gmail.send.assert_called_once()
        notifier.send.assert_called_once()
        self.assertEqual(self.status(), 'sent')

    def test_notification_queue_survives_restart(self):
        self.run_process()
        reopened = MailState(Path(self.tmp.name) / 'state.sqlite3')
        try:
            self.assertEqual(reopened.notification_rows(), [('incoming', 'thread')])
            notifier = SimpleNamespace(send=Mock())
            asyncio.run(notify_replies(self.gmail, reopened, notifier))
            notifier.send.assert_called_once()
        finally:
            reopened.db.close()

    def test_owner_reply_during_generation_prevents_send(self):
        self.gmail.thread.side_effect = [[self.mail], [self.mail, mail('sent', sender=ACCOUNT, labels=['SENT'])]]
        self.run_process()
        self.assertEqual(self.status(), 'skipped')
        self.gmail.send.assert_not_called()

    def test_archived_message_is_skipped_before_generation(self):
        self.mail['labelIds'] = ['UNREAD']
        self.run_process()
        self.assertEqual(self.status(), 'skipped')
        self.api.handle.assert_not_awaited()
        self.gmail.send.assert_not_called()

    def test_archive_during_generation_prevents_send(self):
        archived = dict(self.mail, labelIds=['UNREAD'])
        self.gmail.thread.side_effect = [[self.mail], [archived]]
        self.run_process()
        self.assertEqual(self.status(), 'skipped')
        self.api.handle.assert_awaited_once()
        self.gmail.send.assert_not_called()

    def test_timeout_never_resends_until_sent_reconciled(self):
        self.gmail.send.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.run_process()
        self.assertEqual(self.status(), 'sending')
        asyncio.run(process(self.gmail, self.state, self.api, 'incoming', 'thread', 'sending'))
        self.assertEqual(self.gmail.send.call_count, 1)
        self.assertEqual(self.status(), 'sending')
        self.gmail.sent.return_value = True
        asyncio.run(process(self.gmail, self.state, self.api, 'incoming', 'thread', 'sending'))
        self.assertEqual(self.status(), 'sent')
        self.assertEqual(self.gmail.send.call_count, 1)

    def test_automated_mail_skipped_without_classification(self):
        self.gmail.thread.return_value = [mail(extra=[{'name':'Auto-Submitted', 'value':'auto-generated'}])]
        with patch('messages.gmail.classify', AsyncMock()) as classification:
            asyncio.run(process(self.gmail, self.state, self.api, 'incoming', 'thread', 'pending'))
        classification.assert_not_awaited()
        self.assertEqual(self.status(), 'skipped')

    def test_djinni_reply_domain_skipped_without_classification(self):
        for sender in ('alerts@reply.djinni.com', 'alerts@reply.djinni.co'):
            with self.subTest(sender=sender):
                self.state.set('incoming', 'pending')
                self.gmail.thread.return_value = [mail(sender=sender)]
                with patch('messages.gmail.classify', AsyncMock()) as classification:
                    asyncio.run(process(self.gmail, self.state, self.api, 'incoming', 'thread', 'pending'))
                classification.assert_not_awaited()
                self.assertEqual(self.status(), 'skipped')
                self.gmail.send.assert_not_called()


    def test_gmail_meeting_inside_two_hours_is_never_checked_or_booked(self):
        api = object.__new__(ReplyAPI)
        api.settings = SimpleNamespace(timezone='Europe/Kyiv')
        received = datetime.now(UTC)
        start = (received + timedelta(minutes=90)).isoformat()
        api.responder = SimpleNamespace(
            plan=AsyncMock(return_value={'reply': 'Yes', 'should_reply': True,
                  'calendar_action': 'create', 'confirmed_agreement': True,
                  'assistant_accepts_meeting': True, 'duration_minutes': 30, 'start': start}),
            compose_with_calendar_result=AsyncMock(return_value='That time does not work.'))
        calendar = GoogleCalendar(Path('/unused'), 'Europe/Kyiv')
        calendar.check = Mock()
        calendar.create_external = Mock()
        api.calendar = calendar
        answers = SimpleNamespace(for_recruiter_message=lambda _: [
            {'question': 'Complete candidate profile context', 'answer': '{}'}])
        event = {'incoming_message': 'Can we meet?', 'model': 'test', 'history': [],
                 'recent_replies': [], 'vacancy_context': '', 'effort': 'medium',
                 'profile_id': ACCOUNT, 'thread_id': 'thread', 'message_id': 'incoming',
                 'recruiter_name': 'Recruiter', 'received_at': received}
        # Avoid requiring an OAuth file while exercising the real calendar decision.
        with patch.object(GoogleCalendar, 'configured', new_callable=lambda: property(lambda self: True)):
            response = asyncio.run(api._prepare_reply(event, answers, SimpleNamespace(), platform='gmail'))
        self.assertEqual(response['calendar_status'], 'unavailable')
        calendar.check.assert_not_called()
        calendar.create_external.assert_not_called()
        self.assertEqual(api.responder.plan.await_args.kwargs['now'], received)

    def test_missing_calendar_action_cannot_confirm_unresolved_meeting(self):
        api = object.__new__(ReplyAPI)
        api.settings = SimpleNamespace(timezone='Europe/Kyiv')
        api.responder = SimpleNamespace(
            plan=AsyncMock(return_value={'reply': 'Yes, right now.', 'should_reply': True,
                  'meeting_in_progress': True, 'assistant_accepts_meeting': True,
                  'calendar_action': 'none', 'start': None}),
            compose_with_calendar_result=AsyncMock(return_value='What time works for you?'))
        answers = SimpleNamespace(for_recruiter_message=lambda _: [
            {'question': 'Complete candidate profile context', 'answer': '{}'}])
        event = {'incoming_message': 'Can we talk now?', 'model': 'test', 'history': [],
                 'recent_replies': [], 'vacancy_context': '', 'effort': 'medium',
                 'profile_id': ACCOUNT, 'thread_id': 'thread', 'message_id': 'incoming',
                 'recruiter_name': 'Recruiter', 'received_at': datetime.now(UTC)}
        response = asyncio.run(api._prepare_reply(event, answers, SimpleNamespace(), platform='gmail'))
        self.assertEqual(response['calendar_status'], 'time_unresolved')
        self.assertNotEqual(response['reply_text'], 'Yes, right now.')
        self.assertIn('TIME_UNRESOLVED', api.responder.compose_with_calendar_result.await_args.kwargs['calendar_result'])

    def test_recruiter_message_uses_real_reply_pipeline_and_persistent_decision(self):
        directory = Path(self.tmp.name)
        profile = directory / 'external-form-fields.yaml'
        profile.write_text('persona_id: alexey-lesiuk\nvalues: {}\n', encoding='utf-8')
        settings = SimpleNamespace(
            reply_api_token='', reply_api_persona_id='alexey-lesiuk',
            database_path=directory / 'assistant.sqlite3', google_token_file=directory / 'calendar.json',
            timezone='Europe/Kyiv', google_calendar_ids=('primary',),
            job_apply_profiles={ACCOUNT: profile}, job_apply_telegram_accounts={},
            category_answers_dir=directory / 'answers', default_model='gpt-6-luna')
        responder = SimpleNamespace(
            _run=AsyncMock(return_value='{"classification": "recruiter"}'),
            plan=AsyncMock(return_value={'reply': 'Thank you for the opportunity.',
                'should_reply': True, 'calendar_action': 'none', 'learn_question': None}))
        with patch('messages.reply_api.Responder', return_value=responder):
            api = ReplyAPI(settings, internal=True)
        self.mail['internalDate'] = str(int(datetime.now(UTC).timestamp() * 1000))
        asyncio.run(process(self.gmail, self.state, api, 'incoming', 'thread', 'pending'))
        self.assertEqual(self.status(), 'sent')
        self.assertEqual(responder._run.await_count, 1)
        self.assertEqual(responder.plan.await_count, 1)
        self.assertEqual(responder.plan.await_args.kwargs['platform'], 'gmail')
        sent = message_from_bytes(base64.urlsafe_b64decode(self.gmail.send.call_args.args[0]['raw']))
        self.assertIn('Thank you for the opportunity.', sent.get_payload(decode=True).decode())
        db = api._new_store()
        try:
            row = db.connection.execute('SELECT platform, status FROM integration_requests').fetchone()
            self.assertEqual((row['platform'], row['status']), ('gmail', 'complete'))
        finally:
            db.close()

    def test_plain_text_respects_message_charset(self):
        message = mail()
        message['payload']['headers'].append({'name': 'Content-Type', 'value': 'text/plain; charset=windows-1251'})
        message['payload']['body']['data'] = base64.urlsafe_b64encode('Здравствуйте, есть вакансия'.encode('windows-1251')).decode()
        self.assertEqual(body_text(message), 'Здравствуйте, есть вакансия')

    def test_html_only_message_and_list_mail(self):
        message = mail()
        message['payload']['mimeType'] = 'text/html'
        message['payload']['body']['data'] = base64.urlsafe_b64encode(b'<p>Hello</p><style>hidden</style><p>role</p>').decode()
        self.assertEqual(body_text(message).split(), ['Hello', 'role'])
        self.assertTrue(automatic_mail({'from': 'x@example.com', 'message-id': '<a>', 'list-id': 'jobs'}))


if __name__ == '__main__':
    unittest.main()
