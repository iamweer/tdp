"""Word del informe general de horas por empleado.

Llena la plantilla ``static/report/general_hours_report.docx`` (portada,
encabezados, pies, estilos y textos fijos del informe de referencia) con los
datos ya calculados por ``project.general.hours.report.wizard``.
"""

import io
import re
import zipfile
from xml.sax.saxutils import escape

from odoo.tools import file_open

TEMPLATE = "project_custom_extension/static/report/general_hours_report.docx"
TABLE_WIDTH = 9070
INDEX_BOOKMARK = "indice_empleados"
LOW_OCCUPANCY = 50

NAVY, INDIGO, GREY, LIGHT_GREY = "0D0A30", "2B229D", "595959", "7F7F7F"
MONTH_FILL, CARD_FILL, LOW_COLOR = "ECEAFA", "F4F3FA", "EE0000"
# Colores de la grilla de horas de Odoo
GRID_MUTED, GRID_DANGER, GRID_HOLIDAY = "ADB5BD", "DC3545", "28A745"
GRID_WEEKEND_FILL, GRID_HOLIDAY_FILL = "F3F4F6", "E6F6EA"

_CONTROL_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def format_hour_minutes(hours):
    """Horas y minutos con punto de miles: 1.550:26."""
    minutes = round(hours * 60)
    return f"{minutes // 60:,}".replace(",", ".") + f":{minutes % 60:02d}"


def format_share(value, total):
    """Porcentaje: 33 %, 9,7 %, 0 %; raya si no hay base."""
    if not total:
        return "—"
    share = value / total * 100
    if not share:
        return "0 %"
    if share < 10:
        return f"{share:.1f}".replace(".", ",") + " %"
    return f"{share:.0f} %"


def join_names(names, conjunction="y"):
    names = list(names)
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} {conjunction} {names[-1]}"


def _escape(text):
    return escape(_CONTROL_CHARS.sub("", str(text)))


def run(text, size=24, bold=False, color=None, underline=False):
    properties = "<w:b/><w:bCs/>" if bold else ""
    if color:
        properties += f'<w:color w:val="{color}"/>'
    properties += f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>'
    if underline:
        properties += '<w:u w:val="single"/>'
    return (
        f'<w:r><w:rPr>{properties}</w:rPr><w:t xml:space="preserve">{_escape(text)}</w:t></w:r>'
    )


def rich(parts, size=24):
    """Tramos de texto; los que van en tupla salen en negrita."""
    return "".join(
        run(part[0], size, bold=True) if isinstance(part, tuple) else run(part, size)
        for part in parts
    )


def paragraph(parts):
    return (
        '<w:p><w:pPr><w:spacing w:before="120" w:after="120" w:line="259" w:lineRule="auto"/>'
        f'<w:ind w:left="0" w:firstLine="0"/></w:pPr>{rich(parts)}</w:p>'
    )


def small_paragraph(text, align="left"):
    return (
        '<w:p><w:pPr><w:spacing w:after="160" w:line="259" w:lineRule="auto"/>'
        f'<w:ind w:left="0" w:firstLine="0"/><w:jc w:val="{align}"/></w:pPr>'
        f"{run(text, 18, color=GREY)}</w:p>"
    )


def spacer(after=120):
    return f'<w:p><w:pPr><w:spacing w:after="{after}"/></w:pPr></w:p>'


def bullet(parts):
    return (
        '<w:p><w:pPr><w:pStyle w:val="ListParagraph"/><w:numPr><w:ilvl w:val="0"/>'
        '<w:numId w:val="4"/></w:numPr><w:spacing w:before="60" w:after="60" w:line="259" '
        f'w:lineRule="auto"/></w:pPr>{rich(parts)}</w:p>'
    )


def link(text, anchor, size):
    return (
        f'<w:hyperlink w:anchor="{anchor}" w:history="1">'
        f"{run(text, size, color=INDIGO, underline=True)}</w:hyperlink>"
    )


