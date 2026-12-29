from collections import defaultdict

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """El tipo de actividad pasa de cada registro de horas a la tarea principal.

    Cada tarea principal toma el tipo con más horas entre sus registros y los
    de sus subtareas; luego los registros lo leen de su tarea.
    """
    env = api.Environment(cr, SUPERUSER_ID, {"active_test": False})
    cr.execute("""
        SELECT task_id, activity_type_id, SUM(unit_amount)
          FROM project_task_time_entry
         WHERE task_id IS NOT NULL AND activity_type_id IS NOT NULL
         GROUP BY task_id, activity_type_id
    """)
    hours = defaultdict(lambda: defaultdict(float))
    Wizard = env["project.hours.report.wizard"]
    for task_id, type_id, amount in cr.fetchall():
        root = Wizard._root_task(env["project.task"].browse(task_id))
        hours[root][type_id] += amount
    for root, amounts in hours.items():
        if not root.work_activity_type_id:
            root.with_context(tracking_disable=True).work_activity_type_id = max(
                amounts, key=amounts.get
            )
    env.flush_all()
    cr.execute("""
        UPDATE project_task_time_entry entry
           SET activity_type_id = (
               SELECT task.work_activity_type_id FROM project_task task WHERE task.id = entry.task_id
           )
    """)
    env.invalidate_all()
