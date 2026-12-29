import base64
import io
import zipfile
from datetime import date

from freezegun import freeze_time
from lxml import etree

from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, HttpCase, TransactionCase, new_test_user, tagged
from odoo.tools.pdf import PdfFileReader

from odoo.addons.project_custom_extension.report.general_hours_report_docx import (
    format_hour_minutes,
    format_share,
)
from odoo.addons.project_custom_extension.report.hours_report_pdf import wrap_text


class HoursReportCase:
    """Datos comunes: un cliente con dos proyectos y otro proyecto ajeno."""

    @classmethod
    def _create_report_data(cls):
        def user(login, groups, **values):
            return new_test_user(cls.env, login=login, name=login, groups=groups, **values)

        cls.manager = user("report_manager", "project.group_project_manager")
        cls.responsible = user(
            "report_responsible",
            "project.group_project_user,project_custom_extension.group_project_responsible",
        )
        cls.other_responsible = user(
            "report_other",
            "project.group_project_user,project_custom_extension.group_project_responsible",
        )
        cls.worker = user("report_worker", "project.group_project_user")
        cls.client = user("report_client", "project_custom_extension.group_project_client")
        Partner = cls.env["res.partner"]
        cls.customer = Partner.create({"name": "Cliente Informe", "is_company": True})
        cls.contact = Partner.create({"name": "Contacto", "parent_id": cls.customer.id})
        cls.other_customer = Partner.create({"name": "Otro cliente", "is_company": True})
        cls.client.partner_id.parent_id = cls.customer
        Employee = cls.env["hr.employee"]
        cls.ana = Employee.create({
            "name": "Ana Informe", "user_id": cls.worker.id, "company_type": "tdp",
        })
        cls.beto = Employee.create({
            "name": "Beto <Informe> & Co", "company_type": "abi",
            "user_id": user("report_beto", "project.group_project_user").id,
        })
        Project = cls.env["project.project"]
        cls.project = Project.create({
            "name": "Proyecto A", "partner_id": cls.customer.id,
            "user_id": cls.responsible.id,
            "hour_bag_line_ids": [
                Command.create({"date": "2026-09-01", "hours": 20}),
                Command.create({"date": "2026-10-15", "hours": 10}),
            ],
        })
        cls.project_b = Project.create({
            "name": "Proyecto B", "partner_id": cls.contact.id,
            "user_id": cls.responsible.id,
        })
        cls.foreign = Project.create({
            "name": "Proyecto ajeno", "partner_id": cls.other_customer.id,
            "user_id": cls.other_responsible.id,
        })
        cls.types = cls.env["project.activity.type"].search([], limit=2)
        Task = cls.env["project.task"]
        cls.task = Task.create({
            "name": "Incidente uno", "project_id": cls.project.id,
            "work_activity_type_id": cls.types[0].id,
        })
        cls.subtask = Task.create({
            "name": "Subtarea", "project_id": cls.project.id, "parent_id": cls.task.id,
            "state": "1_done",
        })
        cls.internal = Task.create({
            "name": "Interna", "project_id": cls.project.id, "is_internal_task": True,
        })
        cls.task_b = Task.create({"name": "Tarea B", "project_id": cls.project_b.id})
        cls.foreign_task = Task.create({
            "name": "Tarea ajena", "project_id": cls.foreign.id,
        })
        cls._log(cls.task, "2026-09-10", 5)
        cls._log(cls.task, "2026-10-05", 4)
        cls._log(cls.subtask, "2026-10-20", 3, name="Ajuste ± <b>")
        cls._log(cls.internal, "2026-10-19", 7)
        cls._log(cls.task_b, "2026-10-22", 2)
        cls._log(cls.foreign_task, "2026-10-23", 6)

    @classmethod
    def _log(cls, task, day, hours, employee=None, **values):
        return cls.env["project.task.time.entry"].create({
            "task_id": task.id, "employee_id": (employee or cls.ana).id, "date": day,
            "unit_amount": hours, "name": "Actividad", **values,
        })

    def _wizard(self, projects=None, user=None, **values):
        projects = projects or self.project
        return self.env["project.hours.report.wizard"].with_user(
            user or self.manager
        ).with_context(active_model="project.project", active_ids=projects.ids).create(values)


