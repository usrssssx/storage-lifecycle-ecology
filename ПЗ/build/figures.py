# -*- coding: utf-8 -*-
"""Генерация рисунков для ПЗ через Graphviz (шрифт Times New Roman, ч/б гамма)."""
import os
import subprocess

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(BASE, 'figures')

HEAD = '''digraph G {{
 graph [rankdir={rankdir}, bgcolor="white", pad=0.10, nodesep={nodesep},
        ranksep={ranksep}, fontname="Times New Roman", dpi=220, splines={splines}];
 node [shape=box, style="filled", fillcolor="white", color="#333333",
       fontname="Times New Roman", fontsize={fontsize}, penwidth=0.8,
       margin="0.12,0.06"];
 edge [color="#333333", penwidth=0.9, arrowsize=0.7, fontname="Times New Roman",
       fontsize={fontsize}];
'''

GRAPHS = {}

# ---------------------------------------------------------------- рисунок 1.1
GRAPHS['fig1-1'] = HEAD.format(rankdir='TB', nodesep=0.18, ranksep=0.34,
                               splines='spline', fontsize=10.5) + '''
 node [width=4.3];
 n1 [label="Источники токсичности: жизненный цикл оборудования хранения", fillcolor="#e8e8e8"];
 n2 [label="Сбор и нормализация метаданных: инвентаризация, события, телеметрия"];
 n3 [label="Расчёт метрик четырёх групп: объём, избыточность, актуальность, качество"];
 n4 [label="Интегральный индекс экологичности E и анализ чувствительности", fillcolor="#e8e8e8"];
 n5 [label="Рекомендации и управляющие воздействия: retention, дедупликация, валидация"];
 n1 -> n2 -> n3 -> n4 -> n5;
 n5 -> n3 [style=dashed, constraint=false, tailport=e, headport=e,
          label=" пересчёт после устранения\n выявленных проблем", fontsize=9];
}
'''

GRAPHS['fig1-2'] = HEAD.format(rankdir='TB', nodesep=0.14, ranksep=0.30,
                               splines='spline', fontsize=9.5) + '''
 node [width=2.55, height=0.62];
 s1 [label="1. Планирование\nи закупка", fillcolor="#e8e8e8"];
 s2 [label="2. Ввод\nв эксплуатацию", fillcolor="#e8e8e8"];
 s3 [label="3. Эксплуатация\nи мониторинг", fillcolor="#e8e8e8"];
 s4 [label="4. Модернизация\nи обслуживание", fillcolor="#e8e8e8"];
 s5 [label="5. Вывод\nиз эксплуатации", fillcolor="#e8e8e8"];
 s1 -> s2 -> s3 -> s4 -> s5;
 d1 [label="заявка, спецификация, договор,\nцена, гарантийный срок", style="filled,dashed", fillcolor="#f7f7f7", fontsize=8.5, width=3.4];
 d2 [label="инвентарный и серийный номера,\nразмещение, дата ввода, ёмкость", style="filled,dashed", fillcolor="#f7f7f7", fontsize=8.5, width=3.4];
 d3 [label="снимки ёмкости, SMART-предупреждения,\nпростои, даты обращений, контрольные суммы", style="filled,dashed", fillcolor="#f7f7f7", fontsize=8.5, width=3.4];
 d4 [label="работы ТО, замены компонентов,\nрасходы, перенос данных", style="filled,dashed", fillcolor="#f7f7f7", fontsize=8.5, width=3.4];
 d5 [label="акт списания, подтверждение очистки\nносителя, остаточная стоимость", style="filled,dashed", fillcolor="#f7f7f7", fontsize=8.5, width=3.4];
 s1 -> d1 [style=dotted, arrowhead=none];
 s2 -> d2 [style=dotted, arrowhead=none];
 s3 -> d3 [style=dotted, arrowhead=none];
 s4 -> d4 [style=dotted, arrowhead=none];
 s5 -> d5 [style=dotted, arrowhead=none];
 {rank=same; s1; d1;}
 {rank=same; s2; d2;}
 {rank=same; s3; d3;}
 {rank=same; s4; d4;}
 {rank=same; s5; d5;}
}
'''


