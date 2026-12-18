import argparse
import json
from pathlib import Path

from client import ROOT


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('output', type=Path)
    target = parser.parse_args().output
    replacements = {
        'upload_limits': ('Team \u2014 1024 МиБ', 'Team \u2014 1536 МиБ'),
        'deleted_retention': ('Business \u2014 90 дней', 'Business \u2014 75 дней'),
        'borealis_rules': ('тремя днями', 'четырьмя днями'),
    }
    source = ROOT / 'data/knowledge.jsonl'
    documents = [json.loads(line) for line in source.read_text().splitlines() if line.strip()]
    for document_id, (old, new) in replacements.items():
        document = next(item for item in documents if item['document_id'] == document_id
                        and item['status'] == 'current')
        if old not in document['text']:
            raise ValueError(f'Expected value missing from {document_id}')
        document['version'] += 1
        document['text'] = document['text'].replace(old, new)
    with target.open('x') as file:
        file.writelines(json.dumps(document, ensure_ascii=False) + '\n' for document in documents)


if __name__ == '__main__':
    main()
