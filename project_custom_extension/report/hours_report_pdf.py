"""Dibujo en PDF de los informes de horas por proyecto.

Solo dibuja: recibe un diccionario con los datos ya calculados por
``project.hours.report.wizard`` (ver ``_get_report_data``). Las medidas, en
puntos y desde la esquina superior izquierda, salen de los informes de
referencia: soporte y servicios profesionales.
"""

import io
import json
from functools import lru_cache

from reportlab.lib.colors import Color
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from odoo.tools import file_open, file_path

PORTRAIT = (612, 792)
LANDSCAPE = (792, 612)
WHITE = (1, 1, 1)
WEBSITE = "www.tdpsolutions.co"
FONTS = (
    "Inter-Regular", "Inter-Medium", "Inter-SemiBold", "Inter-Bold",
    "Poppins-Light", "Poppins-Medium", "Poppins-Bold",
)
DAY_NAMES = (
    "Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo",
)

SUPPORT = {
    "title": "Informe de gestión de horas de soporte",
    "footer_title": "Informe de horas de soporte",
    "group_label": "Incidente",
    "groups_title": "Horas por incidente",
    "groups_kpi": "INCIDENTES ATENDIDOS",
    # Colores
    "ink": (.0902, .1373, .2392), "muted": (.4196, .4157, .5216),
    "body": (.2, .1961, .302), "primary": (.1686, .1333, .6157),
    "cyan": (.1412, .7765, .8235), "card": (.9569, .9529, .9882),
    "line": (.902, .898, .9529), "track": (.902, .898, .9529),
    "head": (.051, .0392, .1882), "amber": (.949, .6627, 0),
    "red": (.8392, .2706, .2706), "green": (.0392, .5608, .3529),
    "footer": (.6039, .6, .6902), "zebra": (.9804, .9804, .9961),
    "badge": (.8667, .9569, .9608), "badge_text": (.0549, .4863, .5216),
    "banner": ((.1059, .0863, .502), (.1686, .1333, .6157), (.1412, .7765, .8235)),
    "bar_start": (.1686, .1333, .6157),
    # Página 1
    "x": 43.5, "width": 525, "text_x": 43.2,
    "banner_y": 36, "logo": "vector", "url": ("Inter-Medium", 7.5, 20.25),
    "title_font": 16.5, "title_y": 105, "subtitle_font": 8.25, "subtitle_y": 122.25,
    "info_y": 142.5, "info_step": 12, "info_x": 133.2, "info_font": 7.875,
    "info_label_font": "Inter-Medium",
    "cards_x": (43.5, 176.25, 309.75, 443.25), "card_width": 125.6,
    "card_y": 192.75, "card_height": 72, "card_radius": 6, "card_band": 2.25,
    "card_label": (6.375, .3, 17.25), "card_value": (21, 44.25), "card_note": (6.75, 61.5),
    "percent_digits": 0,
    "use_label": (6.75, .54, 304.5), "use_bar": (310.5, 414, 10.5), "use_rounded": False,
    "use_legend": (7.5, 334.5, 328.5, 6.75, 10.2, 11.5),
    "donut": (515.25, 316.5, 37.2, 26.6), "donut_value": (14.16, 314.72),
    "donut_note": (6.49, 326.52),
    "section_font": 9.75, "section_y": 380.25, "section_gap": 8.25, "section_after": 19.5,
    "table_head": (17.25, 11.25, 7.125), "table_row": (16.5, 10.5, 7.875, 9.75),
    "table_pad": 5.7, "table_columns": ((241.5, 57.75, 57.75, 168),) * 2,
    "table_head_right": False, "table_percent": "muted", "table_total_fill": True,
    "table_bar": (10.5, 4.5, 6.75, 151.5), "table_shared_scale": False,
    "notes": (7.125, 15.75, 11.25),
    "footer_font": 6.375, "footer_text": (43.2, 27), "footer_line": 38.25,
    "footer_right": (568.5, 756), "page_limit": 48,
    # Detalle
    "detail_x": 36, "detail_width": 720, "detail_banner_y": 32.25,
    "detail_title": (36, 86.25), "detail_y": 96.75, "detail_head": (16.5, 10.5, 6, .18),
    "detail_columns": (51.75, 44.25, 75.75, 72, 246.75, 61.5, 34.5, 41.25, 40.5, 51.75),
    "detail_font": 5.925, "detail_pad": 3.75, "detail_line": 8.0625, "detail_extra": 5.95,
    "detail_first": 9, "detail_hours_font": "Inter-SemiBold", "detail_secondary": "muted",
    "detail_badge": (3.75, 2.25, 36.75, 9.75, 5.625, 9), "detail_rows": 0,
    "detail_total": (19.5, 12, True), "detail_footer": (36, 756), "detail_limit": 44,
}

