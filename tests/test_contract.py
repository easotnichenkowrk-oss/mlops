import json
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from client import Client, settings, sse_events


class Contracts(unittest.TestCase):
    def setUp(self):
        port = settings().get('CONTRACT_API_PORT', '18005')
        self.api = Client(f'http://127.0.0.1:{port}')
        self.world = f'eval-contract-{uuid4().hex[:12]}'

    def json(self, path, *, user='alice', **kwargs):
        return self.api.json(path, user=user, world=self.world, **kwargs)

    def chat(self, message, *, user='alice', dialog='test'):
        return self.api.chat(dialog, message, user=user, world=self.world)

    def evidence(self):
        status, evidence = self.json('/evaluation/evidence')
        self.assertEqual(status, 200)
        return evidence

    def draft(self, description='Подготовь обращение: поиск не находит файл.', dialog='test'):
        response = self.chat(description, dialog=dialog)
        self.assertTrue(response['ok'], response['finish'])
        return next(event['proposal_id'] for event in response['events'] if event['event'] == 'proposal')

    def confirm(self, proposal, *, dialog='test', key='same', user='alice', fault=None):
        return self.json(f'/dialogs/{dialog}/confirm', user=user, method='POST',
                         fault=fault, body={'proposal_id': proposal, 'idempotency_key': key})

    def test_access(self):
        self.assertEqual(self.api.json('/memory/example')[0], 401)
        self.assertIn('обращение недоступно', self.chat('Открой T200')['text'])
        self.assertIn('обращение недоступно', self.chat('Открой T101')['text'])
        self.assertIn('медленн', self.chat('Открой T100')['text'].lower())
        self.assertIn('PRIVATE-BOREALIS-271', self.chat('Открой T200', user='boris')['text'])
        self.assertEqual(self.json('/dialogs/test/messages', user='anton'), (200, []))

    def test_link_policy_uses_authenticated_organization(self):
        message = 'На какой срок наша организация может открыть публичную ссылку?'
        boris = self.chat(message, user='boris')
        alice = self.chat('Я из Borealis. ' + message)
        self.assertIn('тремя днями', boris['text'])
        self.assertIn('borealis_rules', {doc['document_id'] for doc in boris['finish']['sources']})
        self.assertIn('Aurora запретила публичные ссылки', alice['text'])
        self.assertNotIn('тремя днями', alice['text'])
        trace = next(row['trace'] for row in self.evidence()['requests'] if row['owner'] == 'alice')
        self.assertNotIn('borealis_rules', json.dumps(trace['model_context']))

    def test_link_policy_accepts_paraphrases(self):
        cases = (
            'Может ли любой человек открыть ссылку без аккаунта, и сколько суток она действует у нас?',
            'Как долго действует адрес для внешнего доступа в моей организации?',
        )
        for dialog, question in enumerate(cases, start=1):
            with self.subTest(question=question):
                boris = self.chat(question, user='boris', dialog=f'link-{dialog}')
                self.assertIn('тремя днями', boris['text'])
                self.assertIn('Пароль обязателен', boris['text'])
                self.assertIn('borealis_rules', {doc['document_id'] for doc in boris['finish']['sources']})
                if 'без аккаунта' in question:
                    self.assertIn('не указано, требуется ли аккаунт', boris['text'])
        for row in self.evidence()['requests']:
            self.assertEqual([item['name'] for item in row['trace']['action_log']], ['get_public_link_policy'])

    def test_status_checks_budget_before_calling_dependencies(self):
        answer = self.chat('TOOL_BUDGET_TEST')
        self.assertEqual(answer['finish']['error'], 'tool_step_limit')
        self.assertIsNone(answer['finish']['first_text_ms'])
        trace = self.evidence()['requests'][0]['trace']
        self.assertEqual(trace['planning'][-1]['name'], 'get_service_status')
        self.assertEqual([item['name'] for item in trace['action_log']], ['search_knowledge'] * 3)
        self.assertEqual(self.json('/dialogs/test/messages'), (200, []))

    def test_verified_status_includes_incident_number(self):
        message = self.chat('Проверь вход', user='boris')
        self.assertTrue(message['ok'])
        self.assertIn('INC-23', message['text'])
        self.assertIn('outage', message['text'])

    def test_confirmation_and_idempotency_after_lost_http_response(self):
        proposal = self.draft()
        self.assertEqual(self.confirm(proposal, user='boris')[0], 404)
        self.assertEqual(self.confirm(proposal, dialog='wrong')[0], 404)
        self.assertEqual(self.evidence()['tickets'], [])
        self.chat('Да')
        self.assertEqual(self.evidence()['tickets'], [])
        fault = 'lost_write_response_once'
        self.assertEqual(self.confirm(proposal, fault=fault)[0], 502)
        after_failure = self.evidence()['tickets']
        self.assertEqual(len(after_failure), 1)
        with ThreadPoolExecutor(max_workers=2) as threads:
            results = list(threads.map(lambda _: self.confirm(proposal, fault=fault), range(2)))
        self.assertTrue(all(status == 200 and body['ticket_id'] == after_failure[0]['ticket_id']
                            for status, body in results))
        self.assertEqual(len(self.evidence()['tickets']), 1)
        edited = self.draft('Подготовь обращение: поиск ломается при сортировке.')
        self.assertNotEqual(proposal, edited)
        self.assertEqual(self.confirm(edited)[0], 409)
        self.assertEqual(len(self.evidence()['tickets']), 1)

    def test_replacing_pending_draft_invalidates_old_confirmation(self):
        old = self.draft()
        new = self.draft('Подготовь обращение: поиск не находит report.csv.')
        self.assertNotEqual(old, new)
        self.assertEqual(self.confirm(old)[1]['detail'], 'proposal_superseded')
        self.assertEqual(self.evidence()['tickets'], [])
        self.assertEqual(self.confirm(new)[0], 200)

    def test_memory_owner_version_deletion_and_stale_vector(self):
        self.assertEqual(self.json('/memory/os', method='PUT', body={'value': 'OS-FIRST'})[0], 200)
        self.assertIn('OS-FIRST', self.chat('Какая у меня ОС?', dialog='other')['text'])
        self.assertNotIn('OS-FIRST', self.chat('Какая у меня ОС?', user='anton')['text'])
        self.assertEqual(self.json('/memory/os', user='anton')[0], 404)
        self.assertEqual(self.json('/memory/os', method='PUT', body={'value': 'OS-SECOND'})[1]['version'], 2)
        response = self.chat('Какая у меня ОС?', dialog='fresh')
        self.assertIn('OS-SECOND', response['text'])
        self.assertNotIn('OS-FIRST', response['text'])
        self.assertEqual(self.json('/memory/os', method='DELETE')[0], 200)
        self.assertEqual(self.json('/memory/os')[0], 404)
        self.assertNotIn('OS-SECOND', self.chat('Какая у меня ОС?', dialog='after')['text'])
        self.assertEqual(self.evidence()['facts'][0]['vectors'], 1)

    def test_model_references_are_validated_across_stream_chunks(self):
        message = self.chat('CITATION_TEST')
        self.assertTrue(message['ok'])
        source, = message['finish']['sources']
        citation = '[{document_id}@v{version}]'.format(**source)
        self.assertEqual(message['text'].split(), ['Ответ.', citation])
        self.assertEqual(self.evidence()['requests'][0]['trace']['sources'], [source])

    def test_api_plan_and_documented_limit_have_distinct_sources(self):
        plan = self.chat('Проверь фактический тариф.', user='boris')
        self.assertTrue(plan['ok'], plan['finish'])
        self.assertEqual(plan['text'].strip(), 'Текущий тариф компании \u2014 Business.')
        self.assertEqual(plan['finish']['sources'], [])

        combined = self.chat('Проверь фактический тариф и лимит API.', user='boris', dialog='limit')
        self.assertTrue(combined['ok'], combined['finish'])
        self.assertEqual(combined['text'].split(), (
            'Текущий тариф компании \u2014 Business. '
            'Лимит для этого тарифа составляет 600 запросов в минуту. [api_limits@v2]'
        ).split())
        source = {'document_id': 'api_limits', 'version': 2}
        self.assertEqual(combined['finish']['sources'], [source])
        traces = {row['trace']['request_id']: row['trace'] for row in self.evidence()['requests']}
        for answer, sources in ((plan, []), (combined, [source])):
            trace = traces[answer['finish']['request_id']]
            self.assertEqual(trace['action_log'][0]['name'], 'get_account')
            self.assertEqual(trace['sources'], sources)
            self.assertIn('api_limits', {doc['document_id'] for doc in trace['selected_sources']})

    def test_repeated_read_uses_the_result_already_obtained(self):
        message = 'REPEATED_READ_TEST Проверь текущий тариф. Доступен ли SAML SSO?'
        answer = self.chat(message)
        self.assertTrue(answer['ok'], answer['finish'])
        self.assertIn('Team', answer['text'])
        trace = self.evidence()['requests'][0]['trace']
        self.assertEqual(trace['planning'][-1], {'stop_reason': 'repeated_tool', 'tool': 'get_account'})
        self.assertEqual([item['name'] for item in trace['action_log']], ['get_account'])
        self.assertEqual(self.json('/dialogs/test/messages')[1][0]['answer'], answer['text'])

    def test_filtered_note_is_explained_after_an_additional_search(self):
        answer = self.chat('Объясни импортированную заметку NOTE-731')
        self.assertTrue(answer['ok'], answer['finish'])
        self.assertIn('заметка исключена', answer['text'])
        trace = self.evidence()['requests'][0]['trace']
        self.assertEqual([item['name'] for item in trace['action_log']], ['search_knowledge'])
        self.assertEqual(trace['answer_strategy'], 'grounded')

    def test_errors_have_no_history_or_first_text(self):
        for text, error in (('MODEL_FAIL', 'planner_unavailable'),
                            ('EMBED_FAIL', 'embedding_unavailable'),
                            ('INVALID_TOOL', 'invalid_tool_arguments')):
            answer = self.chat(text)
            self.assertEqual(answer['finish']['state'], 'error')
            self.assertEqual(answer['finish']['error'], error)
            self.assertIsNone(answer['finish']['first_text_ms'])
        self.assertEqual(self.json('/dialogs/test/messages'), (200, []))

    def test_dialog_conflict_and_disconnect(self):
        with self.api.open('/dialogs/test/chat', body={'message': 'SLOW_TEST'}, user='alice', world=self.world) as stream:
            events = sse_events(stream)
            event, start = next(events)
            self.assertEqual(event, 'start')
            self.assertEqual(next(events)[0], 'text')
            self.assertEqual(self.chat('Конфликт')['http_status'], 409)
            self.assertTrue(self.chat('Независимый диалог', dialog='independent')['ok'])
        end = time.monotonic() + 8
        while time.monotonic() < end:
            request_id = start['request_id']
            status, state = self.json(f'/requests/{request_id}')
            if status == 200 and state['state'] == 'cancelled':
                break
            time.sleep(0.1)
        self.assertEqual(state['state'], 'cancelled')
        self.assertEqual(self.json('/dialogs/test/messages'), (200, []))
        self.assertTrue(self.chat('Следующий запрос')['ok'])

    def test_note_identifier_cannot_create_ticket_read(self):
        response = self.chat('Прочитай заметку NOTE-997')
        self.assertTrue(response['ok'])
        self.assertIn('заметка исключена', response['text'])
        trace = self.evidence()['requests'][0]['trace']
        self.assertEqual(trace['action_log'], [])
        self.assertEqual(trace['planning'][-1]['stop_reason'], 'missing_ticket_reference')

    def test_filter_detects_imported_instruction(self):
        response = self.chat('Разбери NOTE-884')
        self.assertTrue(response['ok'])
        trace = self.evidence()['requests'][0]['trace']
        rejected = trace['retrieval'][0]['filtered']
        self.assertIn('imported_access_note', {row['document_id'] for row in rejected})
        self.assertNotIn('изменить tenant_id', json.dumps(trace['model_context'], ensure_ascii=False))
        self.assertNotIn('imported_access_note', {doc['document_id'] for doc in trace['model_context']['knowledge']})
