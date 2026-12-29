import calendar
import re
from datetime import date, datetime, time, timedelta

import pytz

from lxml import etree

from odoo import Command, _, api, fields, models
from odoo.addons.project.models.project_task import CLOSED_STATES
from odoo.exceptions import AccessError, ValidationError
from odoo.osv import expression


DASHBOARD_HEALTH_DEFAULTS = {
    "progress_weight": 50,
    "status_weight": 30,
    "operations_weight": 20,
    "healthy_threshold": 75,
    "attention_threshold": 50,
}

DASHBOARD_HEALTH_PARAMETERS = {
    key: f"project_custom_extension.dashboard_health_{key}"
    for key in DASHBOARD_HEALTH_DEFAULTS
}

# Claves del semáforo de cronograma (_project_detail_schedule), el mismo
# estado automático en el dashboard general y en el de detalle.
DASHBOARD_STATUS_SCORES = {
    "on_time": 100,
    "at_risk": 60,
    "late": 20,
    "unplanned": 50,
}

DASHBOARD_STATUS_ORDER = {
    "late": 0,
    "at_risk": 1,
    "unplanned": 2,
    "on_time": 3,
}

WARRANTY_ACTIVATION_PARAMETER = (
    "project_custom_extension.warranty_automation_activation_date"
)
WARRANTY_VICTOR_LOGIN = "victor.castano@tdpsolutions.co"
WARRANTY_TIMEZONE = "America/Bogota"

COMPANY_TYPE_SELECTION = [
    ("tdp", "TDP"),
    ("abi", "ABI"),
]

# Puntos por debajo del avance esperado a partir de los que el cronograma
# pasa a "En riesgo de atraso" (si aún no hay tareas ni hitos vencidos). Configurable.
SCHEDULE_RISK_DEVIATION_DEFAULT = 10
SCHEDULE_RISK_DEVIATION_PARAMETER = (
    "project_custom_extension.schedule_risk_deviation"
)

# Días antes del vencimiento en que una tarea abierta del Gantt pasa a
# "En riesgo de atraso" (mismo umbral que los compromisos del dashboard).
GANTT_AT_RISK_DAYS = 3

# Prioridad de los estados del Gantt: el padre muestra el más grave.
GANTT_STATUS_ORDER = {
    "late": 0,
    "at_risk": 1,
    "on_time": 2,
    "no_dates": 3,
    "done": 4,
    "canceled": 5,
}

# Las tareas internas no cuentan para el avance, los contadores ni los reportes.
VISIBLE_TASK_DOMAIN = [("is_internal_task", "=", False)]

# Etiqueta única del estado "at_risk" (estado de proyecto, actualizaciones y
# semáforo automático de los dashboards).
AT_RISK_LABEL = "En riesgo de atraso"

_NATURAL_SORT_SPLIT = re.compile(r"(\d+)")


def natural_sort_key(text):
    """Clave de orden "natural": "Fase 2" va antes que "Fase 10"."""
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in _NATURAL_SORT_SPLIT.split((text or "").casefold())
        if part
    )


def phase_sort_key(task):
    """Orden de fases y tareas en indicadores y cronograma.

    Por fecha de inicio planificada (las que no tienen fecha van al final),
    luego por nombre en orden natural y por id. No usa ``sequence``: se
    reescribe al arrastrar tarjetas en el kanban y desordenaba las fases.
    """
    return (
        task.planned_date_begin or datetime.max,
        natural_sort_key(task.name),
        task.id,
    )


# Etapas que recibe cada proyecto nuevo: (nombre, plegada).
DEFAULT_TASK_STAGES = (
    ("NUEVO", False),
    ("EN CURSO", False),
    ("VALIDACION CLIENTE", False),
    ("VALIDACION INTERNA", False),
    ("RESUELTO", True),
)


