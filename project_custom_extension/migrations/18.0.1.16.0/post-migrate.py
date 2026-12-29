import logging

from odoo import SUPERUSER_ID, api

from odoo.addons.project_custom_extension.hooks import configure_project_security

_logger = logging.getLogger(__name__)


def _grant_responsible_role(env):
    """Da el rol "Responsable de proyectos" a quienes ya son responsables.

    Desde la 18.0.1.15.0 cualquier responsable edita sus proyectos. Ahora hace
    falta el rol, así que sin este paso perderían ese acceso.
    """
    group = env.ref("project_custom_extension.group_project_responsible")
    project_user = env.ref("project.group_project_user")
    client = env.ref("project_custom_extension.group_project_client")
    users = env["project.project"].search([("user_id", "!=", False)]).user_id.filtered(
        lambda user: not user.share
        and project_user in user.groups_id
        and client not in user.groups_id
        and group not in user.groups_id
    )
    if users:
        group.write({"users": [(4, user.id) for user in users]})
    _logger.info("Rol Responsable de proyectos asignado a %s usuarios.", len(users))


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    _grant_responsible_role(env)
    configure_project_security(env)