@tagged("post_install", "-at_install")
@freeze_time("2026-11-27")
class TestProjectHoursReport(HoursReportCase, TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_report_data()

    def test_whole_project_totals(self):
        wizard = self._wizard()
        self.assertEqual(wizard.client_name, "Cliente Informe")
        self.assertEqual(wizard.cutoff_date, date(2026, 10, 20))
        data = wizard._get_report_data(self.project)
        self.assertEqual((data["bag"], data["accumulated"], data["balance"]), (30, 12, 18))
        self.assertEqual([line["accumulated"] for line in data["lines"]], [5, 9, 12])
        self.assertEqual([line["balance"] for line in data["lines"]], [25, 21, 18])
        self.assertEqual(data["groups"], [("Incidente uno", 9), ("Subtarea", 3)])
        # The subtask is classified by its main task.
        self.assertEqual(data["types"], [(self.types[0].name, 12)])
        self.assertEqual(
            [line["state"] for line in data["lines"]], ["En curso", "En curso", "Finalizado"],
        )
        self.assertEqual(data["responsible"], "Equipo TDP Solutions")
        self.assertEqual(
            (wizard.bag_hours, wizard.period_hours, wizard.balance_hours), (30, 12, 18),
        )
        self.assertIn("7.0 h de tareas internas", wizard.warnings)
        self.assertNotIn("registros sin tipo", wizard.warnings)

    def test_month_keeps_the_real_balance(self):
        wizard = self._wizard(period_type="month", month="10", year=2026)
        self.assertEqual(wizard.cutoff_date, date(2026, 10, 31))
        data = wizard._get_report_data(self.project)
        self.assertEqual((data["hours"], data["previous"], data["balance"]), (7, 5, 18))
        self.assertEqual(data["lines"][0]["accumulated"], 9)
        self.assertIn("Antes del 01/10/2026 se habían consumido 5.0 h", wizard.notes)
        early = self._wizard(period_type="range", date_from="2026-09-01", date_to="2026-09-30")
        self.assertEqual((early.bag_hours, early.balance_hours), (20, 15))
        self.assertIn("10.0 h de bolsa con fecha posterior", early.warnings)

    def test_current_month_is_cut_today(self):
        wizard = self._wizard(period_type="month", month="11", year=2026)
        self.assertEqual(wizard.cutoff_date, date(2026, 11, 27))
        with self.assertRaisesRegex(UserError, "No hay horas registradas"):
            wizard.action_generate()
        wizard.cutoff_date = "2026-10-01"
        with self.assertRaisesRegex(UserError, "fecha de corte"):
            wizard.action_generate()

    def test_internal_tasks_are_optional(self):
        wizard = self._wizard(include_internal=True)
        self.assertEqual(wizard.period_hours, 19)
        self.assertNotIn("tareas internas", wizard.warnings)

    def test_group_by_phase(self):
        data = self._wizard(group_by="phase")._get_report_data(self.project)
        self.assertEqual(data["groups"], [("Incidente uno", 12)])

    def test_without_bag(self):
        wizard = self._wizard(self.project_b, report_type="services")
        self.assertIn("Sin bolsa de horas: Proyecto B", wizard.warnings)
        data = wizard._get_report_data(self.project_b)
        self.assertFalse(data["bag"])
        self.assertIn("Horas registradas en Proyecto B", data["notes"][0])
        text = self._pdf_text(wizard)
        self.assertNotIn("HORAS DISPONIBLES", text)
        self.assertNotIn("SALDO", text)

    def test_exceeded_bag(self):
        self._log(self.task, "2026-10-25", 24)
        wizard = self._wizard()
        self.assertEqual(wizard.balance_hours, -6)
        self.assertIn("supera la bolsa en 6.0 h", wizard.warnings)
        self.assertIn("supera la bolsa contratada en 6.0 h", wizard.notes)
        self.assertTrue(self._pdf_text(wizard))

    def _pdf_text(self, wizard):
        name, content = wizard._generate()
        self.assertTrue(name.endswith(".pdf"))
        reader = PdfFileReader(io.BytesIO(content), strict=False)
        return " ".join(page.extractText() for page in reader.pages)

    def test_both_layouts_for_any_project(self):
        support = self._pdf_text(self._wizard(report_type="support"))
        self.assertIn("Informe de gestión de horas de soporte", support)
        services = self._pdf_text(self._wizard(report_type="services"))
        self.assertIn("Informe de horas de servicios profesionales", services)
        self.assertIn("Página 1 de 2", support)

    def test_long_report_has_several_pages(self):
        for day in range(1, 31):
            self._log(self.task, f"2026-10-{day:02d}", 0.25, name="Palabra larga " * 60)
        for report_type in ("support", "services"):
            name, content = self._wizard(report_type=report_type)._generate()
            reader = PdfFileReader(io.BytesIO(content), strict=False)
            self.assertGreater(len(reader.pages), 3)

    def test_wrap_text_breaks_long_words(self):
        lines = wrap_text("x" * 300, "Inter-Regular", 8, 100)
        self.assertGreater(len(lines), 1)
        self.assertEqual("".join(lines), "x" * 300)

    def test_several_projects(self):
        projects = self.project + self.project_b
        wizard = self._wizard(projects)
        self.assertFalse(wizard.single_document)
        name, content = wizard._generate()
        self.assertTrue(name.endswith(".zip"))
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            self.assertEqual(len(archive.namelist()), 2)
            self.assertTrue(all(
                archive.read(item).startswith(b"%PDF") for item in archive.namelist()
            ))
        self.assertIn("no muestra saldo", wizard.warnings)
        wizard.output_mode = "consolidated"
        self.assertIn("se descuentan de la bolsa de los demás", wizard.warnings)
        data = wizard._get_report_data(wizard.project_ids)
        self.assertEqual((data["bag"], data["accumulated"], data["balance"]), (30, 14, 16))
        self.assertIn(("Proyecto B – Tarea B", 2), data["groups"])
        self.assertTrue(wizard._generate()[0].endswith(".pdf"))

    def test_projects_of_one_client(self):
        with self.assertRaisesRegex(UserError, "mismo cliente"):
            self._wizard(self.project + self.foreign)
        wizard = self._wizard()
        self.assertEqual(wizard.available_project_ids, self.project + self.project_b)
        wizard.project_ids = self.foreign
        with self.assertRaises(ValidationError):
            wizard.action_generate()

    def test_form_changes_client(self):
        Wizard = self.env["project.hours.report.wizard"].with_user(self.manager)
        with Form(Wizard.with_context(
            active_model="project.project", active_ids=self.project.ids,
        )) as form:
            self.assertEqual(form.period_hours, 12)
            form.partner_id = self.other_customer
            self.assertEqual(form.project_ids.ids, self.foreign.ids)
            self.assertEqual(form.client_name, "Otro cliente")
            self.assertEqual(form.period_hours, 6)
            self.assertIn("Otro cliente", form.subtitle)

    def test_form_from_the_menu(self):
        Wizard = self.env["project.hours.report.wizard"].with_user(self.responsible)
        with Form(Wizard) as form:
            self.assertEqual(form.available_partner_ids.ids, self.customer.ids)
            form.partner_id = self.customer
            self.assertFalse(form.project_ids)
            form.project_ids.add(self.project)
            self.assertEqual(form.period_hours, 12)

    def test_staffing_hours_without_task(self):
        service = self.env["project.project"].create({
            "name": "Staffing", "partner_id": self.customer.id,
            "project_type": "staffing", "user_id": self.manager.id,
        })
        self.env["project.task.time.entry"].create({
            "project_id": service.id, "employee_id": self.ana.id, "date": "2026-10-06",
            "unit_amount": 8, "name": "Servicio",
        })
        data = self._wizard(service)._get_report_data(service)
        self.assertEqual(data["groups"], [("Staffing", 8)])
        self.assertEqual(data["lines"][0]["state"], "Finalizado")

    # Permisos ---------------------------------------------------------

    def test_responsible_only_own_projects(self):
        wizard = self._wizard(user=self.responsible)
        self.assertEqual(wizard.available_project_ids, self.project + self.project_b)
        self.assertEqual(wizard.action_generate()["type"], "ir.actions.act_url")
        with self.assertRaises(AccessError):
            self._wizard(self.foreign, user=self.responsible)

    def test_foreign_totals_do_not_leak(self):
        wizard = self._wizard(user=self.responsible)
        self.assertFalse(wizard._get_hours(self.foreign)["entries"])
        with self.assertRaises(AccessError):
            wizard.write({
                "partner_id": self.other_customer.id,
                "project_ids": [Command.set(self.foreign.ids)],
            })
            wizard.action_generate()

    def test_user_and_client_have_no_access(self):
        for user in (self.worker, self.client):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self._wizard(user=user)
        self.assertTrue(self.project.with_user(self.responsible).can_generate_hours_report)
        self.foreign_task.user_ids = self.responsible
        self.assertFalse(self.foreign.with_user(self.responsible).can_generate_hours_report)

    def test_bag_permissions(self):
        self.project.with_user(self.responsible).write({
            "hour_bag_line_ids": [Command.create({"date": "2026-11-01", "hours": 5})],
        })
        self.assertEqual(self.project.with_user(self.responsible).hour_bag_total, 35)
        self.assertEqual(self.project.with_user(self.responsible).hour_bag_balance, 23)
        self.assertEqual(self.project.with_user(self.worker).hour_bag_total, 0)
        Line = self.env["project.hour.bag.line"]
        with self.assertRaises(AccessError):
            Line.with_user(self.responsible).create({"project_id": self.foreign.id, "hours": 5})
        for user in (self.worker, self.client):
            with self.assertRaises(AccessError):
                Line.with_user(user).create({"project_id": self.project.id, "hours": 5})
        with self.assertRaises(AccessError):
            self.project.with_user(self.client).read(["hour_bag_total"])
        with self.assertRaises(ValidationError):
            Line.create({"project_id": self.project.id, "hours": 0})

    def test_activity_type_catalogue(self):
        Type = self.env["project.activity.type"]
        with self.assertRaises(ValidationError):
            Type.create({"name": self.types[0].name.upper()})
        self.assertTrue(Type.with_user(self.manager).create({"name": "Nuevo tipo"}))
        self.assertTrue(Type.with_user(self.worker).search([]))
        with self.assertRaises(AccessError):
            Type.with_user(self.worker).create({"name": "Otro tipo"})

    def test_activity_type_is_inherited_from_main_task(self):
        Task = self.env["project.task"]
        grandchild = Task.create({
            "name": "Nieta", "project_id": self.project.id, "parent_id": self.subtask.id,
        })
        entry = self._log(grandchild, "2026-10-26", 1)
        self.assertEqual((self.subtask | grandchild).work_activity_type_id, self.types[0])
        self.assertEqual(entry.activity_type_id, self.types[0])

        # A change on the main task reaches every level and the logged hours.
        self.task.user_ids = self.worker
        self.task.with_user(self.worker).work_activity_type_id = self.types[1]
        self.assertEqual((self.subtask | grandchild).work_activity_type_id, self.types[1])
        self.assertEqual(entry.activity_type_id, self.types[1])

        # Subtasks cannot have a type of their own.
        for task in (self.subtask, grandchild):
            with self.assertRaises(ValidationError):
                task.work_activity_type_id = self.types[0]
                task.flush_recordset()
        with self.assertRaises(ValidationError):
            Task.create({
                "name": "Otra", "project_id": self.project.id, "parent_id": self.task.id,
                "work_activity_type_id": self.types[0].id,
            })

        # Moved below another main task, it takes the type of that one.
        other = Task.create({
            "name": "Incidente dos", "project_id": self.project.id,
            "work_activity_type_id": self.types[0].id,
        })
        self.subtask.parent_id = other
        self.assertEqual((self.subtask | grandchild).work_activity_type_id, self.types[0])
        self.assertEqual(entry.activity_type_id, self.types[0])
        # Turned into a main task, it keeps its type and can change it.
        self.subtask.parent_id = False
        self.assertEqual(self.subtask.work_activity_type_id, self.types[0])
        self.subtask.work_activity_type_id = self.types[1]
        self.assertEqual(entry.activity_type_id, self.types[1])
        self.assertEqual(
            self._wizard()._get_report_data(self.project)["types"],
            [(self.types[1].name, 13)],
        )
        self.task.work_activity_type_id = False
        self.assertEqual(
            self._wizard()._get_report_data(self.project)["types"],
            [(self.types[1].name, 4), ("Sin clasificar", 9)],
        )

    def test_activity_type_is_read_only_on_subtask_form(self):
        view = "project.view_task_form2"
        with Form(self.task.with_user(self.manager), view=view) as form:
            form.work_activity_type_id = self.types[1]
        with Form(self.subtask.with_user(self.manager), view=view) as form:
            self.assertEqual(form.work_activity_type_id, self.types[1])
            with self.assertRaises(AssertionError):
                form.work_activity_type_id = self.types[0]

    def test_client_cannot_use_activity_type(self):
        self.task.user_ids = self.client
        task = self.task.with_user(self.client)
        with self.assertRaises(AccessError):
            task.read(["work_activity_type_id"])
        with self.assertRaises(AccessError):
            task.work_activity_type_id = self.types[1]
        self.assertNotIn(
            "work_activity_type_id",
            task.get_view(self.env.ref("project.view_task_form2").id, "form")["arch"],
        )

    def test_open_incomplete_records(self):
        self.task.work_activity_type_id = False
        entry = self._log(self.subtask, "2026-10-26", 1, name=False)
        wizard = self._wizard(user=self.responsible)
        self.assertEqual((wizard.unclassified_count, wizard.incomplete_count), (1, 1))
        self.assertIn("registros sin tipo", wizard.warnings)
        action = wizard.action_open_incomplete_entries()
        self.assertEqual(
            self.env["project.task.time.entry"].search(action["domain"]), entry,
        )
        # Hours of a subtask lead to its main task, where the type is set.
        action = wizard.action_open_unclassified_tasks()
        tasks = self.env["project.task"].with_user(self.responsible).search(action["domain"])
        self.assertEqual(tasks, self.task)
        tasks.work_activity_type_id = self.types[0]
        wizard = self._wizard(user=self.responsible)
        self.assertEqual((wizard.unclassified_count, wizard.incomplete_count), (0, 1))


@tagged("post_install", "-at_install")
@freeze_time("2026-11-27")
class TestProjectGeneralHoursReport(HoursReportCase, TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_report_data()

    def _general(self, user=None, **values):
        return self.env["project.general.hours.report.wizard"].with_user(
            user or self.manager
        ).create({
            "date_from": "2026-10-01", "date_to": "2026-11-27",
            "employee_ids": [Command.set((self.ana + self.beto).ids)], **values,
        })

    def _document(self, wizard):
        action = wizard.action_generate()
        self.assertTrue(wizard.file_name.endswith(".docx"))
        self.assertIn(wizard.file_name, action["url"])
        archive = zipfile.ZipFile(io.BytesIO(base64.b64decode(wizard.file_data)))
        self.assertFalse(archive.testzip())
        document = etree.fromstring(archive.read("word/document.xml"))
        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        anchors = {node.get(f"{namespace}anchor") for node in document.iter(f"{namespace}hyperlink")}
        names = [node.get(f"{namespace}name") for node in document.iter(f"{namespace}bookmarkStart")]
        self.assertLessEqual(anchors - {None}, set(names))
        self.assertEqual(len(names), len(set(names)))
        for table in document.iter(f"{namespace}tbl"):
            columns = len(table.findall(f"{namespace}tblGrid/{namespace}gridCol"))
            for row in table.findall(f"{namespace}tr"):
                spans = row.findall(f"{namespace}tc/{namespace}tcPr/{namespace}gridSpan")
                cells = len(row.findall(f"{namespace}tc"))
                extra = sum(int(span.get(f"{namespace}val")) - 1 for span in spans)
                self.assertEqual(cells + extra, columns)
        return "\n".join(
            "".join(node.itertext(f"{namespace}t")) for node in document.iter(f"{namespace}p")
        )

    def test_formats(self):
        self.assertEqual(format_hour_minutes(1550 + 26 / 60), "1.550:26")
        self.assertEqual(format_hour_minutes(7.999), "8:00")
        self.assertEqual(format_share(1, 3), "33 %")
        self.assertEqual(format_share(9.7, 100), "9,7 %")
        self.assertEqual(format_share(0, 5), "0 %")
        self.assertEqual(format_share(5, 0), "—")

    def test_months_and_occupancy(self):
        data = self._general()._get_report_data()
        october, november = data["months"]
        self.assertEqual((october["workdays"], october["holidays_text"]), (21, "12 de octubre"))
        self.assertEqual(november["title"], "Noviembre 2026 (al 27)")
        self.assertEqual((november["workdays"], november["holidays_text"]),
                         (18, "2 y 16 de noviembre"))
        ana, beto = data["employees"]
        # Internal tasks are work of the team: this report counts them.
        self.assertEqual(ana["months"][0]["hours"], 22)
        self.assertEqual(ana["months"][0]["capacity"], october["workday_hours"])
        self.assertEqual(ana["months"][0]["projects"][0], ("Proyecto A", 14))
        self.assertIn(date(2026, 10, 12), ana["months"][0]["holidays"])
        self.assertEqual(beto["months"][0]["hours"], 0)
        self.assertIn("Sin horas en noviembre.", ana["observation"])
        self.assertFalse(beto["observation"])

    def test_observation_rules(self):
        self._log(self.task, "2026-10-12", 2)
        self._log(self.task, "2026-10-17", 13)
        for day in (2, 9, 10):
            self._log(self.task, f"2026-10-{day:02d}", 8, employee=self.beto)
        data = self._general(period_type="month", month="10", year=2026)._get_report_data()
        ana = data["employees"][0]["observation"]
        self.assertIn("2:00 h en el festivo del 12", ana)
        self.assertIn("13:00 h el sábado 17", ana)
        self.assertIn("hasta 13:00 h (sábado 17)", ana)
        self.assertIn("no registra horas del 6 al 16", ana)
        text = "\n".join(
            "".join(part[0] if isinstance(part, tuple) else part for part in item)
            for item in data["observations"]
        )
        self.assertIn("Horas en fines de semana: Ana Informe (13:00 h) y Beto", text)
        self.assertIn("Horas trabajadas en festivos: Ana Informe (2:00 h)", text)

    def test_document(self):
        text = self._document(self._general())
        for expected in (
            "Informe General de Horas por Empleado – Octubre y Noviembre 2026", "27 / 11 / 2026",
            "Objetivo", "Total (3 proyectos)", "Total equipo (2 empleados)",
            "Beto <Informe> & Co", "Octubre 2026 · jornada de 168 h", "Observaciones",
            "Figura 1. Octubre 2026, vista por empleado (días 1 a 16).",
            "Periodo: 1 de octubre al 27 de noviembre de 2026.",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("{{", text)

    def test_document_options(self):
        text = self._document(self._general(
            include_evidence=False, include_observations=False, include_without_hours=False,
            employee_ids=False, company_type="tdp", period_type="month", month="10", year=2026,
        ))
        self.assertNotIn("Figura 1", text)
        self.assertNotIn("Observación", text)
        self.assertNotIn("Beto", text)
        self.assertIn("Ana Informe", text)
        self._document(self._general(date_from="2026-08-15"))
        self._document(self._general(date_from="2026-10-31", date_to="2026-11-01"))

    def test_invalid_periods(self):
        with self.assertRaisesRegex(UserError, "hasta 4 meses"):
            self._general(date_from="2026-07-31").action_generate()
        for values in (
            {"date_from": "2026-12-01", "date_to": "2026-12-31"},
            {"date_from": "2026-11-10", "date_to": "2026-11-01"},
        ):
            with self.assertRaisesRegex(UserError, "periodo válido"):
                self._general(**values).action_generate()

    def test_only_managers(self):
        for user in (self.responsible, self.worker, self.client):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self._general(user=user)


@tagged("post_install", "-at_install")
class TestHoursReportDownload(HoursReportCase, HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_report_data()

    def test_only_the_author_downloads(self):
        action = self._wizard(user=self.responsible).action_generate()
        self.env.flush_all()
        self.authenticate("report_responsible", "report_responsible")
        response = self.url_open(action["url"])
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))
        for login in ("report_other", "report_worker", "report_client"):
            self.authenticate(login, login)
            response = self.url_open(action["url"])
            self.assertFalse(response.content.startswith(b"%PDF"), login)