def cell(content, width, align="left", fill=None, span=1, margins=(80, 110)):
    vertical, horizontal = margins
    borders = "".join(
        f'<w:{side} w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
        for side in ("top", "left", "bottom", "right")
    )
    if isinstance(content, str):
        content = [content]
    paragraphs = "".join(
        '<w:p><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
        f'<w:ind w:left="0" w:firstLine="0"/><w:jc w:val="{align}"/></w:pPr>{item}</w:p>'
        for item in content
    )
    return (
        f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/>'
        + (f'<w:gridSpan w:val="{span}"/>' if span > 1 else "")
        + f"<w:tcBorders>{borders}</w:tcBorders>"
        + (f'<w:shd w:val="clear" w:color="auto" w:fill="{fill}"/>' if fill else "")
        + f'<w:tcMar><w:top w:w="{vertical}" w:type="dxa"/>'
        f'<w:left w:w="{horizontal}" w:type="dxa"/>'
        f'<w:bottom w:w="{vertical}" w:type="dxa"/>'
        f'<w:right w:w="{horizontal}" w:type="dxa"/></w:tcMar>'
        f'<w:vAlign w:val="center"/></w:tcPr>{paragraphs}</w:tc>'
    )


def row(cells, header=False):
    return (
        "<w:tr><w:trPr><w:cantSplit/>" + ("<w:tblHeader/>" if header else "")
        + f"</w:trPr>{''.join(cells)}</w:tr>"
    )


def table(widths, rows):
    grid = "".join(f'<w:gridCol w:w="{width}"/>' for width in widths)
    return (
        f'<w:tbl><w:tblPr><w:tblW w:w="{sum(widths)}" w:type="dxa"/>'
        '<w:tblLayout w:type="fixed"/><w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" '
        'w:firstColumn="1" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/></w:tblPr>'
        f"<w:tblGrid>{grid}</w:tblGrid>{''.join(rows)}</w:tbl>"
    )


