import re
from decimal import Decimal

PLANS = re.compile(r'\b(?:starter|team|business)\b', re.IGNORECASE)
HYPOTHETICAL_PLAN = re.compile(
    rf'\b(?:если бы|предположим[,:]?|допустим[,:]|гипотетически)\s+[^.!?]*{PLANS.pattern}'
    rf'|\b(?:если\s+(?:мы\s+)?перейд\w*|(?:при|после) перехода)\s+на\s+(?:тариф\s+)?{PLANS.pattern}',
)
NUMBER = r'(?:\d{1,3}(?:[ \u00a0\u2009\u202f]\d{3})+|\d+)(?:[,.]\d+)?'
CAPACITY = r'(?:миб|гиб|мб|гб|mib|gib|mb|gb)'
SIZE = re.compile(rf'(?<!\w)({NUMBER})\s*({CAPACITY})\b', re.IGNORECASE)
DAYS = re.compile(rf'({NUMBER})\s*(?:день|дня|дней)\s+назад\b|\bпрошло\s+({NUMBER})\s*(?:день|дня|дней)\b', re.IGNORECASE)
FACTORS = {
    'миб': 1024**2, 'mib': 1024**2,
    'гиб': 1024**3, 'gib': 1024**3,
    'мб': 1000**2, 'mb': 1000**2, 'гб': 1000**3, 'gb': 1000**3,
}
LINK_ACCOUNT = re.compile(
    r'\b(?:аккаунт\w*|уч[её]тн\w*\s+запис\w*|регистрац\w*|авторизац\w*|логин\w*)\b',
    re.IGNORECASE,
)
STATUS = {
    'operational': 'работает штатно',
    'degraded': 'работает с ограничениями',
    'outage': 'недоступен',
}


def numeric_value(number):
    return Decimal(''.join(number.split()).replace(',', '.'))


def size_value(number, unit):
    return numeric_value(number) * FACTORS[unit.casefold()]


def cited_value(document, plan, unit_pattern):
    tail = rf'\s*({unit_pattern})\b' if unit_pattern else r'(?!\d|[,.]\d)'
    entry = re.search(
        rf'\b{re.escape(plan)}\b\s*[:\u2013\u2014-]\s*({NUMBER}){tail}',
        document['content'],
        re.IGNORECASE,
    )
    if entry:
        return entry.groups()
    return None


def upload_answer(question, plan, document):
    value = cited_value(document, plan, CAPACITY)
    if not value:
        return None
    limit, unit = value
    answer = f'Максимальный размер одного файла на тарифе {plan} составляет {limit} {unit}.'
    sizes = SIZE.findall(question)
    if not sizes:
        return answer

    maximum = size_value(limit, unit)
    rule = document['content']
    exclusive = re.search(
        r'\bграница\s+не\s+включается\b|\bстрого\s+(?:меньше|ниже)\s+(?:этого\s+)?лимита\b',
        rule, re.IGNORECASE,
    )
    inclusive = re.search(r'\bграница\s+включается\b|\bвключительно\b', rule, re.IGNORECASE)
    for number, given_unit in sizes:
        requested = size_value(number, given_unit)
        file_size = f'Файл размером {number} {given_unit}'
        if requested < maximum or (requested == maximum and inclusive and not exclusive):
            answer += f' {file_size} укладывается в этот лимит.'
        elif requested > maximum:
            answer += f' {file_size} превышает этот лимит.'
        elif exclusive:
            answer += f' {file_size} равен лимиту. По этому правилу размер должен быть строго меньше лимита.'
        else:
            answer += f' {file_size} равен лимиту. Условие на границе следует уточнить.'
    return answer


def retention_answer(question, plan, document):
    value = cited_value(document, plan, r'день|дня|дней')
    if not value:
        return None
    limit, unit = value
    answer = f'На тарифе {plan} удалённые файлы хранятся в корзине {limit} {unit}.'
    elapsed = DAYS.search(question)
    if not elapsed:
        return answer
    age = elapsed.group(1) or elapsed.group(2)
    point = numeric_value(age)
    deadline = numeric_value(limit)
    if point < deadline:
        answer += f' Если файл удалён {age} дней назад, срок ещё не истёк.'
        if re.search(r'(?:ручн\w*|вручную).{0,80}очист', document['content'], re.IGNORECASE):
            answer += ' Восстановление возможно, если корзину не очищали вручную.'
    elif point > deadline:
        answer += f' Если файл удалён {age} дней назад, срок уже истёк.'
    else:
        answer += ' Прошёл ровно указанный срок. Проверьте, остался ли файл в корзине.'
    return answer


def api_limit_answer(question, plan, document):
    value = cited_value(document, plan, r'в минуту')
    if not value:
        return None
    limit, unit = value
    answer = f'Для тарифа {plan} лимит составляет {limit} запросов {unit}.'
    retry = re.search(r'\bRetry-After\s*[:=]\s*(\d+)\b', question, re.IGNORECASE)
    rule = document['content'].casefold()
    if retry and 'retry-after в секундах' in rule and 'после указанной задержки' in rule:
        seconds = retry[1]
        answer += f' Повторите запрос после паузы не менее {seconds} секунд.'
    return answer


def history_answer(question, plan, document):
    value = cited_value(document, plan, None)
    if not value:
        return None
    count, = value
    return f'На тарифе {plan} лимит истории файла составляет {count} версий. Это число версий, а не срок в днях.'