# ---------------------------------------------------------------- рисунок 2.1
GRAPHS['fig2-1'] = HEAD.format(rankdir='LR', nodesep=0.30, ranksep=0.55,
                               splines='spline', fontsize=10) + r"""
 node [shape=plaintext, fontname="Times New Roman"];
 client [label=<
<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="0" CELLPADDING="4" COLOR="#333333">
<TR><TD BGCOLOR="#e8e8e8" ALIGN="CENTER"><B>Клиент: браузер</B></TD></TR>
<TR><TD ALIGN="LEFT">Страницы Jinja2</TD></TR>
<TR><TD ALIGN="LEFT">Bootstrap 5</TD></TR>
<TR><TD ALIGN="LEFT">Chart.js</TD></TR>
<TR><TD ALIGN="LEFT">Формы с CSRF</TD></TR>
<TR><TD ALIGN="LEFT">Запросы по HTTP</TD></TR>
</TABLE>>];
 server [label=<
<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="0" CELLPADDING="4" COLOR="#333333">
<TR><TD BGCOLOR="#e8e8e8" ALIGN="CENTER"><B>Сервер: Flask 3</B></TD></TR>
<TR><TD ALIGN="LEFT">Blueprints: 10 модулей</TD></TR>
<TR><TD ALIGN="LEFT">Сервисы: metrics,</TD></TR>
<TR><TD ALIGN="LEFT">importers, retention,</TD></TR>
<TR><TD ALIGN="LEFT">backup, cost</TD></TR>
<TR><TD ALIGN="LEFT">security, audit, models</TD></TR>
</TABLE>>];
 sqlite [label=<
<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="0" CELLPADDING="4" COLOR="#333333">
<TR><TD BGCOLOR="#e8e8e8" ALIGN="CENTER"><B>SQLite</B></TD></TR>
<TR><TD ALIGN="LEFT">учётные данные</TD></TR>
<TR><TD ALIGN="LEFT">11 таблиц</TD></TR>
<TR><TD ALIGN="LEFT">SQLAlchemy 2.x</TD></TR>
<TR><TD ALIGN="LEFT"> </TD></TR>
<TR><TD ALIGN="LEFT"> </TD></TR>
</TABLE>>];
 mongo [label=<
<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="0" CELLPADDING="4" COLOR="#333333">
<TR><TD BGCOLOR="#e8e8e8" ALIGN="CENTER"><B>MongoDB</B></TD></TR>
<TR><TD ALIGN="LEFT">телеметрия</TD></TR>
<TR><TD ALIGN="LEFT">метаданные</TD></TR>
<TR><TD ALIGN="LEFT">история метрик</TD></TR>
<TR><TD ALIGN="LEFT">PyMongo</TD></TR>
<TR><TD ALIGN="LEFT"> </TD></TR>
</TABLE>>];
 client -> server [label=" HTTP", fontsize=9];
 server -> sqlite [label=" ORM", fontsize=9];
 server -> mongo [label=" драйвер", fontsize=9];
 {rank=same; sqlite; mongo;}
}
"""
# ---------------------------------------------------------------- рисунок 2.2
GRAPHS['fig2-2'] = HEAD.format(rankdir='LR', nodesep=0.22, ranksep=0.42,
                               splines='spline', fontsize=10.5) + """
 node [shape=box, style="filled", fillcolor="#e8e8e8", fontsize=10.5, width=1.75, height=0.42, margin="0.06,0.03"];
 recent [label="", style="invis", width=0.01, height=0.01];
 users [label="users"];
 loc [label="storage_locations"];
 types [label="storage_types"];
 assets [label="storage_assets", fillcolor="#d9d9d9", width=2.05, height=0.52];
 events [label="lifecycle_events"];
 maint [label="maintenance_records"];
 audit [label="audit_log"];
 delreq [label="deletion_requests"];
 svc [label="app_settings\nretention_rules\nimport_batches", style="filled,dashed", fillcolor="#f7f7f7", fontsize=9];
 types -> assets [label="1 : M", fontsize=9];
 loc -> assets [label="1 : M", fontsize=9];
 users -> events [label="1 : M", fontsize=9];
 assets -> events [label="1 : M", fontsize=9];
 assets -> maint [label="1 : M", fontsize=9];
 users -> audit [label="1 : M", fontsize=9];
 assets -> delreq [label="1 : M", fontsize=9];
 recent -> assets [style=invis];
 {rank=same; users; types; loc;}
 {rank=same; events; maint; audit; delreq;}
 {rank=same; svc;}
}
"""

def render(name, dot_src):
    os.makedirs(OUT, exist_ok=True)
    dot_path = os.path.join('/tmp', name + '.dot')
    png_path = os.path.join(OUT, name + '.png')
    with open(dot_path, 'w', encoding='utf-8') as f:
        f.write(dot_src)
    subprocess.run(['dot', '-Tpng', dot_path, '-o', png_path], check=True)
    return png_path


def main(names=None):
    for name, src in GRAPHS.items():
        if names and name not in names:
            continue
        p = render(name, src)
        print('ok:', p)


if __name__ == '__main__':
    import sys
    main(sys.argv[1:] or None)