class GeneralHoursReportDocx:
    def __init__(self, data):
        self.data = data
        self.months = data["months"]
        self.employees = data["employees"]
        self.bookmarks = 0
        self.headings = []

    def render(self):
        body = self._body()
        replacements = {
            "{{COMPANY}}": _escape(self.data["company_title"]),
            "{{DATE}}": self.data["date"].strftime("%d / %m / %Y"),
            "{{DOCUMENT}}": _escape(self.data["document"]),
        }
        marker = "<w:p><w:r><w:t>{{%s}}</w:t></w:r></w:p>"
        output = io.BytesIO()
        with file_open(TEMPLATE, "rb") as template_file, \
                zipfile.ZipFile(template_file) as template, \
                zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as document:
            for name in template.namelist():
                content = template.read(name)
                if name == "word/document.xml":
                    text = content.decode()
                    for key, value in replacements.items():
                        text = text.replace(key, value)
                    text = text.replace(marker % "TOC", self._contents())
                    content = text.replace(marker % "BODY", body).encode()
                elif name == "word/settings.xml":
                    # Word fills the page numbers of the contents when opening.
                    content = content.replace(
                        b"<w:footnotePr", b'<w:updateFields w:val="true"/><w:footnotePr', 1,
                    )
                document.writestr(name, content)
        return output.getvalue()

    # ------------------------------------------------------------------
    # Bloques
    # ------------------------------------------------------------------

    def _heading(self, text, level=1, bookmark=None, new_page=False):
        self.bookmarks += 1
        name = bookmark or f"_Toc9{self.bookmarks:07d}"
        if level == 1:
            self.headings.append((text, name))
        # Far from the ids of the template.
        number = 1000 + self.bookmarks
        return (
            f'<w:p><w:pPr><w:pStyle w:val="Heading{level}"/>'
            # A paragraph with a break would leave a blank page after a full one.
            + ("<w:pageBreakBefore/>" if new_page else "") + "</w:pPr>"
            f'<w:bookmarkStart w:id="{number}" w:name="{name}"/>'
            f"<w:r><w:t>{_escape(text)}</w:t></w:r>"
            f'<w:bookmarkEnd w:id="{number}"/></w:p>'
        )

    def _contents(self):
        """Tabla de contenido: un campo que Word actualiza al abrir."""
        headings = [
            ("Introducción Presentación Documento de Entrega", "_Toc238559693"), *self.headings,
        ]

        def field(kind):
            return f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>'

        paragraphs = []
        for index, (text, anchor) in enumerate(headings):
            start = (
                field("begin")
                + '<w:r><w:instrText xml:space="preserve"> TOC \\z \\o "1-1" \\u \\h </w:instrText>'
                "</w:r>" + field("separate")
            ) if not index else ""
            end = field("end") if index == len(headings) - 1 else ""
            paragraphs.append(
                '<w:p><w:pPr><w:pStyle w:val="TOC1"/><w:tabs><w:tab w:val="right" w:leader="dot" '
                f'w:pos="9064"/></w:tabs></w:pPr>{start}'
                f'<w:hyperlink w:anchor="{anchor}" w:history="1">'
                f'<w:r><w:rPr><w:rStyle w:val="Hyperlink"/></w:rPr><w:t>{_escape(text)}</w:t></w:r>'
                "<w:r><w:tab/></w:r>" + field("begin")
                + f'<w:r><w:instrText xml:space="preserve"> PAGEREF {anchor} \\h </w:instrText>'
                "</w:r>" + field("separate") + "<w:r><w:t xml:space=\"preserve\"> </w:t></w:r>"
                + field("end") + f"</w:hyperlink>{end}</w:p>"
            )
        return "".join(paragraphs)

    @property
    def _compact(self):
        """Más de dos meses necesitan letra y márgenes menores."""
        return len(self.months) > 2

    def _head_row(self, labels, widths, aligns):
        size, margins = (15, (60, 50)) if self._compact else (19, (80, 110))
        return row([
            cell(run(text, size, bold=True, color="FFFFFF"), width, align, NAVY, margins=margins)
            for text, width, align in zip(labels, widths, aligns)
        ], header=True)

    def _body_cell(self, text, width, align="left", bold=False, color=None):
        size, margins = (16, (60, 50)) if self._compact else (20, (80, 110))
        return cell(run(text, size, bold=bold, color=color), width, align, margins=margins)

    def _month_columns(self, fixed, first, second):
        """Anchos de dos columnas por mes y lo que sobra para la primera."""
        if self._compact:
            available = TABLE_WIDTH - 1900 - sum(fixed)
            width = available // (2 * len(self.months))
            first = second = width
        widths = [first, second] * len(self.months)
        return [TABLE_WIDTH - sum(fixed) - sum(widths), *fixed, *widths]

    def _team(self):
        hours = [
            sum(employee["months"][index]["hours"] for employee in self.employees)
            for index in range(len(self.months))
        ]
        capacity = [
            sum(employee["months"][index]["capacity"] for employee in self.employees)
            for index in range(len(self.months))
        ]
        return hours, capacity

    def _month_long(self, month, bold=False):
        return f"{month['name']} de {month['year']}{month['partial_long']}"

    def _workday_text(self):
        """«168 h en octubre y 144 h en noviembre al 27»."""
        return join_names(
            f"{month['workday_hours']:g} h en {month['name']}{month['partial_short']}"
            for month in self.months
        )

    # ------------------------------------------------------------------
    # Contenido
    # ------------------------------------------------------------------

    def _body(self):
        parts = [
            self._objective(), self._summary(), self._companies(), self._projects(),
            self._index(), self._detail(),
        ]
        if self.data["observations"]:
            parts.append(self._heading("Observaciones"))
            parts += [bullet(item) for item in self.data["observations"]]
            parts.append(spacer(60))
        if self.data["evidence"]:
            parts.append(self._evidence())
        parts.append(self._heading("Fuente"))
        parts.append(paragraph(self.data["source"]))
        return "".join(parts)

    def _objective(self):
        parts = [
            "Presentar las horas de trabajo registradas en el sistema de proyectos (Odoo) por "
            f"cada empleado {self.data['company_scope']} en ",
        ]
        for index, month in enumerate(self.months):
            if index:
                parts.append(" y " if index == len(self.months) - 1 else ", ")
            parts.append((self._month_long(month),))
        parts.append(
            ", con el porcentaje de ocupación en cada proyecto que maneja. El informe incluye un "
            "índice con enlaces a la sección de cada empleado"
            + (" y el registro diario de Odoo como evidencia." if self.data["evidence"] else ".")
        )
        return self._heading("Objetivo") + paragraph(parts)

    def _summary(self):
        hours, capacity = self._team()
        cards = [
            (
                format_hour_minutes(hours[index]), f"Horas {month['name']}",
                f"{format_share(hours[index], capacity[index])} "
                + (month["card_partial"] or "de ocupación"),
            )
            for index, month in enumerate(self.months)
        ]
        cards.append((str(len(self.employees)), "Empleados", self.data["company_label"]))
        cards.append(
            (str(len(self.data["projects"])), "Proyectos", "con horas en el periodo")
        )
        width = TABLE_WIDTH // len(cards)
        widths = [width] * (len(cards) - 1)
        widths.append(TABLE_WIDTH - sum(widths))
        size = 40 if len(cards) < 5 else 28
        content = row([
            cell([
                run(value, size, bold=True, color=INDIGO), run(label, 19, bold=True, color=NAVY),
                run(note, 17, color=GREY),
            ], card_width, "center", CARD_FILL, margins=(140, 110 if size == 40 else 50))
            for (value, label, note), card_width in zip(cards, widths)
        ])

        text = [
            "Las horas de este informe son ", ("horas trabajadas en proyectos",), ".",
        ]
        holidays = [month["holidays_text"] for month in self.months if month["holidays_text"]]
        if holidays:
            text.append(
                " No incluyen las horas por día festivo que Odoo asigna automáticamente a cada "
                f"empleado ({'; '.join(holidays)})."
            )
        text.append(" La jornada disponible es de ")
        for index, month in enumerate(self.months):
            if index:
                text.append(" y " if index == len(self.months) - 1 else ", ")
            days = month["workdays"]
            text.append((f"{month['workday_hours']:g} h en {month['name']}",))
            text.append(
                f"{month['partial_short']} ({days} {'día hábil' if days == 1 else 'días hábiles'})"
            )
        text.append(".")
        return (
            self._heading("Resumen general") + table(widths, [content]) + spacer(160)
            + paragraph(text)
        )

    def _companies(self):
        widths = self._month_columns([1200], 1300, 1335)
        aligns = ["left", "center"] + ["right"] * (2 * len(self.months))
        labels = ["Empresa", "Empleados"]
        for month in self.months:
            labels += [f"{month['short']}. horas", f"{month['short']}. ocupación"]
        rows = [self._head_row(labels, widths, aligns)]
        groups = {}
        for employee in self.employees:
            groups.setdefault(employee["company_type"], []).append(employee)
        lines = [
            (label, groups[key], False)
            for key, label in (
                ("tdp", "TDP"), ("abi", "ABI"), (False, "Sin etiqueta de empresa"),
            ) if key in groups
        ]
        for label, employees, bold in [*lines, ("Total", self.employees, True)]:
            values = [label, str(len(employees))]
            for index in range(len(self.months)):
                hours = sum(employee["months"][index]["hours"] for employee in employees)
                capacity = sum(employee["months"][index]["capacity"] for employee in employees)
                values += [format_hour_minutes(hours), format_share(hours, capacity)]
            rows.append(row([
                self._body_cell(value, width, align, bold)
                for value, width, align in zip(values, widths, aligns)
            ]))
        return self._heading("Ocupación por empresa", 2) + table(widths, rows) + spacer()

    def _projects(self):
        widths = self._month_columns([], 1322, 1060)
        aligns = ["left"] + ["right"] * (2 * len(self.months))
        labels = ["Proyecto"]
        for month in self.months:
            labels += [f"{month['short']}. horas", f"% {month['short'].lower()}."]
        totals = [
            sum(project["hours"][index] for project in self.data["projects"])
            for index in range(len(self.months))
        ]
        rows = [self._head_row(labels, widths, aligns)]
        for project in self.data["projects"]:
            values = [project["name"]]
            for hours, total in zip(project["hours"], totals):
                values += (
                    [format_hour_minutes(hours), format_share(hours, total)] if hours
                    else ["—", "—"]
                )
            rows.append(row([
                self._body_cell(value, width, align)
                for value, width, align in zip(values, widths, aligns)
            ]))
        count = len(self.data["projects"])
        values = [f"Total ({count} {'proyecto' if count == 1 else 'proyectos'})"]
        for total in totals:
            values += [format_hour_minutes(total), format_share(total, total)]
        rows.append(row([
            self._body_cell(value, width, align, bold=True)
            for value, width, align in zip(values, widths, aligns)
        ]))
        return (
            self._heading("Horas por proyecto", 2) + table(widths, rows) + spacer()
            + small_paragraph(
                "Porcentaje sobre el total de horas trabajadas del equipo en cada mes."
            )
        )

    def _index(self):
        widths = self._month_columns([1200], 1150, 1135)
        aligns = ["left", "center"] + ["right"] * (2 * len(self.months))
        labels = ["Empleado", "Empresa"]
        for month in self.months:
            labels += [f"{month['short']}. horas", f"{month['short']}. ocupación"]
        size, margins = (16, (60, 50)) if self._compact else (20, (80, 110))
        rows = [self._head_row(labels, widths, aligns)]
        for number, employee in enumerate(self.employees, 1):
            cells = [
                cell(link(employee["name"], f"emp_{number:02d}", size), widths[0],
                     margins=margins),
                self._body_cell(employee["company_label"], widths[1], "center"),
            ]
            for index, month in enumerate(employee["months"]):
                cells.append(self._body_cell(
                    format_hour_minutes(month["hours"]), widths[2 + 2 * index], "right", True,
                ))
                cells.append(self._body_cell(
                    format_share(month["hours"], month["capacity"]), widths[3 + 2 * index],
                    "right",
                ))
            rows.append(row(cells))
        hours, capacity = self._team()
        count = len(self.employees)
        values = [
            f"Total equipo ({count} {'empleado' if count == 1 else 'empleados'})", "",
        ]
        for index in range(len(self.months)):
            values += [
                format_hour_minutes(hours[index]), format_share(hours[index], capacity[index]),
            ]
        rows.append(row([
            self._body_cell(value, width, align, bold=True)
            for value, width, align in zip(values, widths, aligns)
        ]))
        return (
            self._heading("Índice de empleados")
            # Outside the heading: Word drops its bookmark when updating the contents.
            + paragraph([
                "Haga clic en el nombre de cada empleado para ir a su detalle por proyecto. La "
                "ocupación es el porcentaje de la jornada del mes cubierto con horas registradas.",
            ]).replace(
                "</w:pPr>",
                f'</w:pPr><w:bookmarkStart w:id="999" w:name="{INDEX_BOOKMARK}"/>'
                '<w:bookmarkEnd w:id="999"/>', 1,
            )
            + table(widths, rows)
        )

    def _detail(self):
        parts = [
            self._heading("Detalle por empleado", new_page=True),
            paragraph([
                "Una tabla por empleado con los proyectos que manejó en cada mes. ",
                ("% de sus horas",),
                " muestra cómo repartió su tiempo registrado entre proyectos; ",
                ("% de la jornada",),
                " compara las horas de cada proyecto con la jornada disponible del mes "
                f"({self._workday_text()}). Use los enlaces del índice para ir a cada empleado.",
            ]),
        ]
        for number, employee in enumerate(self.employees, 1):
            parts.append(self._employee(number, employee))
        return "".join(parts)

    def _employee(self, number, employee):
        summary = [("Empresa:",), f" {employee['company_text']}"]
        for month, values in zip(self.months, employee["months"]):
            summary += [
                " · ", (f"{month['title_name']}:",),
                f" {format_hour_minutes(values['hours'])} h "
                f"({format_share(values['hours'], values['capacity'])} de la jornada)",
            ]
        widths = [4870, 1300, 1450, 1450]
        aligns = ["left", "right", "right", "right"]
        head = row([
            cell(run(text, 19, bold=True, color="FFFFFF"), width, align, NAVY)
            for text, width, align in zip(
                ("Proyecto", "Horas", "% de sus horas", "% de la jornada"), widths, aligns,
            )
        ], header=True)

        def line(values, bold=False, colors=(None,) * 4):
            return row([
                cell(run(value, 20, bold=bold, color=color), width, align)
                for value, width, align, color in zip(values, widths, aligns, colors)
            ])

        rows = [head]
        for month, values in zip(self.months, employee["months"]):
            hours, capacity = values["hours"], values["capacity"]
            rows.append(row([cell(
                run(f"{month['title']} · jornada de {format_workday(capacity)}", 20, bold=True,
                    color=NAVY),
                TABLE_WIDTH, fill=MONTH_FILL, span=4,
            )]))
            for name, project_hours in values["projects"]:
                rows.append(line((
                    name, format_hour_minutes(project_hours), format_share(project_hours, hours),
                    format_share(project_hours, capacity),
                )))
            if not values["projects"]:
                text = "Sin horas registradas" + (
                    " (solo el festivo que Odoo asigna)" if values["holiday_hours"] else ""
                )
                rows.append(line(
                    (text, "0:00", "—", format_share(0, capacity)),
                    colors=(LIGHT_GREY, None, None, None),
                ))
            low = capacity and hours / capacity * 100 < LOW_OCCUPANCY
            rows.append(line(
                ("Total del mes", format_hour_minutes(hours), format_share(hours, hours),
                 format_share(hours, capacity)),
                bold=True, colors=(None, None, None, LOW_COLOR if low else None),
            ))
        observation = (
            paragraph([("Observación:",), f" {employee['observation']}"])
            if employee["observation"] else ""
        )
        # Link to the index; Word shows the page number when updating the fields.
        back = (
            '<w:p><w:pPr><w:spacing w:after="120"/><w:jc w:val="right"/></w:pPr>'
            f'<w:hyperlink w:anchor="{INDEX_BOOKMARK}" w:history="1">'
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve">'
            f" PAGEREF {INDEX_BOOKMARK} \\h </w:instrText></w:r>"
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            f"{run('Índice', 18, color=INDIGO, underline=True)}"
            '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:hyperlink></w:p>'
        )
        return (
            self._heading(employee["name"], 2, f"emp_{number:02d}", new_page=number > 1)
            + paragraph(summary)
            + table(widths, rows) + spacer() + observation + back
        )

    # ------------------------------------------------------------------
    # Evidencia: la grilla de horas de Odoo
    # ------------------------------------------------------------------

    def _evidence(self):
        parts = [
            self._heading("Evidencias del registro en Odoo"),
            paragraph([
                "Registro diario de Odoo › Proyecto › Horas, vista por empleado, "
                f"{self.data['company_filter']}. Igual que en Odoo, el total del mes suma la "
                "jornada de los festivos; en rojo, los días hábiles sin horas.",
            ]),
        ]
        figure = 0
        for index, month in enumerate(self.months):
            parts.append(self._heading(month["title_plain"], 2))
            days = month["days"]
            middle = (len(days) + 1) // 2 if len(days) > 16 else len(days)
            halves = [half for half in (days[:middle], days[middle:]) if half]
            for half in halves:
                figure += 1
                parts.append(self._grid(index, half, last=half is halves[-1]))
                span = (
                    f"día {half[0]['date'].day}" if len(half) == 1
                    else f"días {half[0]['date'].day} a {half[-1]['date'].day}"
                )
                parts.append(small_paragraph(
                    f"Figura {figure}. {month['title_plain']}, vista por empleado ({span}).",
                    "center",
                ))
        return "".join(parts)

    def _grid(self, index, days, last):
        total_width = 830 if last else 0
        day_width = min((TABLE_WIDTH - 1700 - total_width) // len(days), 460)
        widths = [TABLE_WIDTH - total_width - day_width * len(days)] + [day_width] * len(days)
        if last:
            widths.append(total_width)
        margins = (45, 20)

        def fill(day):
            if day["holiday"]:
                return GRID_HOLIDAY_FILL
            return GRID_WEEKEND_FILL if day["weekend"] else None

        head = [cell(run("Empleado", 13, bold=True), widths[0], margins=(45, 60))]
        for day in days:
            color = GRID_HOLIDAY if day["holiday"] else GRID_MUTED if day["weekend"] else None
            head.append(cell(
                [run(day["weekday"], 12, bold=True, color=color),
                 run(str(day["date"].day), 12, color=color or GREY)],
                day_width, "center", fill(day), margins=margins,
            ))
        if last:
            head.append(cell(run("Tiempo utilizado", 12, bold=True), total_width, "center",
                             margins=margins))
        rows = [row(head, header=True)]
        for employee in self.employees:
            values = employee["months"][index]
            cells = [cell(run(employee["name"], 13, bold=True), widths[0], margins=(45, 60))]
            for day in days:
                hours = values["daily"].get(day["date"], 0)
                holiday = values["holidays"].get(day["date"], 0)
                color = None
                if holiday:
                    color = GRID_HOLIDAY
                elif day["date"] in values["missing_days"]:
                    color = GRID_DANGER
                elif not hours:
                    color = GRID_MUTED
                cells.append(cell(
                    run(format_hour_minutes(hours + holiday), 12, color=color), day_width,
                    "center", fill(day), margins=margins,
                ))
            if last:
                missing = bool(values["missing_days"])
                cells.append(cell(
                    run(format_hour_minutes(values["hours"] + values["holiday_hours"]), 13,
                        bold=True, color="FFFFFF" if missing else None),
                    total_width, "center", GRID_DANGER if missing else None, margins=margins,
                ))
            rows.append(row(cells))
        return table(widths, rows)


def format_workday(hours):
    return f"{hours:.10g} h".replace(".", ",")


def render_general_hours_report(data):
    return GeneralHoursReportDocx(data).render()