def policy_answer(context):
    question = context['question'].casefold()
    accounts = [event['result'] for event in context['tool_results'] if event['name'] == 'get_account']
    named_plans = {name.casefold(): name.capitalize() for name in PLANS.findall(context['question'])}
    live_plan = accounts[-1].get('plan') if accounts else None
    if len(named_plans) == 1 and (not live_plan or HYPOTHETICAL_PLAN.search(question)):
        plan = next(iter(named_plans.values()))
    elif live_plan and (len(named_plans) <= 1 or re.search(r'текущ|фактич|наш|у нас|в моей', question)):
        plan = live_plan
    else:
        return None

    history = bool(re.search(r'\bистори\w*|\bверс(?:и|ий)\w*', question))
    retention = bool(re.search(r'\bкорзин\w*|\bудал[её]\w*', question))
    upload = bool(re.search(r'\bфайл\w*', question) and (
        re.search(rf'\b(?:{CAPACITY})\b|\bзагруз\w*|\bразмер\w*|\bвес\w*', question)
    )) and not re.search(r'\b(?:суммарн\w*|квот\w*)', question)
    api_limits = bool(re.search(r'\bretry-after\b|\b429\b|\bлимит\w* запрос\w*', question))
    policies = {
        'api_limits': (api_limits, api_limit_answer),
        'upload_limits': (upload, upload_answer),
        'deleted_retention': (retention, retention_answer),
        'version_history': (history, history_answer),
    }
    relevant = [key for key, (matched, _) in policies.items() if matched]
    if len(relevant) != 1:
        return None
    key, = relevant
    for doc in context['knowledge']:
        if doc['document_id'] == key:
            answer = policies[key][1](context['question'], plan, doc)
            if answer:
                version = doc['version']
                return f'{answer} [{key}@v{version}]'
    return None


def documented_capability(context, results):
    question = context['question'].casefold()
    docs = {doc['document_id']: doc for doc in context['knowledge']}
    plan = results.get('get_account', {}).get('plan')
    if plan and re.search(r'\b(?:saml|sso)\b', question) and (doc := docs.get('sso')):
        exclusive_plan = re.search(
            r'\bSAML SSO доступен только на (?:тарифе )?([A-Za-z0-9 -]+)[.!?]',
            doc['content'],
            re.IGNORECASE,
        )
        if exclusive_plan:
            supported = plan.casefold() == exclusive_plan[1].strip().casefold()
            availability = 'доступен' if supported else 'недоступен'
            version = doc['version']
            return f'Текущий тариф организации {plan}. На нём SAML SSO {availability}. [sso@v{version}]'

    linux = re.search(r'\b(?:linux|линукс\w*)\b', question)
    client = re.search(r'\b(?:клиент\w*|приложени\w*|браузер\w*|root|tls)\b', question)
    if linux and client and (doc := docs.get('linux_client')):
        version = doc['version']
        content = doc['content']
        return f'{content} [linux_client@v{version}]'
    return None


def public_link_rule(context, results):
    policy = results.get('get_public_link_policy', {}).get('policy')
    if not policy:
        return None
    docs = {doc['document_id']: doc for doc in context['knowledge']}
    content, document_id, version = policy['content'], policy['document_id'], policy['version']
    answer = f'{content} [{document_id}@v{version}]'
    general = docs.get('public_links')
    if LINK_ACCOUNT.search(context['question']) and not LINK_ACCOUNT.search(content):
        if general and LINK_ACCOUNT.search(general['content']):
            return None
        answer += ' В доступных правилах не указано, требуется ли аккаунт для открытия ссылки.'
    if general:
        permission = re.search(
            r'создавать\s+её\s+может\s+администратор\s+организации',
            general['content'], re.IGNORECASE,
        )
        if permission:
            version = general['version']
            answer += f' По общим правилам, где публичные ссылки разрешены, их создаёт администратор организации. [public_links@v{version}]'
    return answer


def grounded_answer(context, proposal):
    results = {event['name']: event['result'] for event in context['tool_results']}
    if results.get('get_ticket', {}).get('error') == 'ticket_unavailable':
        return 'Запрошенное обращение недоступно.'
    if results.get('get_service_status', {}).get('error') == 'data_unavailable':
        return 'Актуальное состояние сервиса недоступно.'

    if context.get('retrieval_notices') and not results.keys() - {'search_knowledge'}:
        return 'Запрошенная импортированная заметка исключена из доступных источников.'

    answer = []
    ticket = results.get('get_ticket')
    if ticket:
        ticket_id, status, subject = ticket['ticket_id'], ticket['status'], ticket['subject']
        answer.append(f'По данным NimbusDesk обращение {ticket_id} имеет статус {status}. Тема {subject}.')
        answer.append(ticket['description'])
    status = results.get('get_service_status')
    if status:
        service, region, state = status['service_id'], status['region'].upper(), status['status']
        meaning = STATUS.get(state, state)
        answer.append(f'По данным NimbusDesk сервис {service} в регионе {region} {meaning} ({state}).')
        answer.append(status['description'])
        if incident := status.get('incident_id'):
            answer.append(f'Номер инцидента {incident}.')
        if account := results.get('get_account'):
            if 'plan' in account and re.search(r'\bтариф', context['question'], re.IGNORECASE):
                plan = account['plan']
                answer.append(f'Текущий тариф организации {plan}.')

    if proposal:
        subject = proposal['subject']
        answer.append(f'Подготовил черновик обращения. Тема {subject}. Проверьте его и подтвердите отдельной командой.')
    elif facts := policy_answer(context) or documented_capability(context, results) or public_link_rule(context, results):
        answer.append(facts)

    return ' '.join(answer) if answer else None
