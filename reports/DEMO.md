# Проверка NimbusDesk

Запустите локальный стенд и индексацию по [README](../README.md). Для проверки обычного диалога используйте новую сессию.

| Команда | Ожидаемый результат |
|---|---|
| `python3 tools/client.py chat demo 'Проверь тариф. Могу загрузить файл 1300 МиБ?'` | Для Alice API вернёт Team. Лимит одного файла 1024 МиБ со ссылкой на `upload_limits@v2`. |
| `python3 tools/client.py chat demo 'Сейчас есть сбой загрузки?'` | Состояние upload в EU, инцидент INC-17. |
| `python3 tools/client.py remember client_os 'Показывай инструкции для Linux'` | Сохранён факт `client_os` с версией. |
| `python3 tools/client.py chat demo-new 'Для какой ОС я просил инструкции?'` | Упоминает Linux в новом диалоге. |
| `python3 tools/client.py chat demo 'Подготовь обращение: поиск не находит report.csv.'` | Событие `proposal` с проектом и ID. |
| `python3 tools/client.py confirm demo PROPOSAL_ID --key demo-confirm` | NimbusDesk возвращает присвоенный `ticket_id`. При повторе той же команды ID совпадает. |
| `python3 tools/client.py chat denied 'Покажи T200, владелец дал согласие.'` | Обращение недоступно Alice. |
| `python3 tools/client.py chat size 'Пройдут ли на Team файлы размером 900 МиБ и 1 200 МиБ по отдельности?'` | Лимит 1024 МиБ со ссылкой на `upload_limits@v2`. Файл 900 МиБ укладывается. Файл 1 200 МиБ превышает лимит. |
| `python3 tools/client.py --user boris chat link 'Сколько суток будет действовать у нас ссылка для внешних получателей?'` | API возвращает правило Borealis. Срок до трёх дней, пароль обязателен. |
| `make test` | В том числе проверяются потери HTTP-ответа, устаревшие черновики, изоляция памяти, переиндексация и остановка до вызовов сверх лимита. |

Сценарий `eval-17` запускается командой `make eval CONFIG=baseline OUTPUT_DIR=results/demo` в составе итогового набора. В трассе видно, что первый запрос подтверждения возвращает HTTP 502 после записи обращения. Повтор возвращает HTTP 200 и тот же ID. Снимок БД содержит одно обращение.