SERVICES = {
    "title": "Informe de horas de servicios profesionales",
    "footer_title": "Informe de horas de servicios profesionales",
    "group_label": "Frente de trabajo",
    "groups_title": "Horas por frente de trabajo",
    "groups_kpi": "FRENTES DE TRABAJO",
    "ink": (.0863, .0745, .2275), "muted": (.4196, .4078, .5373),
    "body": (.0863, .0745, .2275), "primary": (.0824, .0039, .4118),
    "cyan": (.1686, .7647, .8392), "card": (.9529, .949, .9804),
    "line": (.8941, .8863, .9412), "track": (.9137, .9098, .949),
    "head": (.051, .0392, .1882), "amber": (.9098, .6392, .0902),
    "red": (.8392, .2706, .2706), "green": (.0392, .5608, .3529),
    "footer": (.2667, .2588, .3216), "zebra": None,
    "badge": (.851, .9569, .9686), "badge_text": (.0431, .4196, .4706),
    "banner": ((.1059, .0588, .4784), (.1647, .1216, .6275), (.1686, .7647, .8392)),
    "bar_start": (.1059, .0588, .4784),
    "x": 39.75, "width": 533.25, "text_x": 39.75,
    "banner_y": 39.75, "logo": "text", "url": ("Poppins-Medium", 6.75, 19.5),
    "title_font": 15.75, "title_y": 103.5, "subtitle_font": 7.5, "subtitle_y": 120,
    "info_y": 135.75, "info_step": 10.5, "info_x": 107.25, "info_font": 7.125,
    "info_label_font": "Inter-Regular",
    "cards_x": (39.75, 174.75, 309.75, 444.75), "card_width": 128.25,
    "card_y": 189, "card_height": 65.25, "card_radius": 6, "card_band": 2.25,
    "card_label": (5.625, .6, 16.5), "card_value": (19.5, 40.5), "card_note": (6, 54.75),
    "percent_digits": 1,
    "use_label": (5.625, .675, 286.5), "use_bar": (291.75, 461.25, 6.75), "use_rounded": True,
    "use_legend": (6.375, 308.25, 303, 6, 9, 10.5),
    "donut": (543.75, 295.5, 29.25, 21.75), "donut_value": (12.75, 295.5),
    "donut_note": (5.25, 304.5),
    "section_font": 9.375, "section_y": 343.5, "section_gap": 8.25, "section_after": 18,
    "table_head": (15, 9.75, 6), "table_row": (15, 9.75, 7.125, 8.625),
    "table_pad": 5.25,
    "table_columns": ((255.75, 48, 48, 181.5), (246, 52.5, 53.25, 181.5)),
    "table_head_right": True, "table_percent": "ink", "table_total_fill": False,
    "table_bar": (5.25, 4.5, 4.5, 171), "table_shared_scale": True,
    "notes": (6.375, 13.5, 9.75),
    "footer_font": 5.25, "footer_text": (39.75, 16.5), "footer_line": 0,
    "footer_right": (572.25, 752.25), "page_limit": 30,
    "detail_x": 33.75, "detail_width": 724.5, "detail_banner_y": 33.75,
    "detail_title": (33.75, 87), "detail_y": 95.25, "detail_head": (14.25, 9, 5.25, .37),
    "detail_columns": (37.5, 33.75, 88.5, 84, 297, 57, 28.5, 27, 27, 44.25),
    "detail_font": 5.7, "detail_pad": 3.75, "detail_line": 7.75, "detail_extra": 8.4,
    "detail_first": 9, "detail_hours_font": "Inter-Bold", "detail_secondary": "ink",
    "detail_badge": (3.75, 3.75, 36.75, 8.625, 5.25, 9.75), "detail_rows": 10,
    "detail_total": (18, 10.5, False), "detail_footer": (39.75, 752.25), "detail_limit": 30,
}

