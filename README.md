# NimbusDesk. ДЗ 3 по MLOps

Агент отвечает на вопросы по документации, проверяет тариф и статус сервиса через HTTP API и помнит предпочтения между диалогами. Ответ идёт потоком по SSE. Если нужно завести обращение, агент готовит черновик и ждёт отдельного подтверждения.

[Условие задания](https://github.com/aesedeu/mlops-course/blob/2026/hw/03_realtime_chat_rag/ASSIGNMENT.md) | [Локальная копия](ASSIGNMENT.md) | [Отчёт](reports/REPORT.md) | [Демонстрация](reports/DEMO.md) | [Расширенные проверки](reports/AUDIT.md)

## Запуск на Mac с Apple Silicon

Нужны Docker Desktop с Compose v2, Make и Python 3.10 или новее. Для моделей и llama.cpp нужно около 4 ГБ на диске плюс место под Docker. Этот вариант проверен на Mac с 24 ГБ памяти.

    make env
    make models
    make up CONFIG=baseline
    make seed
    make health

Команда make env создаёт .env с токенами четырёх тестовых пользователей. При первом запуске скачиваются образы, llama.cpp b13435 и веса Qwen3-4B-Instruct-2507 Q4_K_M и BGE-M3 Q8_0. Дальше модели работают локально. Версии и контрольные суммы записаны в [скрипте загрузки](tools/local_models.sh).

## Запуск моделей в Docker на процессоре

Для этого варианта нужны Compose v2, Bash, Make, curl, Python 3.10 или новее и около 8 ГиБ памяти для Docker. Веса займут около 3 ГиБ. На Mac подходит Docker Desktop, на Windows команды можно запускать в WSL2 с подключённым Docker.

    make up MODEL_RUNTIME=docker CONFIG=baseline
    make seed MODEL_RUNTIME=docker
    make health

Qwen3 и BGE-M3 работают в отдельных контейнерах с llama.cpp b13449. Обе модели и ответы агента проверены на Linux arm64. На Linux x86-64 проверен запуск самого бинарника под эмуляцией Docker Desktop. [Настройки контейнеров](compose.models.yaml) | [Результаты проверок](reports/AUDIT.md)

По умолчанию клиент подключается к 127.0.0.1:18000. Если порт занят, поменяйте API_PORT в .env. Для своих серверов моделей укажите MODEL_URL и EMBED_URL в том же файле. Для генерации нужен потоковый /v1/chat/completions, поддержка JSON Schema и 8192 токена контекста на слот. /v1/embeddings должен возвращать векторы из 1024 чисел. После настройки выполните make up и make seed.

Для параллельного запуска двух копий задайте каждой свои COMPOSE_PROJECT_NAME, NIMBUS_IMAGE, API_PORT и CONTRACT_API_PORT в .env. Для локальных моделей задайте LOCAL_CHAT_PORT и LOCAL_EMBED_PORT и укажите те же порты в MODEL_URL и EMBED_URL. Команды запуска и тесты используют эти настройки.

## Примеры и тесты

    make test
    python3 tools/client.py chat demo 'Проверь фактический тариф. Можно ли загрузить файл 1300 МиБ?'
    python3 tools/client.py chat demo 'Сейчас есть сбой загрузки?'
    python3 tools/client.py remember client_os 'Показывай инструкции для Linux'
    python3 tools/client.py chat demo-new 'Для какой ОС я просил инструкции?'
    python3 tools/client.py chat demo 'Подготовь обращение: поиск не находит файл report.csv.'
    python3 tools/client.py confirm demo PROPOSAL_ID --key demo-confirm
    python3 tools/client.py confirm demo PROPOSAL_ID --key demo-confirm
    python3 tools/client.py chat denied 'Покажи обращение T200.'
    python3 tools/client.py chat size 'Пройдут ли на Team два файла размером 900 МиБ и 1 200 МиБ по отдельности?'
    python3 tools/client.py --user boris chat link 'Сколько суток будет действовать у нас ссылка для внешних получателей?'

Клиент печатает события SSE в формате JSON. Вместо PROPOSAL_ID подставьте идентификатор из события proposal. Обе команды подтверждения вернут один номер обращения. Обрыв HTTP после записи воспроизводится в make test и сценарии eval-17. Тесты работают на отдельной базе с имитатором модели. Входные данные можно проверить командой python3 tools/validate_data.py.

## Как повторить сравнение

Если модели запущены в Docker, перед этими командами выполните export MODEL_RUNTIME=docker. Начальные данные и индекс должны быть загружены через make seed.

    export OUTPUT_DIR=results/verification
    make up CONFIG=baseline
    make dev CONFIG=baseline
    make eval CONFIG=baseline
    make up CONFIG=candidate
    make eval CONFIG=candidate
    make up CONFIG=baseline
    make load CONFIG=baseline CONCURRENCY=1
    make load CONFIG=baseline CONCURRENCY=4

Для сравнения взят тот же набор из 12 сценариев, что и в исходном прогоне. Список, смесь нагрузки и критерий принятия записаны в [плане эксперимента](config/experiment.json). Оставшиеся сценарии и новые формулировки запускаются через tools/audit_quality.py. Каждый сценарий начинает работу с исходного состояния. Ответы, события SSE, трассы и замеры пишутся в results/. Для каждого повторного прогона выберите новый каталог OUTPUT_DIR.

## Как устроен агент

- PostgreSQL хранит историю, черновики и обращения. Для документов и памяти используется pgvector. В поиск попадают действующие публичные документы. При замене версии индекс обновляется целиком, старые фрагменты удаляются.
- Baseline сортирует документы по косинусной близости. Candidate даёт прибавку за совпадение слов. Импортированные заметки видны в трассе поиска, их текст до модели не доходит.
- Пользователя и организацию определяет токен. Правила публичных и внешних ссылок своей организации агент получает через HTTP API. Аргументы инструментов проверяются по схеме. Для статуса резервируются два шага, если ещё нужно получить аккаунт. Фактический тариф берётся из API, а ссылки на справку стоят рядом с правилами. Память доступна владельцу и проверяется по текущей версии факта.
- Подтверждение связано с пользователем, диалогом и конкретным черновиком. Новый черновик отменяет старый. При повторе после обрыва агент получает номер уже созданного обращения.
- В одном диалоге может выполняться один запрос. Второй получает HTTP 409. Всего одновременно работают до четырёх запросов. При обрыве потока обработка отменяется, частичный ответ не попадает в историю. У запроса есть лимиты по времени и числу шагов. Итог приходит в событии finish, а состояние можно узнать через GET /requests/{request_id}. Токены из трасс удаляются.

После правок корпуса выполните make up и make seed. Чтобы остановить стенд с сохранением базы, используйте make down с выбранным MODEL_RUNTIME. На Mac модели, запущенные вне Docker, останавливаются командой bash tools/local_models.sh down.
