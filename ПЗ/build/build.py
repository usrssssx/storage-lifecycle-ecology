# -*- coding: utf-8 -*-
"""Сборщик пояснительной записки: разметка -> docx -> pdf -> уточнение содержания."""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tables as TB
from pzlib import (PZDocument, WD_ALIGN_PARAGRAPH, find_toc_pages, Mm, Pt,
                   pdf_pages, to_pdf, _fmt, _set_run_font)
from title import build_title

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, 'src')
FIGDIR = os.path.join(BASE, 'figures')
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'toc_pages.json')

DOCX = os.path.join(BASE, 'ПЗ_Глущенко_ИД23-2.docx')
PDF = os.path.join(BASE, 'ПЗ_Глущенко_ИД23-2.pdf')

FILES = [
    '02_intro.md',
    '03_ch1.md',
    '04_ch2.md',
    '05_conclusion.md',
    '06_sources.md',
    '07_appendix_a.md',
    '08_appendix_b.md',
]


def read_src(name):
    path = os.path.join(SRC, name)
    if not os.path.exists(path):
        return ''
    with open(path, encoding='utf-8') as f:
        return f.read()


def prescan_toc():
    """Собирает оглавление по директивам разметки, не собирая документ."""
    entries = []
    for name in FILES:
        for line in read_src(name).split('\n'):
            if line.startswith('@@STRUCT '):
                t = line[len('@@STRUCT '):].strip()
                entries.append((1, t, t))
            elif line.startswith('@@H1 '):
                t = line[len('@@H1 '):].strip()
                entries.append((1, t, t))
            elif line.startswith('@@H2 '):
                t = line[len('@@H2 '):].strip()
                entries.append((2, t, t))
    return entries


def emit(d, text):
    """Разбирает один файл разметки и наполняет документ."""
    lines = text.split('\n')
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].rstrip()
        if not line.strip():
            i += 1
            continue
        if line.startswith('@@'):
            # --- директивы
            if line.startswith('@@H1 '):
                d.chapter(line[len('@@H1 '):].strip())
            elif line.startswith('@@H2 '):
                d.section_heading(line[len('@@H2 '):].strip())
            elif line.startswith('@@STRUCT '):
                d.structural_heading(line[len('@@STRUCT '):].strip())
            elif line.startswith('@@FIG'):
                body = line[len('@@FIG'):].strip()
                parts = [p.strip() for p in body.split('|')]
                name, caption = parts[0], parts[1]
                width = float(parts[2]) if len(parts) > 2 else 150
                path = os.path.join(FIGDIR, name if name.endswith('.png') else name + '.png')
                if os.path.exists(path):
                    d.figure(path, caption, width_mm=width)
                elif os.environ.get('STRICT_FIGS'):
                    raise FileNotFoundError('нет рисунка %s' % path)
                else:
                    print('  !! пропущен рисунок', path)
            elif line.startswith('@@ATITLE '):
                d.appendix_title(line[len('@@ATITLE '):].strip())
            elif line.startswith('@@CODEHEAD '):
                d.code_head(line[len('@@CODEHEAD '):].strip())
            elif line.startswith('@@TBL'):
                key = line[len('@@TBL'):].strip()
                d.table(TB.get(key))
            elif line.startswith('@@FORMULA'):
                m = re.match(r'@@FORMULA\(([^)]+)\)\s*(.*)$', line)
                d.formula(m.group(2), m.group(1))
            elif line.startswith('@@PAGEBREAK'):
                p = d.doc.add_paragraph()
                _fmt(p, first_line_mm=0, spacing=1.0)
                r = p.add_run()
                r.add_break(6)  # WD_BREAK.PAGE
            elif line.startswith('@@BULLETS'):
                i += 1
                while i < n and not lines[i].startswith('@@END'):
                    item = lines[i].strip()
                    if item.startswith('- '):
                        d.bullets([item[2:]])
                    elif item:
                        d.bullets([item])
                    i += 1
            elif line.startswith('@@CODE'):
                i += 1
                block = []
                while i < n and not lines[i].startswith('@@END'):
                    block.append(lines[i])
                    i += 1
                d.code_block('\n'.join(block))
            elif line.startswith('@@SOURCES'):
                i += 1
                while i < n and not lines[i].startswith('@@END'):
                    item = lines[i].strip()
                    if item:
                        d.source_item(item)
                    i += 1
            elif line.startswith('@@PLACEHOLDER_RESULTS'):
                if os.environ.get('STRICT_FIGS'):
                    raise RuntimeError('не заполнен раздел 2.8 (результаты)')
                print('  !! раздел 2.8 не заполнен')
            elif line.startswith('@@NOTE'):
                d.par(line[len('@@NOTE'):].strip(), size=12, first_line_mm=0)
            else:
                raise ValueError('неизвестная директива: %s' % line[:40])
            i += 1
            continue
        # --- обычный абзац (одна строка = один абзац)
        d.par(line.strip())
        i += 1


def build(pages_by_title):
    d = PZDocument()
    build_title(d)                       # секция 1: титульный лист, без номера
    d.add_section(page_numbering=True)   # секция 2: нумерация со 2-й страницы
    toc = prescan_toc()
    toc_filled = []
    for level, title, anchor in toc:
        page = pages_by_title.get(anchor, '')
        toc_filled.append((level, title, page))
    d.toc_page(toc_filled)
    for name in FILES:
        emit(d, read_src(name))
    d.toc_meta = toc
    return d


def main():
    pages_by_title = {}
    if os.path.exists(CACHE):
        with open(CACHE, encoding='utf-8') as f:
            pages_by_title = json.load(f)

    docx_path = DOCX
    for attempt in range(4):
        d = build(pages_by_title)
        d.save(docx_path)
        pdf = to_pdf(docx_path, BASE)
        os.replace(pdf, PDF)
        filled = find_toc_pages(PDF, d.toc_meta)
        new_map = {anchor: page for (level, title, anchor), (l2, t2, page) in zip(d.toc_meta, filled)}
        n_pages = pdf_pages(PDF)
        print('попытка %d: страниц %d' % (attempt + 1, n_pages))
        if new_map == pages_by_title:
            print('содержание стабилизировано')
            break
        pages_by_title = new_map
        with open(CACHE, 'w', encoding='utf-8') as f:
            json.dump(new_map, f, ensure_ascii=False, indent=1)
    else:
        print('ВНИМАНИЕ: содержание не стабилизировалось за 4 попытки')
    # финальная проверка, что pdf от последней сборки
    print('docx:', docx_path)
    print('pdf :', PDF)
    print('страниц:', pdf_pages(PDF))


if __name__ == '__main__':
    main()
