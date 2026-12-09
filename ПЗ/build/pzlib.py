# -*- coding: utf-8 -*-
"""Библиотека сборки пояснительной записки по ГОСТ 7.32-2017.

Содержит:
  * настройку документа (поля, стили, шрифты, интервалы);
  * помощники для абзацев, заголовков, таблиц, рисунков, формул;
  * настоящие подстрочные сноски (вставка word/footnotes.xml в docx);
  * поле PAGE в колонтитуле со второй страницы;
  * сборку содержания с реальными номерами страниц.
"""
import os
import re
import shutil
import subprocess
import tempfile
import zipfile

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING, WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Mm, Pt, RGBColor

FONT = 'Times New Roman'
MONO = 'Courier New'

PAGE_W_MM = 210
PAGE_H_MM = 297
MARGIN_TOP = 20
MARGIN_BOTTOM = 20
MARGIN_LEFT = 30
MARGIN_RIGHT = 10
TEXT_W_MM = PAGE_W_MM - MARGIN_LEFT - MARGIN_RIGHT      # 170 мм
TEXT_W_TWIPS = int(TEXT_W_MM * 56.6929)                  # ≈ 9638


# --------------------------------------------------------------------------
#  низкоуровневые помощники
# --------------------------------------------------------------------------
def _set_run_font(run, size=None, bold=None, name=FONT):
    run.font.name = name
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn('w:rFonts'))
    if rfonts is None:
        rfonts = OxmlElement('w:rFonts')
        rpr.insert(0, rfonts)
    for attr in ('w:ascii', 'w:hAnsi', 'w:cs', 'w:eastAsia'):
        rfonts.set(qn(attr), name)
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    run.font.color.rgb = RGBColor(0, 0, 0)


def _fmt(par, first_line_mm=None, spacing=1.5, before=0, after=0,
         align=WD_ALIGN_PARAGRAPH.JUSTIFY, keep_next=False):
    pf = par.paragraph_format
    pf.line_spacing = spacing
    pf.space_before = Pt(before)
    pf.space_after = Pt(after)
    pf.alignment = align
    pf.first_line_indent = Mm(first_line_mm) if first_line_mm is not None else None
    pf.keep_with_next = keep_next
    pf.widow_control = True
    return par


def _add_field(par, instr, cached='1', size=None):
    """Вставляет поле Word (например PAGE) в абзац."""
    r1 = par.add_run()
    fc = OxmlElement('w:fldChar')
    fc.set(qn('w:fldCharType'), 'begin')
    r1._element.append(fc)
    r2 = par.add_run()
    it = OxmlElement('w:instrText')
    it.set(qn('xml:space'), 'preserve')
    it.text = ' %s ' % instr
    r2._element.append(it)
    r3 = par.add_run()
    fc2 = OxmlElement('w:fldChar')
    fc2.set(qn('w:fldCharType'), 'separate')
    r3._element.append(fc2)
    r4 = par.add_run(cached)
    r5 = par.add_run()
    fc3 = OxmlElement('w:fldChar')
    fc3.set(qn('w:fldCharType'), 'end')
    r5._element.append(fc3)
    for r in (r1, r2, r3, r4, r5):
        _set_run_font(r, size=size)


def _add_page_border(par):
    ppr = par._element.get_or_add_pPr()
    pbdr = OxmlElement('w:pBdr')
    bottom = OxmlElement('w:bottom')
    bottom.set(qn('w:val'), 'single')
    bottom.set(qn('w:sz'), '6')
    bottom.set(qn('w:space'), '1')
    bottom.set(qn('w:color'), '000000')
    pbdr.append(bottom)
    ppr.append(pbdr)