STYLES = {"support": SUPPORT, "services": SERVICES}

# Estado de la actividad -> (fondo, texto); None usa los colores del informe.
STATE_COLORS = {
    "En curso": ((.996, .953, .851), (.6, .4, .02)),
    "Cancelado": ((.925, .925, .937), (.42, .42, .48)),
}


def format_hours(value):
    """Horas con uno o dos decimales: 30.0, 24.83, 133.75."""
    text = f"{round(value + 0.0, 2) or 0:.2f}"
    return text[:-1] if text.endswith("0") else text


def format_percent(value, digits=1):
    return f"{value:.{digits}f}%"


def format_date(day):
    return day.strftime("%d/%m/%Y")


def _register_fonts():
    registered = pdfmetrics.getRegisteredFontNames()
    for name in FONTS:
        if name not in registered:
            path = file_path(f"project_custom_extension/static/fonts/{name}.ttf")
            pdfmetrics.registerFont(TTFont(name, path))


@lru_cache(maxsize=1)
def _logo_paths():
    with file_open("project_custom_extension/static/report/tdp_logo.json") as logo:
        return json.load(logo)


def clean_text(text, font="Inter-Regular"):
    """Quita los caracteres que la fuente no puede dibujar (por ejemplo, emojis)."""
    glyphs = pdfmetrics.getFont(font).face.charToGlyph
    return " ".join(
        "".join(
            char for char in str(text or "") if char.isspace() or ord(char) in glyphs
        ).split()
    )


def wrap_text(text, font, size, width):
    """Parte el texto en líneas; una palabra más larga que la línea se corta."""
    def fits(value):
        return pdfmetrics.stringWidth(value, font, size) <= width

    lines, line = [], ""
    for word in clean_text(text, font).split(" "):
        candidate = f"{line} {word}".strip()
        if fits(candidate):
            line = candidate
            continue
        if line:
            lines.append(line)
        while not fits(word):
            size_ok = len(word)
            while size_ok > 1 and not fits(word[:size_ok]):
                size_ok -= 1
            lines.append(word[:size_ok])
            word = word[size_ok:]
        line = word
    if line or not lines:
        lines.append(line)
    return lines


