from collections import defaultdict
from datetime import datetime, time, timedelta

import logging

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .project_project import COMPANY_TYPE_SELECTION, WARRANTY_TIMEZONE

_logger = logging.getLogger(__name__)

MAX_GRID_DAYS = 62

# Las alertas semanales de horas se calculan con el calendario de Colombia.
TIME_ALERT_TIMEZONE = WARRANTY_TIMEZONE
WEEKDAY_LABELS = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")

# group_by -> (first level field, second level field)
TIME_GRID_GROUPINGS = {
    "employee": ("employee_id", "project_id"),
    "project": ("project_id", "employee_id"),
    "company": ("company_type", "employee_id"),
    "customer": ("customer_id", "project_id"),
}


class ProjectTaskTimeEntry(models.Model):
    _name = "project.task.time.entry"
    _description = "Registro de horas"
    _order = "date desc, id desc"

    # Staffing services log hours on the project, without a task.
    task_id = fields.Many2one(
        "project.task",
        string="Tarea",
        ondelete="cascade",
        index=True,
    )
    project_id = fields.Many2one(
        "project.project",
        string="Proyecto",
        compute="_compute_project_id",
        store=True,
        precompute=True,
        readonly=False,
        ondelete="cascade",
        index=True,
    )
    partner_id = fields.Many2one(
        related="project_id.partner_id",
        string="Cliente",
        store=True,
    )
    # Company of the customer: contacts of one company are grouped together.
    customer_id = fields.Many2one(
        "res.partner",
        related="project_id.partner_id.commercial_partner_id",
        string="Empresa cliente",
        store=True,
        index=True,
    )
    company_id = fields.Many2one(
        "res.company",
        string="Compañía",
        compute="_compute_company_id",
        store=True,
    )
    date = fields.Date(
        string="Fecha",
        required=True,
        default=fields.Date.context_today,
        index=True,
    )
    employee_id = fields.Many2one(
        "hr.employee",
        string="Empleado",
        compute="_compute_employee_id",
        store=True,
        precompute=True,
        readonly=False,
        required=True,
        index=True,
    )
    user_id = fields.Many2one(
        related="employee_id.user_id",
        string="Usuario",
        store=True,
        index=True,
    )
    company_type = fields.Selection(
        string="Empresa (TDP/ABI)",
        related="employee_id.company_type",
        store=True,
        # The source field is HR-only; TDP/ABI is not sensitive here.
        groups="base.group_user",
    )
    name = fields.Char(string="Descripción")
    activity_type_id = fields.Many2one(
        "project.activity.type",
        string="Tipo de actividad",
        ondelete="restrict",
        index=True,
        help="Clasifica las horas en los informes al cliente. Es opcional.",
    )
    unit_amount = fields.Float(string="Horas", required=True, default=0.0)
    # The default is needed for new records: onchange fills every field
    # without a default with False and never recomputes dependency-less fields.
    can_choose_employee = fields.Boolean(
        compute="_compute_can_choose_employee",
        default=lambda self: self._is_project_manager() or self._is_responsible_role(),
    )

    @api.model
    def _is_project_manager(self):
        return self.env.user.has_group("project.group_project_manager")

    @api.model
    def _is_responsible_role(self):
        return self.env.user.has_group(
            "project_custom_extension.group_project_responsible"
        )

    def _can_log_for_others(self):
        """Managers log hours for anyone; a responsable, on their projects."""
        if self.env.su or self._is_project_manager():
            return True
        return bool(self.project_id) and self.project_id._is_responsible_of()

    @api.depends("task_id")
    def _compute_project_id(self):
        for entry in self:
            if entry.task_id:
                entry.project_id = entry.task_id.project_id

    @api.depends("task_id.company_id", "project_id.company_id")
    def _compute_company_id(self):
        for entry in self:
            entry.company_id = entry.task_id.company_id or entry.project_id.company_id

    @api.constrains("task_id", "project_id")
    def _check_task_or_project(self):
        for entry in self:
            if not entry.task_id and not entry.project_id:
                raise ValidationError(
                    _("Indique la tarea o el proyecto de las horas registradas.")
                )
            if entry.task_id and entry.task_id.project_id != entry.project_id:
                raise ValidationError(
                    _("La tarea no pertenece al proyecto de las horas registradas.")
                )
            if not entry.task_id and entry.project_id.project_type != "staffing":
                raise ValidationError(_(
                    "Solo los servicios de staffing registran horas sin tarea; "
                    "elija una tarea del proyecto %(project)s.",
                    project=entry.project_id.display_name,
                ))

    @api.model
    def _is_client_only(self):
        return (
            self.env.user.has_group("project_custom_extension.group_project_client")
            and not self._is_project_manager()
        )

    @api.depends_context("uid")
    @api.depends("project_id")
    def _compute_can_choose_employee(self):
        for entry in self:
            entry.can_choose_employee = entry._can_log_for_others()

    @api.depends("task_id")
    def _compute_employee_id(self):
        own_employee = self.env.user.employee_id
        for entry in self:
            if entry.employee_id:
                entry.employee_id = entry.employee_id
                continue
            assignees = entry.task_id.user_ids
            if entry._can_log_for_others() and self.env.user not in assignees:
                assignee_employee = assignees.employee_id[:1]
                entry.employee_id = assignee_employee or own_employee
            else:
                entry.employee_id = own_employee

    @api.constrains("unit_amount")
    def _check_unit_amount(self):
        for entry in self:
            if not 0 < entry.unit_amount <= 24:
                raise ValidationError(
                    _("Las horas registradas deben ser mayores a 0 y no superar 24.")
                )

    @api.constrains("employee_id")
    def _check_employee_user(self):
        for entry in self.sudo():
            if not entry.employee_id.user_id:
                raise ValidationError(_(
                    "El empleado %(employee)s no tiene un usuario asociado.",
                    employee=entry.employee_id.name,
                ))

    def _check_time_entry_access(self):
        if self.env.su or self._is_project_manager():
            return
        if self.env.user.has_group(
            "project_custom_extension.group_project_client"
        ) or not self.env.user.has_group("project.group_project_user"):
            raise AccessError(_("No tiene permiso para registrar horas."))

    def _check_own_employee(self):
        """Hours for somebody else: managers, or the responsable of the project."""
        if self.env.su or self._is_project_manager():
            return
        for entry in self.sudo():
            if entry.employee_id.user_id != self.env.user and not entry.with_env(
                self.env
            )._can_log_for_others():
                raise AccessError(_(
                    "Solo puede registrar horas a su nombre; el responsable del "
                    "proyecto o un gerente pueden registrarlas por otras personas."
                ))

    def _check_task_readable(self, task_ids):
        if self.env.su or not task_ids:
            return
        self.env["project.task"].browse(task_ids).check_access("read")

    def _check_project_readable(self, project_ids):
        if self.env.su or not project_ids:
            return
        self.env["project.project"].browse(project_ids).check_access("read")

    @api.model_create_multi
    def create(self, vals_list):
        self._check_time_entry_access()
        self._check_task_readable({
            values["task_id"] for values in vals_list if values.get("task_id")
        })
        self._check_project_readable({
            values["project_id"] for values in vals_list if values.get("project_id")
        })
        entries = super().create(vals_list)
        entries._check_own_employee()
        return entries

    def write(self, vals):
        self._check_time_entry_access()
        if vals.get("task_id"):
            self._check_task_readable({vals["task_id"]})
        if vals.get("project_id"):
            self._check_project_readable({vals["project_id"]})
        result = super().write(vals)
        if {"employee_id", "task_id", "project_id"} & set(vals):
            self._check_own_employee()
        return result

    def unlink(self):
        self._check_time_entry_access()
        return super().unlink()

    # ------------------------------------------------------------------
    # Resumen de horas (cuadrícula OWL)
    # ------------------------------------------------------------------

    @api.model
    def _time_grid_group_value(self, group_by_field, value):
        """(key, name) de un valor de agrupación de `_read_group`."""
        if group_by_field == "company_type":
            labels = dict(COMPANY_TYPE_SELECTION)
            return (value or "none", labels.get(value) or _("Sin empresa"))
        if group_by_field == "project_id":
            # The entry is readable, its project may not be (archived).
            return (value.id or 0, value.sudo().display_name or _("Sin proyecto"))
        if group_by_field in ("partner_id", "customer_id"):
            return (value.id or 0, value.sudo().display_name or _("Sin cliente"))
        return (value.id or 0, value.sudo().name or _("Sin empleado"))

    @api.model
    def _time_grid_expected_hours(self, employees, date_from, date_to):
        """Horas laborables por empleado y día según su calendario."""
        tz = pytz.timezone(self.env.context.get("tz") or self.env.user.tz or "UTC")
        start = tz.localize(datetime.combine(date_from, time.min))
        end = tz.localize(datetime.combine(date_to, time.max))
        employees = employees.sudo().filtered(
            lambda employee: employee.resource_calendar_id
            or employee.company_id.resource_calendar_id
        )
        if not employees:
            return {}
        work_time = employees._list_work_time_per_day(start, end)
        return {
            employee_id: {day: hours for day, hours in days}
            for employee_id, days in work_time.items()
        }

    @api.model
    def _time_grid_holidays(self, employees, date_from, date_to):
        """Festivos laborables por empleado: ``{employee_id: {fecha: (horas, nombre)}}``.

        Las horas son las del horario del empleado ese día de la semana: un
        festivo en fin de semana no suma nada.
        """
        result = {}
        holidays_by_calendar = {}
        for employee in employees.sudo():
            calendar = (
                employee.resource_calendar_id
                or employee.company_id.resource_calendar_id
            )
            if not calendar:
                continue
            if calendar not in holidays_by_calendar:
                holidays_by_calendar[calendar] = {
                    day: (calendar._tdp_weekday_hours(day.weekday()), name)
                    for day, name in calendar._tdp_holidays(date_from, date_to).items()
                }
            holidays = {
                day: values
                for day, values in holidays_by_calendar[calendar].items()
                if values[0]
            }
            if holidays:
                result[employee.id] = holidays
        return result

    @api.model
    def _time_grid_responsible_team(self, filters):
        """Equipo de los proyectos a cargo del responsable: asignados a tareas
        abiertas, miembros de staffing y quienes registraron horas allí."""
        projects = self.env["project.project"].search([
            ("active", "=", True),
            ("user_id", "=", self.env.user.id),
        ])
        if not projects:
            return self.env["hr.employee"]
        Task = self.env["project.task"]
        users = Task.search([
            ("project_id", "in", projects.ids),
            ("state", "in", Task.OPEN_STATES),
        ]).user_ids | projects.staffing_member_ids | self.env.user
        users |= self.search([("project_id", "in", projects.ids)]).user_id
        roster = self._time_grid_roster(filters)
        return roster.filtered(lambda employee: employee.user_id in users)

    @api.model
    def _time_grid_roster(self, filters):
        """Empleados que el gerente debe ver aunque no tengan horas."""
        user_group = self.env.ref("project.group_project_user")
        client_group = self.env.ref("project_custom_extension.group_project_client")
        domain = [
            ("user_id", "!=", False),
            ("user_id.share", "=", False),
            ("user_id.groups_id", "in", user_group.ids),
            ("user_id.groups_id", "not in", client_group.ids),
        ]
        if filters.get("employee_id"):
            domain.append(("id", "=", int(filters["employee_id"])))
        if filters.get("company_type"):
            domain.append(("company_type", "=", filters["company_type"]))
        return self.env["hr.employee"].sudo().search(domain)

    @api.model
    def get_time_grid_data(self, date_from, date_to, group_by="employee", filters=None):
        if self._is_client_only() or not self.env.user.has_group(
            "project.group_project_user"
        ):
            raise AccessError(_("No tiene permiso para consultar el registro de horas."))
        if group_by not in TIME_GRID_GROUPINGS:
            raise UserError(_("Agrupación no válida: %s", group_by))
        date_from = fields.Date.to_date(date_from)
        date_to = fields.Date.to_date(date_to)
        if not date_from or not date_to or date_from > date_to:
            raise UserError(_("El rango de fechas no es válido."))
        if (date_to - date_from).days >= MAX_GRID_DAYS:
            raise UserError(_("El rango no puede superar %s días.", MAX_GRID_DAYS))

        filters = filters or {}
        is_manager = self._is_project_manager()
        is_responsible = not is_manager and self._is_responsible_role()
        today = fields.Date.context_today(self)
        first_field, second_field = TIME_GRID_GROUPINGS[group_by]

        period_domain = [("date", ">=", date_from), ("date", "<=", date_to)]
        domain = list(period_domain)
        if filters.get("project_id"):
            domain.append(("project_id", "=", int(filters["project_id"])))
        if filters.get("employee_id"):
            domain.append(("employee_id", "=", int(filters["employee_id"])))
        if filters.get("company_type"):
            domain.append(("company_type", "=", filters["company_type"]))

        company_calendar = self.env.company.resource_calendar_id
        company_holidays = (
            company_calendar._tdp_holidays(date_from, date_to)
            if company_calendar else {}
        )
        days = []
        day = date_from
        while day <= date_to:
            days.append({
                "date": fields.Date.to_string(day),
                "is_weekend": day.weekday() >= 5,
                "is_today": day == today,
                "holiday": company_holidays.get(day, False),
            })
            day += timedelta(days=1)

        groups = {}

        def get_group(key, name, employee=False):
            if key not in groups:
                groups[key] = {
                    "key": key,
                    "name": name,
                    "employee_id": employee.id if employee else False,
                    "company_type": False,
                    "daily": defaultdict(float),
                    "total": 0.0,
                    "lines": {},
                    "expected": False,
                    "balance": False,
                    "missing_days": [],
                }
            return groups[key]

        rows = self._read_group(
            domain,
            groupby=[first_field, second_field, "date:day"],
            aggregates=["unit_amount:sum"],
        )
        totals_daily = defaultdict(float)
        for first_value, second_value, row_day, hours in rows:
            first_key, first_name = self._time_grid_group_value(first_field, first_value)
            second_key, second_name = self._time_grid_group_value(
                second_field, second_value
            )
            day_key = fields.Date.to_string(row_day)
            group = get_group(
                first_key,
                first_name,
                first_value if first_field == "employee_id" else False,
            )
            line = group["lines"].setdefault(second_key, {
                "key": second_key,
                "name": second_name,
                "employee_id": second_value.id if second_field == "employee_id" else False,
                "project_id": second_value.id if second_field == "project_id" else False,
                "is_holiday": False,
                "daily": defaultdict(float),
                "total": 0.0,
            })
            group["daily"][day_key] += hours
            group["total"] += hours
            line["daily"][day_key] += hours
            line["total"] += hours
            totals_daily[day_key] += hours

        if group_by == "employee":
            employees = self.env["hr.employee"].browse([
                group["employee_id"] for group in groups.values() if group["employee_id"]
            ])
            if is_manager and not filters.get("project_id"):
                employees |= self._time_grid_roster(filters)
            elif is_responsible and not filters.get("project_id"):
                employees |= self._time_grid_responsible_team(filters)
            elif not is_manager and self.env.user.employee_id:
                employees |= self.env.user.employee_id
            for employee in employees.sudo():
                get_group(employee.id, employee.name, employee)
            expected = self._time_grid_expected_hours(employees, date_from, date_to)
            holidays = self._time_grid_holidays(employees, date_from, date_to)
            for group in groups.values():
                employee = employees.sudo().browse(group["employee_id"])
                group["company_type"] = employee.company_type or False
                expected_by_day = expected.get(employee.id)
                if expected_by_day is None:
                    continue
                # A responsable only sees part of the hours of other people
                # (those of their projects): no expected hours or balance.
                if not is_manager and employee.user_id != self.env.user:
                    continue
                # Holidays count as worked hours (tarea 2595): the calendar
                # removes them from the expected hours, so they are added back
                # as expected and credited as a "Festivo" line.
                employee_holidays = holidays.get(employee.id, {})
                if employee_holidays:
                    holiday_line = group["lines"].setdefault("holiday", {
                        "key": "holiday",
                        "name": _("Festivo"),
                        "employee_id": False,
                        "project_id": False,
                        "is_holiday": True,
                        "holiday_names": {},
                        "daily": defaultdict(float),
                        "total": 0.0,
                    })
                    for holiday, (hours, holiday_name) in employee_holidays.items():
                        day_key = fields.Date.to_string(holiday)
                        expected_by_day[holiday] = hours
                        holiday_line["daily"][day_key] += hours
                        holiday_line["total"] += hours
                        holiday_line["holiday_names"][day_key] = holiday_name
                        group["daily"][day_key] += hours
                        group["total"] += hours
                        totals_daily[day_key] += hours
                expected_to_date = sum(
                    hours for day, hours in expected_by_day.items() if day <= today
                )
                logged_to_date = sum(
                    hours for day_key, hours in group["daily"].items()
                    if fields.Date.to_date(day_key) <= today
                )
                group["expected"] = sum(expected_by_day.values())
                group["balance"] = logged_to_date - expected_to_date
                group["missing_days"] = sorted(
                    fields.Date.to_string(day)
                    for day, hours in expected_by_day.items()
                    if hours and day <= today
                    and not group["daily"].get(fields.Date.to_string(day))
                )

        def serialize_lines(lines):
            return sorted(
                (dict(line, daily=dict(line["daily"])) for line in lines.values()),
                key=lambda line: (line["is_holiday"], line["name"].lower()),
            )

        serialized_groups = sorted(
            (
                dict(group, daily=dict(group["daily"]), lines=serialize_lines(group["lines"]))
                for group in groups.values()
            ),
            key=lambda group: group["name"].lower(),
        )

        option_rows = self._read_group(period_domain, groupby=["project_id", "employee_id"])
        project_options = {}
        employee_options = {}
        for project, employee in option_rows:
            if project:
                project_options[project.id] = project.sudo().display_name
            if employee:
                employee_options[employee.id] = employee.sudo().name
        if filters.get("project_id") and int(filters["project_id"]) not in project_options:
            project = self.env["project.project"].browse(int(filters["project_id"])).exists()
            if project:
                project_options[project.id] = project.display_name
        if is_manager:
            for employee in self._time_grid_roster({}):
                employee_options.setdefault(employee.id, employee.name)
        elif is_responsible:
            for employee in self._time_grid_responsible_team({}):
                employee_options.setdefault(employee.id, employee.name)

        def sorted_options(options):
            return sorted(
                ([key, name] for key, name in options.items()),
                key=lambda item: (item[1] or "").lower(),
            )

        return {
            "date_from": fields.Date.to_string(date_from),
            "date_to": fields.Date.to_string(date_to),
            "group_by": group_by,
            "days": days,
            "groups": serialized_groups,
            "totals": {
                "daily": dict(totals_daily),
                "total": sum(totals_daily.values()),
            },
            "filters": {
                "projects": sorted_options(project_options),
                "employees": sorted_options(employee_options),
                "company_types": [list(item) for item in COMPANY_TYPE_SELECTION],
            },
            "is_manager": is_manager,
            "can_filter_employees": is_manager or is_responsible,
            "today": fields.Date.to_string(today),
        }

    # ------------------------------------------------------------------
    # Alertas semanales de horas
    # ------------------------------------------------------------------

    @api.model
    def _time_entry_missing_hours(self, employees, date_from, date_to):
        """Empleados con días laborables sin horas entre las dos fechas.

        Solo cuenta hasta hoy, con el calendario de cada empleado y la misma
        regla que los días faltantes del reporte de horas. Devuelve
        ``{employee: {"missing_days", "expected", "logged"}}``.
        """
        date_to = min(date_to, fields.Date.context_today(self))
        if not employees or date_from > date_to:
            return {}
        expected = self._time_grid_expected_hours(employees, date_from, date_to)
        logged = defaultdict(lambda: defaultdict(float))
        for employee, day, hours in self.sudo()._read_group(
            [
                ("employee_id", "in", employees.ids),
                ("date", ">=", date_from),
                ("date", "<=", date_to),
            ],
            groupby=["employee_id", "date:day"],
            aggregates=["unit_amount:sum"],
        ):
            logged[employee.id][fields.Date.to_date(day)] += hours

        holidays = self._time_grid_holidays(employees, date_from, date_to)
        result = {}
        for employee in employees:
            expected_by_day = expected.get(employee.id)
            if not expected_by_day:
                continue
            # Holidays are not working days, even if the calendar did not
            # subtract a global leave for them.
            employee_holidays = holidays.get(employee.id, {})
            expected_by_day = {
                day: hours for day, hours in expected_by_day.items()
                if day not in employee_holidays
            }
            missing_days = sorted(
                day for day, hours in expected_by_day.items()
                if hours and not logged[employee.id].get(day)
            )
            if missing_days:
                result[employee] = {
                    "missing_days": missing_days,
                    "expected": sum(expected_by_day.values()),
                    "logged": sum(logged[employee.id].values()),
                }
        return result

    @api.model
    def _time_alert_row(self, employee, info):
        def format_hours(value):
            minutes = round(value * 60)
            return f"{minutes // 60}:{minutes % 60:02d}"

        return {
            "name": employee.name,
            "days": ", ".join(
                f"{WEEKDAY_LABELS[day.weekday()]} {day.strftime('%d/%m')}"
                for day in info["missing_days"]
            ),
            "logged": format_hours(info["logged"]),
            "expected": format_hours(info["expected"]),
        }

    @api.model
    def _time_alert_rows(self, missing):
        return sorted(
            (self._time_alert_row(employee, info) for employee, info in missing.items()),
            key=lambda row: row["name"].lower(),
        )

    @api.model
    def _time_alert_send(self, template, user, values):
        """Encola el correo de la plantilla para un usuario; False si no tiene correo."""
        email = user.email.strip() if user.email else False
        if not email:
            _logger.info("Alerta de horas sin enviar: %s no tiene correo.", user.login)
            return False
        template.with_context(**values).send_mail(
            user.id,
            force_send=False,
            email_values={"email_to": email},
        )
        return True

    @api.model
    def _time_alert_grid_url(self):
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url")
        return f"{base_url}/odoo/action-project_custom_extension.action_project_timesheet_grid"

    @api.model
    def _cron_remind_missing_hours(self):
        """Viernes: recuerda a cada persona los días de la semana sin horas.

        No cuenta el día en curso: el recordatorio sale a media tarde y aún
        hay tiempo de registrar las horas de hoy. Los festivos no cuentan.
        """
        self = self.sudo().with_context(tz=TIME_ALERT_TIMEZONE)
        today = fields.Date.context_today(self)
        week_start = today - timedelta(days=today.weekday())
        missing = self._time_entry_missing_hours(
            self._time_grid_roster({}), week_start, today - timedelta(days=1)
        )
        template = self.env.ref(
            "project_custom_extension.mail_template_missing_hours_reminder"
        )
        week_label = self._time_alert_week_label(week_start, today)
        grid_url = self._time_alert_grid_url()
        sent = 0
        for employee, info in missing.items():
            sent += self._time_alert_send(template, employee.user_id, {
                "missing_row": self._time_alert_row(employee, info),
                "week_label": week_label,
                "grid_url": grid_url,
            })
        _logger.info(
            "Recordatorio de horas: %s personas con días sin registrar, %s correos.",
            len(missing), sent,
        )
        return True

    @api.model
    def _time_alert_week_label(self, date_from, date_to):
        return f"{date_from.strftime('%d/%m')} – {date_to.strftime('%d/%m/%Y')}"

    @api.model
    def _cron_notify_missing_hours_summary(self):
        """Lunes: resumen de la semana anterior de quién no registró horas.

        Los gerentes de proyecto reciben a todos; cada PM, solo a las
        personas de sus proyectos (asignadas a tareas abiertas o con horas
        en ellos esa semana).
        """
        self = self.sudo().with_context(tz=TIME_ALERT_TIMEZONE)
        today = fields.Date.context_today(self)
        week_start = today - timedelta(days=today.weekday() + 7)
        week_end = week_start + timedelta(days=6)
        missing = self._time_entry_missing_hours(
            self._time_grid_roster({}), week_start, week_end
        )
        if not missing:
            return True

        template = self.env.ref(
            "project_custom_extension.mail_template_missing_hours_summary"
        )
        week_label = self._time_alert_week_label(week_start, week_end)
        grid_url = self._time_alert_grid_url()
        manager_group = self.env.ref("project.group_project_manager")
        managers = self.env["res.users"].search([
            ("groups_id", "in", manager_group.ids),
            ("share", "=", False),
        ])
        all_rows = self._time_alert_rows(missing)
        for manager in managers:
            self._time_alert_send(template, manager, {
                "missing_rows": all_rows,
                "week_label": week_label,
                "grid_url": grid_url,
                "scope_label": _("todo el equipo"),
            })

        Task = self.env["project.task"]
        projects = self.env["project.project"].search([
            ("active", "=", True),
            ("last_update_status", "!=", "done"),
            ("user_id", "!=", False),
            ("user_id", "not in", managers.ids),
        ])
        for pm in projects.user_id:
            pm_projects = projects.filtered(lambda project: project.user_id == pm)
            assigned_users = Task.search([
                ("project_id", "in", pm_projects.ids),
                ("state", "in", Task.OPEN_STATES),
            ]).user_ids | pm_projects.staffing_member_ids
            logged_employees = self.search([
                ("project_id", "in", pm_projects.ids),
                ("date", ">=", week_start),
                ("date", "<=", week_end),
            ]).employee_id
            team = {
                employee: info for employee, info in missing.items()
                if employee.user_id in assigned_users or employee in logged_employees
            }
            if team:
                self._time_alert_send(template, pm, {
                    "missing_rows": self._time_alert_rows(team),
                    "week_label": week_label,
                    "grid_url": grid_url,
                    "scope_label": _("las personas de tus proyectos"),
                })
        return True
