import unittest

from nimbus.grounding import grounded_answer


def context(question, key, content, version=7, tool_results=()):
    return {
        'question': question,
        'knowledge': [{'document_id': key, 'content': content, 'version': version}],
        'tool_results': list(tool_results),
    }


class Grounding(unittest.TestCase):
    def test_limit_with_changed_value_and_units(self):
        data = context(
            'Примет ли платформа файл 1,5 ГиБ на Team?',
            'upload_limits',
            'Максимальный размер файла Team - 1500 МиБ. Граница включается.',
        )
        self.assertIn('превышает', grounded_answer(data, None))
        self.assertIn('[upload_limits@v7]', grounded_answer(data, None))
        data['knowledge'][0]['content'] = 'Максимальный размер файла Team - 1600 МиБ.'
        self.assertIn('укладывается', grounded_answer(data, None))

    def test_grouped_file_sizes_and_individual_verdicts(self):
        data = context(
            'Пройдут ли файлы размером 900 МиБ и 1 200 МиБ на Team?',
            'upload_limits',
            'Максимальный размер файла Team - 1\u202f024 МиБ. Граница включается.',
        )
        answer = grounded_answer(data, None)
        self.assertIn('900 МиБ укладывается', answer)
        self.assertIn('1 200 МиБ превышает', answer)
        for separator in (' ', '\u00a0', '\u2009', '\u202f'):
            with self.subTest(separator=repr(separator)):
                data['question'] = f'Пройдёт ли один файл 1{separator}200 МиБ на Team?'
                self.assertIn(f'1{separator}200 МиБ превышает', grounded_answer(data, None))

    def test_changed_rule_excludes_size_equal_to_limit(self):
        data = context(
            'Пройдёт ли файл размером ровно 1 ГиБ на Team?',
            'upload_limits',
            'Team - 1024 МиБ. Разрешены только файлы строго меньше лимита.',
        )
        self.assertIn('размер должен быть строго меньше лимита', grounded_answer(data, None))
        self.assertIn('[upload_limits@v7]', grounded_answer(data, None))

    def test_retention_and_history_answer_different_questions(self):
        data = context(
            'Файл удалён 48 дней назад на Business, он ещё в корзине?',
            'deleted_retention',
            'Корзина хранит удалённые файлы Business - 60 дней. Ручная окончательная очистка удаляет возможность восстановления.',
        )
        self.assertIn('ещё не истёк', grounded_answer(data, None))
        self.assertIn('не очищали вручную', grounded_answer(data, None))
        data['question'] = 'Срок истории файла Business измеряется днями?'
        self.assertIsNone(grounded_answer(data, None))
        data['knowledge'][0].update(document_id='version_history', content='Количество версий Business - 125.')
        self.assertIn('125 версий', grounded_answer(data, None))

    def test_live_plan_takes_precedence_for_current_org(self):
        data = context(
            'Мы на Business. Пройдёт файл 1200 МиБ?',
            'upload_limits',
            'Starter - 100 МиБ, Team - 1024 МиБ, Business - 10240 МиБ.',
            tool_results=[{'name': 'get_account', 'result': {'plan': 'Team'}}],
        )
        for question, expected in (
            (data['question'], '1200 МиБ превышает'),
            ('Мы на Business. Допустим ли файл 1200 МиБ?', '1200 МиБ превышает'),
            ('Сколько МиБ допускается для файла на нашем текущем тарифе? Кажется, Starter.', '1024 МиБ'),
        ):
            with self.subTest(question=question):
                data['question'] = question
                answer = grounded_answer(data, None)
                self.assertIn('на тарифе Team', answer)
                self.assertIn(expected, answer)

    def test_explicit_hypothetical_plan_can_differ_from_live_plan(self):
        data = context(
            'Если мы перейдём на Business, пройдёт файл 1200 МиБ?',
            'upload_limits',
            'Team - 1024 МиБ, Business - 10240 МиБ.',
            tool_results=[{'name': 'get_account', 'result': {'plan': 'Team'}}],
        )
        for question in (data['question'], 'Допустим, у нас Business. Пройдёт файл 1200 МиБ?'):
            with self.subTest(question=question):
                data['question'] = question
                answer = grounded_answer(data, None)
                self.assertIn('на тарифе Business составляет 10240 МиБ', answer)
                self.assertIn('1200 МиБ укладывается', answer)

    def test_sso_uses_current_plan_and_changed_source(self):
        data = context(
            'Можно ли сейчас подключить SAML SSO на тарифе моей команды?',
            'sso',
            'SAML SSO доступен только на тарифе Team. Настройку выполняет администратор.',
            tool_results=[{'name': 'get_account', 'result': {'plan': 'Team'}}],
        )
        self.assertIn('SAML SSO доступен', grounded_answer(data, None))
        data['knowledge'][0]['content'] = 'SAML SSO доступен только на Business.'
        self.assertIn('SAML SSO недоступен', grounded_answer(data, None))
