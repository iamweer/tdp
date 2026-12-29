import base64
import calendar
import io
import re
import zipfile
from datetime import date

from markupsafe import Markup

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..models.project_hour_bag import HOURS_REPORT_TYPE_SELECTION
from ..report.hours_report_pdf import (
    format_date,
    format_hours,
    format_percent,
    render_hours_report,
)

PROVIDER = "TDP Solutions S.A.S."
RESPONSIBLE = "Equipo TDP Solutions"
MONTH_SELECTION = [
    ("1", "Enero"), ("2", "Febrero"), ("3", "Marzo"), ("4", "Abril"),
    ("5", "Mayo"), ("6", "Junio"), ("7", "Julio"), ("8", "Agosto"),
    ("9", "Septiembre"), ("10", "Octubre"), ("11", "Noviembre"), ("12", "Diciembre"),
]
GROUP_LABELS = {
    "phase": {
        "group_label": "Fase",
        "groups_title": "Horas por fase",
        "groups_kpi": "FASES CON HORAS",
    },
    "project": {
        "group_label": "Proyecto",
        "groups_title": "Horas por proyecto",
        "groups_kpi": "PROYECTOS CON HORAS",
    },
}
TASK_STATE_LABELS = {"1_done": "Finalizado", "1_canceled": "Cancelado"}


def report_file_name(*parts):
    """Nombre de archivo sin espacios ni caracteres especiales."""
    clean = (re.sub(r"[^\w.-]+", "_", str(part)).strip("_") for part in parts if part)
    return "_".join(part for part in clean if part)


