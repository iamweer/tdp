import base64
import calendar
from collections import defaultdict
from datetime import date, timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..report.general_hours_report_docx import (
    format_hour_minutes,
    join_names,
    render_general_hours_report,
)
from .project_hours_report_wizard import MONTH_SELECTION, report_file_name

MAX_MONTHS = 4
LONG_DAY_HOURS = 12
# Working days in a row without hours that are worth a remark.
GAP_DAYS = 4
MONTH_NAMES = [label.lower() for _key, label in MONTH_SELECTION]
WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
WEEKDAY_SHORT = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")


class ProjectGeneralHoursReportWizard(models.TransientModel):
    _name = "project.general.hours.report.wizard"
    _description = "Generar informe general de horas por empleado"

    period_type = fields.Selection(
        [("month", "Un mes"), ("range", "Rango de fechas")],
        string="Periodo",
        required=True,
        default="range",
    )
    month = fields.Selection(
        MONTH_SELECTION,
        string="Mes",
        default=lambda self: str(fields.Date.context_today(self).month),
    )
    year = fields.Integer(
        string="Año", default=lambda self: fields.Date.context_today(self).year,
    )
    date_from = fields.Date(string="Desde", default=lambda self: self._default_date_from())
    date_to = fields.Date(string="Hasta", default=fields.Date.context_today)
    company_type = fields.Selection(
        [("all", "TDP y ABI"), ("tdp", "Solo TDP"), ("abi", "Solo ABI")],
        string="Empresa",
        required=True,
        default="all",
    )
    employee_ids = fields.Many2many(
        "hr.employee",
        "project_general_hours_wizard_employee_rel",
        string="Empleados",
        domain="[('id', 'in', available_employee_ids)]",
        help="Vacío: todos los empleados de la empresa elegida.",
    )
    available_employee_ids = fields.Many2many(
        "hr.employee",
        "project_general_hours_wizard_available_rel",
        compute="_compute_available_employee_ids",
    )
    include_without_hours = fields.Boolean(string="Incluir personas sin horas", default=True)
    include_evidence = fields.Boolean(
        string="Incluir evidencia", default=True,
        help="Tabla de horas por empleado y día, como la grilla de horas de Odoo.",
    )
    include_observations = fields.Boolean(
        string="Incluir observaciones", default=True,
        help="Personas sin horas, ocupación completa, fines de semana, festivos, jornadas "
        "largas y días sin registro.",
    )
    report_date = fields.Date(
        string="Fecha del informe", required=True, default=fields.Date.context_today,
    )
    employee_count = fields.Integer(string="Personas", compute="_compute_preview")
    total_hours = fields.Float(string="Horas registradas", compute="_compute_preview")
    file_data = fields.Binary(string="Archivo", readonly=True, attachment=False)
    file_name = fields.Char(readonly=True)

    @api.model
    def _default_date_from(self):
        first = fields.Date.context_today(self).replace(day=1)
        return (first - timedelta(days=1)).replace(day=1)

    @api.model
    def _check_manager(self):
        if not self.env.user.has_group("project.group_project_manager"):
            raise AccessError(_(
                "Solo los gerentes de proyectos pueden generar el informe general de horas."
            ))

    # ------------------------------------------------------------------
    # Selección
    # ------------------------------------------------------------------

    def _get_period(self):
        """(desde, hasta) sin pasar de hoy; ``(None, None)`` si no es válido."""
        self.ensure_one()
        if self.period_type == "month":
            if not self.month or not 1 < self.year < 9999:
                return None, None
            month = int(self.month)
            start = date(self.year, month, 1)
            end = date(self.year, month, calendar.monthrange(self.year, month)[1])
        else:
            start, end = self.date_from, self.date_to
        if not start or not end:
            return None, None
        end = min(end, fields.Date.context_today(self))
        return (start, end) if start <= end else (None, None)

    def _get_entry_domain(self, start, end):
        domain = [("date", ">=", start), ("date", "<=", end)]
        if self.company_type != "all":
            domain.append(("company_type", "=", self.company_type))
        if self.employee_ids:
            domain.append(("employee_id", "in", self.employee_ids._origin.ids))
        return domain

    def _get_employees(self, start, end):
        """Equipo de la empresa elegida y quienes tienen horas en el periodo."""
        Entry = self.env["project.task.time.entry"].sudo()
        with_hours = Entry.search(self._get_entry_domain(start, end)).employee_id
        if not self.include_without_hours:
            employees = with_hours
        else:
            filters = {} if self.company_type == "all" else {"company_type": self.company_type}
            roster = Entry._time_grid_roster(filters)
            if self.employee_ids:
                roster &= self.employee_ids._origin.sudo()
            employees = with_hours | roster
        return employees.sudo().sorted(lambda employee: (employee.name or "").lower())

    @api.depends("company_type")
    def _compute_available_employee_ids(self):
        Entry = self.env["project.task.time.entry"].sudo()
        for wizard in self:
            filters = {} if wizard.company_type == "all" else {
                "company_type": wizard.company_type,
            }
            wizard.available_employee_ids = Entry._time_grid_roster(filters)

    @api.onchange("company_type")
    def _onchange_company_type(self):
        self.employee_ids = self.employee_ids._origin & self.available_employee_ids._origin

    @api.depends("period_type", "month", "year", "date_from", "date_to", "company_type",
                 "employee_ids", "include_without_hours")
    def _compute_preview(self):
        for wizard in self:
            start, end = wizard._get_period()
            if not start:
                wizard.employee_count = wizard.total_hours = 0
                continue
            wizard.employee_count = len(wizard._get_employees(start, end))
            wizard.total_hours = sum(self.env["project.task.time.entry"].sudo().search(
                wizard._get_entry_domain(start, end)
            ).mapped("unit_amount"))

    # ------------------------------------------------------------------
    # Datos
    # ------------------------------------------------------------------

    def _get_months(self, start, end):
        """Meses del periodo con sus días, festivos y jornada de la compañía."""
        work_calendar = self.env.company.sudo().resource_calendar_id
        holidays = work_calendar._tdp_holidays(start, end) if work_calendar else {}
        months = []
        first = start.replace(day=1)
        while first <= end:
            last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
            month_start, month_end = max(first, start), min(last, end)
            days = [
                month_start + timedelta(days=offset)
                for offset in range((month_end - month_start).days + 1)
            ]
            workdays = [
                day for day in days
                if day not in holidays
                and work_calendar and work_calendar._tdp_weekday_hours(day.weekday())
            ]
            month_holidays = [
                day for day in days
                if day in holidays and work_calendar._tdp_weekday_hours(day.weekday())
            ]
            name = MONTH_NAMES[first.month - 1]
            title = f"{name.capitalize()} {first.year}"
            if month_start > first:
                partial = f"del {month_start.day} al {month_end.day}"
            elif month_end < last:
                partial = f"al {month_end.day}"
            else:
                partial = ""
            months.append({
                "start": month_start,
                "end": month_end,
                "name": name,
                "title_name": name.capitalize(),
                "short": name[:3].capitalize(),
                "year": first.year,
                "title_plain": title,
                "title": f"{title} ({partial})" if partial else title,
                "partial_long": f" ({partial} de {name})" if partial else "",
                "partial_short": f" {partial}" if partial else "",
                "card_partial": f"{partial} {name[:3]}" if partial else "",
                "workdays": len(workdays),
                "workday_hours": sum(
                    work_calendar._tdp_weekday_hours(day.weekday()) for day in workdays
                ),
                "holidays_text": (
                    f"{join_names(str(day.day) for day in month_holidays)} de {name}"
                    if month_holidays else ""
                ),
                "days": [{
                    "date": day,
                    "weekday": WEEKDAY_SHORT[day.weekday()],
                    "weekend": day.weekday() >= 5,
                    "holiday": day in holidays,
                } for day in days],
            })
            first = last + timedelta(days=1)
        return months

    def _get_report_data(self):
        self.ensure_one()
        self._check_manager()
        start, end = self._get_period()
        if not start:
            raise UserError(_("Indique un periodo válido que ya haya comenzado."))
        months = self._get_months(start, end)
        if len(months) > MAX_MONTHS:
            raise UserError(_("El informe general admite hasta %s meses.", MAX_MONTHS))
        employees = self._get_employees(start, end)
        if not employees:
            raise UserError(_("No hay empleados ni horas registradas en este periodo."))

        Entry = self.env["project.task.time.entry"].sudo()
        logged = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        projects = {}
        for employee, project, day, hours in Entry._read_group(
            self._get_entry_domain(start, end),
            groupby=["employee_id", "project_id", "date:day"],
            aggregates=["unit_amount:sum"],
        ):
            logged[employee.id][project.id][fields.Date.to_date(day)] += hours
            projects.setdefault(project.id, {
                "name": project.name or _("Sin proyecto"), "hours": [0.0] * len(months),
            })
        expected = Entry._time_grid_expected_hours(employees, start, end)
        holidays = Entry._time_grid_holidays(employees, start, end)

        rows = []
        for employee in employees:
            employee_expected = expected.get(employee.id, {})
            employee_holidays = holidays.get(employee.id, {})
            values = []
            for index, month in enumerate(months):
                def in_month(day, month=month):
                    return month["start"] <= day <= month["end"]

                month_projects, daily = [], defaultdict(float)
                for project_id, by_day in logged[employee.id].items():
                    hours = sum(amount for day, amount in by_day.items() if in_month(day))
                    if not hours:
                        continue
                    month_projects.append((projects[project_id]["name"], hours))
                    projects[project_id]["hours"][index] += hours
                    for day, amount in by_day.items():
                        if in_month(day):
                            daily[day] += amount
                workdays = {
                    day: hours for day, hours in employee_expected.items()
                    if hours and in_month(day) and day not in employee_holidays
                }
                month_holidays = {
                    day: hours for day, (hours, _name) in employee_holidays.items()
                    if in_month(day)
                }
                values.append({
                    "hours": sum(daily.values()),
                    "capacity": sum(workdays.values()),
                    "projects": sorted(month_projects, key=lambda item: (-item[1], item[0])),
                    "daily": dict(daily),
                    "workdays": sorted(workdays),
                    "holidays": month_holidays,
                    "holiday_hours": sum(month_holidays.values()),
                    "missing_days": sorted(day for day in workdays if not daily.get(day)),
                })
            company = dict(self.env["hr.employee"]._fields["company_type"].selection or {}).get(
                employee.company_type
            ) if employee.company_type else False
            row = {
                "name": employee.name,
                "company_type": employee.company_type or False,
                "company_label": company or _("Sin etiqueta"),
                "company_text": company or _("sin etiqueta en Odoo"),
                "months": values,
            }
            row["observation"] = (
                self._get_employee_observation(months, values)
                if self.include_observations else ""
            )
            rows.append(row)

        period = self._get_period_text(months)
        labels = {
            "all": ("TDP Y ABI", "TDP y ABI", "de TDP y ABI", "filtro TDP y ABI"),
            "tdp": ("TDP", "TDP", "de TDP", "filtro TDP"),
            "abi": ("ABI", "ABI", "de ABI", "filtro ABI"),
        }[self.company_type]
        scope = _("todos los empleados") if not self.employee_ids else _("empleados seleccionados")
        return {
            "date": self.report_date,
            "document": f"Informe General de Horas por Empleado – {period}",
            "company_title": labels[0],
            "company_label": labels[1],
            "company_scope": labels[2],
            "company_filter": f"todos los proyectos, {scope}, {labels[3]}",
            "months": months,
            "employees": rows,
            "projects": sorted(
                projects.values(), key=lambda project: (-sum(project["hours"]), project["name"]),
            ),
            "observations": (
                self._get_observations(months, rows) if self.include_observations else []
            ),
            "evidence": self.include_evidence,
            "source": [
                ("Fuente:",),
                f" Odoo › Proyecto › Horas, vista por empleado, todos los proyectos, {scope}, "
                f"{labels[3]}. ",
                ("Periodo:",), f" {self._get_date_span(start, end)}. ",
                ("Fecha de consulta:",),
                f" {self._get_long_date(fields.Date.context_today(self))}. Las horas se toman "
                "directamente de los registros de Odoo, sin el festivo que el sistema suma a cada "
                "empleado.",
            ],
        }

    @api.model
    def _get_long_date(self, day):
        return f"{day.day} de {MONTH_NAMES[day.month - 1]} de {day.year}"

    @api.model
    def _get_date_span(self, start, end):
        first = f"{start.day} de {MONTH_NAMES[start.month - 1]}"
        if start.year != end.year:
            first += f" de {start.year}"
        return f"{first} al {self._get_long_date(end)}"

    @api.model
    def _get_period_text(self, months):
        """«Octubre y Noviembre 2026», o con cada año si cambia."""
        if months[0]["year"] == months[-1]["year"]:
            return f"{join_names(month['title_name'] for month in months)} {months[0]['year']}"
        return join_names(month["title_plain"] for month in months)

    # ------------------------------------------------------------------
    # Observaciones
    # ------------------------------------------------------------------

    @api.model
    def _get_gap(self, values):
        """Racha más larga de días hábiles sin horas, si vale la pena citarla."""
        best, current = [], []
        for day in values["workdays"]:
            current = current + [day] if day in values["missing_days"] else []
            if len(current) > len(best):
                best = current
        return best if len(best) >= GAP_DAYS else []

    @api.model
    def _get_employee_observation(self, months, values):
        if not any(month["hours"] for month in values):
            return ""
        sentences = []
        full = [
            month["name"] for month, data in zip(months, values)
            if data["capacity"] and data["hours"] >= data["capacity"]
        ]
        if full:
            where = (
                _("en ambos meses") if len(full) == len(months) == 2
                else _("en todos los meses") if len(full) == len(months) > 2
                else _("en %s", join_names(full))
            )
            sentences.append(_("Ocupación completa %s.", where))
        for month, data in zip(months, values):
            if not data["hours"]:
                sentences.append(_("Sin horas en %s.", month["name"]))
                continue
            facts = []
            off_days = []
            for day in sorted(data["daily"]):
                if day in data["workdays"] or not data["daily"][day]:
                    continue
                hours = format_hour_minutes(data["daily"][day])
                if day in data["holidays"]:
                    off_days.append(_("%(hours)s h en el festivo del %(day)s",
                                      hours=hours, day=day.day))
                else:
                    off_days.append(_("%(hours)s h el %(weekday)s %(day)s", hours=hours,
                                      weekday=WEEKDAYS[day.weekday()], day=day.day))
            if len(off_days) > 4:
                total = sum(
                    hours for day, hours in data["daily"].items() if day not in data["workdays"]
                )
                facts.append(_("registra %(hours)s h en %(count)s días no laborables",
                               hours=format_hour_minutes(total), count=len(off_days)))
            elif off_days:
                facts.append(_("registra %s", join_names(off_days)))
            longest = max(data["daily"], key=lambda day: data["daily"][day])
            if data["daily"][longest] > LONG_DAY_HOURS:
                facts.append(_(
                    "tiene jornadas de hasta %(hours)s h (%(weekday)s %(day)s)",
                    hours=format_hour_minutes(data["daily"][longest]),
                    weekday=WEEKDAYS[longest.weekday()], day=longest.day,
                ))
            gap = self._get_gap(data)
            if gap:
                facts.append(_("no registra horas del %(start)s al %(end)s",
                               start=gap[0].day, end=gap[-1].day))
            if facts:
                sentences.append(_("En %(month)s %(facts)s.", month=month["name"],
                                   facts=join_names(facts)))
        return " ".join(sentences)

    @api.model
    def _get_observations(self, months, employees):
        """Lista general: título en negrita y nombres de cada caso."""
        def names(condition):
            return [employee["name"] for employee in employees if condition(employee)]

        def add(title, people):
            if people:
                items.append([(f"{title}:",), f" {join_names(people)}."])

        items = []
        several = len(months) > 1
        absent = names(lambda employee: not any(m["hours"] for m in employee["months"]))
        if several:
            count = {2: "dos", 3: "tres", 4: "cuatro"}[len(months)]
            add(_("Sin horas en ninguno de los %s meses", count), absent)
        else:
            add(_("Sin horas en %s", months[0]["name"]), absent)
        for index, month in enumerate(months if several else []):
            add(_("Sin horas en %s", month["name"]), names(
                lambda employee, index=index: not employee["months"][index]["hours"]
                and employee["name"] not in absent
            ))
        for index, month in enumerate(months):
            add(_("Ocupación completa en %s", month["name"]), names(
                lambda employee, index=index: employee["months"][index]["capacity"]
                and employee["months"][index]["hours"] >= employee["months"][index]["capacity"]
            ))

        def off_hours(employee, holidays):
            return sum(
                hours
                for month in employee["months"] for day, hours in month["daily"].items()
                if day not in month["workdays"] and (day in month["holidays"]) == holidays
            )

        for title, holidays in (
            (_("Horas en fines de semana"), False), (_("Horas trabajadas en festivos"), True),
        ):
            add(title, [
                f"{employee['name']} ({format_hour_minutes(off_hours(employee, holidays))} h)"
                for employee in employees if off_hours(employee, holidays)
            ])
        add(_("Jornadas de más de %s h en un día", LONG_DAY_HOURS), names(
            lambda employee: any(
                hours > LONG_DAY_HOURS
                for month in employee["months"] for hours in month["daily"].values()
            )
        ))
        gaps = [
            employee["name"] for employee in employees
            if employee["name"] not in absent
            and any(month["hours"] and self._get_gap(month) for month in employee["months"])
        ]
        add(_("%s o más días hábiles seguidos sin registro", GAP_DAYS), gaps)
        if any(month["holidays_text"] for month in months):
            items.append([
                (_("Festivos:"),),
                _(" Odoo suma la jornada de cada día festivo a todos los empleados. Este informe "
                  "no la cuenta como horas trabajadas."),
            ])
        return items

    # ------------------------------------------------------------------
    # Generación
    # ------------------------------------------------------------------

    def action_generate(self):
        data = self._get_report_data()
        name = report_file_name(
            "Informe_General_Horas_Empleados", self._get_period_text(data["months"]),
        ) + ".docx"
        self.write({
            "file_data": base64.b64encode(render_general_hours_report(data)), "file_name": name,
        })
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{self._name}/{self.id}/file_data/{name}?download=true",
            "target": "self",
        }
