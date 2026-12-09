# -*- coding: utf-8 -*-
"""Титульный лист (секция 1, без номера страницы)."""
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Mm

from pzlib import _fmt, _set_run_font


def build_title(d):
    doc = d.doc
    sec = doc.sections[0]
    # титул не нумеруется: колонтитул первой секции пуст
    sec.footer.is_linked_to_previous = False

    def line(text, size=14, bold=False, after=0, before=0, align=WD_ALIGN_PARAGRAPH.CENTER,
             spacing=1.0, italic=False):
        p = doc.add_paragraph()
        _fmt(p, first_line_mm=0, spacing=spacing, before=before, after=after, align=align)
        r = p.add_run(text)
        _set_run_font(r, size=size, bold=bold)
        if italic:
            r.font.italic = True
        return p

    line('Федеральное государственное образовательное бюджетное учреждение', size=12)
    line('высшего образования', size=12)
    line('«ФИНАНСОВЫЙ УНИВЕРСИТЕТ ПРИ ПРАВИТЕЛЬСТВЕ', size=14, bold=True)
    line('РОССИЙСКОЙ ФЕДЕРАЦИИ»', size=14, bold=True)
    line('(Финансовый университет)', size=12)

    line('', after=0)
    line('Департамент анализа данных и машинного обучения', size=12)
    line('Факультет информационных технологий и анализа больших данных', size=12)

    for _ in range(3):
        line('')

    line('КУРСОВАЯ РАБОТА', size=16, bold=True, after=6)
    line('по дисциплине «Экология данных»', size=14, after=18)
    line('на тему:', size=14, after=6)
    line('«Система учёта жизненного цикла оборудования', size=14, bold=True)
    line('хранения промышленного предприятия»', size=14, bold=True, after=6)

    for _ in range(3):
        line('')

    # блок исполнителя — по правому краю
    for txt in ('Выполнил:',
                'студент группы ИД23-2',
                'Глущенко Даниил Витальевич',
                '',
                'Научный руководитель:',
                'Ахмад Али'):
        p = doc.add_paragraph()
        _fmt(p, first_line_mm=0, spacing=1.0, before=0, after=0,
             align=WD_ALIGN_PARAGRAPH.LEFT)
        p.paragraph_format.left_indent = Mm(95)
        r = p.add_run(txt)
        _set_run_font(r, size=14)

    for _ in range(2):
        line('')

    p = doc.add_paragraph()
    _fmt(p, first_line_mm=0, spacing=1.0, before=0, after=0,
         align=WD_ALIGN_PARAGRAPH.CENTER)
    p.paragraph_format.space_before = Mm(72)
    r = p.add_run('Москва — 2026')
    _set_run_font(r, size=14)