# --------------------------------------------------------------------------
#  документ и стили
# --------------------------------------------------------------------------
class PZDocument:
    def __init__(self):
        self.doc = Document()
        self.footnotes = []          # список текстов сносок в порядке появления
        self.toc = []                # [(level, title, anchor_text)]
        self._setup_styles()
        self._setup_page(self.doc.sections[0])

    # ---------------- стили ----------------
    def _setup_styles(self):
        styles = self.doc.styles
        normal = styles['Normal']
        normal.font.name = FONT
        normal.font.size = Pt(14)
        normal.font.color.rgb = RGBColor(0, 0, 0)
        rpr = normal.element.get_or_add_rPr()
        rfonts = rpr.find(qn('w:rFonts'))
        if rfonts is None:
            rfonts = OxmlElement('w:rFonts')
            rpr.insert(0, rfonts)
        for attr in ('w:ascii', 'w:hAnsi', 'w:cs', 'w:eastAsia'):
            rfonts.set(qn(attr), FONT)
        pf = normal.paragraph_format
        pf.line_spacing = 1.5
        pf.space_before = Pt(0)
        pf.space_after = Pt(0)
        # для совместимости с Word: язык по умолчанию русский
        lang = OxmlElement('w:lang')
        lang.set(qn('w:val'), 'ru-RU')
        lang.set(qn('w:eastAsia'), 'ru-RU')
        lang.set(qn('w:bidi'), 'ar-SA')
        rpr.append(lang)

    def _setup_page(self, section):
        section.page_width = Mm(PAGE_W_MM)
        section.page_height = Mm(PAGE_H_MM)
        section.top_margin = Mm(MARGIN_TOP)
        section.bottom_margin = Mm(MARGIN_BOTTOM)
        section.left_margin = Mm(MARGIN_LEFT)
        section.right_margin = Mm(MARGIN_RIGHT)
        section.header_distance = Mm(20)
        section.footer_distance = Mm(12.5)

    # ---------------- секции и колонтитулы ----------------
    def add_section(self, page_numbering=True):
        s = self.doc.add_section(WD_SECTION.NEW_PAGE)
        self._setup_page(s)
        s.footer.is_linked_to_previous = False
        s.header.is_linked_to_previous = False
        if page_numbering:
            f = s.footer.paragraphs[0]
            _fmt(f, first_line_mm=0, spacing=1.0, align=WD_ALIGN_PARAGRAPH.CENTER)
            _add_field(f, 'PAGE', size=14)
        return s

    # ---------------- абзацы ----------------
    def par(self, text='', first_line_mm=12.5, spacing=1.5, before=0, after=0,
            align=WD_ALIGN_PARAGRAPH.JUSTIFY, size=14, bold=False, keep_next=False,
            footnotes=True):
        p = self.doc.add_paragraph()
        _fmt(p, first_line_mm=first_line_mm, spacing=spacing, before=before,
             after=after, align=align, keep_next=keep_next)
        if text:
            self._write_rich(p, text, size=size, bold=bold, footnotes=footnotes)
        return p

    def _write_rich(self, p, text, size=14, bold=False, footnotes=True):
        """Пишет текст, разбирая маркеры [[FN: ...]]."""
        if not footnotes:
            r = p.add_run(text)
            _set_run_font(r, size=size, bold=bold)
            return
        pos = 0
        for m in re.finditer(r'\[\[FN:(.*?)\]\]', text, flags=re.S):
            if m.start() > pos:
                r = p.add_run(text[pos:m.start()])
                _set_run_font(r, size=size, bold=bold)
            self._add_footnote_ref(p, m.group(1).strip(), size=size)
            pos = m.end()
        if pos < len(text):
            r = p.add_run(text[pos:])
            _set_run_font(r, size=size, bold=bold)

    def _add_footnote_ref(self, p, text, size=14):
        self.footnotes.append(text)
        fid = len(self.footnotes)
        marker = '@@FN%05d@@' % fid
        r = p.add_run(marker)
        _set_run_font(r, size=size)
        return fid

    # ---------------- заголовки ----------------
    def structural_heading(self, title, new_page=True):
        """ВВЕДЕНИЕ, ЗАКЛЮЧЕНИЕ, СПИСОК..., ПРИЛОЖЕНИЕ — прописными, полужирным, по центру."""
        p = self.doc.add_paragraph()
        if new_page:
            p.paragraph_format.page_break_before = True
        _fmt(p, first_line_mm=0, spacing=1.0, before=0, after=18,
             align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
        r = p.add_run(title)
        _set_run_font(r, size=14, bold=True)
        self.toc.append((1, title, title))
        return p

    def chapter(self, title, new_page=True):
        p = self.doc.add_paragraph()
        if new_page:
            p.paragraph_format.page_break_before = True
        _fmt(p, first_line_mm=12.5, spacing=1.0, before=0, after=18,
             align=WD_ALIGN_PARAGRAPH.LEFT, keep_next=True)
        r = p.add_run(title)
        _set_run_font(r, size=14, bold=True)
        self.toc.append((1, title, title))
        return p

    def section_heading(self, title):
        p = self.doc.add_paragraph()
        _fmt(p, first_line_mm=12.5, spacing=1.0, before=18, after=12,
             align=WD_ALIGN_PARAGRAPH.LEFT, keep_next=True)
        r = p.add_run(title)
        _set_run_font(r, size=14, bold=True)
        self.toc.append((2, title, title))
        return p

    # ---------------- списки ----------------
    def bullets(self, items):
        for it in items:
            p = self.doc.add_paragraph()
            _fmt(p, first_line_mm=12.5, spacing=1.5, align=WD_ALIGN_PARAGRAPH.JUSTIFY)
            p.paragraph_format.left_indent = Mm(0)
            self._write_rich(p, '– ' + it)

    # ---------------- таблицы ----------------
    def table(self, spec):
        cap = self.doc.add_paragraph()
        _fmt(cap, first_line_mm=0, spacing=1.0, before=12, after=6,
             align=WD_ALIGN_PARAGRAPH.LEFT, keep_next=True)
        r = cap.add_run(spec['caption'])
        _set_run_font(r, size=14)

        n_cols = len(spec['header'])
        tbl = self.doc.add_table(rows=1, cols=n_cols)
        tbl.style = 'Table Grid'
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        tbl.autofit = False
        # жёсткая ширина таблицы
        tblpr = tbl._tbl.tblPr
        tblw = OxmlElement('w:tblW')
        tblw.set(qn('w:w'), str(int(sum(spec['widths']) * 56.6929)))
        tblw.set(qn('w:type'), 'dxa')
        tblpr.append(tblw)
        layout = OxmlElement('w:tblLayout')
        layout.set(qn('w:type'), 'fixed')
        tblpr.append(layout)
        cellmar = OxmlElement('w:tblCellMar')
        for side, w in (('left', 85), ('right', 85), ('top', 30), ('bottom', 30)):
            el = OxmlElement('w:%s' % side)
            el.set(qn('w:w'), str(w))
            el.set(qn('w:type'), 'dxa')
            cellmar.append(el)
        tblpr.append(cellmar)

        fs = spec.get('font', 12)
        hdr = tbl.rows[0]
        self._mark_header_row(hdr)
        for i, txt in enumerate(spec['header']):
            cell = hdr.cells[i]
            cell.width = Mm(spec['widths'][i])
            self._fill_cell(cell, txt, fs, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)

        for row in spec['rows']:
            tr = tbl.add_row()
            self._no_split(tr)
            for i, txt in enumerate(row):
                cell = tr.cells[i]
                cell.width = Mm(spec['widths'][i])
                al = WD_ALIGN_PARAGRAPH.CENTER if spec.get('center_cols') and i in spec['center_cols'] \
                    else WD_ALIGN_PARAGRAPH.LEFT
                if spec.get('numeric_cols') and i in spec['numeric_cols']:
                    al = WD_ALIGN_PARAGRAPH.CENTER
                self._fill_cell(cell, str(txt), fs, bold=False, align=al)

        # небольшие таблицы не разрываем; крупные допускают перенос с повтором шапки
        rows = tbl.rows
        keep = len(rows) <= 7
        for tr in (rows[:-1] if keep else []):
            for cell in tr.cells:
                for par in cell.paragraphs:
                    par.paragraph_format.keep_with_next = True

        if spec.get('note'):
            n = self.doc.add_paragraph()
            _fmt(n, first_line_mm=0, spacing=1.0, before=4, after=12,
                 align=WD_ALIGN_PARAGRAPH.LEFT)
            r = n.add_run(spec['note'])
            _set_run_font(r, size=12)
        else:
            sp = self.doc.add_paragraph()
            _fmt(sp, first_line_mm=0, spacing=1.0, before=0, after=6)
            for run in sp.runs:
                run.font.size = Pt(4)
        return tbl

    def _mark_header_row(self, row):
        trpr = row._tr.get_or_add_trPr()
        h = OxmlElement('w:tblHeader')
        trpr.append(h)
        self._no_split(row)
        # повторять шапку и на следующей странице
        self._fill_row_height(row)

    def _fill_row_height(self, row):
        pass

    def _no_split(self, row):
        trpr = row._tr.get_or_add_trPr()
        cs = OxmlElement('w:cantSplit')
        trpr.append(cs)

    def _fill_cell(self, cell, text, size, bold=False, align=WD_ALIGN_PARAGRAPH.LEFT):
        cell.paragraphs[0].text = ''
        lines = str(text).split('\n')
        for i, line in enumerate(lines):
            p = cell.paragraphs[0] if i == 0 else cell.add_paragraph()
            _fmt(p, first_line_mm=0, spacing=1.0, before=0, after=0, align=align)
            r = p.add_run(line)
            _set_run_font(r, size=size, bold=bold)

    # ---------------- рисунки ----------------
    def figure(self, path, caption, width_mm=150):
        p = self.doc.add_paragraph()
        _fmt(p, first_line_mm=0, spacing=1.0, before=12, after=6,
             align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
        r = p.add_run()
        r.add_picture(path, width=Mm(width_mm))
        cap = self.doc.add_paragraph()
        _fmt(cap, first_line_mm=0, spacing=1.0, before=0, after=12,
             align=WD_ALIGN_PARAGRAPH.CENTER)
        rr = cap.add_run(caption)
        _set_run_font(rr, size=14)

    def formula(self, markup, number):
        p = self.doc.add_paragraph()
        _fmt(p, first_line_mm=0, spacing=1.5, before=6, after=6,
             align=WD_ALIGN_PARAGRAPH.LEFT)
        p.paragraph_format.tab_stops.add_tab_stop(Mm(TEXT_W_MM / 2), WD_TAB_ALIGNMENT.CENTER)
        p.paragraph_format.tab_stops.add_tab_stop(Mm(TEXT_W_MM), WD_TAB_ALIGNMENT.RIGHT)
        r = p.add_run('\t')
        _set_run_font(r, size=14)
        self._write_formula_runs(p, markup)
        r = p.add_run('\t(%s)' % number)
        _set_run_font(r, size=14)

    def _write_formula_runs(self, p, markup):
        """Разбирает _{...} (нижний индекс) и ^{...} (верхний индекс)."""
        token = re.compile(r'([_^])\{([^}]*)\}')
        pos = 0
        for m in token.finditer(markup):
            if m.start() > pos:
                r = p.add_run(markup[pos:m.start()])
                _set_run_font(r, size=14)
            r = p.add_run(m.group(2))
            _set_run_font(r, size=14)
            r.font.subscript = (m.group(1) == '_')
            r.font.superscript = (m.group(1) == '^')
            pos = m.end()
        if pos < len(markup):
            r = p.add_run(markup[pos:])
            _set_run_font(r, size=14)

    # ---------------- содержание ----------------
    def toc_page(self, entries):
        """entries: [(level, title, page)] — уже с номерами страниц."""
        h = self.doc.add_paragraph()
        _fmt(h, first_line_mm=0, spacing=1.0, before=0, after=18,
             align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
        r = h.add_run('СОДЕРЖАНИЕ')
        _set_run_font(r, size=14, bold=True)
        for level, title, page in entries:
            p = self.doc.add_paragraph()
            _fmt(p, first_line_mm=0, spacing=1.5, before=0, after=0,
                 align=WD_ALIGN_PARAGRAPH.LEFT)
            ts = p.paragraph_format.tab_stops
            ts.add_tab_stop(Mm(TEXT_W_MM), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)
            if level == 2:
                p.paragraph_format.left_indent = Mm(8)
            r = p.add_run(title)
            _set_run_font(r, size=14)
            rr = p.add_run('\t%s' % page)
            _set_run_font(rr, size=14)

    # ---------------- приложения ----------------
    def appendix_title(self, text):
        p = self.doc.add_paragraph()
        _fmt(p, first_line_mm=0, spacing=1.0, before=0, after=18,
             align=WD_ALIGN_PARAGRAPH.CENTER, keep_next=True)
        r = p.add_run(text)
        _set_run_font(r, size=14, bold=True)
        return p

    def code_head(self, text):
        p = self.doc.add_paragraph()
        _fmt(p, first_line_mm=0, spacing=1.0, before=6, after=4,
             align=WD_ALIGN_PARAGRAPH.LEFT, keep_next=True)
        r = p.add_run(text)
        _set_run_font(r, size=12)

    # ---------------- список источников ----------------
    def source_item(self, text):
        p = self.doc.add_paragraph()
        _fmt(p, first_line_mm=0, spacing=1.5, before=0, after=0,
             align=WD_ALIGN_PARAGRAPH.JUSTIFY)
        p.paragraph_format.left_indent = Mm(8)
        p.paragraph_format.first_line_indent = Mm(-8)
        self._write_rich(p, text)

    # ---------------- листинг кода ----------------
    def code_block(self, text, size=8):
        for line in text.rstrip('\n').split('\n'):
            p = self.doc.add_paragraph()
            _fmt(p, first_line_mm=0, spacing=1.0, before=0, after=0,
                 align=WD_ALIGN_PARAGRAPH.LEFT)
            p.paragraph_format.left_indent = Mm(0)
            r = p.add_run(line if line else ' ')
            _set_run_font(r, size=size, name=MONO)

    # ---------------- сохранение ----------------
    def save(self, path):
        self.doc.save(path)
        inject_footnotes(path, self.footnotes)


# --------------------------------------------------------------------------
#  подстрочные сноски: правка docx после сохранения
# --------------------------------------------------------------------------
FOOTNOTES_CT = ('application/vnd.openxmlformats-officedocument'
                '.wordprocessingml.footnotes+xml')
FOOTNOTES_REL = ('http://schemas.openxmlformats.org/officeDocument/2006/'
                 'relationships/footnotes')
W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'


def _footnote_runs_xml(text):
    """Экранирует текст сноски, сохраняя простые переносы."""
    from xml.sax.saxutils import escape
    return escape(text)


def _build_footnotes_xml(texts):
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<w:footnotes xmlns:w="%s">' % W_NS,
        '<w:footnote w:type="separator" w:id="-1"><w:p><w:pPr>'
        '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
        '</w:pPr><w:r><w:separator/></w:r></w:p></w:footnote>',
        '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:pPr>'
        '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
        '</w:pPr><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>',
    ]
    for i, t in enumerate(texts, start=1):
        parts.append(
            '<w:footnote w:id="%d"><w:p><w:pPr>'
            '<w:pStyle w:val="FootnoteText"/>'
            '<w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>'
            '<w:ind w:firstLine="0"/><w:jc w:val="both"/>'
            '</w:pPr>'
            '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>'
            '<w:footnoteRef/></w:r>'
            '<w:r><w:rPr><w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" '
            'w:cs="Times New Roman"/><w:sz w:val="20"/><w:szCs w:val="20"/></w:rPr>'
            '<w:t xml:space="preserve"> %s</w:t></w:r>'
            '</w:p></w:footnote>' % (i, _footnote_runs_xml(t)))
    parts.append('</w:footnotes>')
    return ''.join(parts)


FOOTNOTE_STYLES = (
    '<w:style w:type="paragraph" w:styleId="FootnoteText">'
    '<w:name w:val="footnote text"/><w:basedOn w:val="Normal"/>'
    '<w:link w:val="FootnoteTextChar"/><w:uiPriority w:val="99"/><w:semiHidden/>'
    '<w:pPr><w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>'
    '<w:ind w:firstLine="0"/><w:jc w:val="both"/></w:pPr>'
    '<w:rPr><w:sz w:val="20"/><w:szCs w:val="20"/></w:rPr></w:style>'
    '<w:style w:type="character" w:customStyle="1" w:styleId="FootnoteTextChar">'
    '<w:name w:val="Footnote Text Char"/><w:basedOn w:val="DefaultParagraphFont"/>'
    '<w:link w:val="FootnoteText"/><w:uiPriority w:val="99"/><w:semiHidden/>'
    '<w:rPr><w:sz w:val="20"/><w:szCs w:val="20"/></w:rPr></w:style>'
    '<w:style w:type="character" w:styleId="FootnoteReference">'
    '<w:name w:val="footnote reference"/><w:basedOn w:val="DefaultParagraphFont"/>'
    '<w:uiPriority w:val="99"/><w:semiHidden/>'
    '<w:rPr><w:vertAlign w:val="superscript"/></w:rPr></w:style>'
)


def inject_footnotes(path, texts):
    """Переписывает docx: добавляет word/footnotes.xml и ссылки на сноски."""
    if not texts:
        return
    tmpdir = tempfile.mkdtemp()
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            z.extractall(tmpdir)
        doc_path = os.path.join(tmpdir, 'word', 'document.xml')
        with open(doc_path, encoding='utf-8') as f:
            xml = f.read()
        for i in range(1, len(texts) + 1):
            marker = '@@FN%05d@@' % i
            pat = re.compile(r'<w:r>(?:(?!</w:r>).)*?' + re.escape(marker) +
                             r'(?:(?!</w:r>).)*?</w:r>', re.S)
            repl = ('<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>'
                    '<w:footnoteReference w:id="%d"/></w:r>' % i)
            xml, n = pat.subn(repl, xml)
            if n != 1:
                raise RuntimeError('не найдена ссылка на сноску %d (найдено %d)' % (i, n))
        with open(doc_path, 'w', encoding='utf-8') as f:
            f.write(xml)

        # word/footnotes.xml
        with open(os.path.join(tmpdir, 'word', 'footnotes.xml'), 'w', encoding='utf-8') as f:
            f.write(_build_footnotes_xml(texts))

        # [Content_Types].xml
        ct_path = os.path.join(tmpdir, '[Content_Types].xml')
        with open(ct_path, encoding='utf-8') as f:
            ct = f.read()
        if 'footnotes+xml' not in ct:
            ct = ct.replace('</Types>',
                            '<Override PartName="/word/footnotes.xml" '
                            'ContentType="%s"/></Types>' % FOOTNOTES_CT)
            with open(ct_path, 'w', encoding='utf-8') as f:
                f.write(ct)

        # word/_rels/document.xml.rels
        rels_path = os.path.join(tmpdir, 'word', '_rels', 'document.xml.rels')
        with open(rels_path, encoding='utf-8') as f:
            rels = f.read()
        if 'footnotes.xml' not in rels:
            ids = [int(m) for m in re.findall(r'Id="rId(\d+)"', rels)]
            new_id = 'rId%d' % (max(ids) + 1 if ids else 1)
            rels = rels.replace('</Relationships>',
                                '<Relationship Id="%s" Type="%s" Target="footnotes.xml"/>'
                                '</Relationships>' % (new_id, FOOTNOTES_REL))
            with open(rels_path, 'w', encoding='utf-8') as f:
                f.write(rels)

        # стили
        styles_path = os.path.join(tmpdir, 'word', 'styles.xml')
        with open(styles_path, encoding='utf-8') as f:
            styles = f.read()
        if 'FootnoteText' not in styles:
            styles = styles.replace('</w:styles>', FOOTNOTE_STYLES + '</w:styles>')
            with open(styles_path, 'w', encoding='utf-8') as f:
                f.write(styles)

        # пересборка архива (порядок частей сохраняем, дубликаты исключаем)
        order = []
        for name in names:
            if name not in order:
                order.append(name)
        if 'word/footnotes.xml' not in order:
            idx = order.index('word/document.xml') + 1 if 'word/document.xml' in order else len(order)
            order.insert(idx, 'word/footnotes.xml')
        tmp_out = path + '.tmp'
        with zipfile.ZipFile(tmp_out, 'w', zipfile.ZIP_DEFLATED) as z:
            for name in order:
                full = os.path.join(tmpdir, name)
                if os.path.exists(full):
                    z.write(full, name)
        shutil.move(tmp_out, path)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
#  конвертация и измерение
# --------------------------------------------------------------------------
def to_pdf(docx_path, outdir):
    subprocess.run(['soffice', '-env:UserInstallation=file:///tmp/lo_profile', '--headless', '--norestore', '--convert-to', 'pdf',
                    '--outdir', outdir, docx_path],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    pdf = os.path.join(outdir, os.path.splitext(os.path.basename(docx_path))[0] + '.pdf')
    return pdf


def pdf_pages(pdf_path):
    out = subprocess.run(['pdfinfo', pdf_path], capture_output=True, text=True).stdout
    m = re.search(r'Pages:\s+(\d+)', out)
    return int(m.group(1))


def page_texts(pdf_path):
    """Возвращает список текстов страниц (1-based индекс = номер страницы)."""
    n = pdf_pages(pdf_path)
    res = []
    for i in range(1, n + 1):
        out = subprocess.run(['pdftotext', '-layout', '-f', str(i), '-l', str(i),
                              pdf_path, '-'], capture_output=True, text=True).stdout
        res.append(out)
    return res


def normalize(s):
    s = s.lower().replace('ё', 'е')
    s = re.sub(r'[^0-9a-zа-я]+', '', s)
    return s


def find_toc_pages(pdf_path, toc):
    """toc: [(level, title, anchor)] -> [(level, title, page)]."""
    texts = page_texts(pdf_path)
    norm_pages = [normalize(t) for t in texts]
    result = []
    start = 2  # титул (1) и содержание (2) пропускаем
    for level, title, anchor in toc:
        key = normalize(anchor)
        page = None
        for idx in range(start, len(norm_pages)):
            if key and key in norm_pages[idx]:
                page = idx + 1
                break
        if page is None:
            page = ''
        result.append((level, title, page))
    return result