class ProjectHoursReportWizard(models.TransientModel):
    _name = "project.hours.report.wizard"
    _description = "Generar informe de horas del proyecto"

    report_type = fields.Selection(
        HOURS_REPORT_TYPE_SELECTION, string="Informe", required=True, default="support",
    )
    partner_id = fields.Many2one(
        "res.partner",
        string="Cliente",
        domain="[('id', 'in', available_partner_ids)]",
        help="Vacío: proyectos sin cliente.",
    )
    available_partner_ids = fields.Many2many(
        "res.partner", compute="_compute_available_partner_ids",
    )
    client_name = fields.Char(
        string="Nombre en el informe",
        compute="_compute_client_name",
        store=True,
        precompute=True,
        readonly=False,
        required=True,
    )
    project_ids = fields.Many2many(
        "project.project",
        "project_hours_report_wizard_project_rel",
        string="Proyectos",
        domain="[('id', 'in', available_project_ids)]",
        required=True,
    )
    available_project_ids = fields.Many2many(
        "project.project",
        "project_hours_report_wizard_available_rel",
        compute="_compute_available_project_ids",
    )
    project_count = fields.Integer(compute="_compute_project_count")
    output_mode = fields.Selection(
        [
            ("separate", "Un PDF por proyecto (ZIP)"),
            ("consolidated", "Un solo PDF con las bolsas sumadas"),
        ],
        string="Varios proyectos",
        required=True,
        default="separate",
    )
    single_document = fields.Boolean(compute="_compute_project_count")

    period_type = fields.Selection(
        [("all", "Todo el proyecto"), ("month", "Un mes"), ("range", "Rango de fechas")],
        string="Periodo",
        required=True,
        default="all",
    )
    month = fields.Selection(
        MONTH_SELECTION,
        string="Mes",
        default=lambda self: str(fields.Date.context_today(self).month),
    )
    year = fields.Integer(
        string="Año", default=lambda self: fields.Date.context_today(self).year,
    )
    date_from = fields.Date(
        string="Desde", default=lambda self: fields.Date.context_today(self).replace(day=1),
    )
    date_to = fields.Date(string="Hasta", default=fields.Date.context_today)
    cutoff_date = fields.Date(
        string="Fecha de corte",
        compute="_compute_cutoff_date",
        store=True,
        precompute=True,
        readonly=False,
        required=True,
        help="El informe incluye las horas registradas hasta este día.",
    )

    group_by = fields.Selection(
        [("task", "Tarea"), ("phase", "Fase"), ("project", "Proyecto")],
        string="Agrupar horas por",
        required=True,
        default="task",
    )
    include_internal = fields.Boolean(
        string="Incluir tareas internas",
        help="Los clientes no ven las tareas internas en Odoo.",
    )
    prepared_by = fields.Char(
        string="Elaborado por", required=True, default=lambda self: self.env.user.name,
    )
    subtitle = fields.Char(
        string="Subtítulo", compute="_compute_subtitle", store=True, readonly=False,
    )
    notes = fields.Text(
        string="Notas",
        compute="_compute_notes",
        store=True,
        readonly=False,
        help="Una nota por línea.",
    )
    extra_notes = fields.Text(
        string="Notas adicionales", help="Una nota por línea; salen en todos los PDF.",
    )

    # Revisión previa
    activity_count = fields.Integer(string="Actividades", compute="_compute_preview")
    period_hours = fields.Float(string="Horas del periodo", compute="_compute_preview")
    bag_hours = fields.Float(string="Bolsa contratada", compute="_compute_preview")
    previous_hours = fields.Float(string="Consumo anterior", compute="_compute_preview")
    balance_hours = fields.Float(string="Saldo", compute="_compute_preview")
    incomplete_count = fields.Integer(compute="_compute_preview")
    unclassified_count = fields.Integer(compute="_compute_preview")
    warnings = fields.Html(compute="_compute_preview", sanitize=False)

    file_data = fields.Binary(string="Archivo", readonly=True, attachment=False)
    file_name = fields.Char(readonly=True)

    # ------------------------------------------------------------------
    # Valores iniciales y opciones
    # ------------------------------------------------------------------

    @api.model
    def _allowed_projects(self):
        """Todos para el gerente; los que tiene a cargo para el responsable."""
        user = self.env.user
        Project = self.env["project.project"]
        if user.has_group("project.group_project_manager"):
            return Project.search([])
        if user.has_group("project_custom_extension.group_project_responsible"):
            return Project.search([("user_id", "=", user.id)])
        return Project

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        if self.env.context.get("active_model") != "project.project":
            return values
        projects = self._allowed_projects().filtered(
            lambda project: project.id in (self.env.context.get("active_ids") or [])
        )
        if not projects:
            raise AccessError(_(
                "Solo puede generar informes de horas de los proyectos que tiene a cargo."
            ))
        if len(projects.partner_id.commercial_partner_id) > 1 or (
            projects.partner_id and not all(project.partner_id for project in projects)
        ):
            raise UserError(_("Seleccione proyectos de un mismo cliente."))
        values.update({
            "partner_id": projects.partner_id.commercial_partner_id.id,
            "project_ids": [Command.set(projects.ids)],
            "report_type": projects[0].hours_report_type or "support",
        })
        return values

    # Without a field dependency a new form does not get the value.
    @api.depends("partner_id")
    @api.depends_context("uid")
    def _compute_available_partner_ids(self):
        partners = self._allowed_projects().partner_id.commercial_partner_id
        for wizard in self:
            wizard.available_partner_ids = partners

    @api.depends("partner_id")
    @api.depends_context("uid")
    def _compute_available_project_ids(self):
        projects = self._allowed_projects()
        for wizard in self:
            wizard.available_project_ids = projects.filtered(
                lambda project: project.partner_id.commercial_partner_id
                == wizard.partner_id._origin
            )

    @api.onchange("partner_id")
    def _onchange_partner_id(self):
        available = self.available_project_ids._origin
        selected = self.project_ids._origin & available
        if not selected and len(available) == 1:
            selected = available
        self.project_ids = selected

    @api.depends("partner_id")
    def _compute_client_name(self):
        for wizard in self:
            wizard.client_name = wizard.partner_id.name or _("Sin cliente")

    @api.depends("project_ids", "output_mode")
    def _compute_project_count(self):
        for wizard in self:
            wizard.project_count = len(wizard.project_ids)
            wizard.single_document = (
                wizard.project_count <= 1 or wizard.output_mode == "consolidated"
            )

    # ------------------------------------------------------------------
    # Periodo
    # ------------------------------------------------------------------

    def _get_period(self):
        """(desde, hasta) del periodo; ``None`` si no tiene límite."""
        self.ensure_one()
        if self.period_type == "month" and self.month and 1 < self.year < 9999:
            month = int(self.month)
            last_day = calendar.monthrange(self.year, month)[1]
            return date(self.year, month, 1), date(self.year, month, last_day)
        if self.period_type == "range":
            return self.date_from or None, self.date_to or None
        return None, None

    @api.depends("period_type", "month", "year", "date_from", "date_to", "project_ids",
                 "include_internal")
    def _compute_cutoff_date(self):
        today = fields.Date.context_today(self)
        for wizard in self:
            _start, end = wizard._get_period()
            if end:
                wizard.cutoff_date = min(end, today)
                continue
            last = wizard.env["project.task.time.entry"].sudo().search(
                wizard._get_entry_domain(wizard.project_ids._origin & wizard._allowed_projects()),
                order="date desc", limit=1,
            )
            wizard.cutoff_date = last.date or today

    def _check_period(self):
        self.ensure_one()
        start, end = self._get_period()
        if self.period_type == "month" and not start:
            raise UserError(_("Indique el mes y el año del informe."))
        if self.period_type == "range" and not (start and end and start <= end):
            raise UserError(_("Indique un rango de fechas válido."))
        if (start and self.cutoff_date < start) or (end and self.cutoff_date > end):
            raise UserError(_("La fecha de corte debe estar dentro del periodo del informe."))

    # ------------------------------------------------------------------
    # Datos del informe
    # ------------------------------------------------------------------

    def _get_entry_domain(self, projects, internal=None):
        """Registros de los proyectos; sin tareas internas si no se piden."""
        domain = [("project_id", "in", projects.ids)]
        if internal:
            return domain + [("task_id.is_internal_task", "=", True)]
        if self.include_internal and internal is None:
            return domain
        return domain + [
            "|", ("task_id", "=", False), ("task_id.is_internal_task", "=", False),
        ]

    def _get_hours(self, projects):
        """Cálculos comunes a la revisión previa y al PDF."""
        self.ensure_one()
        # The totals are read as superuser: never for projects of someone else.
        projects &= self._allowed_projects()
        start, _end = self._get_period()
        cutoff = self.cutoff_date or fields.Date.context_today(self)
        entries = self.env["project.task.time.entry"].sudo().search(
            self._get_entry_domain(projects) + [("date", "<=", cutoff)], order="date, id",
        )
        period_entries = entries.filtered(lambda entry: not start or entry.date >= start)
        all_lines = projects.sudo().hour_bag_line_ids
        bag_lines = all_lines.filtered(lambda line: line.date <= cutoff)
        hours = sum(period_entries.mapped("unit_amount"))
        previous = sum((entries - period_entries).mapped("unit_amount"))
        bag = sum(bag_lines.mapped("hours"))
        return {
            "start": start,
            "cutoff": cutoff,
            "entries": period_entries,
            "hours": hours,
            "previous": previous,
            "accumulated": previous + hours,
            "bag": bag,
            "bag_lines": bag_lines,
            "later_bag_lines": all_lines - bag_lines,
            # Avoids a -0.00 balance when the bag is exactly used up.
            "balance": round(bag - previous - hours, 6) + 0.0,
        }

    @staticmethod
    def _root_task(task):
        while task.parent_id:
            task = task.parent_id
        return task

    def _get_entry_group(self, entry, several_projects):
        """(clave de orden, etiqueta) de la agrupación de un registro."""
        project = entry.project_id
        if self.group_by == "project":
            return (project.sequence, project.id, 0), project.name
        task = self._root_task(entry.task_id) if self.group_by == "phase" else entry.task_id
        if not task:
            # Staffing: hours logged on the service itself.
            return (project.sequence, project.id, 1, 0, 0), project.name
        name = f"{project.name} – {task.name}" if several_projects else task.name
        return (project.sequence, project.id, 0, task.sequence, task.id), name

    def _get_default_subtitle(self, projects):
        names = projects.mapped("name")
        label = " · ".join(names) if len(names) <= 3 else _("%s proyectos", len(names))
        return " · ".join(part for part in (self.client_name, label) if part)

    def _get_default_notes(self, projects, values=None):
        """Notas propuestas, con la redacción de los informes de referencia."""
        values = values or self._get_hours(projects)
        if not projects or not values["entries"]:
            return []
        services = self.report_type == "services"
        cutoff = format_date(values["cutoff"])
        names = projects.mapped("name")
        target = names[0] if len(names) == 1 else _("%s proyectos", len(names))
        notes = []
        if values["bag"]:
            kind = _("servicios profesionales") if services else _("soporte")
            note = _(
                "Bolsa de %(hours)s horas de %(kind)s activada por %(client)s para %(target)s.",
                hours=f"{values['bag']:.10g}", kind=kind, client=self.client_name, target=target,
            )
            if services and values["balance"] >= 0:
                note += " " + _(
                    "Al %(cutoff)s se han consumido %(used)s h (%(share)s) y quedan "
                    "%(balance)s h disponibles.",
                    cutoff=cutoff,
                    used=format_hours(values["accumulated"]),
                    share=format_percent(values["accumulated"] / values["bag"] * 100),
                    balance=format_hours(values["balance"]),
                )
            notes.append(note)
            if len(values["bag_lines"]) > 1:
                notes.append(_("La bolsa suma estas activaciones: %s.", ", ".join(
                    f"{format_date(line.date)} ({line.hours:.10g} h)"
                    for line in values["bag_lines"].sorted("date")
                )))
            if values["previous"]:
                notes.append(_(
                    "Antes del %(start)s se habían consumido %(hours)s h, que también se "
                    "descuentan del saldo.",
                    start=format_date(values["start"]), hours=format_hours(values["previous"]),
                ))
            if values["balance"] < 0:
                notes.append(_(
                    "El consumo supera la bolsa contratada en %s h.",
                    format_hours(-values["balance"]),
                ))
        else:
            notes.append(_(
                "Horas registradas en %(target)s entre el %(first)s y el %(last)s.",
                target=target,
                first=format_date(values["entries"][0].date),
                last=format_date(values["entries"][-1].date),
            ))
        last = values["entries"][-1]
        if services and last.name:
            notes.append(_(
                "La última atención fue el %(day)s: %(description)s",
                day=format_date(last.date), description=last.name,
            ))
        return notes

    @api.depends("client_name", "project_ids", "output_mode")
    def _compute_subtitle(self):
        for wizard in self:
            wizard.subtitle = wizard._get_default_subtitle(wizard.project_ids._origin)

    @api.depends("client_name", "project_ids", "output_mode", "report_type", "period_type",
                 "month", "year", "date_from", "date_to", "cutoff_date", "include_internal")
    def _compute_notes(self):
        for wizard in self:
            wizard.notes = "\n".join(
                wizard._get_default_notes(wizard.project_ids._origin)
            ) if wizard.single_document else False

    def _get_report_data(self, projects, single=True):
        """Datos del PDF de uno o varios proyectos (ver ``hours_report_pdf``)."""
        self.ensure_one()
        values = self._get_hours(projects)
        groups, types, lines = {}, {}, []
        accumulated = values["previous"]
        several = len(projects) > 1
        for entry in values["entries"]:
            group_key, group = self._get_entry_group(entry, several)
            activity_type = entry.activity_type_id
            type_key = (not activity_type, activity_type.sequence, activity_type.id)
            type_name = activity_type.name or _("Sin clasificar")
            groups.setdefault(group_key, [group, 0.0])[1] += entry.unit_amount
            types.setdefault(type_key, [type_name, 0.0])[1] += entry.unit_amount
            accumulated += entry.unit_amount
            state = TASK_STATE_LABELS.get(entry.task_id.state, "En curso")
            lines.append({
                "date": entry.date,
                "group": group,
                "type": type_name,
                "description": entry.name or "",
                "hours": entry.unit_amount,
                "accumulated": accumulated,
                "balance": round(values["bag"] - accumulated, 6) + 0.0,
                # Hours of a service without task are already delivered work.
                "state": state if entry.task_id else "Finalizado",
            })
        if single:
            notes = (self.notes or "").splitlines()
            subtitle = self.subtitle or self._get_default_subtitle(projects)
        else:
            notes = self._get_default_notes(projects, values)
            notes += (self.extra_notes or "").splitlines()
            subtitle = self._get_default_subtitle(projects)
        return {
            "report_type": self.report_type,
            "labels": GROUP_LABELS.get(self.group_by, {}),
            "client": self.client_name,
            "provider": PROVIDER,
            "responsible": RESPONSIBLE,
            "prepared_by": self.prepared_by,
            "subtitle": subtitle,
            "footer": self.client_name,
            "cutoff": values["cutoff"],
            "bag": values["bag"],
            "hours": values["hours"],
            "previous": values["previous"],
            "accumulated": values["accumulated"],
            "balance": values["balance"],
            "activity_count": len(lines),
            "first_date": lines[0]["date"] if lines else False,
            "last_date": lines[-1]["date"] if lines else False,
            "groups": [tuple(groups[key]) for key in sorted(groups)],
            "types": [tuple(types[key]) for key in sorted(types)],
            "lines": lines,
            "notes": [note.strip() for note in notes if note.strip()],
        }

    # ------------------------------------------------------------------
    # Revisión previa
    # ------------------------------------------------------------------

    def _get_incomplete_entries(self, entries):
        return entries.filtered(lambda entry: not (entry.name or "").strip())

    def _get_unclassified_tasks(self, entries):
        """Tareas principales sin tipo de actividad de los registros."""
        tasks = entries.filtered(lambda entry: not entry.activity_type_id).task_id
        return tasks.browse({self._root_task(task).id for task in tasks})

    @api.depends("project_ids", "period_type", "month", "year", "date_from", "date_to",
                 "cutoff_date", "include_internal", "output_mode")
    def _compute_preview(self):
        for wizard in self:
            projects = wizard.project_ids._origin & wizard._allowed_projects()
            values = wizard._get_hours(projects)
            entries = values["entries"]
            wizard.activity_count = len(entries)
            wizard.period_hours = values["hours"]
            wizard.bag_hours = values["bag"]
            wizard.previous_hours = values["previous"]
            wizard.balance_hours = values["balance"] if values["bag"] else 0
            wizard.incomplete_count = len(wizard._get_incomplete_entries(entries))
            wizard.unclassified_count = len(wizard._get_unclassified_tasks(entries))
            messages = wizard._get_warnings(projects, values) if projects else []
            wizard.warnings = Markup("<ul class='mb-0'>%s</ul>") % Markup().join(
                Markup("<li>%s</li>") % message for message in messages
            ) if messages else False

    def _get_warnings(self, projects, values):
        entries = values["entries"]
        messages = []
        if not entries:
            messages.append(_("No hay horas registradas en este periodo."))
        untyped = len(entries.filtered(lambda entry: not entry.activity_type_id))
        if untyped:
            messages.append(_(
                "%s registros sin tipo de actividad: saldrán como «Sin clasificar». "
                "El tipo se asigna en la tarea principal.", untyped,
            ))
        undescribed = len(self._get_incomplete_entries(entries))
        if undescribed:
            messages.append(_("%s registros sin descripción.", undescribed))
        without_bag = projects.sudo().filtered(lambda project: not project.hour_bag_line_ids)
        if without_bag and self.single_document and values["bag"]:
            messages.append(_(
                "Sin bolsa de horas: %s. En el PDF consolidado sus horas se descuentan de la "
                "bolsa de los demás proyectos.",
                ", ".join(without_bag.mapped("name")),
            ))
        elif without_bag:
            messages.append(_(
                "Sin bolsa de horas: %s. Se configura en la pestaña «Bolsa de horas» del "
                "proyecto; sin ella el informe no muestra saldo.",
                ", ".join(without_bag.mapped("name")),
            ))
        if values["later_bag_lines"]:
            messages.append(_(
                "Hay %s h de bolsa con fecha posterior al corte: no se cuentan.",
                format_hours(sum(values["later_bag_lines"].mapped("hours"))),
            ))
        for project in projects if not self.single_document else projects[:1]:
            scope = projects if self.single_document else project
            scope_values = values if self.single_document else self._get_hours(project)
            if scope_values["bag"] and scope_values["balance"] < 0:
                messages.append(_(
                    "El consumo de %(projects)s supera la bolsa en %(hours)s h.",
                    projects=", ".join(scope.mapped("name")),
                    hours=format_hours(-scope_values["balance"]),
                ))
        if not self.include_internal:
            start = values["start"]
            internal = self.env["project.task.time.entry"].sudo().search(
                self._get_entry_domain(projects, internal=True)
                + [("date", "<=", values["cutoff"])]
                + ([("date", ">=", start)] if start else [])
            )
            if internal:
                messages.append(_(
                    "Quedan por fuera %s h de tareas internas.",
                    format_hours(sum(internal.mapped("unit_amount"))),
                ))
        return messages

    def action_open_incomplete_entries(self):
        """Abre los registros sin descripción para completarlos."""
        self.ensure_one()
        projects = self._check_projects()
        entries = self._get_incomplete_entries(self._get_hours(projects)["entries"])
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "project_custom_extension.action_project_task_time_entry"
        )
        action.update({
            "name": _("Registros por completar"),
            "domain": [("id", "in", entries.ids)],
            "context": {},
        })
        return action

    def action_open_unclassified_tasks(self):
        """Abre las tareas principales sin tipo de actividad para clasificarlas."""
        self.ensure_one()
        projects = self._check_projects()
        tasks = self._get_unclassified_tasks(self._get_hours(projects)["entries"])
        return {
            "type": "ir.actions.act_window",
            "name": _("Tareas por clasificar"),
            "res_model": "project.task",
            "view_mode": "list",
            "views": [(
                self.env.ref(
                    "project_custom_extension.project_task_view_list_activity_type"
                ).id, "list",
            )],
            "domain": [("id", "in", tasks.ids)],
            # Archived main tasks can still have hours in the report.
            "context": {"active_test": False},
        }

    # ------------------------------------------------------------------
    # Generación
    # ------------------------------------------------------------------

    def _check_projects(self):
        self.ensure_one()
        projects = self.project_ids
        if not projects:
            raise UserError(_("Elija al menos un proyecto."))
        if projects - self._allowed_projects():
            raise AccessError(_(
                "Solo puede generar informes de horas de los proyectos que tiene a cargo."
            ))
        if any(
            project.partner_id.commercial_partner_id != self.partner_id for project in projects
        ):
            raise ValidationError(_("Los proyectos deben ser del cliente elegido."))
        return projects

    def _get_file_name(self, *names):
        kind = "Servicios" if self.report_type == "services" else "Soporte"
        return report_file_name(
            "Informe_Horas", kind, self.client_name, *names, self.cutoff_date.strftime("%d.%m.%y"),
        )

    def _generate(self):
        """(nombre, contenido) del PDF, o del ZIP con un PDF por proyecto."""
        projects = self._check_projects()
        self._check_period()
        if self.single_document:
            data = self._get_report_data(projects)
            if not data["lines"]:
                raise UserError(_("No hay horas registradas en este periodo."))
            return f"{self._get_file_name()}.pdf", render_hours_report(data)

        output, used = io.BytesIO(), set()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for project in projects:
                data = self._get_report_data(project, single=False)
                if not data["lines"]:
                    continue
                name = self._get_file_name(project.name[:80])
                if name in used:
                    name = f"{name}_{project.id}"
                used.add(name)
                archive.writestr(f"{name}.pdf", render_hours_report(data))
        if not used:
            raise UserError(_("No hay horas registradas en este periodo."))
        return f"{self._get_file_name()}.zip", output.getvalue()

    def _download_action(self, download=True):
        name, content = self._generate()
        self.write({"file_data": base64.b64encode(content), "file_name": name})
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{self._name}/{self.id}/file_data/{name}"
            + ("?download=true" if download else ""),
            "target": "self" if download else "new",
        }

    def action_generate(self):
        return self._download_action()

    def action_preview(self):
        self.ensure_one()
        if not self.single_document:
            raise UserError(_("La vista previa solo está disponible para un solo PDF."))
        return self._download_action(download=False)
