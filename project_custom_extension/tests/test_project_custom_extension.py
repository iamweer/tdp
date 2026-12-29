from datetime import date, datetime, timedelta

from lxml import etree

from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from ..hooks import (
    _copy_field_if_empty,
    _hide_existing_subtasks,
    mark_resolved_stage_tasks_done,
)
from ..models.project_project import (
    DASHBOARD_HEALTH_DEFAULTS,
    DASHBOARD_HEALTH_PARAMETERS,
    SCHEDULE_RISK_DEVIATION_PARAMETER,
    WARRANTY_ACTIVATION_PARAMETER,
    WARRANTY_TIMEZONE,
    WARRANTY_VICTOR_LOGIN,
)
from ..models.project_task import is_resolved_stage_name


@tagged("post_install", "-at_install")
class TestProjectCustomExtension(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.project = cls.env["project.project"].create({
            "name": "Proyecto de prueba",
        })

    def test_task_planned_dates_allow_partial_values(self):
        start_only = self.env["project.task"].create({
            "name": "Solo inicio",
            "project_id": self.project.id,
            "planned_date_begin": datetime(2026, 1, 1, 8, 0),
        })
        end_only = self.env["project.task"].create({
            "name": "Solo fin",
            "project_id": self.project.id,
            "date_deadline": datetime(2026, 1, 31, 17, 0),
        })

        self.assertTrue(start_only.planned_date_begin)
        self.assertTrue(end_only.date_deadline)

    def test_task_planned_dates_reject_inverted_range(self):
        with self.assertRaises(ValidationError):
            self.env["project.task"].create({
                "name": "Rango invertido",
                "project_id": self.project.id,
                "planned_date_begin": datetime(2026, 2, 1, 8, 0),
                "date_deadline": datetime(2026, 1, 31, 17, 0),
            })

    def test_hierarchical_priority_rejects_negative_values(self):
        with self.assertRaises(ValidationError):
            self.env["project.task"].create({
                "name": "Prioridad negativa",
                "project_id": self.project.id,
                "hierarchical_priority": -1,
            })

    def test_resolved_stage_marks_tasks_done_on_create_and_batch_write(self):
        stage = self.env["project.task.type"].create({
            "name": "Resuelto",
            "project_ids": [Command.link(self.project.id)],
        })
        task_model = self.env["project.task"]
        task = task_model.create({
            "name": "Creada como resuelta",
            "project_id": self.project.id,
            "stage_id": stage.id,
        })
        self.assertEqual(task.state, "1_done")

        tasks = task_model.create([
            {"name": "Resuelta A", "project_id": self.project.id},
            {"name": "Resuelta B", "project_id": self.project.id},
        ])
        tasks.write({"stage_id": stage.id})
        self.assertEqual(set(tasks.mapped("state")), {"1_done"})

    def test_resolved_stage_name_variants(self):
        for name in (
            "Resuelto", "Resuelta", "RESUELTO", "resuelta", "Resueltos",
            "RESUELTAS", "  Resuelto  ", "Resuelto.", "RESUÉLTO",
            "Completado", "COMPLETADAS", "Terminado", "Finalizada", "Cerrado",
            "Concluido", "Hecho", "Listo", "Done", "Completed", "Closed",
        ):
            self.assertTrue(is_resolved_stage_name(name), name)
        for name in (
            False, "", "Resolver", "No resuelto", "Resuelto parcialmente",
            "En progreso", "Pendiente cliente", "Listo para revisión",
            "Cancelado", "No completado",
        ):
            self.assertFalse(is_resolved_stage_name(name), name)

    def test_resolved_stage_variants_mark_tasks_done(self):
        stage_model = self.env["project.task.type"]
        in_progress = stage_model.create({
            "name": "En progreso",
            "project_ids": [Command.link(self.project.id)],
        })
        for stage_name in ("Resuelta", "RESUELTO", " resueltas ", "Completado", "Terminada"):
            stage = stage_model.create({
                "name": stage_name,
                "project_ids": [Command.link(self.project.id)],
            })
            task = self.env["project.task"].create({
                "name": f"Tarea {stage_name}",
                "project_id": self.project.id,
                "stage_id": in_progress.id,
            })
            self.assertNotEqual(task.state, "1_done")
            task.write({"stage_id": stage.id})
            self.assertEqual(task.state, "1_done", stage_name)

    def test_migration_marks_historical_resolved_tasks_done(self):
        stage_model = self.env["project.task.type"]
        task_model = self.env["project.task"]
        in_progress = stage_model.create({
            "name": "En progreso",
            "project_ids": [Command.link(self.project.id)],
        })
        resolved = stage_model.create({
            "name": "RESUELTAS",
            "project_ids": [Command.link(self.project.id)],
        })
        self.project.write({
            "allow_task_dependencies": True,
        })
        historical, canceled, recurring = task_model.create([
            {"name": "Histórica", "project_id": self.project.id},
            {"name": "Cancelada", "project_id": self.project.id},
            {
                "name": "Recurrente",
                "project_id": self.project.id,
                "recurring_task": True,
                "repeat_interval": 1,
                "repeat_unit": "week",
                "repeat_type": "forever",
            },
        ])
        blocked = task_model.create({
            "name": "Bloqueada",
            "project_id": self.project.id,
            "stage_id": in_progress.id,
            "depend_on_ids": [Command.link(historical.id)],
        })
        untouched = task_model.create({
            "name": "Otra etapa",
            "project_id": self.project.id,
            "stage_id": in_progress.id,
        })
        # Simula datos previos a la regla: tareas en etapa resuelta sin cerrar.
        self.env.flush_all()
        self.env.cr.execute(
            """
            UPDATE project_task
               SET stage_id = %s,
                   state = CASE WHEN id = %s THEN '1_canceled'
                                ELSE '01_in_progress' END
             WHERE id IN %s
            """,
            [resolved.id, canceled.id, (historical.id, canceled.id, recurring.id)],
        )
        self.env.cr.execute(
            "UPDATE project_task SET state = '04_waiting_normal' WHERE id = %s",
            [blocked.id],
        )
        self.env.invalidate_all()
        self.assertEqual(blocked.state, "04_waiting_normal")
        recurrence_task_count = task_model.search_count([
            ("recurrence_id", "=", recurring.recurrence_id.id),
        ])

        updated = mark_resolved_stage_tasks_done(self.env)

        self.assertEqual(updated, historical | recurring)
        self.assertEqual(historical.state, "1_done")
        self.assertEqual(recurring.state, "1_done")
        self.assertEqual(canceled.state, "1_canceled")
        self.assertEqual(untouched.state, "01_in_progress")
        self.assertEqual(blocked.state, "01_in_progress")
        self.assertEqual(
            task_model.search_count([
                ("recurrence_id", "=", recurring.recurrence_id.id),
            ]),
            recurrence_task_count,
        )
        self.assertFalse(mark_resolved_stage_tasks_done(self.env))

    def test_warranty_display_formats(self):
        self.project.write({
            "warranty_start_date": date(2026, 1, 1),
            "warranty_end_date": date(2026, 1, 31),
        })
        self.assertEqual(
            self.project.warranty_period_display,
            "Garantía: 01-01-2026 > 31-01-2026",
        )

        self.project.warranty_end_date = False
        self.assertEqual(
            self.project.warranty_period_display,
            "Garantía: 01-01-2026 >",
        )

        self.project.write({
            "warranty_start_date": False,
            "warranty_end_date": date(2026, 1, 31),
        })
        self.assertEqual(
            self.project.warranty_period_display,
            "Garantía: > 31-01-2026",
        )

    def test_warranty_dates_reject_inverted_range(self):
        with self.assertRaises(ValidationError):
            self.project.write({
                "warranty_start_date": date(2026, 2, 1),
                "warranty_end_date": date(2026, 1, 31),
            })

    def test_new_project_gets_its_own_default_stages(self):
        expected = [
            "NUEVO",
            "EN CURSO",
            "VALIDACION CLIENTE",
            "VALIDACION INTERNA",
            "RESUELTO",
        ]
        stages = self.project.type_ids.sorted("sequence")
        self.assertEqual(stages.mapped("name"), expected)
        self.assertEqual(stages.mapped("fold"), [False] * 4 + [True])
        self.assertTrue(is_resolved_stage_name(stages[-1].name))

        other_project = self.env["project.project"].create({"name": "Otro"})
        self.assertFalse(other_project.type_ids & self.project.type_ids)
        self.assertEqual(other_project.type_ids.project_ids, other_project)

        project_id, _name = self.env["project.project"].name_create("Rápido")
        quick_project = self.env["project.project"].browse(project_id)
        self.assertEqual(
            quick_project.type_ids.sorted("sequence").mapped("name"),
            expected,
        )

        copied_project = self.project.copy()
        self.assertEqual(copied_project.type_ids, self.project.type_ids)

        explicit_stage = self.env["project.task.type"].create({"name": "Propia"})
        explicit_project = self.env["project.project"].create({
            "name": "Con etapas explícitas",
            "type_ids": [Command.set(explicit_stage.ids)],
        })
        self.assertEqual(explicit_project.type_ids, explicit_stage)

    def test_project_manager_creation_gets_default_stages(self):
        project_manager = new_test_user(
            self.env,
            login="default_stages_project_manager",
            groups="project.group_project_manager",
        )
        project = self.env["project.project"].with_user(project_manager).create({
            "name": "Proyecto de gerente",
        })
        self.assertEqual(len(project.sudo().type_ids), 5)

    def test_existing_subtasks_are_hidden_from_project_flow(self):
        root_task = self.env["project.task"].create({
            "name": "Tarea principal",
            "project_id": self.project.id,
        })
        subtask = self.env["project.task"].create({
            "name": "Subtarea",
            "project_id": self.project.id,
            "parent_id": root_task.id,
            "display_in_project": True,
        })

        _hide_existing_subtasks(self.env)

        self.assertTrue(root_task.display_in_project)
        self.assertFalse(subtask.display_in_project)

    def test_copy_field_preserves_existing_target(self):
        source_date = datetime(2026, 1, 1, 8, 0)
        preserved_date = datetime(2025, 12, 31, 8, 0)
        copied_task = self.env["project.task"].create({
            "name": "Valor por copiar",
            "project_id": self.project.id,
            "date_deadline": source_date,
        })
        preserved_task = self.env["project.task"].create({
            "name": "Valor existente",
            "project_id": self.project.id,
            "date_deadline": source_date,
            "planned_date_begin": preserved_date,
        })

        _copy_field_if_empty(
            self.env["project.task"],
            "date_deadline",
            "planned_date_begin",
        )

        self.assertEqual(copied_task.planned_date_begin, source_date)
        self.assertEqual(preserved_task.planned_date_begin, preserved_date)

    def test_custom_views_are_applied(self):
        task_form = etree.fromstring(self.env["project.task"].get_view(
            view_id=self.env.ref("project.view_task_form2").id,
            view_type="form",
        )["arch"])
        task_list = etree.fromstring(self.env["project.task"].get_view(
            view_id=self.env.ref("project.project_task_view_tree_main_base").id,
            view_type="list",
        )["arch"])
        project_form = etree.fromstring(self.env["project.project"].get_view(
            view_id=self.env.ref("project.edit_project").id,
            view_type="form",
        )["arch"])
        project_kanban = etree.fromstring(self.env["project.project"].get_view(
            view_id=self.env.ref("project.view_project_kanban").id,
            view_type="kanban",
        )["arch"])
        task_kanban = etree.fromstring(self.env["project.task"].get_view(
            view_id=self.env.ref("project.view_task_kanban").id,
            view_type="kanban",
        )["arch"])
        sprint_list = etree.fromstring(self.env["project.sprint"].get_view(
            view_id=self.env.ref(
                "project_custom_extension.project_sprint_view_list"
            ).id,
            view_type="list",
        )["arch"])

        self.assertEqual(
            len(task_form.xpath(
                "//field[@name='planned_date_begin' and @widget='daterange']"
            )),
            1,
        )
        self.assertEqual(
            len(task_list.xpath("//field[@name='planned_date_begin']")),
            1,
        )
        self.assertEqual(
            len(task_form.xpath("//field[@name='hierarchical_priority']")),
            1,
        )
        self.assertEqual(
            [field.get("name") for field in task_form.xpath(
                "//div[@id='date_deadline_and_recurring_task']/"
                "following-sibling::*[position() <= 2]"
            )],
            ["sprint_id", "hierarchical_priority"],
        )
        self.assertTrue(task_list.xpath("//field[@name='hierarchical_priority']"))
        self.assertTrue(task_kanban.xpath("//field[@name='hierarchical_priority']"))
        self.assertTrue(task_form.xpath("//field[@name='sprint_id']"))
        self.assertTrue(task_list.xpath("//field[@name='sprint_id']"))
        self.assertTrue(task_kanban.xpath("//field[@name='sprint_id']"))
        self.assertIn(
            "sprint_sequence_order, hierarchical_priority_order",
            task_list.get("default_order"),
        )
        self.assertIn(
            "sprint_sequence_order, hierarchical_priority_order",
            task_kanban.get("default_order"),
        )
        self.assertTrue(task_list.xpath(
            "//field[@name='sprint_sequence_order' and @column_invisible='True']"
        ))
        self.assertTrue(sprint_list.xpath("//field[@name='sequence']"))
        self.assertEqual(
            len(project_form.xpath("//field[@name='warranty_start_date']")),
            1,
        )
        self.assertEqual(
            len(project_form.xpath("//field[@name='warranty_end_date']")),
            1,
        )
        self.assertEqual(
            len(project_kanban.xpath("//field[@name='warranty_period_display']")),
            1,
        )

    def test_task_actions_use_the_expected_flow_domains(self):
        project_action = self.env["ir.actions.actions"]._for_xml_id(
            "project.act_project_project_2_project_task_all"
        )
        all_tasks_action = self.env["ir.actions.actions"]._for_xml_id(
            "project.action_view_all_task"
        )

        self.assertIn(
            "('display_in_project', '=', True)",
            project_action["domain"],
        )
        self.assertEqual(all_tasks_action["domain"], "[]")

    def test_dashboard_views_and_action_are_available(self):
        action = self.env["ir.actions.actions"]._for_xml_id(
            "project_custom_extension.action_project_dashboard"
        )
        detail_action = self.env["ir.actions.actions"]._for_xml_id(
            "project_custom_extension.action_project_detail_dashboard"
        )
        settings_view = etree.fromstring(self.env["res.config.settings"].get_view(
            view_id=self.env.ref(
                "project_custom_extension.res_config_settings_view_form_project_dashboard"
            ).id,
            view_type="form",
        )["arch"])

        self.assertEqual(action["type"], "ir.actions.client")
        self.assertEqual(
            action["tag"],
            "project_custom_extension.ProjectDashboard",
        )
        self.assertEqual(detail_action["type"], "ir.actions.client")
        self.assertEqual(
            detail_action["tag"],
            "project_custom_extension.ProjectDetailDashboard",
        )
        sprint_action = self.env["ir.actions.actions"]._for_xml_id(
            "project_custom_extension.project_sprint_action"
        )
        sprint_action_record = self.env.ref(
            "project_custom_extension.project_sprint_action"
        )
        self.assertEqual(sprint_action_record.context, "{}")
        self.assertNotIn("active_id", str(sprint_action.get("context", {})))
        self.assertEqual(
            len(settings_view.xpath(
                "//field[@name='project_dashboard_progress_weight']"
            )),
            1,
        )
        self.assertEqual(
            len(settings_view.xpath(
                "//field[@name='project_dashboard_healthy_threshold']"
            )),
            1,
        )
        self.assertEqual(sprint_action["res_model"], "project.sprint")


@tagged("post_install", "-at_install")
class TestProjectDashboard(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner_a = cls.env["res.partner"].create({"name": "Cliente A"})
        cls.partner_b = cls.env["res.partner"].create({"name": "Cliente B"})
        cls.partner_private = cls.env["res.partner"].create({
            "name": "Cliente privado",
        })

        cls.on_track_project = cls._create_project(
            "Proyecto en tiempo",
            cls.partner_a,
            "on_track",
            allow_task_dependencies=True,
        )
        cls.at_risk_project = cls._create_project(
            "Proyecto en riesgo",
            cls.partner_a,
            "at_risk",
        )
        cls.off_track_project = cls._create_project(
            "Proyecto atrasado",
            cls.partner_b,
            "off_track",
        )
        cls.on_hold_project = cls._create_project(
            "Proyecto en pausa",
            cls.partner_a,
            "on_hold",
        )
        cls.to_define_project = cls._create_project(
            "Proyecto sin definir",
            cls.partner_a,
            "to_define",
        )
        cls.done_project = cls._create_project(
            "Proyecto terminado",
            cls.partner_a,
            "done",
        )
        cls.archived_project = cls._create_project(
            "Proyecto archivado",
            cls.partner_a,
            "on_track",
            active=False,
        )
        cls.private_project = cls._create_project(
            "Proyecto privado",
            cls.partner_private,
            "off_track",
            privacy_visibility="followers",
        )

        cls.completed_task = cls.env["project.task"].create({
            "name": "Tarea completada",
            "project_id": cls.on_track_project.id,
            "state": "1_done",
        })
        cls.safe_task = cls.env["project.task"].create({
            "name": "Tarea segura",
            "project_id": cls.on_track_project.id,
            "date_deadline": fields.Datetime.now() + timedelta(days=10),
        })
        cls.critical_subtask = cls.env["project.task"].create({
            "name": "Subtarea crítica",
            "project_id": cls.on_track_project.id,
            "parent_id": cls.safe_task.id,
            "priority": "1",
            "date_deadline": fields.Datetime.now() - timedelta(days=1),
        })
        cls.upcoming_subtask = cls.env["project.task"].create({
            "name": "Subtarea próxima",
            "project_id": cls.on_track_project.id,
            "parent_id": cls.safe_task.id,
            "date_deadline": fields.Datetime.now() + timedelta(days=2),
        })
        cls.blocker_task = cls.env["project.task"].create({
            "name": "Tarea bloqueadora",
            "project_id": cls.on_track_project.id,
        })
        cls.blocked_subtask = cls.env["project.task"].create({
            "name": "Subtarea bloqueada",
            "project_id": cls.on_track_project.id,
            "parent_id": cls.safe_task.id,
            # Explicitly undated: subtasks otherwise inherit the parent deadline.
            "date_deadline": False,
            "depend_on_ids": [Command.link(cls.blocker_task.id)],
        })
        cls.blocked_subtask.write({"state": "04_waiting_normal"})
        cls.overdue_task = cls.env["project.task"].create({
            "name": "Tarea vencida",
            "project_id": cls.on_track_project.id,
            "date_deadline": fields.Datetime.now() - timedelta(days=2),
        })
        cls.env["project.task"].create({
            "name": "Tarea de proyecto terminado",
            "project_id": cls.done_project.id,
            "priority": "1",
            "date_deadline": fields.Datetime.now() + timedelta(days=1),
        })

        cls.project_user = new_test_user(
            cls.env,
            login="project_dashboard_user",
            groups="project.group_project_user",
        )

    @classmethod
    def _create_project(cls, name, partner, status, **extra_values):
        project = cls.env["project.project"].create({
            "name": name,
            "partner_id": partner.id,
            **extra_values,
        })
        if status != "to_define":
            project.write({"last_update_status": status})
        return project

    def setUp(self):
        super().setUp()
        parameters = self.env["ir.config_parameter"]
        for key, default_value in DASHBOARD_HEALTH_DEFAULTS.items():
            parameters.set_param(DASHBOARD_HEALTH_PARAMETERS[key], default_value)

    def _item_by_key(self, items, key):
        return next(item for item in items if item["key"] == key)

    def test_project_detail_dashboard_filters_use_active_projects(self):
        archived_partner = self.env["res.partner"].create({
            "name": "Cliente archivado",
        })
        self._create_project(
            "Proyecto archivado del cliente",
            archived_partner,
            "on_track",
            active=False,
        )

        filters = self.env["project.project"].get_project_detail_dashboard_filters()

        self.assertIn(self.partner_a.id, filters["customer_ids"])
        self.assertIn(self.partner_b.id, filters["customer_ids"])
        self.assertIn(self.partner_private.id, filters["customer_ids"])
        self.assertNotIn(archived_partner.id, filters["customer_ids"])
        self.assertIn(self.on_track_project.user_id.id, filters["manager_ids"])

        selected_filters = (
            self.env["project.project"].get_project_detail_dashboard_filters(
                self.partner_a.id,
                self.on_track_project.id,
            )
        )
        self.assertEqual(
            selected_filters["selected_customer"]["id"],
            self.partner_a.id,
        )
        self.assertEqual(
            selected_filters["selected_project"]["id"],
            self.on_track_project.id,
        )

    def test_project_detail_dashboard_filters_always_select_a_project(self):
        Project = self.env["project.project"]
        filters = Project.get_project_detail_dashboard_filters()
        self.assertTrue(filters["selected_project"])
        self.assertTrue(Project.browse(filters["selected_project"]["id"]).active)

        # A project of another customer is replaced by one of the customer.
        filters = Project.get_project_detail_dashboard_filters(
            self.partner_b.id,
            self.on_track_project.id,
        )
        self.assertEqual(
            filters["selected_project"]["id"],
            self.off_track_project.id,
        )

        manager = new_test_user(
            self.env,
            login="project_detail_manager",
            groups="project.group_project_manager",
        )
        managed_project = self._create_project(
            "Proyecto gestionado",
            self.partner_b,
            "on_track",
            user_id=manager.id,
        )
        filters = Project.get_project_detail_dashboard_filters(
            manager_id=manager.id,
        )
        self.assertEqual(filters["selected_manager"]["id"], manager.id)
        self.assertEqual(filters["selected_project"]["id"], managed_project.id)

        filters = Project.get_project_detail_dashboard_filters(
            self.partner_a.id,
            manager_id=manager.id,
        )
        self.assertFalse(filters["selected_project"])

        filters = Project.get_project_detail_dashboard_filters(manager_id=999999)
        self.assertFalse(filters["selected_manager"])

    def test_project_detail_dashboard_returns_kpis_and_tables(self):
        data = self.env["project.project"].get_project_detail_dashboard_data(
            self.on_track_project.id,
            self.partner_a.id,
        )
        Task = self.env["project.task"]
        kpis = data["kpis"]

        self.assertEqual(data["project"]["id"], self.on_track_project.id)
        self.assertEqual(data["project"]["customer_name"], "Cliente A")
        self.assertFalse(kpis["progress"]["percentage"])
        # Without dates or weights, an overdue subtask is enough to be late.
        self.assertEqual(kpis["schedule"]["key"], "late")
        self.assertIn("1 tarea(s) vencida(s)", kpis["schedule"]["detail"])

        # Only subtasks count as overdue tasks.
        self.assertEqual(kpis["overdue"]["count"], 1)
        self.assertEqual(Task.search(kpis["overdue"]["domain"]), self.critical_subtask)

        self.assertEqual(kpis["blockers"]["count"], 1)
        self.assertEqual(Task.search(kpis["blockers"]["domain"]), self.blocked_subtask)

        self.assertEqual(kpis["milestones"]["total"], 4)
        self.assertEqual(kpis["milestones"]["done"], 1)
        self.assertEqual(Task.search_count(kpis["milestones"]["domain"]), 4)
        self.assertEqual(data["milestone_chart"]["pending"], 3)
        self.assertEqual(
            Task.search(data["milestone_chart"]["done_domain"]),
            self.completed_task,
        )
        self.assertEqual(
            {item["id"] for item in data["phase_progress"]},
            {
                self.completed_task.id,
                self.safe_task.id,
                self.blocker_task.id,
                self.overdue_task.id,
            },
        )

        # Upcoming commitments only (tarea 2477): the overdue subtask is
        # counted in "Tareas vencidas", not here.
        commitments = data["commitments"]
        self.assertEqual(commitments["count"], 1)
        self.assertEqual(
            [(item["id"], item["status"]) for item in commitments["items"]],
            [(self.upcoming_subtask.id, "at_risk")],
        )

        risk = data["risks"]["items"][0]
        self.assertEqual(data["risks"]["count"], 1)
        self.assertEqual(risk["id"], self.blocked_subtask.id)
        self.assertEqual(risk["priority"], "medium")
        self.assertIn("Tarea bloqueadora", risk["next_action"])

    def test_project_detail_dashboard_star_priority_and_workload(self):
        first_user, second_user = (
            new_test_user(
                self.env,
                login=login,
                groups="project.group_project_user",
            )
            for login in ("detail_workload_first", "detail_workload_second")
        )
        project = self._create_project(
            "Proyecto con carga",
            self.partner_a,
            "on_track",
            allow_task_dependencies=True,
        )
        Task = self.env["project.task"]
        phase = Task.create({"name": "Fase", "project_id": project.id})
        blocker = Task.create({
            "name": "Bloqueante",
            "project_id": project.id,
            "parent_id": phase.id,
            "user_ids": [Command.set(second_user.ids)],
        })
        Task.create({
            "name": "Compartida",
            "project_id": project.id,
            "parent_id": phase.id,
            "user_ids": [Command.set((first_user | second_user).ids)],
        })
        Task.create({
            "name": "Hecha",
            "project_id": project.id,
            "parent_id": phase.id,
            "state": "1_done",
            "user_ids": [Command.set(first_user.ids)],
        })
        blocked = Task.create({
            "name": "Bloqueada con estrella",
            "project_id": project.id,
            "parent_id": phase.id,
            "priority": "1",
            "user_ids": [Command.set(first_user.ids)],
            "depend_on_ids": [Command.link(blocker.id)],
        })
        blocked.write({"state": "04_waiting_normal"})

        data = self.env["project.project"].get_project_detail_dashboard_data(
            project.id,
        )

        workload = {item["name"]: item for item in data["workload"]}
        self.assertEqual(workload[first_user.name]["count"], 2)
        self.assertEqual(workload[second_user.name]["count"], 2)
        self.assertEqual(
            Task.search_count(workload[first_user.name]["domain"]),
            2,
        )
        risk = data["risks"]["items"][0]
        self.assertEqual(risk["priority"], "high")
        self.assertEqual(risk["responsible"], first_user.name)
        self.assertEqual(risk["next_action_owner"], second_user.name)
        commitments = data["commitments"]["items"]
        self.assertFalse(commitments)

    def test_project_detail_dashboard_schedule_traffic_light(self):
        today = fields.Date.context_today(self.env["project.project"])
        now = fields.Datetime.now()
        project = self._create_project(
            "Proyecto planificado",
            self.partner_a,
            "on_track",
            date_start=today - timedelta(days=60),
            date=today + timedelta(days=40),
        )
        phase = self._create_weighted_task(project, "Fase única", 100)
        self._create_weighted_task(project, "Hecha", parent=phase, state="1_done")
        pending = self._create_weighted_task(project, "Pendiente", parent=phase)

        def schedule(cutoff=False):
            return self.env["project.project"].get_project_detail_dashboard_data(
                project.id,
                cutoff=cutoff,
            )["kpis"]["schedule"]

        # Expected 60%, real 50%: 10 points behind is still within the
        # default deviation of 10 points.
        result = schedule()
        self.assertEqual(result["key"], "on_time")
        self.assertEqual(result["expected"], 60.0)
        self.assertEqual(result["deviation"], -10.0)

        # With a stricter deviation it is at risk, as nothing is overdue yet.
        self.env["ir.config_parameter"].set_param(
            SCHEDULE_RISK_DEVIATION_PARAMETER, 5
        )
        self.assertEqual(schedule()["key"], "at_risk")

        project.date = today + timedelta(days=60)
        self.assertEqual(schedule()["key"], "on_time")
        self.assertEqual(schedule()["label"], "A tiempo")

        # Ending tomorrow far behind plan is a risk, not a delay.
        project.date = today + timedelta(days=1)
        self.assertEqual(schedule()["key"], "at_risk")

        # An overdue task makes it late.
        project.date = today + timedelta(days=60)
        pending.write({
            "planned_date_begin": now - timedelta(days=3),
            "date_deadline": now - timedelta(days=1),
        })
        result = schedule()
        self.assertEqual(result["key"], "late")
        self.assertIn("1 tarea(s) vencida(s)", result["detail"])

        # So does a phase that should already be closed.
        pending.write({"date_deadline": now + timedelta(days=5)})
        phase.date_deadline = now - timedelta(days=1)
        result = schedule()
        self.assertEqual(result["key"], "late")
        self.assertIn("1 hito(s) vencido(s)", result["detail"])

        # And the end date passed with work still open.
        phase.date_deadline = False
        project.date = today - timedelta(days=1)
        result = schedule()
        self.assertEqual(result["key"], "late")
        self.assertEqual(result["detail"], "Fecha fin superada")

        # Before the project starts nothing is expected yet.
        start = today - timedelta(days=60)
        previous_month = (start.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        self.assertEqual(schedule(previous_month)["expected"], 0.0)
        self.assertEqual(schedule(previous_month)["key"], "on_time")

    def test_dashboard_date_range_filters_projects_by_period(self):
        Project = self.env["project.project"]
        project_2025 = self._create_project(
            "Proyecto 2025",
            self.partner_a,
            "on_track",
            date_start=date(2025, 2, 1),
            date=date(2025, 6, 30),
        )
        project_2026 = self._create_project(
            "Proyecto 2026",
            self.partner_a,
            "at_risk",
            date_start=date(2025, 12, 15),
            date=date(2026, 12, 31),
        )
        task_2026 = self.env["project.task"].create({
            "name": "Vencida 2026",
            "project_id": project_2026.id,
            "date_deadline": fields.Datetime.now() - timedelta(days=3),
        })

        # Scoped to the test customer: the database may hold real projects.
        data = Project.get_project_dashboard_data(
            self.partner_a.id,
            date_from="2025-01-01",
            date_to="2025-12-31",
        )
        self.assertEqual((data["date_from"], data["date_to"]), ("2025-01-01", "2025-12-31"))
        project_ids = {row["id"] for row in data["projects"]}
        # Both overlap 2025; projects without dates are left out.
        self.assertEqual(project_ids, {project_2025.id, project_2026.id})
        active = self._item_by_key(data["kpis"], "active")
        self.assertEqual(active["count"], 2)
        self.assertEqual(Project.search(active["domain"]), project_2025 | project_2026)

        data = Project.get_project_dashboard_data(self.partner_a.id, date_from="2026-01-01")
        self.assertEqual({row["id"] for row in data["projects"]}, {project_2026.id})
        critical = self._item_by_key(data["alerts"], "critical")
        self.assertEqual(self.env["project.task"].search(critical["domain"]), task_2026)

        # An inverted or invalid range is ignored.
        for date_from, date_to in (("2026-01-01", "2025-01-01"), ("bad", "worse")):
            data = Project.get_project_dashboard_data(
                self.partner_a.id, date_from=date_from, date_to=date_to
            )
            self.assertFalse(data["date_from"])
            self.assertIn(self.on_track_project.id, {row["id"] for row in data["projects"]})

    def test_project_detail_dashboard_task_due_today_is_not_overdue(self):
        Project = self.env["project.project"]
        today = fields.Date.context_today(Project)
        project = self._create_project("Proyecto de hoy", self.partner_a, "on_track")
        phase = self._create_weighted_task(project, "Fase", 100)
        task = self._create_weighted_task(project, "Para hoy", parent=phase)
        # Due today, at a time that has already passed.
        day_start = Project._dashboard_local_day_start(today)
        task.write({
            "planned_date_begin": day_start - timedelta(days=3),
            "date_deadline": day_start + timedelta(minutes=1),
        })

        data = Project.get_project_detail_dashboard_data(project.id)
        self.assertEqual(data["kpis"]["overdue"]["count"], 0)
        self.assertNotEqual(data["kpis"]["schedule"]["key"], "late")
        self.assertEqual(data["commitments"]["items"][0]["status"], "at_risk")
        alerts = Project.get_project_dashboard_data()["alerts"]
        self.assertNotIn(
            task,
            self.env["project.task"].search(
                self._item_by_key(alerts, "critical")["domain"]
            ),
        )

        # Due yesterday, it is overdue.
        task.date_deadline = day_start - timedelta(minutes=1)
        data = Project.get_project_detail_dashboard_data(project.id)
        self.assertEqual(data["kpis"]["overdue"]["count"], 1)
        self.assertEqual(data["kpis"]["schedule"]["key"], "late")

    def test_project_detail_dashboard_deliverables(self):
        Project = self.env["project.project"]
        Deliverable = self.env["project.deliverable"]
        today = fields.Date.context_today(Project)
        project = self._create_project(
            "Proyecto con entregables",
            self.partner_a,
            "on_track",
            date_start=today - timedelta(days=10),
            date=today + timedelta(days=90),
        )
        first = self._create_weighted_task(project, "Análisis", 50)
        second = self._create_weighted_task(project, "Construcción", 50)
        subtask = self._create_weighted_task(project, "Subtarea", parent=first)
        delivered = Deliverable.create({
            "name": "Documento de requisitos",
            "phase_id": first.id,
            "state": "delivered",
        })
        overdue = Deliverable.create({
            "name": "Mapa de procesos",
            "phase_id": first.id,
            "date_commitment": today - timedelta(days=1),
        })
        Deliverable.create({
            "name": "Prototipo",
            "phase_id": second.id,
            "date_commitment": today + timedelta(days=5),
        })
        self.assertEqual(delivered.project_id, project)
        self.assertEqual(delivered.date_delivered, today)
        self.assertEqual(first.deliverable_ids, delivered | overdue)

        with self.assertRaises(ValidationError):
            Deliverable.create({"name": "En subtarea", "phase_id": subtask.id})

        data = Project.get_project_detail_dashboard_data(project.id)
        deliverables = data["deliverables"]
        self.assertEqual(
            (deliverables["done"], deliverables["total"], deliverables["overdue"]),
            (1, 3, 1),
        )
        self.assertEqual(deliverables["percentage"], 33.3)
        self.assertEqual(
            [(item["id"], item["done"], item["total"]) for item in deliverables["phases"]],
            [(first.id, 1, 2), (second.id, 0, 1)],
        )
        self.assertEqual(
            [(item["name"], item["status"]) for item in deliverables["items"]],
            [("Mapa de procesos", "overdue"), ("Prototipo", "pending")],
        )
        self.assertEqual(Deliverable.search(deliverables["overdue_domain"]), overdue)
        # Overdue deliverables are only reported: the schedule is unaffected.
        self.assertNotEqual(data["kpis"]["schedule"]["key"], "late")

        # The phase filter narrows the deliverables.
        phase_data = Project.get_project_detail_dashboard_data(
            project.id,
            phase_id=second.id,
        )["deliverables"]
        self.assertEqual((phase_data["done"], phase_data["total"]), (0, 1))

        # Back to pending clears the delivery date.
        delivered.state = "pending"
        self.assertFalse(delivered.date_delivered)

    def test_project_detail_dashboard_schedule_matches_the_reference_case(self):
        """80% real, 96% expected, nothing overdue, ending tomorrow: at risk."""
        today = fields.Date.context_today(self.env["project.project"])
        project = self._create_project(
            "Proyecto del caso analizado",
            self.partner_a,
            "on_track",
            date_start=today - timedelta(days=24),
            date=today + timedelta(days=1),
        )
        done_phase = self._create_weighted_task(project, "Fases cerradas", 80)
        self._create_weighted_task(project, "Cerrada", parent=done_phase, state="1_done")
        last_phase = self._create_weighted_task(project, "Última fase", 20)
        self._create_weighted_task(project, "Abierta", parent=last_phase)

        result = self.env["project.project"].get_project_detail_dashboard_data(
            project.id,
        )["kpis"]["schedule"]

        self.assertEqual(result["expected"], 96.0)
        self.assertEqual(result["deviation"], -16.0)
        self.assertEqual(result["key"], "at_risk")
        self.assertEqual(result["label"], "En riesgo de atraso")

    def test_project_detail_dashboard_schedule_without_planning(self):
        project = self._create_project("Proyecto sin fechas", self.partner_a, "on_track")
        self.env["project.task"].create({"name": "Tarea", "project_id": project.id})
        result = self.env["project.project"].get_project_detail_dashboard_data(
            project.id,
        )["kpis"]["schedule"]
        self.assertEqual(result["key"], "unplanned")
        self.assertFalse(result["deviation"])

    def test_project_detail_dashboard_phase_filter_and_cutoff(self):
        Project = self.env["project.project"]
        safe_phase = Project.get_project_detail_dashboard_data(
            self.on_track_project.id,
            phase_id=self.safe_task.id,
        )
        self.assertEqual(safe_phase["filters"]["phase_id"], self.safe_task.id)
        self.assertEqual(safe_phase["kpis"]["overdue"]["count"], 1)
        self.assertEqual(safe_phase["kpis"]["blockers"]["count"], 1)
        # Milestones still cover the whole project.
        self.assertEqual(safe_phase["kpis"]["milestones"]["total"], 4)
        self.assertTrue(next(
            item for item in safe_phase["phase_progress"]
            if item["id"] == self.safe_task.id
        )["selected"])

        done_phase = Project.get_project_detail_dashboard_data(
            self.on_track_project.id,
            phase_id=self.completed_task.id,
        )
        self.assertEqual(done_phase["kpis"]["overdue"]["count"], 0)
        self.assertEqual(done_phase["kpis"]["blockers"]["count"], 0)

        for invalid_phase in (self.critical_subtask.id, "invalid"):
            self.assertFalse(Project.get_project_detail_dashboard_data(
                self.on_track_project.id,
                phase_id=invalid_phase,
            )["project"])

        past = Project.get_project_detail_dashboard_data(
            self.on_track_project.id,
            cutoff="2020-02",
        )
        self.assertEqual(past["filters"]["reference_date"], "2020-02-29")
        self.assertEqual(past["kpis"]["overdue"]["count"], 0)
        self.assertEqual(
            [item["status"] for item in past["commitments"]["items"]],
            ["on_time", "on_time"],
        )

        today = fields.Date.context_today(Project)
        current = Project.get_project_detail_dashboard_data(
            self.on_track_project.id,
            cutoff=today.strftime("%Y-%m"),
        )
        self.assertEqual(
            current["filters"]["reference_date"],
            fields.Date.to_string(today),
        )
        self.assertFalse(Project.get_project_detail_dashboard_data(
            self.on_track_project.id,
            cutoff="2020-13",
        )["project"])

    def test_project_detail_dashboard_validates_customer_and_active_project(self):
        Project = self.env["project.project"]
        self.assertFalse(
            Project.get_project_detail_dashboard_data(
                self.on_track_project.id,
                self.partner_b.id,
            )["project"]
        )
        self.assertFalse(
            Project.get_project_detail_dashboard_data(
                self.archived_project.id,
                self.partner_a.id,
            )["project"]
        )
        self.assertFalse(
            Project.get_project_detail_dashboard_data(
                "invalid",
                self.partner_a.id,
            )["project"]
        )
        other_manager = new_test_user(
            self.env,
            login="project_detail_other_manager",
            groups="project.group_project_manager",
        )
        self.assertFalse(
            Project.get_project_detail_dashboard_data(
                self.on_track_project.id,
                manager_id=other_manager.id,
            )["project"]
        )

        unassigned_project = Project.create({
            "name": "Proyecto sin cliente",
        })
        unassigned_data = Project.get_project_detail_dashboard_data(
            unassigned_project.id,
        )
        self.assertEqual(
            unassigned_data["project"]["customer_name"],
            "Sin cliente",
        )

    def test_project_detail_dashboard_respects_project_record_rules(self):
        filters = self.env["project.project"].with_user(
            self.project_user
        ).get_project_detail_dashboard_filters()
        data = self.env["project.project"].with_user(
            self.project_user
        ).get_project_detail_dashboard_data(
            self.private_project.id,
            self.partner_private.id,
        )

        self.assertNotIn(self.partner_private.id, filters["customer_ids"])
        self.assertNotEqual(
            filters["selected_project"] and filters["selected_project"]["id"],
            self.private_project.id,
        )
        self.assertFalse(data["project"])

    def test_dashboard_metrics_customer_filter_and_click_domains(self):
        data = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id
        )

        self.assertEqual(data["selected_customer"]["id"], self.partner_a.id)
        # The cards use the automatic schedule, not the manual update status:
        # the "on track" project has overdue tasks and the rest have no dates.
        self.assertEqual(self._item_by_key(data["kpis"], "active")["count"], 4)
        self.assertEqual(self._item_by_key(data["kpis"], "on_time")["count"], 0)
        self.assertEqual(self._item_by_key(data["kpis"], "at_risk")["count"], 0)
        self.assertEqual(self._item_by_key(data["kpis"], "late")["count"], 1)
        self.assertEqual(self._item_by_key(data["kpis"], "unplanned")["count"], 3)
        self.assertNotIn(self.done_project.id, [row["id"] for row in data["projects"]])
        self.assertNotIn(
            self.archived_project.id,
            [row["id"] for row in data["projects"]],
        )

        for metric in (*data["kpis"], *data["alerts"]):
            count = self.env[metric["model"]].search_count(metric["domain"])
            self.assertEqual(count, metric["count"])

    def test_dashboard_status_cards_add_up_and_match_the_detail_schedule(self):
        today = fields.Date.context_today(self.env["project.project"])
        # Manually marked "on track" but its end date passed with work open.
        expired_project = self._create_project(
            "Proyecto con fecha fin superada",
            self.partner_a,
            "on_track",
            date_start=today - timedelta(days=60),
            date=today - timedelta(days=1),
        )
        self._create_weighted_task(expired_project, "Fase abierta", 100)
        # Manually "to define" but progressing as planned.
        on_time_project = self._create_project(
            "Proyecto al día",
            self.partner_a,
            "to_define",
            date_start=today - timedelta(days=5),
            date=today + timedelta(days=95),
        )
        self._create_weighted_task(on_time_project, "Fase al día", 100)

        Project = self.env["project.project"]
        data = Project.get_project_dashboard_data(self.partner_a.id)
        kpis = {kpi["key"]: kpi["count"] for kpi in data["kpis"]}
        self.assertEqual(
            kpis["active"],
            kpis["on_time"] + kpis["at_risk"] + kpis["late"] + kpis["unplanned"],
        )
        rows = {row["id"]: row for row in data["projects"]}
        self.assertEqual(rows[expired_project.id]["status"], "late")
        self.assertEqual(rows[on_time_project.id]["status"], "on_time")
        for project_id, row in rows.items():
            detail = Project.get_project_detail_dashboard_data(project_id)
            self.assertEqual(row["status"], detail["kpis"]["schedule"]["key"])

    def test_dashboard_includes_subtasks_in_alerts(self):
        data = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id
        )
        critical = self._item_by_key(data["alerts"], "critical")
        upcoming = self._item_by_key(data["alerts"], "upcoming")
        blocked = self._item_by_key(data["alerts"], "blocked")
        no_deadline = self._item_by_key(data["alerts"], "no_deadline")

        self.assertIn(
            self.critical_subtask,
            self.env["project.task"].search(critical["domain"]),
        )
        self.assertNotIn(
            self.safe_task,
            self.env["project.task"].search(critical["domain"]),
        )
        self.assertIn(
            self.upcoming_subtask,
            self.env["project.task"].search(upcoming["domain"]),
        )
        self.assertIn(
            self.blocked_subtask,
            self.env["project.task"].search(blocked["domain"]),
        )
        self.assertIn(
            self.blocker_task,
            self.env["project.task"].search(no_deadline["domain"]),
        )
        self.assertIn(
            self.blocked_subtask,
            self.env["project.task"].search(no_deadline["domain"]),
        )
        self.assertEqual(no_deadline["count"], 2)
        self.assertNotIn(
            self.done_project,
            self.env["project.task"].search(critical["domain"]).project_id,
        )

    def _create_weighted_task(self, project, name, weight=0, parent=False, state=False):
        values = {
            "name": name,
            "project_id": project.id,
            "project_weight": weight,
        }
        if parent:
            values["parent_id"] = parent.id
        if state:
            values["state"] = state
        return self.env["project.task"].create(values)

    def test_project_progress_splits_main_task_weight_among_subtasks(self):
        project = self._create_project(
            "Proyecto con pesos",
            self.partner_a,
            "on_track",
        )
        first = self._create_weighted_task(project, "Épica 20%", 20)
        for index in range(5):
            self._create_weighted_task(
                project,
                f"Subtarea {index}",
                parent=first,
                state="1_done" if index < 2 else False,
            )
        second = self._create_weighted_task(project, "Épica 10%", 10)
        self._create_weighted_task(project, "Hecha", parent=second, state="1_done")
        self._create_weighted_task(project, "Pendiente", parent=second)

        progress = self.env["project.project"]._get_project_execution_progress(
            project
        )
        # 2 subtareas de 4% + 1 subtarea de 5%.
        self.assertEqual(progress["percentage"], 13.0)
        self.assertEqual(project.weighted_progress, 13.0)
        self.assertEqual(project.progress_weight_total, 30.0)
        self.assertEqual(first.project_progress_percentage, 40.0)
        self.assertEqual(second.project_progress_percentage, 50.0)

        detail = self.env["project.project"].get_project_detail_dashboard_data(
            project.id,
            self.partner_a.id,
        )
        dashboard = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id,
        )
        project_row = next(row for row in dashboard["projects"] if row["id"] == project.id)
        self.assertEqual(detail["kpis"]["progress"]["percentage"], 13.0)
        self.assertEqual(project_row["progress"], 13.0)
        phases = {item["id"]: item for item in detail["phase_progress"]}
        self.assertEqual(phases[first.id]["weight"], 20.0)
        self.assertEqual(phases[first.id]["percentage"], 40.0)
        self.assertEqual(phases[first.id]["completed"], 2)
        self.assertEqual(phases[first.id]["total"], 5)
        self.assertEqual(phases[second.id]["weight"], 10.0)

        phase_detail = self.env["project.project"].get_project_detail_dashboard_data(
            project.id,
            phase_id=first.id,
        )
        self.assertEqual(phase_detail["kpis"]["progress"]["percentage"], 40.0)
        self.assertEqual(phase_detail["kpis"]["progress"]["completed"], 2)
        self.assertEqual(phase_detail["kpis"]["progress"]["total"], 5)

    def test_dashboards_include_project_and_phase_dates_and_expected_progress(self):
        today = fields.Date.context_today(self.env["project.project"])
        project = self._create_project(
            "Proyecto con fechas",
            self.partner_a,
            "at_risk",
            date_start=today - timedelta(days=30),
            date=today + timedelta(days=70),
        )
        phase = self._create_weighted_task(project, "Fase con fechas", 100)
        phase.write({
            "planned_date_begin": fields.Datetime.to_datetime(
                today - timedelta(days=10)
            ).replace(hour=12),
            "date_deadline": fields.Datetime.to_datetime(
                today + timedelta(days=20)
            ).replace(hour=12),
        })

        dashboard = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id,
        )
        project_row = next(
            row for row in dashboard["projects"] if row["id"] == project.id
        )
        self.assertEqual(
            project_row["start_date"],
            fields.Date.to_string(today - timedelta(days=30)),
        )
        self.assertEqual(
            project_row["deadline"],
            fields.Date.to_string(today + timedelta(days=70)),
        )
        self.assertEqual(project_row["expected_progress"], 30.0)
        self.assertEqual(project_row["status_label"], "En riesgo de atraso")
        self.assertEqual(
            self._item_by_key(dashboard["kpis"], "at_risk")["title"],
            "En Riesgo de Atraso",
        )
        no_dates_row = next(
            row for row in dashboard["projects"]
            if row["id"] == self.at_risk_project.id
        )
        self.assertFalse(no_dates_row["expected_progress"])

        detail = self.env["project.project"].get_project_detail_dashboard_data(
            project.id,
        )
        phase_row = next(
            item for item in detail["phase_progress"] if item["id"] == phase.id
        )
        self.assertEqual(
            phase_row["start_date"],
            fields.Date.to_string(today - timedelta(days=10)),
        )
        self.assertEqual(
            phase_row["end_date"],
            fields.Date.to_string(today + timedelta(days=20)),
        )

    def test_project_progress_ignores_canceled_and_splits_nested_subtasks(self):
        project = self._create_project(
            "Proyecto con anidamiento",
            self.partner_a,
            "on_track",
        )
        phase = self._create_weighted_task(project, "Fase", 60)
        self._create_weighted_task(project, "Cancelada", parent=phase, state="1_canceled")
        self._create_weighted_task(project, "Hecha", parent=phase, state="1_done")
        container = self._create_weighted_task(project, "Contenedor", parent=phase)
        self._create_weighted_task(project, "Anidada hecha", parent=container, state="1_done")
        self._create_weighted_task(project, "Anidada pendiente", parent=container)
        self._create_weighted_task(project, "Sin subtareas hecha", 30, state="1_done")
        self._create_weighted_task(project, "Principal cancelada", 10, state="1_canceled")

        progress = self.env["project.project"]._get_project_execution_progress(
            project
        )
        # Fase: 30% (hecha) + 15% (mitad del contenedor); principal hecha: 30%.
        self.assertEqual(progress["percentage"], 75.0)
        phases = {item["task"].name: item for item in progress["phases"]}
        self.assertEqual(phases["Fase"]["completed_count"], 2)
        self.assertEqual(phases["Fase"]["total_count"], 3)
        self.assertEqual(phases["Principal cancelada"]["percentage"], 0.0)

    def test_project_progress_ignores_dates_and_needs_weights(self):
        project = self._create_project(
            "Proyecto sin pesos",
            self.partner_a,
            "on_track",
        )
        task = self.env["project.task"].create({
            "name": "Fase sin fechas",
            "project_id": project.id,
            "state": "1_done",
        })
        progress = self.env["project.project"]._get_project_execution_progress(
            project
        )
        self.assertIs(progress["percentage"], False)

        task.project_weight = 40
        progress = self.env["project.project"]._get_project_execution_progress(
            project
        )
        self.assertEqual(progress["percentage"], 40.0)

    def test_project_weight_sum_cannot_exceed_one_hundred(self):
        project = self._create_project(
            "Proyecto con exceso de peso",
            self.partner_a,
            "on_track",
        )
        first = self._create_weighted_task(project, "Primera", 70)
        with self.assertRaises(ValidationError):
            self._create_weighted_task(project, "Segunda", 40)
        second = self._create_weighted_task(project, "Segunda", 30)
        with self.assertRaises(ValidationError):
            second.project_weight = 30.01
        with self.assertRaises(ValidationError):
            first.project_weight = -1
        # Subtask weights are ignored by the limit and by the progress.
        self._create_weighted_task(project, "Subtarea", 50, parent=first)

    def test_project_form_validates_weight_total_after_all_rows(self):
        project = self._create_project(
            "Proyecto con pesos redistribuidos",
            self.partner_a,
            "on_track",
        )
        first = self._create_weighted_task(project, "Primera", 60)
        second = self._create_weighted_task(project, "Segunda", 40)
        # The form sends the rows in order: the first one alone exceeds 100%.
        project.write({"main_task_ids": [
            Command.update(first.id, {"project_weight": 70}),
            Command.update(second.id, {"project_weight": 29}),
        ]})
        self.assertEqual(project.progress_weight_total, 99)
        with self.assertRaises(ValidationError):
            project.write({"main_task_ids": [
                Command.update(first.id, {"project_weight": 72}),
                Command.update(second.id, {"project_weight": 29}),
            ]})

    def test_dashboard_progress_uses_weighted_main_tasks(self):
        project = self._create_project(
            "Proyecto de avance general",
            self.partner_a,
            "on_track",
        )
        self._create_weighted_task(project, "Fase completada", 30, state="1_done")
        self._create_weighted_task(project, "Fase pendiente", 70)
        data = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id
        )
        project_row = next(
            row for row in data["projects"]
            if row["id"] == project.id
        )

        self.assertEqual(project_row["progress"], 30.0)
        self.assertEqual(data["health"]["components"]["progress"], 30.0)
        # Late projects (overdue tasks) are listed first.
        self.assertEqual(data["projects"][0]["id"], self.on_track_project.id)
        self.assertEqual(data["projects"][0]["status"], "late")

    def test_dashboard_health_formula_and_problem_deduplication(self):
        data = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id
        )
        health = data["health"]

        self.assertIsNot(health["score"], False)
        self.assertGreaterEqual(health["components"]["operations"], 0)
        self.assertLessEqual(health["components"]["operations"], 100)
        self.assertFalse(health["components"]["progress"])
        self.assertEqual(
            health["score"],
            round(
                (health["components"]["status"] * 0.3
                 + health["components"]["operations"] * 0.2) / 0.5
            ),
        )

        previous_critical_count = self._item_by_key(
            data["alerts"],
            "critical",
        )["count"]
        new_overdue_task = self.env["project.task"].create({
            "name": "Otra tarea retrasada",
            "project_id": self.on_track_project.id,
            "date_deadline": fields.Datetime.now() - timedelta(days=1),
        })
        refreshed = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id
        )
        self.assertEqual(
            previous_critical_count + 1,
            self._item_by_key(refreshed["alerts"], "critical")["count"],
        )
        self.assertIn(
            new_overdue_task,
            self.env["project.task"].search(
                self._item_by_key(refreshed["alerts"], "critical")["domain"]
            ),
        )
        self.assertGreaterEqual(refreshed["health"]["components"]["operations"], 0)

    def test_dashboard_no_data_and_invalid_saved_customer(self):
        empty_partner = self.env["res.partner"].create({"name": "Sin proyectos"})
        data = self.env["project.project"].get_project_dashboard_data(
            empty_partner.id
        )

        self.assertFalse(data["selected_customer"])
        self.assertGreater(self._item_by_key(data["kpis"], "active")["count"], 0)

        self.env["project.project"].search([
            ("active", "=", True),
            ("last_update_status", "!=", "done"),
        ]).write({"active": False})
        empty_data = self.env["project.project"].get_project_dashboard_data()
        self.assertFalse(empty_data["projects"])
        self.assertFalse(empty_data["health"]["score"])
        self.assertEqual(empty_data["health"]["label"], "Sin datos")

    def test_dashboard_health_configuration_falls_back_safely(self):
        parameters = self.env["ir.config_parameter"]
        parameters.set_param(
            DASHBOARD_HEALTH_PARAMETERS["progress_weight"],
            "invalid",
        )
        parameters.set_param(
            DASHBOARD_HEALTH_PARAMETERS["status_weight"],
            99,
        )
        configuration = (
            self.env["project.project"]._get_dashboard_health_configuration()
        )

        self.assertEqual(
            configuration["progress_weight"],
            DASHBOARD_HEALTH_DEFAULTS["progress_weight"],
        )
        self.assertEqual(
            configuration["status_weight"],
            DASHBOARD_HEALTH_DEFAULTS["status_weight"],
        )

    def test_dashboard_health_uses_custom_configuration(self):
        parameters = self.env["ir.config_parameter"]
        parameters.set_param(DASHBOARD_HEALTH_PARAMETERS["progress_weight"], 0)
        parameters.set_param(DASHBOARD_HEALTH_PARAMETERS["status_weight"], 0)
        parameters.set_param(DASHBOARD_HEALTH_PARAMETERS["operations_weight"], 100)
        parameters.set_param(DASHBOARD_HEALTH_PARAMETERS["healthy_threshold"], 90)
        parameters.set_param(DASHBOARD_HEALTH_PARAMETERS["attention_threshold"], 70)

        health = self.env["project.project"].get_project_dashboard_data(
            self.partner_a.id
        )["health"]

        self.assertEqual(
            health["score"],
            round(health["components"]["operations"]),
        )
        self.assertEqual(health["label"], "Crítica")

    def test_dashboard_health_settings_validation(self):
        Settings = self.env["res.config.settings"]
        with self.assertRaises(ValidationError):
            Settings.create({
                "project_dashboard_progress_weight": 80,
                "project_dashboard_status_weight": 30,
                "project_dashboard_operations_weight": 20,
            })
        with self.assertRaises(ValidationError):
            Settings.create({
                "project_dashboard_progress_weight": 50,
                "project_dashboard_status_weight": 30,
                "project_dashboard_operations_weight": 20,
                "project_dashboard_healthy_threshold": 50,
                "project_dashboard_attention_threshold": 75,
            })

    def test_dashboard_respects_project_record_rules(self):
        data = self.env["project.project"].with_user(
            self.project_user
        ).get_project_dashboard_data()

        self.assertNotIn(
            self.private_project.id,
            [row["id"] for row in data["projects"]],
        )
        self.assertNotIn(self.partner_private.id, data["customer_ids"])

    def test_sprint_permissions_follow_project_visibility_and_clients_read_only(self):
        project = self._create_project(
            "Proyecto con permisos de Sprint",
            self.partner_a,
            "on_track",
        )
        assigned_task = self.env["project.task"].create({
            "name": "Tarea del usuario interno",
            "project_id": project.id,
            "user_ids": [Command.link(self.project_user.id)],
        })
        sprint_model = self.env["project.sprint"]
        sprint = sprint_model.with_user(self.project_user).create({
            "name": "Sprint interno",
            "project_id": project.id,
        })
        self.assertTrue(sprint_model.with_user(self.project_user).search([
            ("id", "=", sprint.id),
        ]))

        client = new_test_user(
            self.env,
            login="project_sprint_client",
            groups="project_custom_extension.group_project_client",
        )
        assigned_task.write({"user_ids": [Command.link(client.id)]})
        self.assertTrue(sprint_model.with_user(client).search([
            ("id", "=", sprint.id),
        ]))
        with self.assertRaises(AccessError):
            sprint_model.with_user(client).browse(sprint.id).write({
                "name": "Cambio no permitido",
            })

    def test_task_cannot_use_a_sprint_from_another_project(self):
        other_project = self.env["project.project"].create({
            "name": "Otro proyecto",
        })
        sprint = self.env["project.sprint"].create({
            "name": "Sprint ajeno",
            "project_id": other_project.id,
        })
        task = self.env["project.task"].create({
            "name": "Tarea de prueba",
            "project_id": self.on_track_project.id,
        })
        with self.assertRaises(ValidationError):
            task.write({"sprint_id": sprint.id})

    def test_warranty_cron_closes_due_projects_and_notifies_once(self):
        # Same day as the cron, which runs in Colombia time.
        today = fields.Date.context_today(
            self.env["project.project"].with_context(tz=WARRANTY_TIMEZONE)
        )
        parameters = self.env["ir.config_parameter"]
        parameters.set_param(
            WARRANTY_ACTIVATION_PARAMETER,
            fields.Date.to_string(today),
        )
        manager = new_test_user(
            self.env,
            login="warranty_project_manager",
            groups="project.group_project_manager",
        )
        victor = self.env["res.users"].search(
            [("login", "=", WARRANTY_VICTOR_LOGIN)],
            limit=1,
        ) or new_test_user(
            self.env,
            login=WARRANTY_VICTOR_LOGIN,
            groups="project.group_project_user",
        )
        manager.partner_id.email = "manager@example.com"
        victor.partner_id.email = "victor@example.com"
        self.assertEqual(manager.email, "manager@example.com")
        self.assertEqual(victor.email, "victor@example.com")
        due_project = self._create_project(
            "Garantía vence hoy",
            self.partner_a,
            "on_track",
            user_id=manager.id,
            warranty_end_date=today,
        )
        self.assertEqual(due_project.user_id, manager)
        past_project = self._create_project(
            "Garantía histórica",
            self.partner_a,
            "on_track",
            warranty_end_date=today - timedelta(days=1),
        )
        root_user = self.env.ref("base.user_root")
        project_model = self.env["project.project"].with_user(root_user)

        project_model._cron_close_projects_after_warranty()

        self.assertEqual(due_project.last_update_status, "done")
        self.assertEqual(due_project.warranty_auto_closed_on, today)
        self.assertEqual(past_project.last_update_status, "on_track")
        activities = self.env["mail.activity"].search([
            ("res_model", "=", "project.project"),
            ("res_id", "=", due_project.id),
            ("summary", "=", "Garantía finalizada"),
        ])
        self.assertEqual(set(activities.mapped("user_id").ids), {manager.id, victor.id})
        mail_model = self.env["mail.mail"]
        queued_addresses = mail_model.search([]).mapped("email_to")
        self.assertIn("manager@example.com", queued_addresses)
        self.assertIn("victor@example.com", queued_addresses)

        activity_count = len(activities)
        mail_count = mail_model.search_count([
            ("email_to", "ilike", "manager@example.com"),
        ]) + mail_model.search_count([
            ("email_to", "ilike", "victor@example.com"),
        ])
        project_model._cron_close_projects_after_warranty()
        self.assertEqual(
            self.env["mail.activity"].search_count([
                ("res_model", "=", "project.project"),
                ("res_id", "=", due_project.id),
                ("summary", "=", "Garantía finalizada"),
            ]),
            activity_count,
        )
        self.assertEqual(
            mail_model.search_count([
                ("email_to", "ilike", "manager@example.com"),
            ]) + mail_model.search_count([
                ("email_to", "ilike", "victor@example.com"),
            ]),
            mail_count,
        )

    def test_warranty_cron_closes_when_recipients_are_missing_and_logs_them(self):
        # Same day as the cron, which runs in Colombia time.
        today = fields.Date.context_today(
            self.env["project.project"].with_context(tz=WARRANTY_TIMEZONE)
        )
        self.env["ir.config_parameter"].set_param(
            WARRANTY_ACTIVATION_PARAMETER,
            fields.Date.to_string(today),
        )
        victor = self.env["res.users"].search(
            [("login", "=", WARRANTY_VICTOR_LOGIN)],
            limit=1,
        ) or new_test_user(
            self.env,
            login=WARRANTY_VICTOR_LOGIN,
            groups="project.group_project_user",
        )
        victor.partner_id.email = False
        project = self._create_project(
            "Proyecto sin destinatario completo",
            self.partner_a,
            "on_track",
            user_id=False,
            warranty_end_date=today,
        )

        self.env["project.project"].with_user(
            self.env.ref("base.user_root")
        )._cron_close_projects_after_warranty()

        self.assertEqual(project.last_update_status, "done")
        activities = self.env["mail.activity"].search([
            ("res_model", "=", "project.project"),
            ("res_id", "=", project.id),
            ("summary", "=", "Garantía finalizada"),
        ])
        self.assertEqual(activities.mapped("user_id").ids, [victor.id])
        self.assertFalse(self.env["mail.mail"].search([
            ("email_to", "ilike", WARRANTY_VICTOR_LOGIN),
        ]))
        self.assertIn(
            "gerente del proyecto sin asignar",
            " ".join(project.message_ids.mapped("body")),
        )

    def test_warranty_cron_deduplicates_recipients_with_the_same_email(self):
        # Same day as the cron, which runs in Colombia time.
        today = fields.Date.context_today(
            self.env["project.project"].with_context(tz=WARRANTY_TIMEZONE)
        )
        self.env["ir.config_parameter"].set_param(
            WARRANTY_ACTIVATION_PARAMETER,
            fields.Date.to_string(today),
        )
        manager = new_test_user(
            self.env,
            login="warranty_shared_email_manager",
            groups="project.group_project_manager",
        )
        victor = self.env["res.users"].search(
            [("login", "=", WARRANTY_VICTOR_LOGIN)],
            limit=1,
        ) or new_test_user(
            self.env,
            login=WARRANTY_VICTOR_LOGIN,
            groups="project.group_project_user",
        )
        shared_email = "shared-warranty@example.com"
        manager.partner_id.email = shared_email
        victor.partner_id.email = shared_email
        project = self._create_project(
            "Garantía con correo compartido",
            self.partner_a,
            "on_track",
            user_id=manager.id,
            warranty_end_date=today,
        )

        self.env["project.project"].with_user(
            self.env.ref("base.user_root")
        )._cron_close_projects_after_warranty()

        activities = self.env["mail.activity"].search([
            ("res_model", "=", "project.project"),
            ("res_id", "=", project.id),
            ("summary", "=", "Garantía finalizada"),
        ])
        self.assertEqual(set(activities.mapped("user_id").ids), {manager.id, victor.id})
        self.assertEqual(
            self.env["mail.mail"].search_count([
                ("email_to", "=", shared_email),
            ]),
            1,
        )
