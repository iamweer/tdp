from odoo.tools.sql import column_exists


def migrate(cr, version):
    # "Soporte" se eliminó de los tipos de servicio: se comportaba igual que
    # Staffing. Va en pre-migrate para que ningún proyecto quede con un valor
    # que el campo ya no reconoce. La columna no existe antes de la 18.0.1.14.0.
    if column_exists(cr, "project_project", "project_type"):
        cr.execute(
            "UPDATE project_project SET project_type = 'staffing' "
            "WHERE project_type = 'support'"
        )
