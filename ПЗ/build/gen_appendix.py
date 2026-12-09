# -*- coding: utf-8 -*-
"""Генерация приложения А (листинги кода) из реальных файлов проекта."""
import os
import re

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT = os.path.dirname(BASE)
SRC = os.path.join(BASE, 'src')
OUT = os.path.join(SRC, '07_appendix_a.md')

# (файл, заголовок листинга, начало, конец, максимум строк)
EXCERPTS = [
    ('app/models.py', 'Файл app/models.py — модель актива и вычисляемые свойства',
     'class StorageAsset(db.Model):', 'class LifecycleEvent(db.Model):', 55),
    ('app/services/metrics.py', 'Файл app/services/metrics.py — веса и расчёт интегрального индекса',
     'BASE_WEIGHTS = ', 'def grade_for(', 28),
    ('app/services/metrics.py', 'Файл app/services/metrics.py — анализ чувствительности',
     'def _sensitivity(', 'def build_candidates(', 34),
    ('app/security.py', 'Файл app/security.py — хеширование паролей, шифрование и проверка ролей',
     'def hash_password(', 'def _deny(', 30),
]


def extract(path, start, end, limit):
    full = os.path.join(PROJECT, path)
    if not os.path.exists(full):
        return None
    lines = open(full, encoding='utf-8').read().split('\n')
    i = next((k for k, l in enumerate(lines) if l.startswith(start)), None)
    if i is None:
        return None
    j = next((k for k in range(i + 1, len(lines)) if lines[k].startswith(end)), len(lines))
    block = lines[i:j]
    if len(block) > limit:
        block = block[:limit]
        block.append('# ... (фрагмент сокращён)')
    return '\n'.join(l.rstrip() for l in block)


def main():
    parts = [
        '@@STRUCT ПРИЛОЖЕНИЕ А',
        '@@ATITLE Исходный код ключевых модулей системы',
        'В приложении приведены фрагменты исходного кода, иллюстрирующие реализацию модели данных, '
        'расчёт интегрального индекса и анализ чувствительности, средства безопасности и проверку '
        'целостности резервных копий. Полный код размещён в репозитории проекта.',
    ]
    for path, title, start, end, limit in EXCERPTS:
        block = extract(path, start, end, limit)
        if not block:
            print('  !! не найден фрагмент', path, start)
            continue
        parts.append('@@CODEHEAD ' + title)
        parts.append('@@CODE')
        parts.append(block)
        parts.append('@@END')
    with open(OUT, 'w', encoding='utf-8') as f:
        f.write('\n'.join(parts) + '\n')
    print('записано', OUT)


if __name__ == '__main__':
    main()