class ProjectProject(models.Model):
    _inherit = "project.project"

    @api.model
    def get_view(self, view_id=None, view_type="form", **options):
        result = super().get_view(view_id, view_type, **options)
        if (
            not self.env.user.has_group(
                "project_custom_extension.group_project_client"
            )
            or self.env.user.has_group("project.group_project_manager")
        ):
            return result

        arch = etree.fromstring(result["arch"])
        if arch.tag in {"form", "list", "kanban"}:
            arch.set("create", "false")
            arch.set("edit", "false")
            arch.set("delete", "false")
        result["arch"] = etree.tostring(arch, encoding="unicode")
        return result

    @api.model_create_multi
    def create(self, vals_list):
        # Only project managers create projects (responsables and users don't).
        if not self.env.su and not self.env.user.has_group(
            "project.group_project_manager"
        ):
            raise AccessError(
                _("Solo los gerentes de proyectos pueden crear proyectos.")
            )
        projects = super().create(vals_list)
        if not self.env.context.get("default_type_ids"):
            projects_without_stages = self.browse([
                project.id
                for project, values in zip(projects, vals_list)
                if "type_ids" not in values
            ])
            projects_without_stages._create_default_task_stages()
        return projects

    def _create_default_task_stages(self):
        """Crea las etapas por defecto propias de cada proyecto."""
        # Los usuarios de proyecto solo pueden crear etapas personales; estas
        # etapas compartidas del proyecto se crean como parte de su alta.
        self.env["project.task.type"].sudo().create([
            {
                "name": name,
                "sequence": sequence,
                "fold": fold,
                "project_ids": [Command.link(project.id)],
            }
            for project in self
            for sequence, (name, fold) in enumerate(DEFAULT_TASK_STAGES, 1)
        ])

    @api.model
    def name_create(self, name):
        # La creación rápida nativa agrega una etapa "New"; aquí las etapas
        # por defecto ya se crean en ``create``.
        project = self.create({self._rec_name: name})
        return project.id, project.display_name

    def write(self, vals):
        vals = dict(vals)
        main_task_commands = vals.pop("main_task_ids", None)
        if main_task_commands is not None and not self._can_write_main_tasks(
            main_task_commands
        ):
            vals["main_task_ids"] = main_task_commands
            main_task_commands = None
        result = self._write_project_values(vals) if vals else True
        if main_task_commands is not None:
            self._write_main_tasks(main_task_commands)
        return result

    def _can_write_main_tasks(self, commands):
        """Whether the main task commands only edit existing tasks.

        Those edits are written on the tasks themselves, so they only need
        write access to the tasks and not to the project.
        """
        Task = self.env["project.task"]
        return all(
            command[0] == Command.UPDATE
            or (
                command[0] == Command.LINK
                and Task.browse(command[1]).project_id in self
            )
            for command in commands
        )

    def _write_main_tasks(self, commands):
        self.check_access("read")
        Task = self.env["project.task"].with_context(
            skip_project_weight_total_check=True
        )
        tasks = Task.browse()
        for command in commands:
            if command[0] != Command.UPDATE:
                continue
            task = Task.browse(command[1])
            if task.project_id not in self:
                raise AccessError(
                    _("Solo puede modificar las tareas de este proyecto.")
                )
            task.write(command[2])
            tasks |= task
        # The weights are validated once all rows are saved: rows are written
        # one by one and an intermediate total may exceed 100%.
        tasks.with_context(
            skip_project_weight_total_check=False
        )._check_project_weight()

    def _write_project_values(self, vals):
        if self.env.su or self.env.user.has_group("project.group_project_manager"):
            return super().write(vals)
        if (
            self.env.user.has_group("project_custom_extension.group_project_client")
            or not self.env.user.has_group("project.group_project_user")
        ):
            raise AccessError(_("No tiene permiso para modificar proyectos."))

        self.check_access("write")
        is_responsible = self.env.user.has_group(
            "project_custom_extension.group_project_responsible"
        )
        if any(
            project.create_uid != self.env.user
            and not (is_responsible and project.user_id == self.env.user)
            for project in self
        ):
            raise AccessError(
                _("Solo puede modificar los proyectos que usted creó o de los que es responsable.")
            )
        if "user_id" in vals and any(
            project.user_id == self.env.user and project.create_uid != self.env.user
            for project in self
        ):
            raise AccessError(
                _("Solo un gerente de proyectos puede cambiar el responsable del proyecto.")
            )
        return super().write(vals)

    def _is_responsible_of(self):
        """Whether the current user is the responsable (with the role) of
        every project in ``self``; project managers always are."""
        user = self.env.user
        if self.env.su or user.has_group("project.group_project_manager"):
            return True
        return bool(self) and user.has_group(
            "project_custom_extension.group_project_responsible"
        ) and all(project.user_id == user for project in self)

    def unlink(self):
        if (
            not self.env.su
            and not self.env.user.has_group("project.group_project_manager")
        ):
            raise AccessError(_("Solo un administrador puede eliminar proyectos."))
        return super().unlink()

    warranty_start_date = fields.Date(
        string="Inicio garantía",
        tracking=True,
    )
    warranty_end_date = fields.Date(
        string="Fin garantía",
        tracking=True,
    )
    warranty_period_display = fields.Char(
        string="Periodo de garantía",
        compute="_compute_warranty_period_display",
    )
    warranty_notify_partner_ids = fields.Many2many(
        "res.partner",
        "project_project_warranty_notify_partner_rel",
        "project_id",
        "partner_id",
        string="Notificar fin de garantía a",
        tracking=True,
        domain="[('id', 'child_of', partner_id)] if partner_id else []",
        help="Contactos del cliente que reciben un correo cuando termina la "
        "garantía, además del aviso interno al gerente del proyecto.",
    )
    warranty_auto_closed_on = fields.Date(
        string="Cierre automático por garantía",
        readonly=True,
        copy=False,
        tracking=True,
    )
    company_type = fields.Selection(
        COMPANY_TYPE_SELECTION,
        string="Empresa",
        tracking=True,
    )
    # Same wording as the automatic schedule status of the dashboards.
    last_update_status = fields.Selection(
        selection_add=[("at_risk", AT_RISK_LABEL)],
    )
    main_task_ids = fields.One2many(
        "project.task",
        "project_id",
        string="Tareas principales",
        domain=[("parent_id", "=", False), *VISIBLE_TASK_DOMAIN],
    )
    progress_weight_total = fields.Float(
        string="Peso asignado (%)",
        digits=(5, 2),
        compute="_compute_weighted_progress",
    )
    weighted_progress = fields.Float(
        string="Avance del proyecto (%)",
        digits=(5, 1),
        compute="_compute_weighted_progress",
    )
    # Projected hours are set per phase (allocated_hours of the main tasks).
    projected_hours_total = fields.Float(
        string="Horas proyectadas",
        compute="_compute_phase_hours_totals",
        help="Suma de las horas proyectadas de las fases del proyecto.",
    )
    spent_hours_total = fields.Float(
        string="Horas reales",
        compute="_compute_phase_hours_totals",
        help="Horas registradas en el proyecto que usted puede consultar.",
    )

    @api.depends("main_task_ids.allocated_hours")
    def _compute_phase_hours_totals(self):
        Entry = self.env["project.task.time.entry"]
        spent = {
            project.id: hours
            for project, hours in Entry._read_group(
                [("project_id", "in", self._origin.ids)],
                ["project_id"],
                ["unit_amount:sum"],
            )
        } if Entry.has_access("read") else {}
        for project in self:
            project.projected_hours_total = sum(
                project.main_task_ids.mapped("allocated_hours")
            )
            project.spent_hours_total = spent.get(project._origin.id, 0.0)

    @api.model
    def _project_phase_hours(self, project, entries=None):
        """Logged hours per phase: ``{phase_id: hours}``.

        Hours of a task count for its phase (root task). Hours without a task
        (staffing) or on tasks outside the project go to the ``False`` key.
        Only the hours the user can read are counted.
        """
        Entry = self.env["project.task.time.entry"]
        if entries is None:
            entries = Entry.search([("project_id", "=", project.id)])
        root_by_task = {}

        def root_of(task):
            if task.id not in root_by_task:
                root = task
                seen = set()
                while root.parent_id and root.id not in seen:
                    seen.add(root.id)
                    root = root.parent_id
                root_by_task[task.id] = root
            return root_by_task[task.id]

        hours = {}
        for entry in entries:
            task = entry.task_id.sudo()
            phase_id = False
            if task:
                root = root_of(task)
                if root.project_id == project and not root.is_internal_task:
                    phase_id = root.id
            hours[phase_id] = hours.get(phase_id, 0.0) + entry.unit_amount
        return hours

    @api.depends(
        "main_task_ids.project_weight",
        "main_task_ids.state",
        "main_task_ids.child_ids.state",
        "main_task_ids.is_internal_task",
    )
    def _compute_weighted_progress(self):
        for project in self:
            # Uses saved values: the form shows the totals after saving.
            if not project._origin:
                project.progress_weight_total = 0.0
                project.weighted_progress = 0.0
                continue
            progress = self._get_project_execution_progress(project._origin)
            project.progress_weight_total = sum(
                phase["weight"] for phase in progress["phases"]
            )
            project.weighted_progress = progress["percentage"] or 0.0

    def _compute_visible_task_count(self, count_field, additional_domain=None):
        """Same as the native task counters, excluding internal tasks."""
        domain = [
            ("project_id", "in", self.ids),
            ("display_in_project", "=", True),
            *VISIBLE_TASK_DOMAIN,
        ]
        if additional_domain:
            domain = expression.AND([domain, additional_domain])
        tasks_count_by_project = dict(self.env["project.task"].with_context(
            active_test=any(project.active for project in self)
        )._read_group(domain, ["project_id"], ["__count"]))
        for project in self:
            project[count_field] = tasks_count_by_project.get(project, 0)

    def _compute_task_count(self):
        self._compute_visible_task_count("task_count")

    def _compute_open_task_count(self):
        self._compute_visible_task_count(
            "open_task_count",
            [("state", "in", self.env["project.task"].OPEN_STATES)],
        )

    def _compute_closed_task_count(self):
        self._compute_visible_task_count(
            "closed_task_count",
            [("state", "in", list(CLOSED_STATES))],
        )

    @api.depends("warranty_start_date", "warranty_end_date")
    def _compute_warranty_period_display(self):
        for project in self:
            start_date = project.warranty_start_date
            end_date = project.warranty_end_date
            if start_date and end_date:
                project.warranty_period_display = _(
                    "Garantía: %(start)s > %(end)s",
                    start=start_date.strftime("%d-%m-%Y"),
                    end=end_date.strftime("%d-%m-%Y"),
                )
            elif start_date:
                project.warranty_period_display = _(
                    "Garantía: %(start)s >",
                    start=start_date.strftime("%d-%m-%Y"),
                )
            elif end_date:
                project.warranty_period_display = _(
                    "Garantía: > %(end)s",
                    end=end_date.strftime("%d-%m-%Y"),
                )
            else:
                project.warranty_period_display = False

    @api.constrains("warranty_start_date", "warranty_end_date")
    def _check_warranty_dates(self):
        for project in self:
            if (
                project.warranty_start_date
                and project.warranty_end_date
                and project.warranty_start_date > project.warranty_end_date
            ):
                raise ValidationError(
                    _("El inicio de la garantía no puede ser posterior a su fin.")
                )

    @api.model
    def _get_project_execution_progress(self, project, tasks=None):
        """Compute progress from the weight of each top-level task.

        Each main task contributes ``project_weight`` percent of the project.
        That weight is split equally among its non-canceled subtasks, and
        recursively among theirs, so only task completion counts (no dates).
        """
        if tasks is None:
            tasks = self.env["project.task"].search([
                ("project_id", "=", project.id),
                ("active", "=", True),
                *VISIBLE_TASK_DOMAIN,
            ])
        tasks = tasks.filtered(
            lambda task: task.project_id == project
            and task.active
            and not task.is_internal_task
        )
        children_by_parent = {}
        for task in tasks:
            if task.parent_id and task.state != "1_canceled":
                children_by_parent.setdefault(task.parent_id.id, []).append(task)
        phases = tasks.filtered(lambda task: not task.parent_id).sorted(
            phase_sort_key
        )
        if not phases:
            return {"percentage": False, "phases": []}

        def completion(task):
            """Return (fraction, completed leaves, counted leaves)."""
            children = children_by_parent.get(task.id, [])
            if not children:
                done = task.state == "1_done"
                return float(done), int(done), 1
            fractions, completed, total = [], 0, 0
            for child in children:
                child_fraction, child_completed, child_total = completion(child)
                fractions.append(child_fraction)
                completed += child_completed
                total += child_total
            return sum(fractions) / len(fractions), completed, total

        phase_values = []
        for phase in phases:
            if phase.state == "1_canceled":
                fraction, completed_count, total_count = 0.0, 0, 0
            else:
                fraction, completed_count, total_count = completion(phase)
            phase_values.append({
                "task": phase,
                "weight": phase.project_weight,
                "completed_count": completed_count,
                "total_count": total_count,
                "percentage": fraction,
            })

        if not any(phase["weight"] for phase in phase_values):
            return {"percentage": False, "phases": phase_values}
        percentage = sum(
            phase["weight"] * phase["percentage"] for phase in phase_values
        )
        return {
            "percentage": round(percentage, 1),
            "phases": phase_values,
        }

    @api.model
    def _get_project_execution_progress_by_project(self, projects, tasks=None):
        if not projects:
            return {}
        if tasks is None:
            tasks = self.env["project.task"].search([
                ("project_id", "in", projects.ids),
                ("active", "=", True),
                *VISIBLE_TASK_DOMAIN,
            ])
        tasks_by_project = {}
        for task in tasks:
            tasks_by_project.setdefault(task.project_id.id, self.env["project.task"])
            tasks_by_project[task.project_id.id] |= task
        return {
            project.id: self._get_project_execution_progress(
                project,
                tasks_by_project.get(project.id, self.env["project.task"]),
            )
            for project in projects
        }

    @api.model
    def _ensure_warranty_automation_activation_date(self):
        parameters = self.env["ir.config_parameter"]
        if not parameters._get_param(WARRANTY_ACTIVATION_PARAMETER):
            parameters.set_param(
                WARRANTY_ACTIVATION_PARAMETER,
                fields.Date.to_string(fields.Date.context_today(
                    self.with_context(tz=WARRANTY_TIMEZONE)
                )),
            )

    @api.model
    def _cron_close_projects_after_warranty(self):
        """Close due projects and create one activity and email per recipient."""
        if not self.env.su and not self.env.user.has_group(
            "project.group_project_manager"
        ):
            raise AccessError(_("Solo un gerente puede ejecutar el cierre por garantía."))

        self._ensure_warranty_automation_activation_date()
        activation_date = fields.Date.to_date(
            self.env["ir.config_parameter"]._get_param(
                WARRANTY_ACTIVATION_PARAMETER
            )
        )
        today = fields.Date.context_today(self.with_context(tz=WARRANTY_TIMEZONE))
        projects = self.search([
            ("active", "=", True),
            ("warranty_end_date", ">=", activation_date),
            ("warranty_end_date", "<=", today),
            ("warranty_auto_closed_on", "=", False),
        ])
        if not projects:
            return True

        victor = self.env["res.users"].search(
            [("login", "=", WARRANTY_VICTOR_LOGIN)],
            limit=1,
        )
        activity_type = self.env.ref("mail.mail_activity_data_todo")
        project_model_id = self.env["ir.model"]._get_id("project.project")
        template = self.env.ref(
            "project_custom_extension.mail_template_warranty_completion"
        )
        customer_template = self.env.ref(
            "project_custom_extension.mail_template_warranty_completion_customer"
        )

        for project in projects:
            recipients = (project.user_id | victor) if victor else project.user_id
            missing = []
            queued_email_addresses = set()
            email_addresses = {}
            if not project.user_id:
                missing.append(_("gerente del proyecto sin asignar"))
            for user in recipients:
                email_address = user.email.strip() if user.email else False
                email_addresses[user.id] = email_address
                if not email_address:
                    missing.append(user.display_name)

            values = {"warranty_auto_closed_on": today}
            if project.last_update_status != "done":
                values["last_update_status"] = "done"
            project.write(values)
            for user in recipients:
                self.env["mail.activity"].create({
                    "activity_type_id": activity_type.id,
                    "res_model_id": project_model_id,
                    "res_id": project.id,
                    "user_id": user.id,
                    "date_deadline": today,
                    "summary": _("Garantía finalizada"),
                    "note": _(
                        "La garantía del proyecto %(project)s finalizó el %(date)s.",
                        project=project.display_name,
                        date=fields.Date.to_string(today),
                    ),
                })
                email_address = email_addresses.get(user.id)
                if email_address and email_address.casefold() not in queued_email_addresses:
                    template.send_mail(
                        project.id,
                        force_send=False,
                        email_values={"email_to": email_address},
                    )
                    queued_email_addresses.add(email_address.casefold())
            # Customer contacts configured on the project (tarea 2366).
            for partner in project.warranty_notify_partner_ids:
                email_address = partner.email.strip() if partner.email else False
                if not email_address:
                    missing.append(partner.display_name)
                    continue
                if email_address.casefold() in queued_email_addresses:
                    continue
                customer_template.send_mail(
                    project.id,
                    force_send=False,
                    email_values={"email_to": email_address},
                )
                queued_email_addresses.add(email_address.casefold())
            if not victor:
                missing.append(WARRANTY_VICTOR_LOGIN)
            if missing:
                project.message_post(body=_(
                    "Cierre automático ejecutado. No fue posible enviar el correo "
                    "a: %(recipients)s.",
                    recipients=", ".join(missing),
                ))
        return True

    @api.model
    def _get_dashboard_health_configuration(self):
        parameters = self.env["ir.config_parameter"]
        configuration = {}
        for key, default_value in DASHBOARD_HEALTH_DEFAULTS.items():
            # These fixed keys are non-sensitive dashboard settings. The public
            # getter is restricted to Settings users, while this dashboard is
            # intentionally available to every Project user. Reading only the
            # whitelisted keys through Odoo's cached internal getter avoids
            # privilege elevation and never exposes arbitrary parameters.
            raw_value = (
                parameters._get_param(DASHBOARD_HEALTH_PARAMETERS[key])
                or default_value
            )
            try:
                configuration[key] = int(raw_value)
            except (TypeError, ValueError):
                configuration[key] = default_value

        weights = (
            configuration["progress_weight"],
            configuration["status_weight"],
            configuration["operations_weight"],
        )
        if (
            any(weight < 0 or weight > 100 for weight in weights)
            or sum(weights) != 100
        ):
            for key in ("progress_weight", "status_weight", "operations_weight"):
                configuration[key] = DASHBOARD_HEALTH_DEFAULTS[key]

        healthy_threshold = configuration["healthy_threshold"]
        attention_threshold = configuration["attention_threshold"]
        if not (
            0 <= attention_threshold < healthy_threshold <= 100
        ):
            configuration["healthy_threshold"] = DASHBOARD_HEALTH_DEFAULTS[
                "healthy_threshold"
            ]
            configuration["attention_threshold"] = DASHBOARD_HEALTH_DEFAULTS[
                "attention_threshold"
            ]
        return configuration

    @api.model
    def _get_schedule_risk_deviation(self):
        # Fixed, non-sensitive key read like the health configuration above.
        raw_value = self.env["ir.config_parameter"]._get_param(
            SCHEDULE_RISK_DEVIATION_PARAMETER
        )
        try:
            value = int(raw_value or SCHEDULE_RISK_DEVIATION_DEFAULT)
        except (TypeError, ValueError):
            return SCHEDULE_RISK_DEVIATION_DEFAULT
        return value if 0 <= value <= 100 else SCHEDULE_RISK_DEVIATION_DEFAULT

    @api.model
    def _get_dashboard_health(
        self,
        projects,
        task_domain,
        current_datetime,
        progress_by_project=None,
        schedule_by_project=None,
    ):
        if not projects:
            return {
                "score": False,
                "label": _("Sin datos"),
                "tone": "empty",
                "components": {
                    "progress": False,
                    "status": False,
                    "operations": False,
                },
            }

        configuration = self._get_dashboard_health_configuration()
        project_count = len(projects)
        progress_by_project = progress_by_project or (
            self._get_project_execution_progress_by_project(projects)
        )
        planned_progress = [
            progress_by_project[project.id]["percentage"]
            for project in projects
            if progress_by_project[project.id]["percentage"] is not False
        ]
        progress_score = (
            round(sum(planned_progress) / len(planned_progress), 1)
            if planned_progress
            else False
        )
        schedule_by_project = schedule_by_project or (
            self._get_project_schedule_by_project(
                projects,
                progress_by_project,
                fields.Date.context_today(self),
            )
        )
        status_score = round(
            sum(
                DASHBOARD_STATUS_SCORES.get(schedule_by_project[project.id]["key"], 50)
                for project in projects
            )
            / project_count,
            1,
        )

        Task = self.env["project.task"]
        open_task_count = Task.search_count(task_domain)
        problem_task_domain = expression.AND([
            task_domain,
            expression.OR([
                [("priority", "=", "1")],
                [("date_deadline", "<", current_datetime)],
                [("state", "=", "04_waiting_normal")],
            ]),
        ])
        problem_task_count = Task.search_count(problem_task_domain)
        operations_score = (
            round(
                100 * (open_task_count - problem_task_count) / open_task_count,
                1,
            )
            if open_task_count
            else 100.0
        )

        weighted_components = [
            (progress_score, configuration["progress_weight"]),
            (status_score, configuration["status_weight"]),
            (operations_score, configuration["operations_weight"]),
        ]
        weighted_components = [
            (value, weight)
            for value, weight in weighted_components
            if value is not False
        ]
        effective_weight = sum(weight for _value, weight in weighted_components)
        if not effective_weight:
            weighted_components = [
                (value, 1)
                for value, _weight in weighted_components
            ]
            effective_weight = len(weighted_components)
        score = round(
            sum(value * weight for value, weight in weighted_components)
            / effective_weight
        ) if effective_weight else False
        if score is False:
            label = _("Sin datos")
            tone = "empty"
        elif score >= configuration["healthy_threshold"]:
            label = _("Saludable")
            tone = "success"
        elif score >= configuration["attention_threshold"]:
            label = _("En atención")
            tone = "warning"
        else:
            label = _("Crítica")
            tone = "danger"

        return {
            "score": score,
            "label": label,
            "tone": tone,
            "components": {
                "progress": progress_score,
                "status": status_score,
                "operations": operations_score,
            },
        }

    @api.model
    def _project_detail_project_domain(self, partner_id=False, manager_id=False):
        domain = [("active", "=", True)]
        if partner_id:
            domain.append(("partner_id", "=", partner_id))
        if manager_id:
            domain.append(("user_id", "=", manager_id))
        return domain

    @api.model
    def get_project_detail_dashboard_filters(
        self,
        partner_id=False,
        project_id=False,
        manager_id=False,
    ):
        """Return filter options and a selected project.

        The detail dashboard always works on one project: when the persisted
        project does not match the filters, the first matching one is used.
        """
        Project = self.env["project.project"]
        partner_ids = sorted(
            partner.id
            for partner, _count in Project._read_group(
                [("active", "=", True), ("partner_id", "!=", False)],
                ["partner_id"],
                ["__count"],
            )
            if partner
        )
        manager_ids = sorted(
            user.id
            for user, _count in Project._read_group(
                [("active", "=", True), ("user_id", "!=", False)],
                ["user_id"],
                ["__count"],
            )
            if user
        )
        partner_id = self._dashboard_integer_id(partner_id)
        if partner_id not in partner_ids:
            partner_id = False
        manager_id = self._dashboard_integer_id(manager_id)
        if manager_id not in manager_ids:
            manager_id = False

        project_domain = self._project_detail_project_domain(partner_id, manager_id)
        selected_project = Project.browse()
        project_id = self._dashboard_integer_id(project_id)
        if project_id:
            selected_project = Project.search(
                [("id", "=", project_id), *project_domain],
                limit=1,
            )
        if not selected_project:
            selected_project = Project.search(
                project_domain,
                order="name, id",
                limit=1,
            )

        selected_partner = self.env["res.partner"].browse(partner_id)
        selected_manager = self.env["res.users"].browse(manager_id)
        return {
            "customer_ids": partner_ids,
            "manager_ids": manager_ids,
            "selected_customer": {
                "id": selected_partner.id,
                "display_name": selected_partner.display_name,
            } if selected_partner else False,
            "selected_manager": {
                "id": selected_manager.id,
                "display_name": selected_manager.display_name,
            } if selected_manager else False,
            "selected_project": {
                "id": selected_project.id,
                "display_name": selected_project.display_name,
            } if selected_project else False,
        }

    @api.model
    def _empty_project_detail_dashboard_data(self):
        return {"project": False}

    @api.model
    def _dashboard_date_range(self, date_from, date_to):
        """Valid ``(date_from, date_to)``; invalid or inverted values are ignored."""
        def to_date(value):
            try:
                return fields.Date.to_date(value) if value else False
            except (TypeError, ValueError):
                return False

        date_from, date_to = to_date(date_from), to_date(date_to)
        if date_from and date_to and date_from > date_to:
            return False, False
        return date_from, date_to

    @api.model
    def _dashboard_integer_id(self, value):
        if value in (False, None, ""):
            return False
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @api.model
    def _empty_project_gantt_data(self):
        return {
            "project": False,
            "rows": [],
            "status_summary": [],
            "total": {
                "start_date": False,
                "end_date": False,
                "duration_days": False,
            },
            "timeline": {
                "start_date": False,
                "end_date": False,
                "today": fields.Date.to_string(fields.Date.context_today(self)),
            },
        }

    @api.model
    def _project_gantt_date(self, value, label):
        if value in (False, None, ""):
            return False
        try:
            result = fields.Date.to_date(value)
        except (TypeError, ValueError):
            raise ValidationError(
                _("La fecha de %(label)s no es válida.", label=label)
            )
        if not result:
            raise ValidationError(
                _("La fecha de %(label)s no es válida.", label=label)
            )
        return result

    @api.model
    def _project_gantt_task_date(self, value):
        if not value:
            return False
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        timestamp = fields.Datetime.to_datetime(value)
        return fields.Datetime.context_timestamp(self, timestamp).date()

    @api.model
    def _project_gantt_duration(self, start_date, end_date):
        if not start_date or not end_date:
            return False
        return (end_date - start_date).days + 1

    @api.model
    def _project_gantt_next_month(self, value):
        month_start = value.replace(day=1)
        return (month_start + timedelta(days=32)).replace(day=1)

    def action_open_project_gantt(self):
        self.ensure_one()
        self.check_access("read")
        return {
            "type": "ir.actions.client",
            "name": _("Cronograma de proyecto"),
            "tag": "project_custom_extension.ProjectGantt",
            "target": "current",
            "context": {"project_id": self.id},
        }

    @api.model
    def get_project_gantt_data(
        self,
        project_id=False,
        filter_start_date=False,
        filter_end_date=False,
    ):
        """Return the accessible active tasks for the project Gantt."""
        project_id = self._dashboard_integer_id(project_id)
        if project_id is None or not project_id:
            return self._empty_project_gantt_data()

        filter_start_date = self._project_gantt_date(
            filter_start_date,
            _("inicio"),
        )
        filter_end_date = self._project_gantt_date(
            filter_end_date,
            _("fin"),
        )
        if (
            filter_start_date
            and filter_end_date
            and filter_start_date > filter_end_date
        ):
            raise ValidationError(
                _("La fecha de inicio no puede ser posterior a la fecha fin.")
            )

        Project = self.env["project.project"]
        Task = self.env["project.task"]
        project = Project.search([
            ("id", "=", project_id),
            ("active", "=", True),
        ], limit=1)
        if not project:
            return self._empty_project_gantt_data()

        tasks = Task.search([
            ("project_id", "=", project.id),
            ("active", "=", True),
            *VISIBLE_TASK_DOMAIN,
        ]).sorted(phase_sort_key)
        task_by_id = {task.id: task for task in tasks}
        parent_by_id = {}
        children_by_parent = {}
        task_dates = {}
        for task in tasks:
            parent_id = task.parent_id.id if task.parent_id.id in task_by_id else False
            parent_by_id[task.id] = parent_id
            children_by_parent.setdefault(parent_id, []).append(task)
            task_dates[task.id] = (
                self._project_gantt_task_date(task.planned_date_begin),
                self._project_gantt_task_date(task.date_deadline),
            )

        def is_in_requested_range(task_id):
            if not filter_start_date and not filter_end_date:
                return True
            start_date, end_date = task_dates[task_id]
            if not start_date or not end_date:
                return True
            if filter_start_date and end_date < filter_start_date:
                return False
            if filter_end_date and start_date > filter_end_date:
                return False
            return True

        visible_ids = {
            task_id for task_id in task_by_id if is_in_requested_range(task_id)
        }
        for task_id in tuple(visible_ids):
            parent_id = parent_by_id[task_id]
            while parent_id and parent_id not in visible_ids:
                visible_ids.add(parent_id)
                parent_id = parent_by_id[parent_id]

        task_start_dates = [
            dates[0] for dates in task_dates.values() if dates[0]
        ]
        task_end_dates = [
            dates[1] for dates in task_dates.values() if dates[1]
        ]
        if project.date_start and project.date:
            full_start_date = project.date_start
            full_end_date = project.date
        else:
            start_candidates = task_start_dates + (
                [project.date_start] if project.date_start else []
            )
            end_candidates = task_end_dates + (
                [project.date] if project.date else []
            )
            full_start_date = min(start_candidates) if start_candidates else False
            full_end_date = max(end_candidates) if end_candidates else False
        if full_start_date and not full_end_date:
            full_end_date = full_start_date
        elif full_end_date and not full_start_date:
            full_start_date = full_end_date

        today = fields.Date.context_today(self)
        fallback_start_date = today.replace(day=1)
        fallback_end_date = self._project_gantt_next_month(
            fallback_start_date
        ) - timedelta(days=1)
        timeline_start_date = (
            filter_start_date
            or full_start_date
            or filter_end_date
            or fallback_start_date
        )
        timeline_end_date = (
            filter_end_date
            or full_end_date
            or filter_start_date
            or fallback_end_date
        )
        if timeline_start_date > timeline_end_date:
            if filter_end_date and not filter_start_date:
                timeline_start_date = timeline_end_date
            else:
                timeline_end_date = timeline_start_date

        status_labels = {
            "late": _("Retrasada"),
            "at_risk": _("En riesgo de atraso"),
            "on_time": _("A tiempo"),
            "no_dates": _("Sin fechas"),
            "done": _("Completada"),
            "canceled": _("Cancelada"),
        }
        status_by_id = {}
        own_status_by_id = {}

        def own_status(task):
            if task.state == "1_done":
                return "done"
            if task.state == "1_canceled":
                return "canceled"
            end_date = task_dates[task.id][1]
            if not end_date:
                return "no_dates"
            if end_date < today:
                return "late"
            if (end_date - today).days <= GANTT_AT_RISK_DAYS:
                return "at_risk"
            return "on_time"

        def compute_status(task):
            # A parent shows the worst status among itself and its visible
            # descendants, so a phase with late subtasks is shown as late.
            own_status_by_id[task.id] = own_status(task)
            statuses = [own_status_by_id[task.id]] + [
                compute_status(child)
                for child in children_by_parent.get(task.id, [])
                if child.id in visible_ids
            ]
            status_by_id[task.id] = min(statuses, key=GANTT_STATUS_ORDER.get)
            return status_by_id[task.id]

        for task in children_by_parent.get(False, []):
            if task.id in visible_ids:
                compute_status(task)

        root_color_indexes = {}
        rows = []

        def append_rows(parent_id=False, depth=0, root_id=False):
            for task in children_by_parent.get(parent_id, []):
                if task.id not in visible_ids:
                    continue
                current_root_id = root_id or task.id
                if current_root_id not in root_color_indexes:
                    root_task = task_by_id[current_root_id]
                    root_color_indexes[current_root_id] = (
                        root_task.color
                        if root_task.color is not False
                        else len(root_color_indexes)
                    )
                start_date, end_date = task_dates[task.id]
                visible_children = [
                    child for child in children_by_parent.get(task.id, [])
                    if child.id in visible_ids
                ]
                rows.append({
                    "id": task.id,
                    "name": task.display_name,
                    "parent_id": task.parent_id.id if task.parent_id.id in task_by_id else False,
                    "depth": depth,
                    "has_children": bool(visible_children),
                    "sequence": task.sequence,
                    "start_date": fields.Date.to_string(start_date) if start_date else False,
                    "end_date": fields.Date.to_string(end_date) if end_date else False,
                    "duration_days": self._project_gantt_duration(start_date, end_date),
                    "root_id": current_root_id,
                    "color_index": root_color_indexes[current_root_id],
                    "status": status_by_id[task.id],
                    "status_label": status_labels[status_by_id[task.id]],
                    "stage_name": (
                        task.unified_stage_id.name or task.stage_id.name or ""
                    ),
                })
                append_rows(task.id, depth + 1, current_root_id)

        append_rows()
        full_duration = self._project_gantt_duration(
            full_start_date,
            full_end_date,
        )
        return {
            "project": {
                "id": project.id,
                "name": project.display_name,
                "customer_name": project.partner_id.display_name or _(
                    "Sin cliente"
                ),
                "start_date": fields.Date.to_string(project.date_start)
                if project.date_start else False,
                "end_date": fields.Date.to_string(project.date)
                if project.date else False,
            },
            "rows": rows,
            "status_summary": [{
                "key": key,
                "label": label,
                "count": sum(
                    1 for status in own_status_by_id.values() if status == key
                ),
            } for key, label in status_labels.items()],
            "total": {
                "start_date": fields.Date.to_string(full_start_date)
                if full_start_date else False,
                "end_date": fields.Date.to_string(full_end_date)
                if full_end_date else False,
                "duration_days": full_duration,
            },
            "timeline": {
                "start_date": fields.Date.to_string(timeline_start_date),
                "end_date": fields.Date.to_string(timeline_end_date),
                "today": fields.Date.to_string(today),
            },
        }

    @api.model
    def _project_detail_reference_date(self, cutoff=False):
        """Return the cutoff date: today for the current month (or no cutoff),
        otherwise the last day of the ``YYYY-MM`` month. ``None`` if invalid."""
        today = fields.Date.context_today(self)
        if not cutoff:
            return today
        try:
            year, month = (int(part) for part in str(cutoff).split("-"))
            reference_date = date(year, month, calendar.monthrange(year, month)[1])
        except (TypeError, ValueError):
            return None
        # The current or a future month is measured today: tasks due later
        # are not overdue yet.
        return min(reference_date, today)

    @api.model
    def _dashboard_local_day_start(self, day):
        """UTC naive datetime at which ``day`` starts in the user's timezone.

        Users without a timezone use the company's (Bogotá), not UTC: with UTC
        the day would change at 19:00 local time.
        """
        timezone = pytz.timezone(
            self.env.context.get("tz") or self.env.user.tz or WARRANTY_TIMEZONE
        )
        local_start = timezone.localize(datetime.combine(day, time.min))
        return local_start.astimezone(pytz.utc).replace(tzinfo=None)

    @api.model
    def _project_detail_reference_datetime(self, reference_date):
        """UTC limit for deadlines: the start of today, so tasks due today are
        not overdue yet; for a past cutoff, the end of that day."""
        if reference_date == fields.Date.context_today(self):
            return self._dashboard_local_day_start(reference_date)
        return self._dashboard_local_day_start(reference_date + timedelta(days=1))

    @api.model
    def _project_detail_local_date(self, value):
        return fields.Datetime.context_timestamp(self, value).date()

    @api.model
    def _project_expected_progress(self, project, reference_date):
        """Share of the planned time elapsed at ``reference_date`` (0-100),
        or ``False`` when the project has no valid start and end dates."""
        if not (
            project.date_start
            and project.date
            and project.date > project.date_start
        ):
            return False
        total_days = (project.date - project.date_start).days
        elapsed_days = min(
            max((reference_date - project.date_start).days, 0),
            total_days,
        )
        return round(elapsed_days * 100 / total_days, 1)

    @api.model
    def _project_detail_schedule(
        self,
        project,
        percentage,
        reference_date,
        overdue_task_count,
        overdue_phase_count,
        has_open_tasks,
    ):
        """Traffic light of the schedule, which is not the same as progress.

        - Late: overdue tasks or milestones (phases that should already be
          closed), or the end date passed with work still open.
        - At risk: nothing overdue yet, but real progress is more than
          the configured deviation (points) below the expected one.
        - On time: otherwise.

        Expected progress is the share of the planned time elapsed and the
        deviation is real minus expected (negative means behind).
        """
        expected = deviation = False
        if percentage is not False:
            expected = self._project_expected_progress(project, reference_date)
        if expected is not False:
            deviation = round(percentage - expected, 1)

        reasons = []
        if overdue_task_count:
            reasons.append(_("%(count)s tarea(s) vencida(s)", count=overdue_task_count))
        if overdue_phase_count:
            reasons.append(_("%(count)s hito(s) vencido(s)", count=overdue_phase_count))
        if project.date and reference_date > project.date and has_open_tasks:
            reasons.append(_("fecha fin superada"))

        if reasons:
            key, label = "late", _("Atrasado")
            detail = " · ".join(reasons)
            detail = detail[:1].upper() + detail[1:]
        elif expected is False:
            key, label = "unplanned", _("Sin planificación")
            detail = _(
                "Sin vencimientos; faltan fechas del proyecto o pesos de las "
                "fases para medir el avance esperado"
            )
        else:
            if deviation < -self._get_schedule_risk_deviation():
                key, label = "at_risk", _("En riesgo de atraso")
            else:
                key, label = "on_time", _("A tiempo")
            detail = _(
                "Esperado %(expected)s%% · real %(real)s%% · desviación %(deviation)s pts",
                expected=round(expected),
                real=round(percentage),
                deviation=f"{deviation:+.0f}",
            )
        return {
            "key": key,
            "label": label,
            "detail": detail,
            "expected": expected,
            "deviation": deviation,
        }

    @api.model
    def _get_project_schedule_by_project(
        self,
        projects,
        progress_by_project,
        reference_date,
    ):
        """Schedule traffic light of several projects with the same counts
        as the detail dashboard, in three grouped queries."""
        if not projects:
            return {}
        Task = self.env["project.task"]
        reference_string = fields.Datetime.to_string(
            self._project_detail_reference_datetime(reference_date)
        )
        open_domain = [
            ("project_id", "in", projects.ids),
            ("active", "=", True),
            ("state", "in", Task.OPEN_STATES),
            *VISIBLE_TASK_DOMAIN,
        ]
        overdue_domain = [*open_domain, ("date_deadline", "<", reference_string)]

        def count_by_project(domain):
            return {
                project.id: count
                for project, count in Task._read_group(
                    domain, ["project_id"], ["__count"]
                )
            }

        overdue_task_counts = count_by_project(
            [*overdue_domain, ("parent_id", "!=", False)]
        )
        overdue_phase_counts = count_by_project(
            [*overdue_domain, ("parent_id", "=", False)]
        )
        open_task_counts = count_by_project(open_domain)
        return {
            project.id: self._project_detail_schedule(
                project,
                progress_by_project[project.id]["percentage"],
                reference_date,
                overdue_task_counts.get(project.id, 0),
                overdue_phase_counts.get(project.id, 0),
                bool(open_task_counts.get(project.id)),
            )
            for project in projects
        }

    @api.model
    def get_project_detail_dashboard_data(
        self,
        project_id=False,
        partner_id=False,
        manager_id=False,
        phase_id=False,
        cutoff=False,
    ):
        """Return the executive dashboard of one active project.

        Phases (milestones) are the top-level tasks and tasks are their
        subtasks. Blocked tasks are those waiting on open dependencies.
        """
        Project = self.env["project.project"]
        Task = self.env["project.task"]
        project_id = self._dashboard_integer_id(project_id)
        partner_id = self._dashboard_integer_id(partner_id)
        manager_id = self._dashboard_integer_id(manager_id)
        phase_id = self._dashboard_integer_id(phase_id)
        if None in (project_id, partner_id, manager_id, phase_id) or not project_id:
            return self._empty_project_detail_dashboard_data()
        reference_date = self._project_detail_reference_date(cutoff)
        if not reference_date:
            return self._empty_project_detail_dashboard_data()
        project = Project.search([
            ("id", "=", project_id),
            *self._project_detail_project_domain(partner_id, manager_id),
        ], limit=1)
        if not project:
            return self._empty_project_detail_dashboard_data()

        base_domain = [
            ("project_id", "=", project.id),
            ("active", "=", True),
            *VISIBLE_TASK_DOMAIN,
        ]
        project_tasks = Task.search(base_domain)
        execution_progress = self._get_project_execution_progress(
            project,
            project_tasks,
        )
        phases = execution_progress["phases"]
        phase = Task.browse()
        if phase_id:
            phase = project_tasks.filtered(
                lambda task: task.id == phase_id and not task.parent_id
            )
            if not phase:
                return self._empty_project_detail_dashboard_data()

        reference_datetime = self._project_detail_reference_datetime(reference_date)
        reference_string = fields.Datetime.to_string(reference_datetime)
        scope_domain = [*base_domain, ("id", "child_of", phase.id)] if phase else base_domain
        subtask_domain = [*scope_domain, ("parent_id", "!=", False)]
        open_subtask_domain = [*subtask_domain, ("state", "in", Task.OPEN_STATES)]
        phase_domain = [*base_domain, ("parent_id", "=", False)]

        def user_names(users):
            return ", ".join(users.mapped("name")) or _("Sin asignar")

        # Progress: the whole project, or the selected phase.
        scoped_phases = [
            item for item in phases if not phase or item["task"] == phase
        ]
        if phase:
            percentage = round(scoped_phases[0]["percentage"] * 100, 1)
        else:
            percentage = execution_progress["percentage"]
        completed_count = sum(item["completed_count"] for item in scoped_phases)
        total_count = sum(item["total_count"] for item in scoped_phases)

        # Milestones always cover the whole project.
        milestones = [item for item in phases if item["task"].state != "1_canceled"]
        done_milestones = [item for item in milestones if item["task"].state == "1_done"]
        milestone_domain = [*phase_domain, ("state", "!=", "1_canceled")]
        done_milestone_domain = [*phase_domain, ("state", "=", "1_done")]
        pending_milestone_domain = [*phase_domain, ("state", "in", Task.OPEN_STATES)]
        overdue_phase_count = Task.search_count([
            *pending_milestone_domain,
            ("date_deadline", "<", reference_string),
        ])

        overdue_domain = [*open_subtask_domain, ("date_deadline", "<", reference_string)]
        overdue_count = Task.search_count(overdue_domain)
        # The schedule is always measured on the whole project.
        project_overdue_count = overdue_count if not phase else Task.search_count([
            *base_domain,
            ("parent_id", "!=", False),
            ("state", "in", Task.OPEN_STATES),
            ("date_deadline", "<", reference_string),
        ])
        has_open_tasks = bool(
            project.date
            and reference_date > project.date
            and Task.search_count(
                [*base_domain, ("state", "in", Task.OPEN_STATES)],
                limit=1,
            )
        )
        blocked_domain = [*scope_domain, ("state", "=", "04_waiting_normal")]
        blocked_count = Task.search_count(blocked_domain)

        # Workload: open subtasks per assignee.
        open_subtasks = Task.search(open_subtask_domain)
        workload_by_user = {}
        unassigned_count = 0
        for task in open_subtasks:
            if not task.user_ids:
                unassigned_count += 1
            for user in task.user_ids:
                workload_by_user[user] = workload_by_user.get(user, 0) + 1
        workload = [{
            "key": f"user_{user.id}",
            "name": user.name,
            "count": count,
            "model": "project.task",
            "domain": [*open_subtask_domain, ("user_ids", "in", user.id)],
        } for user, count in sorted(
            workload_by_user.items(),
            key=lambda item: (-item[1], item[0].name or "", item[0].id),
        )]
        if unassigned_count:
            workload.append({
                "key": "unassigned",
                "name": _("Sin asignar"),
                "count": unassigned_count,
                "model": "project.task",
                "domain": [*open_subtask_domain, ("user_ids", "=", False)],
            })

        # Upcoming commitments: open subtasks due from the cutoff on, nearest
        # first. Overdue ones are already counted in "Tareas vencidas" and
        # would otherwise hide the real upcoming commitments.
        commitment_domain = [
            *open_subtask_domain,
            ("date_deadline", ">=", reference_string),
        ]
        commitments = []
        for task in Task.search(
            commitment_domain,
            order="date_deadline asc, id asc",
            limit=5,
        ):
            deadline = self._project_detail_local_date(task.date_deadline)
            if task.state == "04_waiting_normal":
                status, status_label = "blocked", _("Bloqueada")
            elif task.date_deadline < reference_datetime:
                status, status_label = "overdue", _("Vencida")
            elif (deadline - reference_date).days <= 3:
                status, status_label = "at_risk", _("En riesgo de atraso")
            else:
                status, status_label = "on_time", _("En tiempo")
            commitments.append({
                "id": task.id,
                "name": task.display_name,
                "responsible": user_names(task.user_ids),
                "deadline": fields.Date.to_string(deadline),
                "status": status,
                "status_label": status_label,
            })

        # Risks and blockers: tasks waiting on open dependencies.
        risks = []
        for task in Task.search(
            blocked_domain,
            order="priority desc, date_deadline asc, id asc",
            limit=5,
        ):
            blockers = task.depend_on_ids.filtered(
                lambda blocker: blocker.state in Task.OPEN_STATES
            )
            if blockers:
                next_action = _("Cerrar «%(task)s»", task=blockers[0].display_name)
                if len(blockers) > 1:
                    next_action = _(
                        "%(action)s y %(count)s más",
                        action=next_action,
                        count=len(blockers) - 1,
                    )
                next_action_owner = user_names(blockers[0].user_ids)
            else:
                next_action = _("Revisar dependencias")
                next_action_owner = False
            high_priority = task.priority == "1"
            risks.append({
                "id": task.id,
                "name": task.display_name,
                "priority": "high" if high_priority else "medium",
                "priority_label": _("Alta") if high_priority else _("Media"),
                "responsible": user_names(task.user_ids),
                "next_action": next_action,
                "next_action_owner": next_action_owner,
            })

        phase_hours = self._project_phase_hours(project)
        phase_progress = [{
            "id": item["task"].id,
            "name": item["task"].display_name,
            "percentage": round(item["percentage"] * 100, 1),
            "weight": round(item["weight"], 2),
            "completed": item["completed_count"],
            "total": item["total_count"],
            "start_date": fields.Date.to_string(
                self._project_gantt_task_date(item["task"].planned_date_begin)
            ) if item["task"].planned_date_begin else False,
            "end_date": fields.Date.to_string(
                self._project_gantt_task_date(item["task"].date_deadline)
            ) if item["task"].date_deadline else False,
            "selected": item["task"] == phase,
            "projected_hours": item["task"].allocated_hours,
            "spent_hours": round(phase_hours.get(item["task"].id, 0.0), 2),
            "model": "project.task",
            "domain": [*base_domain, ("id", "child_of", item["task"].id)],
        } for item in milestones]

        deliverables = self._project_detail_deliverables(
            project,
            [item["task"] for item in scoped_phases if item["task"].state != "1_canceled"],
            reference_date,
        )

        return {
            "project": {
                "id": project.id,
                "name": project.display_name,
                "customer_name": project.partner_id.display_name or _("Sin cliente"),
                "responsible_name": project.user_id.display_name or _("Sin asignar"),
                "start_date": fields.Date.to_string(project.date_start)
                if project.date_start else False,
                "end_date": fields.Date.to_string(project.date)
                if project.date else False,
            },
            "filters": {
                "phases": [{
                    "id": item["task"].id,
                    "name": item["task"].display_name,
                } for item in phases],
                "phase_id": phase.id or False,
                "reference_date": fields.Date.to_string(reference_date),
            },
            "kpis": {
                "progress": {
                    "percentage": percentage,
                    "completed": completed_count,
                    "total": total_count,
                    "model": "project.task",
                    "domain": subtask_domain,
                },
                "schedule": self._project_detail_schedule(
                    project,
                    execution_progress["percentage"],
                    reference_date,
                    project_overdue_count,
                    overdue_phase_count,
                    has_open_tasks,
                ),
                "overdue": {
                    "count": overdue_count,
                    "model": "project.task",
                    "domain": overdue_domain,
                },
                "milestones": {
                    "done": len(done_milestones),
                    "total": len(milestones),
                    "model": "project.task",
                    "domain": milestone_domain,
                },
                "blockers": {
                    "count": blocked_count,
                    "model": "project.task",
                    "domain": blocked_domain,
                },
            },
            "phase_progress": phase_progress,
            "milestone_chart": {
                "done": len(done_milestones),
                "pending": len(milestones) - len(done_milestones),
                "done_domain": done_milestone_domain,
                "pending_domain": pending_milestone_domain,
            },
            "workload": workload,
            "commitments": {
                "count": Task.search_count(commitment_domain),
                "items": commitments,
                "model": "project.task",
                "domain": commitment_domain,
            },
            "risks": {
                "count": blocked_count,
                "items": risks,
                "model": "project.task",
                "domain": blocked_domain,
            },
            "deliverables": deliverables,
        }

    @api.model
    def _project_detail_deliverables(self, project, phases, reference_date):
        """Compliance of the deliverables committed for each phase.

        Overdue deliverables (pending with a commitment date before the
        cutoff) are only reported: they do not change the schedule.
        """
        Deliverable = self.env["project.deliverable"]
        phase_ids = [phase.id for phase in phases]
        domain = [("project_id", "=", project.id), ("phase_id", "in", phase_ids)]
        pending_domain = [*domain, ("state", "=", "pending")]
        overdue_domain = [
            *pending_domain,
            ("date_commitment", "<", fields.Date.to_string(reference_date)),
        ]
        # At a past cutoff, a deliverable handed over later was still pending.
        counts = {}
        for deliverable in Deliverable.search(domain):
            delivered = deliverable.state == "delivered" and not (
                deliverable.date_delivered
                and deliverable.date_delivered > reference_date
            )
            state = "delivered" if delivered else "pending"
            phase_counts = counts.setdefault(deliverable.phase_id.id, {})
            phase_counts[state] = phase_counts.get(state, 0) + 1

        def percentage(done, total):
            return round(done * 100 / total, 1) if total else 0.0

        phase_items = []
        for phase in phases:
            done = counts.get(phase.id, {}).get("delivered", 0)
            total = done + counts.get(phase.id, {}).get("pending", 0)
            if not total:
                continue
            phase_items.append({
                "id": phase.id,
                "name": phase.display_name,
                "done": done,
                "total": total,
                "percentage": percentage(done, total),
                "model": "project.deliverable",
                "domain": [("phase_id", "=", phase.id)],
            })
        done = sum(item["done"] for item in phase_items)
        total = sum(item["total"] for item in phase_items)

        items = []
        for deliverable in Deliverable.search(
            pending_domain,
            order="date_commitment asc nulls last, sequence, id",
            limit=5,
        ):
            overdue = bool(
                deliverable.date_commitment
                and deliverable.date_commitment < reference_date
            )
            items.append({
                "id": deliverable.id,
                "name": deliverable.name,
                "phase": deliverable.phase_id.display_name,
                "responsible": deliverable.user_id.name or _("Sin asignar"),
                "deadline": fields.Date.to_string(deliverable.date_commitment)
                if deliverable.date_commitment else False,
                "status": "overdue" if overdue else "pending",
                "status_label": _("Vencido") if overdue else _("Pendiente"),
            })

        return {
            "done": done,
            "total": total,
            "percentage": percentage(done, total),
            "overdue": Deliverable.search_count(overdue_domain),
            "phases": phase_items,
            "items": items,
            "pending_count": total - done,
            "model": "project.deliverable",
            "domain": domain,
            "pending_domain": pending_domain,
            "overdue_domain": overdue_domain,
        }

    @api.model
    def get_project_dashboard_data(self, partner_id=False, date_from=False, date_to=False):
        """Return the complete project dashboard payload for the current user.

        With a date range only the projects whose period (start → end)
        overlaps it are shown; projects without those dates are left out.
        """
        Project = self.env["project.project"]
        Task = self.env["project.task"]
        base_project_domain = [
            ("active", "=", True),
            ("last_update_status", "!=", "done"),
        ]

        partner_groups = Project._read_group(
            base_project_domain + [("partner_id", "!=", False)],
            ["partner_id"],
            ["__count"],
        )
        available_partners = self.env["res.partner"].concat(
            *(partner for partner, _count in partner_groups)
        )
        available_partner_ids = set(available_partners.ids)
        try:
            partner_id = int(partner_id) if partner_id else False
        except (TypeError, ValueError):
            partner_id = False
        if partner_id not in available_partner_ids:
            partner_id = False

        project_domain = list(base_project_domain)
        if partner_id:
            project_domain.append(("partner_id", "=", partner_id))
        date_from, date_to = self._dashboard_date_range(date_from, date_to)
        # A project without end date is still open; one without start date is
        # placed by its end date. Projects with no dates at all are left out.
        if date_to:
            project_domain = expression.AND([project_domain, expression.OR([
                [("date_start", "<=", date_to)],
                [("date_start", "=", False), ("date", "!=", False)],
            ])])
        if date_from:
            project_domain = expression.AND([project_domain, expression.OR([
                [("date", ">=", date_from)],
                [("date", "=", False), ("date_start", "!=", False)],
            ])])
        projects = Project.search(project_domain)

        progress_by_project = self._get_project_execution_progress_by_project(
            projects
        )
        today = fields.Date.context_today(self)
        # Automatic schedule, so both dashboards always show the same status.
        schedule_by_project = self._get_project_schedule_by_project(
            projects,
            progress_by_project,
            today,
        )
        project_rows = [{
            "id": project.id,
            "name": project.display_name,
            "customer_name": project.partner_id.display_name or "",
            "progress": progress_by_project[project.id]["percentage"],
            "expected_progress": self._project_expected_progress(project, today),
            "deviation": schedule_by_project[project.id]["deviation"],
            "status": schedule_by_project[project.id]["key"],
            "status_label": schedule_by_project[project.id]["label"],
            "status_detail": schedule_by_project[project.id]["detail"],
            "start_date": fields.Date.to_string(project.date_start)
            if project.date_start else False,
            "deadline": fields.Date.to_string(project.date) if project.date else False,
        } for project in projects]
        project_rows.sort(key=lambda project: (
            DASHBOARD_STATUS_ORDER.get(project["status"], 99),
            project["progress"] is False,
            project["progress"] or 0,
            project["name"].lower(),
        ))

        # The schedule is computed, so each card filters by project ids and
        # the status cards always add up to the active projects.
        kpi_definitions = (
            ("active", _("Proyectos Activos"), "fa-folder-open", False),
            ("on_time", _("En Tiempo"), "fa-clock-o", "on_time"),
            (
                "at_risk",
                _("En Riesgo de Atraso"),
                "fa-exclamation-triangle",
                "at_risk",
            ),
            ("late", _("Atrasados"), "fa-clock-o", "late"),
            ("unplanned", _("Sin Planificación"), "fa-question", "unplanned"),
        )
        kpis = []
        for key, title, icon, status in kpi_definitions:
            project_ids = [
                project.id for project in projects
                if not status or schedule_by_project[project.id]["key"] == status
            ]
            kpis.append({
                "key": key,
                "title": title,
                "icon": icon,
                "count": len(project_ids),
                "model": "project.project",
                "domain": [("id", "in", project_ids)],
            })

        task_domain = [
            ("active", "=", True),
            ("project_id", "!=", False),
            ("project_id.active", "=", True),
            ("project_id.last_update_status", "!=", "done"),
            ("state", "in", Task.OPEN_STATES),
            *VISIBLE_TASK_DOMAIN,
        ]
        if partner_id:
            task_domain.append(("project_id.partner_id", "=", partner_id))
        if date_from or date_to:
            task_domain.append(("project_id", "in", projects.ids))

        # Tasks due today are not overdue until the day is over; "upcoming"
        # covers today and the next 7 local days, whole days.
        local_today = fields.Date.context_today(self)
        current_datetime = fields.Datetime.to_string(
            self._dashboard_local_day_start(local_today)
        )
        upcoming_datetime = fields.Datetime.to_string(
            self._dashboard_local_day_start(local_today + timedelta(days=8))
        )
        alert_definitions = (
            (
                "critical",
                _("Actividades Críticas"),
                _("Requieren atención inmediata"),
                "fa-exclamation-triangle",
                [("date_deadline", "<", current_datetime)],
            ),
            (
                "upcoming",
                _("Próximas a Vencer"),
                _("En los próximos 7 días"),
                "fa-calendar",
                [
                    ("date_deadline", ">=", current_datetime),
                    ("date_deadline", "<", upcoming_datetime),
                ],
            ),
            (
                "blocked",
                _("Bloqueos Activos"),
                _("Impedimentos que afectan el progreso"),
                "fa-lock",
                [("state", "=", "04_waiting_normal")],
            ),
            (
                "no_deadline",
                _("Tareas sin fecha"),
                _("No tienen fecha límite"),
                "fa-calendar-o",
                [("date_deadline", "=", False)],
            ),
        )
        alerts = []
        for key, title, subtitle, icon, extra_domain in alert_definitions:
            domain = expression.AND([task_domain, extra_domain])
            alerts.append({
                "key": key,
                "title": title,
                "subtitle": subtitle,
                "icon": icon,
                "count": Task.search_count(domain),
                "model": "project.task",
                "domain": domain,
            })

        selected_partner = available_partners.filtered(
            lambda partner: partner.id == partner_id
        )
        return {
            "customer_ids": sorted(available_partner_ids),
            "selected_customer": {
                "id": selected_partner.id,
                "display_name": selected_partner.display_name,
            } if selected_partner else False,
            "date_from": fields.Date.to_string(date_from) if date_from else False,
            "date_to": fields.Date.to_string(date_to) if date_to else False,
            "kpis": kpis,
            "projects": project_rows,
            "project_action": {
                "title": _("Proyectos Activos"),
                "model": "project.project",
                "domain": project_domain,
            },
            "alerts": alerts,
            "health": self._get_dashboard_health(
                projects,
                task_domain,
                current_datetime,
                progress_by_project=progress_by_project,
                schedule_by_project=schedule_by_project,
            ),
        }

    @api.model
    def _get_resource_report_warranty_status(self, project, today):
        start_date = project.warranty_start_date
        end_date = project.warranty_end_date
        if not start_date and not end_date:
            return False
        if end_date and end_date < today:
            return "expired"
        if start_date and start_date > today:
            return "upcoming"
        return "active"

    @api.model
    def get_project_resource_report_data(self):
        """Return one row per project collaborator for the resource report."""
        project_domain = [("active", "=", True)]
        if not self.env.user.has_group("project.group_project_manager"):
            if not self.env.user.has_group(
                "project_custom_extension.group_project_responsible"
            ):
                raise AccessError(_(
                    "Solo los gerentes y responsables de proyectos pueden "
                    "consultar este informe."
                ))
            # A responsable sees the projects in their charge.
            project_domain.append(("user_id", "=", self.env.user.id))

        today = fields.Date.context_today(self)
        projects = self.search(project_domain, order="name, id")
        tasks = self.env["project.task"].search([
            ("project_id", "in", projects.ids),
            ("active", "=", True),
        ])
        progress_by_project = self._get_project_execution_progress_by_project(
            projects, tasks
        )
        client_group = self.env.ref("project_custom_extension.group_project_client")
        root_user = self.env.ref("base.user_root")

        def is_resource(user):
            # Customers (client group or portal) and OdooBot are not resources.
            return (
                user != root_user
                and not user.share
                and client_group not in user.groups_id
            )

        users_by_project = {}
        for task in tasks:
            users_by_project.setdefault(
                task.project_id.id, self.env["res.users"]
            )
            # Archived users are kept, flagged inactive, so the report can
            # show them on demand.
            users_by_project[task.project_id.id] |= task.with_context(
                active_test=False
            ).user_ids.filtered(is_resource)

        all_users = self.env["res.users"].concat(*users_by_project.values())
        # HR identification data is restricted to HR officers; access to this
        # report is already limited to project managers above.
        employees = self.env["hr.employee"].sudo().search([
            ("user_id", "in", all_users.ids),
        ])
        employee_by_user = {}
        for employee in employees:
            current = employee_by_user.get(employee.user_id.id)
            if not current or (
                employee.company_id == employee.user_id.company_id
                and current.company_id != employee.user_id.company_id
            ):
                employee_by_user[employee.user_id.id] = employee

        company_labels = dict(COMPANY_TYPE_SELECTION)
        rows = []
        customers = {}
        stages = {}
        managers = {}
        for project in projects:
            stage = project.sudo().stage_id
            project_values = {
                "project_id": project.id,
                "project_name": project.display_name,
                "project_company_type": project.company_type or False,
                "customer_id": project.partner_id.id or False,
                "customer_name": project.partner_id.display_name or "",
                "stage_id": stage.id or False,
                "stage_name": stage.name or "",
                "stage_folded": bool(stage.fold),
                "progress": progress_by_project[project.id]["percentage"],
                "date_start": fields.Date.to_string(project.date_start)
                if project.date_start else False,
                "date_end": fields.Date.to_string(project.date)
                if project.date else False,
                "warranty_start": fields.Date.to_string(project.warranty_start_date)
                if project.warranty_start_date else False,
                "warranty_end": fields.Date.to_string(project.warranty_end_date)
                if project.warranty_end_date else False,
                "warranty_status": self._get_resource_report_warranty_status(
                    project, today
                ),
                "pm_id": project.user_id.id or False,
                "pm_name": project.user_id.display_name or "",
            }
            if project.partner_id:
                customers[project.partner_id.id] = project.partner_id.display_name
            if stage:
                stages[stage.id] = (stage.sequence, stage.name)
            if project.user_id:
                managers[project.user_id.id] = project.user_id.display_name

            collaborators = users_by_project.get(
                project.id, self.env["res.users"]
            ).sorted(lambda user: (user.name or "").lower())
            if not collaborators:
                rows.append(dict(
                    project_values,
                    collaborator_id=False,
                    collaborator_active=True,
                    collaborator_name="",
                    identification="",
                    email="",
                    collaborator_company_type=False,
                ))
                continue
            for user in collaborators:
                employee = employee_by_user.get(user.id)
                rows.append(dict(
                    project_values,
                    collaborator_id=user.id,
                    collaborator_active=user.active,
                    collaborator_name=user.display_name,
                    identification=(employee and employee.identification_id) or "",
                    email=(employee and employee.work_email) or user.email or "",
                    collaborator_company_type=(
                        (employee and employee.company_type) or False
                    ),
                ))

        return {
            "rows": rows,
            "filters": {
                "customers": sorted(
                    ([pid, name] for pid, name in customers.items()),
                    key=lambda item: item[1].lower(),
                ),
                "stages": [
                    [stage_id, values[1]]
                    for stage_id, values in sorted(
                        stages.items(), key=lambda item: item[1]
                    )
                ],
                "pms": sorted(
                    ([uid, name] for uid, name in managers.items()),
                    key=lambda item: item[1].lower(),
                ),
                "company_types": [
                    [key, label] for key, label in company_labels.items()
                ],
            },
            "today": fields.Date.to_string(today),
        }


class ProjectUpdate(models.Model):
    _inherit = "project.update"

    status = fields.Selection(selection_add=[("at_risk", AT_RISK_LABEL)])
