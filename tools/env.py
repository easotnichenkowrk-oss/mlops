from pathlib import Path
from secrets import token_urlsafe
import os

path = Path('.env')
settings = {
    'API_PORT': '18000',
    'MODEL_URL': 'http://host.docker.internal:18080/v1',
    'EMBED_URL': 'http://host.docker.internal:18081/v1',
    **{f'TOKEN_{user}': token_urlsafe(32) for user in ('ALICE', 'ANTON', 'OLGA', 'BORIS')},
    'EVAL_SECRET': token_urlsafe(32),
}
try:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as file:
        file.writelines(f'{name}={value}\n' for name, value in settings.items())
except FileExistsError:
    pass
