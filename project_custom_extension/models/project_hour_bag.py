from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

HOURS_REPORT_TYPE_SELECTION = [
    ("support", "Horas de soporte"),
    ("services", "Horas de servicios profesionales"),
]


class ProjectActivityType(models.Model):
    """Catálogo para clasificar las horas en los informes al cliente."""

    _name = "project.activity.type"
    _description = "Tipo de actividad"
    _order = "sequence, id"

    name = fields.Char(string="Nombre", required=True)
    sequence = fields.Integer(string="Secuencia", default=10)
    active = fields.Boolean(string="Activo", default=True)

    @api.constrains("name")
    def _check_name_unique(self):
        for activity_type in self:
            if self.with_context(active_test=False).search_count([
                ("id", "!=", activity_type.id),
                ("name", "=ilike", activity_type.name.strip()),
            ], limit=1):
                raise ValidationError(
                    _("Ya existe el tipo de actividad %s.", activity_type.name)
                )


class ProjectHourBagLine(models.Model):
    """Recarga de la bolsa de horas contratada por el cliente."""

    _name = "project.hour.bag.line"
    _description = "Recarga de la bolsa de horas"
    _order = "date, id"

    project_id = fields.Many2one(
        "project.project",
        string="Proyecto",
        required=True,
        ondelete="cascade",
        index=True,
    )
    date = fields.Date(
        string="Fecha de activación",
        required=True,
        default=fields.Date.context_today,
    )
    hours = fields.Float(string="Horas", required=True)
    name = fields.Char(string="Nota")

    @api.constrains("hours")
    def _check_hours(self):
        for line in self:
            if line.hours <= 0:
                raise ValidationError(
                    _("Las horas de cada recarga de la bolsa deben ser mayores a 0.")
                )


class ProjectProject(models.Model):
    _inherit = "project.project"

    hour_bag_line_ids = fields.One2many(
        "project.hour.bag.line",
        "project_id",
        string="Bolsa de horas",
        groups="project.group_project_user",
    )
    hours_report_type = fields.Selection(
        HOURS_REPORT_TYPE_SELECTION,
        string="Informe de horas sugerido",
        default="support",
        groups="project.group_project_user",
        help="Informe que aparece elegido al generar el informe de horas. "
        "Todos los proyectos pueden generar los dos.",
    )
    hour_bag_total = fields.Float(
        string="Horas contratadas",
        compute="_compute_hour_bag",
        groups="project.group_project_user",
    )
    hour_bag_consumed = fields.Float(
        string="Horas consumidas",
        compute="_compute_hour_bag",
        groups="project.group_project_user",
        help="Horas registradas en el proyecto, sin las de tareas internas.",
    )
    hour_bag_balance = fields.Float(
        string="Horas disponibles",
        compute="_compute_hour_bag",
        groups="project.group_project_user",
    )
    can_generate_hours_report = fields.Boolean(
        compute="_compute_can_generate_hours_report"
    )

    @api.depends("hour_bag_line_ids.hours")
    @api.depends_context("uid")
    def _compute_hour_bag(self):
        # Plain users only read their own hours: they do not see the totals.
        editable = self.filtered("can_edit_project")
        consumed = {
            project.id: hours
            for project, hours in self.env["project.task.time.entry"].sudo()._read_group(
                [
                    ("project_id", "in", editable._origin.ids),
                    "|",
                    ("task_id", "=", False),
                    ("task_id.is_internal_task", "=", False),
                ],
                ["project_id"],
                ["unit_amount:sum"],
            )
        }
        for project in self:
            visible = project in editable
            project.hour_bag_total = (
                sum(project.hour_bag_line_ids.mapped("hours")) if visible else 0
            )
            project.hour_bag_consumed = (
                consumed.get(project._origin.id, 0) if visible else 0
            )
            project.hour_bag_balance = project.hour_bag_total - project.hour_bag_consumed

    @api.depends("user_id")
    @api.depends_context("uid")
    def _compute_can_generate_hours_report(self):
        for project in self:
            project.can_generate_hours_report = project._is_responsible_of()

    def action_open_hours_report_wizard(self):
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "project_custom_extension.action_project_hours_report_wizard"
        )
        action["context"] = {"active_model": "project.project", "active_ids": self.ids}
        return action