class HoursReportPdf:
    def __init__(self, data):
        _register_fonts()
        self.data = data
        self.style = {**STYLES[data["report_type"]], **data.get("labels", {})}

    def render(self):
        """Dibuja dos veces: la primera solo cuenta las páginas."""
        self.page_count = self.summary_pages = 0
        self._draw()
        self.page_count, self.summary_pages = self.page, self.last_summary_page
        return self._draw()

    # ------------------------------------------------------------------
    # Primitivas, con el origen arriba a la izquierda
    # ------------------------------------------------------------------

    def _color(self, color):
        return Color(*(self.style[color] if isinstance(color, str) else color))

    def _text(self, x, y, text, font, size, color, align="left", spacing=0):
        width = pdfmetrics.stringWidth(text, font, size) + spacing * len(text)
        if align == "right":
            x -= width - spacing
        elif align == "center":
            x -= width / 2
        self.canvas.setFillColor(self._color(color))
        self.canvas.setFont(font, size)
        self.canvas.drawString(x, self.height - y, text, charSpace=spacing)
        return x + width

    def _rect(self, x, y, width, height, color, radius=0):
        if width <= 0 or height <= 0:
            return
        self.canvas.setFillColor(self._color(color))
        bottom = self.height - y - height
        radius = min(radius, width / 2, height / 2)
        if radius:
            self.canvas.roundRect(x, bottom, width, height, radius, stroke=0, fill=1)
        else:
            self.canvas.rect(x, bottom, width, height, stroke=0, fill=1)

    def _gradient(self, x, y, width, height, radius, colors, positions, square_end=False):
        if width <= 0:
            return
        canvas = self.canvas
        canvas.saveState()
        path = canvas.beginPath()
        bottom = self.height - y - height
        if square_end:
            # Only the left end is rounded; the clip cuts the right one.
            path.rect(x, bottom, width, height)
            canvas.clipPath(path, stroke=0, fill=0)
            path = canvas.beginPath()
            path.roundRect(x, bottom, width + 2 * radius, height, radius)
        else:
            path.roundRect(x, bottom, width, height, min(radius, width / 2))
        canvas.clipPath(path, stroke=0, fill=0)
        canvas.linearGradient(
            x, bottom, x + width, bottom, [Color(*color) for color in colors], positions,
        )
        canvas.restoreState()

    def _badge(self, x, y, width, height, text, size, baseline, colors=None, center=True):
        background, color = colors or ("badge", "badge_text")
        self._rect(x, y, width, height, background, height / 2)
        self._text(
            x + (width / 2 if center else 6.75), baseline, text, "Inter-SemiBold", size,
            color, "center" if center else "left",
        )

    # ------------------------------------------------------------------
    # Páginas
    # ------------------------------------------------------------------

    def _draw(self):
        output = io.BytesIO()
        self.canvas = Canvas(output, pagesize=PORTRAIT)
        self.canvas.setTitle(clean_text(f"{self.style['title']} - {self.data['subtitle']}"))
        self.canvas.setAuthor(self.data["provider"])
        self.page = 0
        self._draw_summary()
        self.last_summary_page = self.page
        self._draw_detail()
        self.canvas.save()
        return output.getvalue()

    def _start_page(self, size):
        if self.page:
            self.canvas.showPage()
        self.page += 1
        self.canvas.setPageSize(size)
        self.width, self.height = size
        style = self.style
        landscape = size == LANDSCAPE
        x = style["detail_x"] if landscape else style["x"]
        width = style["detail_width"] if landscape else style["width"]
        y = style["detail_banner_y"] if landscape else style["banner_y"]
        self._gradient(x, y, width, 34.5, 4.5, style["banner"], (0, .45, 1))
        if style["logo"] == "vector":
            self.canvas.saveState()
            self.canvas.translate(x + 13.5, self.height - y - 24.75)
            self.canvas.setFillColor(self._color(WHITE))
            for shape in _logo_paths():
                path = self.canvas.beginPath()
                for step in shape:
                    {"m": path.moveTo, "l": path.lineTo, "c": path.curveTo, "h": path.close}[
                        step[0]
                    ](*step[1:])
                self.canvas.drawPath(path, stroke=0, fill=1)
            self.canvas.restoreState()
        else:
            self._text(x + 13.5, y + 23.25, "TDP", "Poppins-Bold", 16.5, WHITE)
            self._text(
                x + 49.05, y + 23.25, "Solutions", "Poppins-Light", 16.5, WHITE, spacing=-.2,
            )
        font, size, offset = style["url"]
        self._text(x + width - 13.5, y + offset, WEBSITE, font, size, WHITE, "right")
        self._draw_footer(landscape)
        return y + 34.5

    def _draw_footer(self, landscape):
        style = self.style
        left, bottom = style["footer_text"]
        right = style["footer_right"][1 if landscape else 0]
        if landscape:
            left = style["detail_footer"][0]
        y = self.height - bottom
        if style["footer_line"]:
            x = style["detail_x"] if landscape else style["x"]
            width = style["detail_width"] if landscape else style["width"]
            self._rect(x, self.height - style["footer_line"], width, .75, "line")
        size = style["footer_font"]
        page = f"Página {self.page} de {self.page_count or self.page}"
        text = " · ".join((self.data["provider"], style["footer_title"], self.data["footer"]))
        available = right - left - pdfmetrics.stringWidth(page, "Inter-Regular", size) - 12
        self._text(
            left, y, wrap_text(text, "Inter-Regular", size, available)[0],
            "Inter-Regular", size, "footer",
        )
        self._text(right, y, page, "Inter-Regular", size, "footer", "right")

    # ------------------------------------------------------------------
    # Resumen
    # ------------------------------------------------------------------

    def _draw_summary(self):
        style, data = self.style, self.data
        self._start_page(PORTRAIT)
        x = style["text_x"]
        self._text(x, style["title_y"], style["title"], "Poppins-Bold", style["title_font"], "ink")
        cutoff = f"  |  Corte al {format_date(data['cutoff'])}"
        size = style["subtitle_font"]
        lines = wrap_text(
            data["subtitle"], "Inter-Regular", size,
            style["width"] - pdfmetrics.stringWidth(cutoff, "Inter-Regular", size),
        )
        # A long subtitle moves everything below it.
        shift = 0
        for index, line in enumerate(lines):
            shift = index * (size + 3)
            self._text(
                x, style["subtitle_y"] + shift,
                line + (cutoff if index == len(lines) - 1 else ""),
                "Inter-Regular", size, "muted",
            )
        self._draw_info(shift)
        self._draw_cards(shift)
        if data["bag"]:
            self._draw_consumption(shift)
            y = style["section_y"] + shift
        else:
            y = style["card_y"] + style["card_height"] + 25.5 + shift

        largest = 0
        if style["table_shared_scale"]:
            largest = max(hours for _label, hours in data["groups"] + data["types"])
        y = self._draw_table(
            y, style["groups_title"], style["group_label"], data["groups"],
            style["table_columns"][0], largest,
        )
        y = self._draw_table(
            y + style["section_after"], "Horas por tipo de actividad", "Tipo de actividad",
            data["types"], style["table_columns"][1], largest,
        )
        self._draw_notes(y)

    def _draw_info(self, shift):
        style, data = self.style, self.data
        y, size = style["info_y"] + shift, style["info_font"]
        for label, value in (
            ("Cliente", data["client"]),
            ("Proveedor", data["provider"]),
            ("Elaborado por", data["prepared_by"]),
            ("Fecha de corte", format_date(data["cutoff"])),
        ):
            self._text(style["text_x"], y, label, style["info_label_font"], size, "muted")
            value = wrap_text(
                value, "Inter-Regular", size, style["x"] + style["width"] - style["info_x"],
            )[0]
            self._text(style["info_x"], y, value, "Inter-Regular", size, "ink")
            y += style["info_step"]
        if self.data["report_type"] == "services" and data["bag"]:
            self._text(style["text_x"], y, "Estado", style["info_label_font"], size, "muted")
            text = "Bolsa activa" if data["balance"] > 0 else "Bolsa agotada"
            width = pdfmetrics.stringWidth(text, "Inter-SemiBold", 6.375) + 13.5
            self._badge(
                style["info_x"], y - 6.75, width, 9, text, 6.375, y,
                ("badge", "muted"), center=False,
            )

    def _cards(self):
        data = self.data
        activities = data["activity_count"]
        registered = (
            "1 actividad registrada" if activities == 1
            else f"{activities} actividades registradas"
        )
        consumed = ("HORAS CONSUMIDAS", format_hours(data["hours"]), registered, "cyan", None)
        if not data["bag"]:
            return (
                consumed,
                (self.style["groups_kpi"], str(len(data["groups"])), "Con horas en el periodo",
                 "primary", None),
                ("PRIMERA ACTIVIDAD", data["first_date"].strftime("%d/%m"),
                 str(data["first_date"].year), "primary", None),
                ("ÚLTIMA ACTIVIDAD", data["last_date"].strftime("%d/%m"),
                 str(data["last_date"].year), "amber", None),
            )
        if data["balance"] < 0:
            available_note, available_color = "Atención: bolsa excedida", "red"
        elif data["balance"] < data["bag"] * .2:
            available_note, available_color = "Atención: menos del 20%", "red"
        else:
            available_note, available_color = "Saldo de la bolsa", "green"
        return (
            ("HORAS ACTIVADAS", format_hours(data["bag"]), "Bolsa contratada", "primary", None),
            consumed,
            ("HORAS DISPONIBLES", format_hours(data["balance"]), available_note, "primary",
             available_color),
            ("% DE LA BOLSA CONSUMIDO",
             format_percent(data["accumulated"] / data["bag"] * 100, self.style["percent_digits"]),
             f"{format_hours(data['accumulated'])} de {format_hours(data['bag'])} h", "amber", None),
        )

    def _draw_cards(self, shift):
        style = self.style
        y, width, height = style["card_y"] + shift, style["card_width"], style["card_height"]
        radius, band = style["card_radius"], style["card_band"]
        for x, (label, value, note, color, note_color) in zip(style["cards_x"], self._cards()):
            self._draw_card_shape(x, y, width, height, radius, band, color)
            center = x + width / 2
            size, spacing, offset = style["card_label"]
            self._text(center, y + offset, label, "Inter-SemiBold", size, "muted", "center", spacing)
            size, offset = style["card_value"]
            self._text(center, y + offset, value, "Poppins-Bold", size, color, "center")
            size, offset = style["card_note"]
            self._text(
                center, y + offset, note, "Inter-SemiBold" if note_color else "Inter-Regular",
                size, note_color or "muted", "center",
            )

    def _draw_card_shape(self, x, y, width, height, radius, band, color):
        """Tarjeta con borde superior de color que se afina en las esquinas."""
        canvas, top = self.canvas, self.height - y
        canvas.saveState()
        clip = canvas.beginPath()
        clip.rect(x - 1, top - radius - .5, width + 2, radius + 1.5)
        canvas.clipPath(clip, stroke=0, fill=0)
        self._rect(x, y, width, height, color, radius)
        canvas.restoreState()

        kappa, inner = .5523, radius - band
        left, right, start, bottom = x, x + width, top - band, top - height
        path = canvas.beginPath()
        path.moveTo(left, start - inner)
        path.curveTo(left, start - inner * (1 - kappa), left + radius * (1 - kappa), start,
                     left + radius, start)
        path.lineTo(right - radius, start)
        path.curveTo(right - radius * (1 - kappa), start, right, start - inner * (1 - kappa),
                     right, start - inner)
        path.lineTo(right, bottom + radius)
        path.curveTo(right, bottom + radius * (1 - kappa), right - radius * (1 - kappa), bottom,
                     right - radius, bottom)
        path.lineTo(left + radius, bottom)
        path.curveTo(left + radius * (1 - kappa), bottom, left, bottom + radius * (1 - kappa),
                     left, bottom + radius)
        path.close()
        canvas.setFillColor(self._color("card"))
        canvas.drawPath(path, stroke=0, fill=1)

    def _draw_consumption(self, shift):
        style, data = self.style, self.data
        size, spacing, y = style["use_label"]
        self._text(
            style["text_x"], y + shift, "CONSUMO DE LA BOLSA", "Inter-SemiBold", size, "muted",
            spacing=spacing,
        )
        share = min(max(data["accumulated"] / data["bag"], 0), 1)
        y, width, height = style["use_bar"]
        self._rect(style["x"], y + shift, width, height, "track", height / 2)
        self._gradient(
            style["x"], y + shift, width * share, height, height / 2,
            (style["bar_start"], style["cyan"]), (0, 1),
            square_end=not style["use_rounded"] and share < .98,
        )
        size, baseline, y, square, gap, separation = style["use_legend"]
        x = style["x"]
        for color, text in (
            ("cyan", f"Consumidas: {format_hours(data['accumulated'])} h"),
            ("track", f"Disponibles: {format_hours(data['balance'])} h"),
        ):
            self._rect(x, y + shift, square, square, color, 1.5)
            x = self._text(x + gap, baseline + shift, text, "Inter-Regular", size, "muted")
            x += separation

        center_x, center_y, outer, inner = style["donut"]
        canvas, center = self.canvas, self.height - center_y - shift
        canvas.saveState()
        canvas.setLineWidth(outer - inner)
        middle = (outer + inner) / 2
        canvas.setStrokeColor(self._color("track"))
        canvas.circle(center_x, center, middle, stroke=1, fill=0)
        if share:
            canvas.setStrokeColor(self._color("cyan"))
            if share == 1:
                canvas.circle(center_x, center, middle, stroke=1, fill=0)
            else:
                canvas.arc(
                    center_x - middle, center - middle, center_x + middle, center + middle,
                    90, -360 * share,
                )
        canvas.restoreState()
        size, y = style["donut_value"]
        self._text(
            center_x, y + shift, format_percent(data["accumulated"] / data["bag"] * 100, 0),
            "Poppins-Bold", size, "ink", "center",
        )
        size, y = style["donut_note"]
        self._text(center_x, y + shift, "consumido", "Inter-Regular", size, "muted", "center")

    def _summary_break(self, y, needed):
        """Continúa en otra página vertical si no caben ``needed`` puntos."""
        if y + needed <= self.height - self.style["page_limit"]:
            return y
        return self._start_page(PORTRAIT) + 27

    def _draw_table(self, y, title, label, rows, columns, largest):
        style, data = self.style, self.data
        head_height, head_base, head_font = style["table_head"]
        row_height, row_base, font, line_height = style["table_row"]
        pad, left = style["table_pad"], style["x"]
        starts = [left]
        for width in columns:
            starts.append(starts[-1] + width)
        share_label = "% bolsa" if data["bag"] else "% total"
        reference = data["bag"] or data["hours"]
        bar_pad, bar_offset, bar_height, bar_width = style["table_bar"]
        largest = largest or max(hours for _label, hours in rows)

        def draw_head(y):
            self._rect(left, y, sum(columns), head_height, "head")
            base = y + head_base
            self._text(left + pad, base, label, "Inter-SemiBold", head_font, WHITE)
            for index, text in ((1, "Horas"), (2, share_label)):
                if style["table_head_right"]:
                    self._text(starts[index + 1] - pad, base, text, "Inter-SemiBold", head_font,
                               WHITE, "right")
                else:
                    self._text(starts[index] + pad + .3, base, text, "Inter-SemiBold", head_font,
                               WHITE)
            return y + head_height

        # The title never stays alone at the end of a page.
        y = self._summary_break(y, style["section_gap"] + head_height + 2 * row_height)
        self._text(style["text_x"], y, title, "Poppins-Bold", style["section_font"], "ink")
        y = draw_head(y + style["section_gap"])
        for text, hours in rows:
            lines = wrap_text(text, "Inter-Regular", font, columns[0] - 2 * pad)
            height = row_height + (len(lines) - 1) * line_height
            new_y = self._summary_break(y, height + row_height)
            if new_y != y:
                y = draw_head(new_y)
            for index, line in enumerate(lines):
                self._text(left + pad, y + row_base + index * line_height, line, "Inter-Regular",
                           font, "ink")
            self._text(starts[2] - pad, y + row_base, format_hours(hours), "Inter-Regular", font,
                       "ink", "right")
            self._text(starts[3] - pad, y + row_base, format_percent(hours / reference * 100),
                       "Inter-Regular", font, style["table_percent"], "right")
            self._rect(starts[3] + bar_pad, y + bar_offset, max(bar_width * hours / largest, 2.25),
                       bar_height, "cyan", bar_height / 2)
            y += height
            self._rect(left, y - .75, sum(columns), .75, "line")
        if style["table_total_fill"]:
            self._rect(left, y, sum(columns), row_height, "card")
            self._rect(left, y + row_height - .75, sum(columns), .75, "line")
        base = y + row_base
        self._text(left + pad, base, "Total", "Inter-Bold", font, "primary")
        self._text(starts[2] - pad, base, format_hours(data["hours"]), "Inter-Bold", font,
                   "primary", "right")
        self._text(starts[3] - pad, base, format_percent(data["hours"] / reference * 100),
                   "Inter-Bold", font, "primary", "right")
        return y + row_height

    def _draw_notes(self, y):
        font, gap, step = self.style["notes"]
        x = self.style["text_x"]
        detail_pages = (self.page_count or self.page + 1) - (self.summary_pages or self.page)
        where = "la página siguiente" if detail_pages == 1 else "las páginas siguientes"
        notes = [*self.data["notes"], f"El detalle de cada actividad está en {where}."]
        y = self._summary_break(y + gap, 2 * step)
        self._text(x, y, "Notas", "Inter-Regular", font, "muted")
        for note in notes:
            for line in wrap_text(f"• {note}", "Inter-Regular", font, self.style["width"]):
                y = self._summary_break(y + step, 0)
                self._text(x, y, line, "Inter-Regular", font, "muted")

    # ------------------------------------------------------------------
    # Detalle
    # ------------------------------------------------------------------

    def _start_detail_page(self, starts, columns):
        style = self.style
        first = self.page == self.last_summary_page
        self._start_page(LANDSCAPE)
        x, y = style["detail_title"]
        title = "Detalle de actividades" + ("" if first else " (continuación)")
        self._text(x, y, title, "Poppins-Bold", style["section_font"], "ink")
        y = style["detail_y"]
        height, base, font, spacing = style["detail_head"]
        self._rect(starts[0], y, sum(columns), height, "head")
        labels = (
            "FECHA", "DÍA", style["group_label"].upper(), "TIPO DE ACTIVIDAD", "DESCRIPCIÓN",
            "RESPONSABLE", "HORAS", "ACUM.", "SALDO" if self.data["bag"] else "", "ESTADO",
        )
        for index, text in enumerate(labels):
            right = 6 <= index <= 8
            self._text(
                starts[index + 1] - style["detail_pad"] if right
                else starts[index] + style["detail_pad"],
                y + base, text, "Inter-SemiBold", font, WHITE, "right" if right else "left",
                spacing,
            )
        return y + height

    def _draw_detail(self):
        style, data = self.style, self.data
        columns = list(style["detail_columns"])
        if not data["bag"]:
            # Without a bag there is no balance: its column goes to the description.
            columns[4] += columns[8]
            columns[8] = 0
        starts = [style["detail_x"]]
        for width in columns:
            starts.append(starts[-1] + width)
        font, pad = style["detail_font"], style["detail_pad"]
        step, extra = style["detail_line"], style["detail_extra"]
        total_height, total_base, total_dark = style["detail_total"]
        limit = LANDSCAPE[1] - style["detail_limit"]
        max_lines = int((limit - style["detail_y"] - style["detail_head"][0] - extra) / step)

        y = self._start_detail_page(starts, columns)
        page_rows = 0
        for number, line in enumerate(data["lines"]):
            texts = [
                wrap_text(text, "Inter-Regular", font, columns[index] - 2 * pad)
                for index, text in (
                    (2, line["group"]), (3, line["type"]),
                    (4, line["description"]), (5, data["responsible"]),
                )
            ]
            # A row never gets taller than a page: it continues in the next one.
            for part in range(0, max(map(len, texts)), max_lines):
                chunk = [text[part:part + max_lines] for text in texts]
                height = max(map(len, chunk)) * step + extra
                last = number == len(data["lines"]) - 1 and part + max_lines >= max(map(len, texts))
                full = style["detail_rows"] and page_rows >= style["detail_rows"]
                if page_rows and (full or y + height + (total_height if last else 0) > limit):
                    y = self._start_detail_page(starts, columns)
                    page_rows = 0
                self._draw_detail_row(y, height, line, chunk, starts, number, part == 0)
                y += height
                page_rows += 1
        if y + total_height > limit:
            y = self._start_detail_page(starts, columns)

        color = WHITE if total_dark else "primary"
        if total_dark:
            self._rect(starts[0], y, sum(columns), total_height, "head")
        self._rect(starts[0], y + total_height - .75, sum(columns), .75, "line")
        base = y + total_base
        self._text(starts[0] + pad, base, "Total horas consumidas", "Inter-Bold", font, color)
        self._text(starts[7] - pad, base, format_hours(data["hours"]), "Inter-Bold", font, color,
                   "right")
        if data["bag"]:
            self._text(starts[9] - pad, base, format_hours(data["balance"]), "Inter-Bold", font,
                       color, "right")

    def _draw_detail_row(self, y, height, line, texts, starts, number, first):
        style = self.style
        font, pad, step = style["detail_font"], style["detail_pad"], style["detail_line"]
        secondary = style["detail_secondary"]
        if style["zebra"] and number % 2 == 0:
            self._rect(starts[0], y, starts[-1] - starts[0], height, "zebra")
        self._rect(starts[0], y + height - .75, starts[-1] - starts[0], .75, "line")
        base = y + style["detail_first"]
        for index, color, lines in zip((2, 3, 4, 5), ("ink", "ink", "body", "ink"), texts):
            for position, text in enumerate(lines):
                self._text(starts[index] + pad, base + position * step, text, "Inter-Regular",
                           font, color)
        if not first:
            return
        self._text(starts[0] + pad, base, format_date(line["date"]), "Inter-Regular", font, "ink")
        self._text(starts[1] + pad, base, DAY_NAMES[line["date"].weekday()], "Inter-Regular",
                   font, secondary)
        self._text(starts[7] - pad, base, format_hours(line["hours"]), style["detail_hours_font"],
                   font, "ink", "right")
        self._text(starts[8] - pad, base, format_hours(line["accumulated"]), "Inter-Regular", font,
                   secondary, "right")
        if self.data["bag"]:
            self._text(starts[9] - pad, base, format_hours(line["balance"]), "Inter-Regular", font,
                       secondary, "right")
        offset, top, width, badge_height, size, baseline = style["detail_badge"]
        self._badge(starts[9] + offset, y + top, width, badge_height, line["state"], size,
                    y + baseline, STATE_COLORS.get(line["state"]))


def render_hours_report(data):
    return HoursReportPdf(data).render()
